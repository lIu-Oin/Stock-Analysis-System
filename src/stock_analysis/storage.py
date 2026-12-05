import json
from contextlib import contextmanager
from dataclasses import astuple
from pathlib import Path
import os

import duckdb

from .evidence import encode_evidence
from .migrations import migrate, schema_version
from .models import DataError
SCHEMA = """
CREATE TABLE IF NOT EXISTS stock_info (
    symbol VARCHAR NOT NULL, name VARCHAR NOT NULL, source VARCHAR NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL, PRIMARY KEY (symbol, source)
);
CREATE TABLE IF NOT EXISTS daily_prices (
    symbol VARCHAR NOT NULL, trade_date DATE NOT NULL, trade_time TIMESTAMPTZ NOT NULL,
    adjust VARCHAR NOT NULL CHECK (adjust IN ('none', 'forward')),
    open DOUBLE NOT NULL, high DOUBLE NOT NULL, low DOUBLE NOT NULL, close DOUBLE NOT NULL,
    volume DOUBLE NOT NULL CHECK (volume >= 0), turnover DOUBLE NOT NULL CHECK (turnover >= 0),
    currency VARCHAR NOT NULL, source VARCHAR NOT NULL, updated_at TIMESTAMPTZ NOT NULL,
    CHECK (high >= greatest(open, close, low) AND low <= least(open, close)),
    PRIMARY KEY (symbol, trade_date, adjust, source)
);
CREATE TABLE IF NOT EXISTS quote_snapshot (
    symbol VARCHAR NOT NULL, trade_time TIMESTAMPTZ NOT NULL, adjust VARCHAR NOT NULL,
    last DOUBLE NOT NULL, open DOUBLE NOT NULL, high DOUBLE NOT NULL, low DOUBLE NOT NULL,
    previous_close DOUBLE NOT NULL, change_pct DOUBLE NOT NULL,
    volume DOUBLE NOT NULL CHECK (volume >= 0), turnover DOUBLE NOT NULL CHECK (turnover >= 0),
    currency VARCHAR NOT NULL, source VARCHAR NOT NULL, updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (symbol, trade_time, source)
);
CREATE TABLE IF NOT EXISTS sync_records (
    run_id UUID PRIMARY KEY, symbol VARCHAR NOT NULL, source VARCHAR NOT NULL, adjust VARCHAR NOT NULL,
    start_date DATE NOT NULL, end_date DATE NOT NULL, started_at TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ NOT NULL, status VARCHAR NOT NULL,
    written_rows INTEGER NOT NULL, no_bar_dates DATE[] NOT NULL, error VARCHAR
);
"""


