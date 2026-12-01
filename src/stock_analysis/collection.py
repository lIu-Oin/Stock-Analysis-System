"""Explicit single-stock collection with immutable page evidence and resumable writes."""

import json
from calendar import monthrange
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from hashlib import file_digest, sha256
from pathlib import Path
from uuid import UUID, uuid4

from .evidence import encode_evidence
from .migrations import SCHEMA_VERSION, migrate, schema_version
from .models import MARKET_TZ, DailyPrice, DataError, MarketError, stock_code, validate_prices, validate_window
from .providers.raw_hithink import fetch_raw
from .queries import QUERIES, _index_code
from .quality import release_cutoff, utc_now

STATEMENTS = ("income-statement", "balance-sheet", "cash-flow-statement")
ENDPOINTS = {
    "calendar": "/api/a-share/calendar/trading-days",
    "daily": "/api/a-share/prices/historical-batch",
    "quote": "/api/a-share/prices/snapshot",
    "corporate-actions": "/api/a-share/corporate-actions/adjustment-factors",
    **{name: QUERIES[name][1] for name in (
        "valuation", "auction", "financial-indicators", "index-daily", "sector-members", "stock-news", *STATEMENTS,
    )},
}


def five_year_start(end):
    try:
        return end.replace(year=end.year - 5)
    except ValueError:
        return end.replace(year=end.year - 5, day=28)


def _ms(day, clock=time.min):
    return int(datetime.combine(day, clock, MARKET_TZ).timestamp() * 1000)


def _stamp(value):
    if type(value) is not int or value <= 0:
        raise DataError("响应时间戳无效")
    return datetime.fromtimestamp(value / 1000, MARKET_TZ)


def collection_pages(symbol, start, end, endpoints, indices=(), adjustments=("none", "forward"), *, coherent_forward=False):
    for name in endpoints:
        if name == "calendar":
            yield name, {}
        elif name in ("valuation", "quote", "auction"):
            yield name, {"thscodes": symbol, **({"stage": "final"} if name == "auction" else {})}
        elif name == "corporate-actions":
            yield name, {"thscode": symbol, "from": start.isoformat(), "to": end.isoformat()}
        elif name == "stock-news":
            yield name, {"thscode": symbol, "offset": "first"}
        elif name in ("index-daily", "sector-members"):
            for code in indices:
                params = {"thscode": code}
                if name == "index-daily":
                    params.update(interval="1d", start=_ms(start), end=_ms(end, time(23, 59, 59, 999000)))
                yield name, params
        elif name in STATEMENTS:
            yield name, {"thscode": symbol, "period": "quarterly",
                         "start": _ms(start), "end": _ms(end, time(23, 59, 59, 999000))}
        elif name == "financial-indicators":
            for year in range(start.year, end.year + 1):
                for quarter, month in enumerate((3, 6, 9, 12), 1):
                    period_end = date(year, month, monthrange(year, month)[1])
                    if start <= period_end <= end:
                        yield name, {"thscode": symbol, "report": f"{year}-{quarter}"}
        else:
            first = start
            while first <= end:
                last = min(end, date(first.year, 12, 31))
                for adjustment in adjustments:
                    if coherent_forward and adjustment == "forward":
                        continue
                    yield name, {"thscodes": symbol, "interval": "1d", "adjust": adjustment,
                                 "start": _ms(first), "end": _ms(last, time(23, 59, 59, 999000))}
                first = last + timedelta(days=1)
            if coherent_forward and "forward" in adjustments:
                yield name, {"thscodes": symbol, "interval": "1d", "adjust": "forward",
                             "start": _ms(start), "end": _ms(end, time(23, 59, 59, 999000))}


