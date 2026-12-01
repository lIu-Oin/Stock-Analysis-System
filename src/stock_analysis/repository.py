"""Read one observed collection series, with a legacy compatibility fallback."""

import json
from dataclasses import asdict
from datetime import date
from decimal import Decimal

from .collection import _daily_bar, _stamp, normalize_page
from .models import MARKET_TZ, DataError, number, stock_code, validate_window
from .migrations import schema_version


def observations(storage, con, endpoint, symbol, source, *, as_of=None):
    if schema_version(con) < 2:
        return []
    return storage.rows(con, """
        SELECT p.run_id, r.raw_id, r.fetched_at, r.response_json, p.request_json,
               runs.started_at
        FROM api_sync_checkpoints p
        JOIN api_raw_responses r ON r.raw_id = p.raw_id
        JOIN api_sync_runs runs ON runs.run_id = p.run_id
        WHERE p.endpoint_id = ? AND (? = 'A_SHARE' OR runs.symbol = ?) AND runs.source = ?
          AND p.status IN ('SUCCESS', 'EMPTY') AND r.run_id = p.run_id AND r.endpoint_id = p.endpoint_id
          AND (CAST(? AS TIMESTAMPTZ) IS NULL OR r.fetched_at <= ?)
        ORDER BY runs.started_at DESC, p.run_id DESC, r.fetched_at DESC, r.raw_id DESC
    """, (endpoint, symbol, symbol, source, as_of, as_of))


def daily_series(storage, con, symbol, source, adjust, start, end, lookback=0,
                 *, version=None, as_of=None):
    pages = []
    for page in observations(storage, con, "daily", symbol, source, as_of=as_of):
        params = json.loads(page["request_json"])["params"]
        if params["adjust"] != adjust or (version and str(page["run_id"]) != version):
            continue
        first, last = _stamp(params["start"]).date(), _stamp(params["end"]).date()
        if first <= end and (last >= start or lookback):
            pages.append((page, params, first, last))
    candidates = [page["run_id"] for page, _, _, last in pages if last >= start]
    if not candidates:
        if version or as_of:
            return []
        return storage.daily(con, symbol, source, adjust, start, end, lookback)

    run_id = candidates[0]
    rows = {}
    expected = {}
    # A repeated observation can point to a prior deduplicated normalized row.
    for page, params, _, _ in pages:
        if page["run_id"] != run_id:
            continue
        envelope = json.loads(page["response_json"], parse_float=Decimal)
        for record in normalize_page("daily", params, symbol, envelope["data"], page["fetched_at"]):
            _, key, day, _, _, _, _, digest, _ = record
            if day <= end and (day >= start or lookback):
                if key in expected and expected[key][0] != digest:
                    raise DataError("同一采集版本中存在冲突日K")
                expected[key] = (digest, page)
    if expected:
        records = storage.rows(con, """
            SELECT record_key, content_hash, fields
            FROM api_normalized_records
            WHERE source = ? AND endpoint_id = 'daily' AND symbol = ? AND adjustment = ?
              AND record_key IN (SELECT unnest(?))
        """, (source, symbol, adjust, list(expected)))
        for record in records:
            digest, page = expected[record["record_key"]]
            if digest != record["content_hash"]:
                continue
            fields = json.loads(record["fields"])
            for name in ("open_price", "high_price", "low_price", "close_price", "volume", "turnover"):
                if isinstance(fields[name], str):
                    fields[name] = Decimal(fields[name])
            bar = _daily_bar(symbol, fields, adjust, page["fetched_at"])
            rows[bar.trade_date] = {**asdict(bar), "data_version": str(run_id),
                                   "observation_raw_id": page["raw_id"], "quality_status": "UNVERIFIED"}
    if len(rows) != len(expected):
        raise DataError("采集观察缺少匹配的规范化版本")
    previous = sorted(day for day in rows if day < start)
    current = sorted(day for day in rows if day >= start)
    return [rows[day] for day in (previous[-lookback:] if lookback else []) + current]


def local_calendar(storage, con, source, start, end):
    for page in observations(storage, con, "calendar", "A_SHARE", source):
        observed = normalize_page("calendar", {}, "A_SHARE",
                                  json.loads(page["response_json"])["data"], page["fetched_at"])
        days = sorted(record[2] for record in observed)
        if days and days[0] <= start <= end <= days[-1]:
            return [day for day in days if start <= day <= end]
    return None