class MarketStorage:
    def __init__(self, path: str | Path = "data/market.duckdb"):
        self.path = Path(path).resolve()

    @contextmanager
    def _connection(self, *, read_only=False):
        with duckdb.connect(str(self.path), read_only=read_only,
                            config={"autoinstall_known_extensions": "false"}) as con:
            con.execute("SET TimeZone = 'UTC'")
            yield con

    @contextmanager
    def connect(self):
        with self._lock("write"):
            if not self.path.is_file():
                raise DataError("数据库不存在，请先运行 init")
            with self._connection() as con:
                schema_version(con)
                yield con

    @contextmanager
    def connect_read_only(self):
        if not self.path.is_file():
            raise DataError("数据库不存在，请先运行 init")
        with self._connection(read_only=True) as con:
            schema_version(con)
            yield con

    def initialize(self):
        with self._lock("write"):
            create = not self.path.exists()
            with self._connection(read_only=not create) as con:
                if create:
                    with self.transaction(con):
                        con.execute(SCHEMA)
                        migrate(con)
                return create, schema_version(con)

    def collection_lock(self):
        return self._lock("collection")

    @contextmanager
    def _lock(self, operation):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and self.path.stat().st_nlink > 1:
            raise DataError("写入拒绝使用存在硬链接的数据库")
        conflict = f"数据库锁冲突（{operation}）：{self.path.name}"
        if os.name == "nt":
            from ctypes import WinDLL, wintypes

            kernel = WinDLL("kernel32", use_last_error=True)
            drive_type = kernel.GetDriveTypeW
            drive_type.argtypes = (wintypes.LPCWSTR,)
            drive_type.restype = wintypes.UINT
            # Remote and unknown volumes need a lock shared by all hosts.
            if drive_type(self.path.anchor) in (2, 3, 6):
                with self._windows_mutex(kernel, operation, conflict):
                    yield
                return

        lock_path = self.path.with_name(self.path.name + f".{operation}.lock")
        with lock_path.open("a+b") as lock:
            try:
                if os.name == "nt":
                    import msvcrt

                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    from fcntl import LOCK_EX, LOCK_NB, flock

                    flock(lock.fileno(), LOCK_EX | LOCK_NB)
            except OSError:
                raise DataError(conflict) from None
            yield

    @contextmanager
    def _windows_mutex(self, kernel, operation, conflict):
        from ctypes import WinError, get_last_error, wintypes
        from hashlib import sha256

        identity = f"{os.path.normcase(str(self.path))}:{operation}"
        digest = sha256(identity.encode("utf-8")).hexdigest()
        name = f"Global\\StockAnalysisSystem-{digest}"
        create = kernel.CreateMutexW
        create.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
        create.restype = wintypes.HANDLE
        release = kernel.ReleaseMutex
        release.argtypes = (wintypes.HANDLE,)
        release.restype = wintypes.BOOL
        close = kernel.CloseHandle
        close.argtypes = (wintypes.HANDLE,)
        close.restype = wintypes.BOOL

        # A newly created mutex is owned immediately. An existing one does not
        # confer ownership, so fail fast as the filesystem lock does.
        handle = create(None, True, name)
        error = get_last_error()
        if not handle:
            raise WinError(error)
        try:
            if error == 183:  # ERROR_ALREADY_EXISTS
                raise DataError(conflict)
            try:
                yield
            finally:
                if not release(handle):
                    raise WinError(get_last_error())
        finally:
            close(handle)

    def freeze_evidence(self, kind, symbol, source, data_date, quality_status, payload):
        data_version, content = encode_evidence(payload)
        with self.connect() as con, self.transaction(con):
            if schema_version(con) < 1:
                raise DataError("冻结证据需要先显式执行 migrate-db")
            key = (kind, symbol, source, data_date, data_version)
            con.execute("""
                INSERT INTO research_evidence (kind, symbol, source, data_date,
                    data_version, schema_version, quality_status, payload)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING
            """, (*key, 1, quality_status, content))
            return self._read_evidence(con, key)

    def read_evidence(self, kind, symbol, source, data_date, data_version):
        with self.connect_read_only() as con:
            exists, = con.execute("""
                SELECT count(*) FROM information_schema.tables
                WHERE table_schema = 'main' AND table_name = 'research_evidence'
            """).fetchone()
            if not exists:
                return None
            return self._read_evidence(con, (kind, symbol, source, data_date, data_version))

    def _read_evidence(self, con, key):
        records = self.rows(con, """
            SELECT * FROM research_evidence WHERE kind = ? AND symbol = ? AND source = ?
                AND data_date = ? AND data_version = ?
        """, key)
        if not records:
            return None
        record = records[0]
        record["payload"] = json.loads(record["payload"])
        return record

    @staticmethod
    @contextmanager
    def transaction(connection):
        connection.begin()
        try:
            yield
            connection.commit()
        except BaseException:
            connection.rollback()
            raise

    @staticmethod
    def rows(connection, sql, params=()):
        result = connection.execute(sql, params)
        names = [column[0] for column in result.description]
        return [dict(zip(names, row)) for row in result.fetchall()]

    @staticmethod
    def save_stocks(connection, stocks):
        if stocks:
            connection.executemany("""
                INSERT INTO stock_info (symbol, name, source, updated_at) VALUES (?, ?, ?, ?)
                ON CONFLICT (symbol, source) DO UPDATE SET
                    name = excluded.name, updated_at = excluded.updated_at
            """, [astuple(stock) for stock in stocks])

    @staticmethod
    def save_quote(connection, quote):
        connection.execute("""
            INSERT INTO quote_snapshot VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (symbol, trade_time, source) DO UPDATE SET
                adjust = excluded.adjust, last = excluded.last, open = excluded.open,
                high = excluded.high, low = excluded.low, previous_close = excluded.previous_close,
                change_pct = excluded.change_pct, volume = excluded.volume,
                turnover = excluded.turnover, currency = excluded.currency, updated_at = excluded.updated_at
        """, astuple(quote))

    @staticmethod
    def save_daily(connection, bars):
        if bars:
            connection.executemany("""
                INSERT INTO daily_prices (symbol, trade_date, trade_time, adjust, open, high, low, close,
                    volume, turnover, currency, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (symbol, trade_date, adjust, source) DO UPDATE SET
                    trade_time = excluded.trade_time, open = excluded.open, high = excluded.high,
                    low = excluded.low, close = excluded.close, volume = excluded.volume,
                    turnover = excluded.turnover, currency = excluded.currency, updated_at = excluded.updated_at
            """, [astuple(bar) for bar in bars])

    @staticmethod
    def save_sync(connection, values):
        connection.execute("""
            INSERT INTO sync_records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, values)

    def daily(self, connection, symbol, source, adjust, start, end, lookback=0):
        key = (symbol, source, adjust)
        previous = self.rows(connection, """
            SELECT * FROM daily_prices WHERE symbol = ? AND source = ? AND adjust = ?
                AND trade_date < ? ORDER BY trade_date DESC LIMIT ?
        """, (*key, start, lookback)) if lookback else []
        current = self.rows(connection, """
            SELECT * FROM daily_prices WHERE symbol = ? AND source = ? AND adjust = ?
                AND trade_date BETWEEN ? AND ? ORDER BY trade_date
        """, (*key, start, end))
        return list(reversed(previous)) + current

    def coverage(self, connection, symbol, source, adjust, start, end, recheck_after):
        available = self.rows(connection, """
            SELECT trade_date FROM daily_prices WHERE symbol = ? AND source = ?
                AND adjust = ? AND trade_date BETWEEN ? AND ?
        """, (symbol, source, adjust, start, end))
        checked = self.rows(connection, """
            SELECT DISTINCT day AS trade_date FROM sync_records,
                UNNEST(no_bar_dates) AS dates(day)
            WHERE symbol = ? AND source = ? AND adjust = ? AND status = 'ok'
                AND finished_at >= ? AND day BETWEEN ? AND ?
        """, (symbol, source, adjust, recheck_after, start, end))
        return {row["trade_date"] for row in available}, {row["trade_date"] for row in checked}

    def bounds(self, connection, symbol, source, adjust):
        return connection.execute("""
            SELECT min(trade_date), max(trade_date) FROM daily_prices
            WHERE symbol = ? AND source = ? AND adjust = ?
        """, (symbol, source, adjust)).fetchone()

    def status(self, connection):
        version = schema_version(connection)
        tables = ["stock_info", "daily_prices", "quote_snapshot", "sync_records"]
        if version >= 1:
            tables.append("research_evidence")
        if version >= 2:
            tables.extend(("api_sync_runs", "api_sync_checkpoints", "api_raw_responses",
                           "api_normalized_records"))
        if version >= 3:
            tables.extend(("market_calendar_evidence", "security_status_evidence",
                           "daily_release_evidence", "api_record_observations", "corporate_action_coverage"))
        if version >= 4:
            tables.extend(("collection_task_definitions", "collection_attempts"))
        if version >= 5:
            tables.extend(("research_workflow_tasks", "research_workflow_events", "report_archives"))
        if version >= 6:
            tables.append("quant_results")
        if version >= 7:
            tables.append("formal_report_archives")
        counts = {name: connection.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
                  for name in tables}
        return {
            "path": str(self.path),
            "schema_version": version,
            "v1_checksum": "HISTORICAL_NOT_RECORDED" if version else None,
            "counts": counts,
            "incomplete_collections": self.rows(connection, """
                SELECT run_id, symbol, status, started_at FROM api_sync_runs
                WHERE status <> 'COMPLETE_REQUESTS' ORDER BY started_at DESC LIMIT 10
            """) if version >= 2 else [],
            "collection_freshness": self.rows(connection, """
                SELECT endpoint_id, max(fetched_at) AS last_observed_at FROM api_raw_responses
                WHERE http_status = 200 AND business_status = 0 GROUP BY endpoint_id ORDER BY endpoint_id
            """) if version >= 2 else [],
            "coverage": self.rows(connection, """
                SELECT symbol, source, adjust, count(*) AS row_count, min(trade_date) AS start_date,
                    max(trade_date) AS end_date, max(updated_at) AS updated_at
                FROM daily_prices GROUP BY symbol, source, adjust ORDER BY symbol, source, adjust
            """),
            "recent_syncs": self.rows(connection, """
                SELECT * FROM sync_records ORDER BY finished_at DESC LIMIT 10
            """),
        }