def _json_exact(value):
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise DataError("非有限数值")
        return str(value)
    if isinstance(value, dict):
        return {key: _json_exact(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_exact(item) for item in value]
    return value


def _object_rows(rows):
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise DataError("响应 item 须为对象列表")
    return rows


def normalize_page(name, params, symbol, data, fetched_at):
    if not isinstance(data, dict):
        raise DataError("响应 data 须为对象")
    if name == "financial-indicators":
        if data.get("thscode") != symbol or data.get("report") != params["report"]:
            raise DataError("财务指标报告期或证券不符")
        year, quarter = map(int, params["report"].split("-"))
        month = quarter * 3
        day = date(year, month, monthrange(year, month)[1])
        result = {}
        for group in _object_rows(data["abilities"]):
            ability = group["ability"]
            if not isinstance(ability, str) or not ability:
                raise DataError("财务指标能力标识无效")
            for indicator in _object_rows(group["indicators"]):
                identifier, value = indicator["index_id"], indicator["value"]
                if not isinstance(identifier, str) or not identifier or not (value is None or isinstance(value, str)):
                    raise DataError("财务指标字段类型无效")
                key = f"{params['report']}:{ability}:{identifier}"
                digest, fields = encode_evidence({"ability": ability, **indicator})
                record = (symbol, key, day, None, None, None, None, digest, fields)
                if key in result and result[key] != record:
                    raise DataError("同一报告期存在冲突财务指标")
                result[key] = record
        return list(result.values())
    if name == "stock-news":
        if (type(data.get("has_more")) is not bool or (data["has_more"] and
                (not isinstance(data.get("offset"), str) or not (1 <= len(data["offset"]) <= 4096)))):
            raise DataError("新闻分页元数据无效")
        rows = _object_rows(data["items"])
    else:
        rows = _object_rows(data["item"])
    adjustment = params.get("adjust")
    if name == "index-daily" and ("adjust" not in data or data["adjust"] is not None):
        raise DataError("指数日K复权口径无效")
    scope = params.get("thscode") if name in ("index-daily", "sector-members") else symbol
    if name == "corporate-actions" and data.get("thscode") != symbol:
        raise DataError("公司行动证券不符")
    if name == "daily":
        if (data.get("interval") != "1d" or data.get("adjust") != adjustment
                or len(rows) != 1 or rows[0].get("thscode") != symbol):
            raise DataError("日K分组、周期或复权口径不符")
        rows = _object_rows(rows[0]["item"])
    seen = {}
    for row in rows:
        target = "A_SHARE" if name == "calendar" else scope
        if (name not in ("daily", "calendar", "corporate-actions", "index-daily", "sector-members", "stock-news")
                and row.get("thscode") != symbol):
            raise DataError("返回标的与请求不符")
        observed = published = day = currency = None
        if name in ("daily", "calendar", "index-daily"):
            observed = _stamp(row["date_ms"])
            day = observed.date()
            if day.weekday() >= 5:
                raise DataError("交易日落在周末")
            if name == "calendar" and row["date"] != day.strftime("%Y%m%d"):
                raise DataError("日历日期与时间戳不一致")
            if name in ("daily", "index-daily"):
                if not _stamp(params["start"]).date() <= day <= _stamp(params["end"]).date():
                    raise DataError("日K超出请求范围")
                if name == "daily":
                    _daily_bar(symbol, row, adjustment, fetched_at)
                else:
                    _ohlcv(row)
                currency = "CNY"
            key = f"{day}:{adjustment or ''}"
        elif name == "sector-members":
            observed = _stamp(data["timestamp"])
            day = observed.date()
            key = f"{observed.isoformat()}:{stock_code(row['thscode'])}"
        elif name == "stock-news":
            key = row["id"]
            if not isinstance(key, str) or not key or not isinstance(row.get("title"), str):
                raise DataError("新闻 ID 或标题无效")
            published = _stamp(row["publish_time_ms"]) if row.get("publish_time_ms") is not None else None
            day = published.date() if published else None
        elif name == "valuation":
            observed = _stamp(data["timestamp"]) if data.get("timestamp") is not None else None
            day = observed.date() if observed else None
            key = observed.isoformat() if observed else "no-upstream-timestamp"
            for field in ("pe_ttm", "pe_mrq", "pb_mrq", "ps_ttm", "pcf_ttm"):
                value = row[field]
                if value is not None and type(value) not in (int, Decimal):
                    raise DataError("估值字段类型无效")
        elif name in ("quote", "auction"):
            observed = _stamp(data["timestamp"])
            day = observed.date()
            currency = "CNY"
            key = observed.isoformat()
            if name == "quote":
                values = [row[field] for field in ("open_price", "high_price", "low_price",
                                                   "last_price", "volume", "turnover")]
                if any(type(value) not in (int, Decimal) for value in values):
                    raise DataError("股票快照数值无效")
                validate_prices(*map(float, values))
            else:
                phase, status = data.get("auction_phase"), data.get("data_status")
                if (phase, status) not in (("final", "ready"), ("closed", "final")):
                    raise DataError("集合竞价正式快照状态未确认")
                row = {**row, "auction_phase": phase, "data_status": status}
        elif name == "corporate-actions":
            observed = _stamp(row["ex_date_ms"])
            day = observed.date()
            if (row.get("ticker") != symbol.split(".")[0]
                    or not date.fromisoformat(params["from"]) <= day <= date.fromisoformat(params["to"])):
                raise DataError("公司行动日期或证券不符")
            for field in ("dividend_per_share", "per_share_bonus"):
                if type(row[field]) not in (int, Decimal) or row[field] < 0:
                    raise DataError("公司行动字段无效")
            key = day.isoformat()
        elif name in STATEMENTS:
            observed = _stamp(row["period_end_ms"])
            day = observed.date()
            published = _stamp(row["report_date_ms"]) if row.get("report_date_ms") is not None else None
            currency = row["currency"]
            if (currency != "CNY" or row.get("period") != params["period"]
                    or not _stamp(params["start"]).date() <= day <= _stamp(params["end"]).date()):
                raise DataError("财报币种、周期或日期不符")
            key = f"{day}:{row['period']}"
        digest, fields = encode_evidence(_json_exact(row))
        record = (target, key, day, observed, published, adjustment, currency, digest, fields)
        if key in seen and seen[key] != record:
            raise DataError("同一业务键存在冲突记录")
        seen[key] = record
    return list(seen.values())


def _daily_bar(symbol, row, adjustment, fetched_at):
    stamp = _stamp(row["date_ms"])
    values = _ohlcv(row)
    if adjustment == "none" and (values[4] or values[5]) and min(values[:4]) <= 0:
        raise DataError("不复权有效日K的价格须为正")
    return DailyPrice(symbol, stamp.date(), stamp, adjustment, *values,
                      "CNY", "hithink", fetched_at)


def _ohlcv(row):
    units = {"currency": "CNY", "volume_unit": "shares", "turnover_unit": "CNY"}
    if any(key in row and row[key] != unit for key, unit in units.items()):
        raise DataError("行情明示的币种或单位与接口口径不符")
    fields = ("open_price", "high_price", "low_price", "close_price", "volume", "turnover")
    values = [row[field] for field in fields]
    if any(type(value) not in (float, int, Decimal) for value in values):
        raise DataError("日K数值字段类型无效")
    values = list(map(float, values))
    validate_prices(*values)
    return values


def _checkpoint(con, run_id, page_key, name, request, status, count, error, raw_id):
    con.execute("""
        INSERT OR REPLACE INTO api_sync_checkpoints
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, now())
    """, (run_id, page_key, name, request, status, count, error, raw_id))


def _collect_page(storage, run_id, name, params, symbol, fetch):
    page_key, request = encode_evidence({"endpoint": name, "params": params})
    with storage.connect_read_only() as con:
        previous = con.execute("""
            SELECT status FROM api_sync_checkpoints WHERE run_id = ? AND page_key = ?
        """, (run_id, page_key)).fetchone()
        if previous and previous[0] in ("SUCCESS", "EMPTY"):
            return
    raw_id = None
    try:
        http, envelope, text, fetched_at = fetch(ENDPOINTS[name], params)
        raw_id = uuid4()
        code = envelope["code"]
        with storage.connect() as con, storage.transaction(con):
            con.execute("""
                INSERT INTO api_raw_responses VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (raw_id, run_id, name, request, http, code, text,
                  sha256(text.encode("utf-8")).hexdigest(), fetched_at))
        if http in (401, 403) or code in (2001, 2003, 2004):
            status, error, records = "BLOCKED", f"HTTP {http} / 业务码 {code}", []
        elif http != 200 or code != 0:
            status, error, records = "FAILED", f"HTTP {http} / 业务码 {code}", []
        else:
            records = normalize_page(name, params, symbol, envelope["data"], fetched_at)
            status, error = ("SUCCESS" if records else "EMPTY"), None
        with storage.connect() as con, storage.transaction(con):
            if records:
                con.executemany("""
                    INSERT INTO api_normalized_records
                    VALUES ('hithink', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING
                """, [(name, *record, raw_id) for record in records])
                if schema_version(con) >= 3:
                    con.executemany("""
                        INSERT INTO api_record_observations VALUES (?, 'hithink', ?, ?, ?, ?)
                        ON CONFLICT DO NOTHING
                    """, [(raw_id, name, record[0], record[1], record[7]) for record in records])
            _checkpoint(con, run_id, page_key, name, request, status, len(records), error, raw_id)
    except (MarketError, KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
        with storage.connect() as con, storage.transaction(con):
            _checkpoint(con, run_id, page_key, name, request, "FAILED", None,
                        type(exc).__name__, raw_id)


def collect_stock(storage, symbol, start, end, endpoints, *, indices=(), news_pages=20,
                  run_id=None, fetch=None, adjustments=("none", "forward"), clock=utc_now):
    if not 1 <= news_pages <= 20:
        raise DataError("每次新闻采集须限制为 1 至 20 页")
    if not adjustments or not set(adjustments) <= {"none", "forward"}:
        raise DataError("采集复权口径无效")
    if fetch is None:
        fetch = fetch_raw
    with storage.collection_lock():
        return _collect_stock(storage, symbol, start, end, endpoints, indices, news_pages, run_id, fetch, adjustments, clock)


def _collect_stock(storage, symbol, start, end, endpoints, indices, news_pages, run_id, fetch, adjustments, clock):
    symbol = stock_code(symbol)
    validate_window(start, end)
    if not endpoints or not set(endpoints) <= ENDPOINTS.keys():
        raise DataError("采集端点不在允许列表")
    now = clock()
    today = now.astimezone(MARKET_TZ).date()
    if end > today or start < five_year_start(end):
        raise DataError("采集窗口须在五年内，且截止日不得晚于北京时间今天")
    if end == today and {"daily", "index-daily"}.intersection(endpoints) and now < release_cutoff(today):
        raise DataError("收盘前不能采集当日正式日K")
    indices = tuple(dict.fromkeys(_index_code(code) for code in indices))
    if set(endpoints).intersection(("index-daily", "sector-members")) and not 1 <= len(indices) <= 5:
        raise DataError("板块和指数采集须显式指定 1 至 5 个上下文代码")
    plan = (symbol, start, end, dict.fromkeys(endpoints), indices, adjustments)
    pages = list(collection_pages(*plan, coherent_forward=True))
    if not pages:
        raise DataError("范围内没有可请求的页面")
    page_keys = [(name, *encode_evidence({"endpoint": name, "params": params})) for name, params in pages]
    run_id = UUID(str(run_id)) if run_id else uuid4()
    with storage.connect() as con, storage.transaction(con):
        if con.execute("""
            SELECT count(*) FROM information_schema.tables WHERE table_name = 'api_sync_runs'
        """).fetchone()[0] != 1:
            raise DataError("请先在备份并验收后的数据库运行 migrate-db")
        previous = con.execute("SELECT symbol FROM api_sync_runs WHERE run_id = ?", (run_id,)).fetchone()
        if previous:
            existing = set()
            for key, endpoint, request in con.execute("""
                SELECT page_key, endpoint_id, request_json FROM api_sync_checkpoints WHERE run_id = ?
            """, (run_id,)).fetchall():
                if endpoint != "stock-news" or json.loads(request)["params"]["offset"] == "first":
                    existing.add(key)
            if existing != {page_key for _, page_key, _ in page_keys}:
                legacy_pages = list(collection_pages(*plan))
                legacy_keys = {encode_evidence({"endpoint": name, "params": params})[0]
                               for name, params in legacy_pages}
                if existing == legacy_keys:
                    pages = legacy_pages
                else:
                    raise DataError("续传须使用相同证券、窗口和端点")
            if previous[0] != symbol:
                raise DataError("续传须使用相同证券、窗口和端点")
        else:
            con.execute("""
                INSERT INTO api_sync_runs (run_id, source, symbol, started_at, status)
                VALUES (?, 'hithink', ?, ?, 'RUNNING')
            """, (run_id, symbol, now))
            for name, page_key, request in page_keys:
                _checkpoint(con, run_id, page_key, name, request, "PENDING", None, None, None)
    news_truncated = False
    for name, params in pages:
        if name == "stock-news":
            news_truncated = _collect_news(storage, run_id, params, symbol, fetch, news_pages)
        else:
            _collect_page(storage, run_id, name, params, symbol, fetch)
    with storage.connect() as con, storage.transaction(con):
        result = collection_status(storage, con, run_id, include_quality=False)
        statuses = {page["status"] for page in result["pages"]}
        if statuses == {"BLOCKED"}:
            status = "BLOCKED"
        elif not statuses.intersection({"SUCCESS", "EMPTY"}):
            status = "FAILED"
        else:
            status = "PARTIAL" if news_truncated or statuses - {"SUCCESS", "EMPTY"} else "COMPLETE_REQUESTS"
        finished_at = clock()
        con.execute("UPDATE api_sync_runs SET status = ?, finished_at = ? WHERE run_id = ?",
                    (status, finished_at, run_id))
        return collection_status(storage, con, run_id, as_of=finished_at)


def _collect_news(storage, run_id, params, symbol, fetch, page_limit):
    seen = set()
    for _ in range(page_limit):
        cursor = params["offset"]
        if cursor in seen:
            return True
        seen.add(cursor)
        page_key, request = encode_evidence({"endpoint": "stock-news", "params": params})
        with storage.connect() as con, storage.transaction(con):
            con.execute("""
                INSERT INTO api_sync_checkpoints (run_id, page_key, endpoint_id, request_json, status)
                VALUES (?, ?, 'stock-news', ?, 'PENDING') ON CONFLICT DO NOTHING
            """, (run_id, page_key, request))
        _collect_page(storage, run_id, "stock-news", params, symbol, fetch)
        with storage.connect_read_only() as con:
            row = con.execute("""
                SELECT raw.response_json FROM api_sync_checkpoints page
                JOIN api_raw_responses raw ON page.raw_id = raw.raw_id
                WHERE page.run_id = ? AND page.page_key = ? AND page.status IN ('SUCCESS', 'EMPTY')
            """, (run_id, page_key)).fetchone()
        if not row:
            return False
        data = json.loads(row[0])["data"]
        if not data["has_more"]:
            return False
        params = {**params, "offset": data["offset"]}
    return True


def collection_status(storage, con, run_id, *, include_quality=True, as_of=None):
    runs = storage.rows(con, "SELECT * FROM api_sync_runs WHERE run_id = ?", (run_id,))
    if not runs:
        raise DataError("找不到采集任务")
    pages = storage.rows(con, """
        SELECT endpoint_id, request_json, status, row_count, error, raw_id
        FROM api_sync_checkpoints WHERE run_id = ? ORDER BY endpoint_id, page_key
    """, (run_id,))
    for page in pages:
        page["request_json"] = json.loads(page["request_json"])
    task_coverage = []
    if include_quality:
        from .repository import daily_quality

        groups = {}
        for page in pages:
            params = page["request_json"]["params"]
            key = (page["endpoint_id"], params.get("adjust"))
            groups.setdefault(key, []).append(page)
        for (endpoint, adjust), selected in sorted(groups.items()):
            coverage = {
                "endpoint_id": endpoint, "adjustment": adjust,
                "successful_pages": sum(page["status"] == "SUCCESS" for page in selected),
                "empty_pages": sum(page["status"] == "EMPTY" for page in selected),
                "unfinished_pages": sum(page["status"] not in ("SUCCESS", "EMPTY") for page in selected),
                "observed_records": sum(page["row_count"] or 0 for page in selected
                                        if page["status"] == "SUCCESS"),
                "coverage_status": "UNVERIFIED",
            }
            if endpoint == "stock-news":
                last = con.execute("""
                    SELECT json_extract(r.response_json, '$.data.has_more')
                    FROM api_sync_checkpoints p JOIN api_raw_responses r USING (raw_id)
                    WHERE p.run_id = ? AND p.endpoint_id = 'stock-news'
                      AND p.status IN ('SUCCESS', 'EMPTY')
                    ORDER BY p.updated_at DESC, r.fetched_at DESC LIMIT 1
                """, (run_id,)).fetchone()
                terminal = last and last[0] == "false" and not coverage["unfinished_pages"]
                coverage["pagination_status"] = ("TERMINAL" if terminal else "INCOMPLETE"
                                                 if coverage["observed_records"] else "UNKNOWN")
                coverage["coverage_status"] = "PARTIAL" if coverage["pagination_status"] == "INCOMPLETE" else "UNVERIFIED"
            if endpoint in (*STATEMENTS, "financial-indicators"):
                coverage["requested_periods"] = sorted({
                    f"{params['report']}" if "report" in params else
                    f"{_stamp(params['start']).date()} 至 {_stamp(params['end']).date()}"
                    for page in selected for params in [page["request_json"]["params"]]
                })
                coverage["pending_checks"] = ["披露状态与应有报告期须有独立证据"]
            if endpoint == "daily":
                first = min(_stamp(page["request_json"]["params"]["start"]).date() for page in selected)
                last = max(_stamp(page["request_json"]["params"]["end"]).date() for page in selected)
                quality, _ = daily_quality(storage, con, runs[0]["symbol"], runs[0]["source"], adjust,
                                           first, last, as_of or utc_now(), version=str(run_id))
                coverage.update({key: quality[key] for key in (
                    "coverage_status", "missing_dates", "unknown_dates", "consistency", "series",
                )})
            task_coverage.append(coverage)
    dates = storage.rows(con, """
        SELECT n.endpoint_id, n.adjustment, min(n.data_date) AS earliest, max(n.data_date) AS latest,
               count(DISTINCT n.record_key) AS business_keys
        FROM api_normalized_records n
        WHERE n.symbol = ? OR n.symbol = 'A_SHARE' OR n.symbol IN (
            SELECT json_extract_string(request_json, '$.params.thscode')
            FROM api_sync_checkpoints WHERE run_id = ? AND endpoint_id IN ('sector-members', 'index-daily')
        )
        GROUP BY n.endpoint_id, n.adjustment ORDER BY n.endpoint_id, n.adjustment
    """, (runs[0]["symbol"], run_id))
    return {**runs[0], "pages": pages, "task_coverage": task_coverage, "database_coverage": dates}


def migrate_database(storage, *, backup=None, authorized=False):
    with storage.collection_lock(), storage._lock("write"):
        if not storage.path.is_file():
            raise DataError("数据库不存在，请使用 init 初始化新库")
        with storage.connect_read_only() as con:
            if schema_version(con) == SCHEMA_VERSION:
                return storage.rows(con, "SELECT * FROM market_schema_version ORDER BY version")
            if not authorized or backup is None:
                raise DataError("升级已有库须显式授权并提供可验证的备份")
            backup = Path(backup).resolve()
            candidates = (storage.path, backup)
            if not backup.is_file() or storage.path.samefile(backup) or any(
                candidate.with_name(candidate.name + ".wal").exists() for candidate in candidates
            ):
                raise DataError("备份须为独立的一致副本，源库和备份均不能存在 WAL")
            with type(storage)(backup).connect_read_only(), storage.path.open("rb") as original, backup.open("rb") as copy:
                if file_digest(original, "sha256").digest() != file_digest(copy, "sha256").digest():
                    raise DataError("备份与当前数据库摘要不一致")
        with storage._connection() as con, storage.transaction(con):
            migrate(con)
            return storage.rows(con, "SELECT * FROM market_schema_version ORDER BY version")


def read_collected(storage, endpoint, symbol, *, limit=50, adjustment=None, start=None, end=None):
    if endpoint == "calendar":
        symbol = "A_SHARE"
    elif endpoint in ("index-daily", "sector-members"):
        symbol = _index_code(symbol)
    else:
        symbol = stock_code(symbol)
    if not 1 <= limit <= 5000:
        raise DataError("回读上限须为 1 至 5000 条")
    if start is not None and end is not None:
        validate_window(start, end)
    with storage.connect_read_only() as con:
        rows = storage.rows(con, """
            SELECT n.*, r.fetched_at FROM api_normalized_records n
            JOIN api_raw_responses r ON n.raw_id = r.raw_id
            WHERE n.endpoint_id = ? AND n.symbol = ?
            AND (? IS NULL OR n.adjustment = ?)
            AND (CAST(? AS DATE) IS NULL OR n.data_date >= ?)
            AND (CAST(? AS DATE) IS NULL OR n.data_date <= ?)
            ORDER BY n.data_date DESC NULLS LAST, r.fetched_at DESC, n.record_key, n.content_hash
            LIMIT ?
        """, (endpoint, symbol, adjustment, adjustment, start, start, end, end, limit))
    for row in rows:
        row["fields"] = json.loads(row["fields"])
    return rows


def read_raw_response(storage, raw_id):
    with storage.connect_read_only() as con:
        records = storage.rows(con, "SELECT * FROM api_raw_responses WHERE raw_id = ?", (raw_id,))
    if not records:
        raise DataError("找不到已保存的原始响应")
    return records[0]