def local_quote(storage, con, symbol, source):
    legacy = storage.rows(con, """
        SELECT * FROM quote_snapshot WHERE symbol = ? AND source = ?
        ORDER BY trade_time DESC LIMIT 1
    """, (symbol, source))
    if schema_version(con) >= 2:
        normalized = storage.rows(con, """
            SELECT n.*, r.fetched_at FROM api_normalized_records n
            JOIN api_raw_responses r USING (raw_id)
            WHERE n.endpoint_id = 'quote' AND n.symbol = ? AND n.source = ?
            ORDER BY n.data_time DESC, r.fetched_at DESC, n.content_hash LIMIT 1
        """, (symbol, source))
        if normalized and (not legacy or normalized[0]["data_time"] >= legacy[0]["trade_time"]):
            row = normalized[0]
            fields = json.loads(row["fields"])
            mapping = {"last": "last_price", "open": "open_price", "high": "high_price",
                       "low": "low_price", "previous_close": "prev_price",
                       "change_pct": "price_change_ratio_pct", "volume": "volume", "turnover": "turnover"}
            if all(fields.get(key) is not None for key in mapping.values()):
                return {"symbol": symbol, "source": source, "trade_time": row["data_time"],
                        "adjust": "none", "currency": row["currency"], "updated_at": row["fetched_at"],
                        "data_version": row["content_hash"], "quality_status": "UNVERIFIED",
                        **{key: number(float(fields[value]) if isinstance(fields[value], str) else fields[value])
                           for key, value in mapping.items()}}
    return legacy[0] if legacy else None


def inspect_data(storage, operation, endpoint, symbol, *, source="hithink", adjust="none",
                 start=None, end=None, version=None, as_of=None, order="asc", limit=50, offset=0):
    if operation not in ("query", "coverage", "freshness", "conflicts"):
        raise DataError("未知数据检查类型")
    if endpoint not in ("daily", "quote", "calendar", "security"):
        raise DataError("未知数据类型")
    symbol = "A_SHARE" if endpoint == "calendar" else stock_code(symbol)
    start, end = start or date(1900, 1, 1), end or date(9999, 12, 31)
    validate_window(start, end)
    if not 1 <= limit <= 5000 or offset < 0:
        raise DataError("分页要求 limit 为 1 至 5000，offset 非负")
    if as_of and as_of.tzinfo is None:
        raise DataError("--as-of 须包含时区")
    if (operation == "conflicts" or endpoint != "daily") and (version or as_of):
        raise DataError("当前仅日K的查询、覆盖和时效支持指定采集版本及观察时点")
    with storage.connect_read_only() as con:
        if operation == "conflicts":
            rows = storage.rows(con, """
                SELECT record_key, min(data_date) AS data_date, count(*) AS distinct_versions
                FROM api_normalized_records
                WHERE endpoint_id = ? AND symbol = ? AND source = ?
                  AND (? <> 'daily' OR adjustment = ?)
                  AND (data_date BETWEEN ? AND ? OR data_date IS NULL)
                GROUP BY record_key HAVING count(*) > 1 ORDER BY record_key
            """, (endpoint, symbol, source, endpoint, adjust, start, end)
            ) if schema_version(con) >= 2 else []
            quality = "CONFLICT" if rows else "UNVERIFIED"
        elif endpoint == "daily":
            rows = daily_series(storage, con, symbol, source, adjust, start, end,
                                version=str(version) if version else None, as_of=as_of)
            quality = "UNVERIFIED" if not rows or rows[0].get("data_version") else "LEGACY"
        elif endpoint == "calendar":
            rows = []
            for page in observations(storage, con, "calendar", symbol, source):
                records = normalize_page("calendar", {}, symbol,
                                         json.loads(page["response_json"])["data"], page["fetched_at"])
                rows = [{"data_date": record[2], "data_version": str(page["run_id"]),
                         "updated_at": page["fetched_at"]} for record in records if start <= record[2] <= end]
                break
            quality = "UNVERIFIED"
        elif endpoint == "quote":
            snapshot = local_quote(storage, con, symbol, source)
            rows = [snapshot] if snapshot and start <= snapshot["trade_time"].astimezone(MARKET_TZ).date() <= end else []
            quality = rows[0].get("quality_status", "LEGACY") if rows else "UNVERIFIED"
        else:
            rows = storage.rows(con, "SELECT * FROM stock_info WHERE symbol = ? AND source = ?",
                                (symbol, source))
            quality = "LEGACY" if rows else "UNVERIFIED"
    dates = [day for row in rows if (day := row.get("trade_date", row.get("data_date"))) is not None]
    times = [row["updated_at"] for row in rows if row.get("updated_at")]
    result = {"endpoint": endpoint, "symbol": symbol, "source": source,
              "quality_status": quality, "row_count": len(rows),
              "versions": sorted({row["data_version"] for row in rows if row.get("data_version")})}
    if operation == "coverage":
        return {**result, "start": min(dates, default=None), "end": max(dates, default=None),
                "coverage_status": "UNVERIFIED"}
    if operation == "freshness":
        return {**result, "last_observed_at": max(times, default=None), "freshness_status": "UNKNOWN"}
    if order == "desc":
        rows.reverse()
    return {**result, "offset": offset, "limit": limit,
            "rows": rows[offset:offset + limit]}
