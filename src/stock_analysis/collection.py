"""Explicit single-stock collection with immutable page evidence and resumable writes."""

import json
import duckdb
from calendar import monthrange
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from hashlib import file_digest, sha256
from pathlib import Path
from uuid import UUID, uuid4

from .evidence import encode_evidence
from .migrations import SCHEMA_VERSION, migrate, schema_version
from .operational_log import request_event
from .models import MARKET_TZ, DailyPrice, DataError, MarketError, stock_code, validate_prices, validate_window
from .providers.raw_hithink import INVALID_ENVELOPE, TransportError, classify, fetch_raw
from .queries import _index_code
from .endpoint_registry import REGISTRY, STATEMENTS, authorized_endpoints
from .quality import release_cutoff, utc_now

ENDPOINTS = {name: entry.path for name, entry in REGISTRY.items()}


def five_year_start(end, years=5):
    try:
        return end.replace(year=end.year - years)
    except ValueError:
        return end.replace(year=end.year - years, day=28)


def _ms(day, clock=time.min):
    return int(datetime.combine(day, clock, MARKET_TZ).timestamp() * 1000)


def _stamp(value):
    if type(value) is not int or value <= 0:
        raise DataError("响应时间戳无效")
    return datetime.fromtimestamp(value / 1000, MARKET_TZ)


def collection_pages(symbol, start, end, endpoints, indices=(), adjustments=("none", "forward"), *,
                     coherent_forward=False, statement_period="quarterly", split_statements=False):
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
            first = start
            periods = ("annual", "quarterly") if statement_period == "both" else (statement_period,)
            while first <= end:
                last = min(end, date(first.year, 12, 31)) if split_statements else end
                for period in periods:
                    yield name, {"thscode": symbol, "period": period,
                                 "start": _ms(first), "end": _ms(last, time(23, 59, 59, 999000))}
                first = last + timedelta(days=1)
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


class RequestBudget:
    def __init__(self, fetch, limit, live):
        self.fetch = fetch
        self.remaining = limit
        self.live = live

    def __call__(self, path, params):
        if self.remaining <= 0:
            raise TransportError("BUDGET_EXHAUSTED", "本次运行的请求预算已用尽", attempts=0)
        reserved = min(self.remaining, 3) if self.live else 1
        try:
            result = (self.fetch(path, params, budget=reserved, preserve_invalid_envelope=True)
                      if self.live else self.fetch(path, params))
        except TransportError as exc:
            self.remaining -= exc.diagnostics.get("attempts", 0)
            raise
        except (MarketError, OSError):
            self.remaining -= reserved
            raise
        self.remaining -= getattr(result, "diagnostics", {}).get("attempts", reserved)
        return result


def _finish_attempt(con, attempt_id, status, diagnostics, raw_id=None):
    con.execute("""
        UPDATE collection_attempts SET finished_at = now(), status = ?, diagnostics = ?, raw_id = ?
        WHERE attempt_id = ?
    """, (status, json.dumps(diagnostics), raw_id, attempt_id))


def _collect_page(storage, run_id, name, params, symbol, fetch):
    page_key, request = encode_evidence({"endpoint": name, "params": params})
    with storage.connect() as con, storage.transaction(con):
        previous = con.execute("""
            SELECT status FROM api_sync_checkpoints WHERE run_id = ? AND page_key = ?
        """, (run_id, page_key)).fetchone()
        if previous and previous[0] in ("SUCCESS", "EMPTY", "REUSED"):
            return False, None
        pending = con.execute("""
            SELECT a.attempt_id, r.raw_id, r.http_status, r.response_json, r.fetched_at,
                   a.diagnostics, r.business_status
            FROM collection_attempts a JOIN api_raw_responses r USING (raw_id)
            WHERE a.run_id = ? AND a.page_key = ? AND a.status = 'RAW_SAVED'
            ORDER BY a.started_at DESC, a.attempt_id DESC LIMIT 1
        """, (run_id, page_key)).fetchone()
        if pending is None:
            if fetch.remaining <= 0:
                return False, "BUDGET_EXHAUSTED"
            con.execute("""
                UPDATE collection_attempts SET status = 'INTERRUPTED', finished_at = now()
                WHERE run_id = ? AND page_key = ? AND status = 'RUNNING'
            """, (run_id, page_key))
            attempt_id = uuid4()
            con.execute("""
                INSERT INTO collection_attempts (attempt_id, run_id, page_key, started_at, status)
                VALUES (?, ?, ?, now(), 'RUNNING')
            """, (attempt_id, run_id, page_key))
    raw_id = None
    diagnostics = {}
    try:
        if pending:
            attempt_id, raw_id, http, text, fetched_at, stored_diagnostics, business_status = pending
            envelope = ({"code": INVALID_ENVELOPE} if business_status == INVALID_ENVELOPE
                        else json.loads(text, parse_float=Decimal))
            diagnostics = json.loads(stored_diagnostics)
        else:
            result = fetch(ENDPOINTS[name], params)
            http, envelope, text, fetched_at = result
            raw_id = uuid4()
            diagnostics = getattr(result, "diagnostics", {})
            with storage.connect() as con, storage.transaction(con):
                con.execute("""
                    INSERT INTO api_raw_responses VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (raw_id, run_id, name, request, http, envelope["code"], text,
                      sha256(text.encode("utf-8")).hexdigest(), fetched_at))
                _finish_attempt(con, attempt_id, "RAW_SAVED", diagnostics, raw_id)
        code = envelope["code"]
        category = classify(http, code)
        if http == 200 and code == INVALID_ENVELOPE:
            category = "SCHEMA_MISMATCH"
        diagnostics = {**diagnostics, "category": category, "http_status": http, "business_code": code}
        if category != "SUCCESS":
            status = "BLOCKED" if category in ("AUTH_FAILED", "PERMISSION_DENIED") else "FAILED"
            error, records = category, []
        else:
            records = normalize_page(name, params, symbol, envelope["data"], fetched_at)
            status, error = ("SUCCESS" if records else "EMPTY"), None
        with storage.connect() as con, storage.transaction(con):
            if records:
                con.executemany("""
                    INSERT INTO api_normalized_records
                    VALUES ('hithink', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING
                """, [(name, *record, raw_id) for record in records])
                con.executemany("""
                    INSERT INTO api_record_observations VALUES (?, 'hithink', ?, ?, ?, ?)
                    ON CONFLICT DO NOTHING
                """, [(raw_id, name, record[0], record[1], record[7]) for record in records])
            _checkpoint(con, run_id, page_key, name, request, status, len(records), error, raw_id)
            _finish_attempt(con, attempt_id, status, diagnostics, raw_id)
    except duckdb.Error:
        # The raw response transaction is independent. Leave RAW_SAVED available
        # for replay if the normalization transaction rolls back.
        request_event(run_id, name, symbol, "FAILED", {"category": "DATABASE_WRITE_FAILED"})
        raise
    except (MarketError, KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
        category = getattr(exc, "category", None)
        if category is None:
            category = ("DATA_CONFLICT" if isinstance(exc, DataError) and "冲突" in str(exc)
                        else "UPSTREAM_ERROR" if isinstance(exc, MarketError) and not isinstance(exc, DataError)
                        else "SCHEMA_MISMATCH")
        status = "BLOCKED" if category in ("AUTH_FAILED", "PERMISSION_DENIED", "SDK_UNAVAILABLE") else "FAILED"
        diagnostics = {**diagnostics, **getattr(exc, "diagnostics", {}), "category": category}
        with storage.connect() as con, storage.transaction(con):
            _checkpoint(con, run_id, page_key, name, request, status, None, category, raw_id)
            _finish_attempt(con, attempt_id, status, diagnostics, raw_id)
    request_event(run_id, name, symbol, status, diagnostics)
    return pending is None, category


def collect_stock(storage, symbol, start, end, endpoints, *, indices=(), news_pages=20,
                  run_id=None, fetch=None, adjustments=("none", "forward"), clock=utc_now,
                  request_budget=100, refresh=False, statement_period="quarterly", dry_run=False,
                  continue_on_rate_limit=False, reuse_news=False, persist_endpoints=()):
    if not 1 <= news_pages <= 20:
        raise DataError("每次新闻采集须限制为 1 至 20 页")
    if not adjustments or not set(adjustments) <= {"none", "forward"}:
        raise DataError("采集复权口径无效")
    if statement_period not in ("quarterly", "annual", "both"):
        raise DataError("财报口径须为年度、季度或二者兼取")
    if dry_run:
        if run_id is not None:
            raise DataError("dry-run 规划新任务；已有任务请使用 collection-status 回读")
        return plan_collection(storage, symbol, start, end, endpoints, indices=indices,
                               news_pages=news_pages, request_budget=request_budget, refresh=refresh,
                               adjustments=adjustments, statement_period=statement_period, clock=clock,
                               reuse_news=reuse_news, persist_endpoints=persist_endpoints)
    if type(request_budget) is not int or not 1 <= request_budget <= 500:
        raise DataError("请求预算须为 1 至 500")
    live = fetch is None
    if live and set(endpoints) - authorized_endpoints(persist_endpoints):
        raise DataError("BLOCKED：存在未核验保存许可的端点")
    runner = RequestBudget(fetch_raw if live else fetch, request_budget, live)
    with storage.collection_lock():
        return _collect_stock(storage, symbol, start, end, endpoints, indices, news_pages, run_id,
                              runner, adjustments, clock, request_budget, refresh, live, statement_period,
                              continue_on_rate_limit, reuse_news)


def _validate_scope(symbol, start, end, endpoints, indices, clock):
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
    return symbol, indices, now


def _cached_page(storage, con, endpoint, params, request, symbol, now):
    # Explicitly shared requests have no security-specific scope.
    shared = endpoint in ("calendar", "index-daily", "sector-members")
    if schema_version(con) < 3:
        return None
    row = con.execute("""
        SELECT raw.raw_id, p.row_count, raw.fetched_at
        FROM api_sync_checkpoints p JOIN api_raw_responses raw USING (raw_id)
        JOIN api_sync_runs r ON r.run_id = p.run_id
        WHERE p.endpoint_id = ? AND p.request_json = ?
          AND (p.status = 'SUCCESS' OR (p.endpoint_id = 'stock-news' AND p.status = 'EMPTY'))
          AND raw.http_status = 200 AND raw.business_status = 0 AND raw.fetched_at <= ?
          AND r.source = 'hithink' AND (? OR r.symbol = ?)
        ORDER BY raw.fetched_at DESC, raw.raw_id DESC LIMIT 1
    """, (endpoint, request, now, shared, symbol)).fetchone()
    if not row:
        return None
    age = now - row[2]
    if endpoint == "daily":
        from .repository import daily_quality

        start, end = _stamp(params["start"]).date(), _stamp(params["end"]).date()
        coverage, _ = daily_quality(storage, con, symbol, "hithink", params["adjust"], start, end, now)
        verified = coverage["formal_ready"] and str(row[0]) in coverage["series"]["observation_raw_ids"]
        # A recently collected, successfully normalized page need not be downloaded
        # again just because independent formal-release evidence is still missing.
        stable = params["adjust"] == "none" and end < now.astimezone(MARKET_TZ).date()
        ttl = timedelta(days=30) if stable else timedelta(hours=6)
        usable = (age <= ttl and row[2] >= release_cutoff(end)
                  and coverage["consistency"] != "CONFLICT" and not coverage["missing_dates"])
        if not verified and not usable:
            return None
        if params["adjust"] == "forward":
            changed = con.execute("""
                SELECT count(*) FROM api_normalized_records n JOIN api_raw_responses raw USING (raw_id)
                WHERE n.endpoint_id = 'corporate-actions' AND n.symbol = ?
                  AND raw.fetched_at > ? AND n.data_date >= ? AND raw.fetched_at <= ?
            """, (symbol, row[2], start, now)).fetchone()[0]
            if changed:
                return None
        return row[:2]
    seconds = {"calendar": 3600, "quote": 300, "auction": 60, "valuation": 300, "stock-news": 300,
               "sector-members": 3600, "index-daily": 3600, "corporate-actions": 86400}
    year = now.astimezone(MARKET_TZ).year
    if endpoint in STATEMENTS and _stamp(params["end"]).year < year - 1:
        return row[:2] if age <= timedelta(days=30) else None
    if endpoint == "financial-indicators" and int(params["report"][:4]) < year - 1:
        return row[:2] if age <= timedelta(days=30) else None
    if endpoint in ("quote", "auction", "valuation", "sector-members"):
        data_time = con.execute("""
            SELECT min(n.data_time) FROM api_record_observations o JOIN api_normalized_records n
            USING (source, endpoint_id, symbol, record_key, content_hash) WHERE o.raw_id = ?
        """, (row[0],)).fetchone()[0]
        if data_time is None or not 0 <= (now - data_time).total_seconds() <= seconds[endpoint]:
            return None
    return row[:2] if age.total_seconds() <= seconds.get(endpoint, 86400) else None


def _incremental_pages(storage, con, pages, symbol, now):
    """Reuse eligible prefixes or one coherent forward response covering the window."""
    for endpoint, params in pages:
        if endpoint == "daily" and params["adjust"] == "forward":
            from .repository import daily_quality

            first, last = _stamp(params["start"]).date(), _stamp(params["end"]).date()
            quality, _ = daily_quality(storage, con, symbol, "hithink", "forward", first, last, now)
            windows = quality["series"]["request_windows"]
            if quality["formal_ready"] and len(windows) == 1:
                window = windows[0]
                if window["start"] <= first and last <= window["end"]:
                    covering = {**params, "start": _ms(window["start"]),
                                "end": _ms(window["end"], time(23, 59, 59, 999000))}
                    _, request = encode_evidence({"endpoint": endpoint, "params": covering})
                    cached = _cached_page(storage, con, endpoint, covering, request, symbol, now)
                    if cached and str(cached[0]) in quality["series"]["observation_raw_ids"]:
                        yield endpoint, covering
                        continue
        if endpoint not in STATEMENTS and (endpoint != "daily" or params["adjust"] != "none"):
            yield endpoint, params
            continue
        remaining = params.copy()
        while remaining["start"] < remaining["end"]:
            candidates = con.execute("""
                SELECT p.request_json, json_extract(p.request_json, '$.params.end')::BIGINT AS stop
                FROM api_sync_checkpoints p JOIN api_sync_runs r USING (run_id)
                WHERE p.endpoint_id = ? AND p.status = 'SUCCESS'
                  AND r.symbol = ? AND r.source = 'hithink'
                  AND json_extract_string(p.request_json, '$.params.adjust') IS NOT DISTINCT FROM ?
                  AND json_extract_string(p.request_json, '$.params.period') IS NOT DISTINCT FROM ?
                  AND json_extract(p.request_json, '$.params.start')::BIGINT <= ?
                  AND json_extract(p.request_json, '$.params.end')::BIGINT BETWEEN ? AND ?
                GROUP BY 1, 2 ORDER BY stop DESC
            """, (endpoint, symbol, remaining.get("adjust"), remaining.get("period"),
                 remaining["start"], remaining["start"], remaining["end"])).fetchall()
            for request, _ in candidates:
                prefix = json.loads(request)["params"]
                if _cached_page(storage, con, endpoint, prefix, request, symbol, now):
                    yield endpoint, prefix
                    remaining["start"] = _ms(_stamp(prefix["end"]).date() + timedelta(days=1))
                    break
            else:
                break
        if remaining["start"] <= remaining["end"]:
            yield endpoint, remaining


def plan_collection(storage, symbol, start, end, endpoints, *, indices, news_pages, request_budget,
                    refresh, adjustments, statement_period, clock, reuse_news=False, persist_endpoints=()):
    from contextlib import nullcontext

    if type(request_budget) is not int or not 1 <= request_budget <= 500:
        raise DataError("请求预算须为 1 至 500")
    symbol, indices, now = _validate_scope(symbol, start, end, endpoints, indices, clock)
    allowed = authorized_endpoints(persist_endpoints)
    pages = []
    context = storage.connect_read_only() if storage.path.exists() else nullcontext(None)
    with context as con:
        requested = collection_pages(symbol, start, end, dict.fromkeys(endpoints), indices,
                                     adjustments, coherent_forward=True, statement_period=statement_period,
                                     split_statements=True)
        if con is not None and not refresh and schema_version(con) >= 3:
            requested = _incremental_pages(storage, con, requested, symbol, now)
        for name, params in requested:
            _, request = encode_evidence({"endpoint": name, "params": params})
            reusable = (con is not None and not refresh and (name != "stock-news" or reuse_news)
                        and _cached_page(storage, con, name, params, request, symbol, now))
            pages.append({"endpoint": name, "params": params, "decision": "REUSE" if reusable else "REQUEST",
                          "coverage_status": "UNVERIFIED", "authorization": "DECLARED" if name in allowed else "BLOCKED"})
    minimum = sum(page["decision"] == "REQUEST" for page in pages)
    potential = minimum + (news_pages - 1 if "stock-news" in endpoints else 0)
    return {"status": "DRY_RUN", "symbol": symbol, "start": start, "end": end, "pages": pages,
            "request_pages": minimum, "potential_pages": potential, "max_http_attempts": min(request_budget, 3 * potential),
            "budget_insufficient": minimum > request_budget, "request_budget": request_budget,
            "blocked_endpoints": sorted(set(endpoints) - allowed),
            "scope": "explicit_single_security", "refresh": refresh}


def _collect_stock(storage, symbol, start, end, endpoints, indices, news_pages, run_id, fetch,
                   adjustments, clock, request_budget, refresh, live, statement_period,
                   continue_on_rate_limit, reuse_news):
    symbol, indices, now = _validate_scope(symbol, start, end, endpoints, indices, clock)
    plan = (symbol, start, end, dict.fromkeys(endpoints), indices, adjustments)
    pages = list(collection_pages(*plan, coherent_forward=True, statement_period=statement_period,
                                  split_statements=True))
    if not pages:
        raise DataError("范围内没有可请求的页面")
    page_keys = [(name, *encode_evidence({"endpoint": name, "params": params})) for name, params in pages]
    definition = {"symbol": symbol, "start": start, "end": end, "endpoints": sorted(set(endpoints)),
                  "indices": sorted(indices), "adjustments": sorted(set(adjustments)),
                  "refresh": refresh, "transport": "live" if live else "fixture", "statement_period": statement_period}
    definition_hash, definition_json = encode_evidence(definition)
    plan_hash, _ = encode_evidence(sorted(key for _, key, _ in page_keys))
    run_id = UUID(str(run_id)) if run_id else uuid4()
    with storage.connect() as con, storage.transaction(con):
        version = schema_version(con)
        if version < 4:
            raise DataError("采集执行需要显式迁移至 schema V4")
        stored = con.execute("""
            SELECT definition_hash, plan_hash FROM collection_task_definitions WHERE run_id = ?
        """, (run_id,)).fetchone()
        if stored and stored[0] != definition_hash:
            raise DataError("续传须使用相同证券、窗口、端点和采集配置")
        previous = con.execute("SELECT symbol FROM api_sync_runs WHERE run_id = ?", (run_id,)).fetchone()
        if previous:
            existing = set()
            stored_pages = []
            for key, endpoint, request in con.execute("""
                SELECT page_key, endpoint_id, request_json FROM api_sync_checkpoints WHERE run_id = ?
            """, (run_id,)).fetchall():
                params = json.loads(request)["params"]
                if key != encode_evidence({"endpoint": endpoint, "params": params})[0]:
                    raise DataError("任务检查点的请求键与请求参数不一致")
                if endpoint != "stock-news" or params["offset"] == "first":
                    existing.add(key)
                    stored_pages.append((endpoint, params))
            if stored:
                if stored[1] != encode_evidence(sorted(existing))[0]:
                    raise DataError("任务检查点与原请求计划不一致")
                priority = {name: order for order, name in enumerate(dict.fromkeys(endpoints))}
                pages = sorted(stored_pages, key=lambda page: (priority[page[0]], page[1].get("start", 0)))
            elif existing != {page_key for _, page_key, _ in page_keys}:
                legacy_pages = list(collection_pages(*plan, statement_period=statement_period))
                legacy_keys = {encode_evidence({"endpoint": name, "params": params})[0]
                               for name, params in legacy_pages}
                if existing == legacy_keys:
                    pages = legacy_pages
                else:
                    raise DataError("续传须使用相同证券、窗口和端点")
            if not stored and any(REGISTRY[name].snapshot_only or name in ("calendar", "stock-news")
                                  for name in endpoints):
                raise DataError("旧任务没有可核验的原始请求窗口，请新建任务")
            if previous[0] != symbol:
                raise DataError("续传须使用相同证券、窗口和端点")
        else:
            if not refresh:
                pages = list(_incremental_pages(storage, con, pages, symbol, now))
                page_keys = [(name, *encode_evidence({"endpoint": name, "params": params})) for name, params in pages]
                plan_hash = encode_evidence(sorted(key for _, key, _ in page_keys))[0]
            con.execute("""
                INSERT INTO api_sync_runs (run_id, source, symbol, started_at, status)
                VALUES (?, 'hithink', ?, ?, 'RUNNING')
            """, (run_id, symbol, now))
            for (name, page_key, request), (_, params) in zip(page_keys, pages):
                cached = (_cached_page(storage, con, name, params, request, symbol, now)
                          if not refresh and (name != "stock-news" or reuse_news) else None)
                if cached:
                    _checkpoint(con, run_id, page_key, name, request, "REUSED", cached[1], None, cached[0])
                else:
                    _checkpoint(con, run_id, page_key, name, request, "PENDING", None, None, None)
        if stored:
            con.execute("""
                UPDATE collection_task_definitions SET budget = ?, invocations = invocations + 1, resumed_at = ?, stop_reason = NULL
                WHERE run_id = ?
            """, (request_budget, now, run_id))
            con.execute("UPDATE api_sync_runs SET status = 'RUNNING', finished_at = NULL WHERE run_id = ?", (run_id,))
        else:
            con.execute("""
                INSERT INTO collection_task_definitions VALUES (?, ?, ?, ?, ?, 1, ?, 1, NULL, NULL)
            """, (run_id, definition_json, definition_hash, plan_hash, version, request_budget))
    news_truncated = False
    global_block = False
    stop_reason = None
    throttled_endpoints = set()
    for name, params in pages:
        if name in throttled_endpoints:
            continue
        if name == "stock-news":
            news_truncated, category = _collect_news(storage, run_id, params, symbol, fetch, news_pages,
                                                     reuse_at=now if reuse_news and not refresh else None)
            if news_truncated:
                stop_reason = category or "NEWS_PAGE_BUDGET"
        else:
            _, category = _collect_page(storage, run_id, name, params, symbol, fetch)
        if category in ("AUTH_FAILED", "SDK_UNAVAILABLE"):
            stop_reason = category
            global_block = True
            break
        if category == "RATE_LIMITED" and continue_on_rate_limit:
            throttled_endpoints.add(name)
            stop_reason = category
        elif category in ("BUDGET_EXHAUSTED", "RATE_LIMITED"):
            stop_reason = category
            break
    with storage.connect() as con, storage.transaction(con):
        result = collection_status(storage, con, run_id, include_quality=False)
        statuses = {page["status"] for page in result["pages"]}
        if global_block or statuses == {"BLOCKED"}:
            status = "BLOCKED"
        elif not statuses.intersection({"SUCCESS", "EMPTY", "REUSED"}):
            status = "PARTIAL" if "PENDING" in statuses else "FAILED"
        else:
            status = "PARTIAL" if news_truncated or statuses - {"SUCCESS", "EMPTY", "REUSED"} else "COMPLETE_REQUESTS"
        con.execute("UPDATE collection_task_definitions SET stop_reason = ? WHERE run_id = ?",
                    (stop_reason, run_id))
        finished_at = clock()
        con.execute("UPDATE api_sync_runs SET status = ?, finished_at = ? WHERE run_id = ?",
                    (status, finished_at, run_id))
        return collection_status(storage, con, run_id, as_of=finished_at)


def _collect_news(storage, run_id, params, symbol, fetch, page_limit, *, reuse_at):
    seen = set()
    new_requests = 0
    while True:
        cursor = params["offset"]
        if cursor in seen:
            return True, "CURSOR_REPEAT"
        seen.add(cursor)
        page_key, request = encode_evidence({"endpoint": "stock-news", "params": params})
        with storage.connect() as con, storage.transaction(con):
            previous = con.execute("""
                SELECT status FROM api_sync_checkpoints WHERE run_id = ? AND page_key = ?
            """, (run_id, page_key)).fetchone()
            if previous is None and reuse_at is not None:
                cached = _cached_page(storage, con, "stock-news", params, request, symbol, reuse_at)
                if cached:
                    _checkpoint(con, run_id, page_key, "stock-news", request, "REUSED", cached[1], None, cached[0])
                    previous = ("REUSED",)
            recoverable = con.execute("""
                SELECT 1 FROM collection_attempts WHERE run_id = ? AND page_key = ? AND status = 'RAW_SAVED'
            """, (run_id, page_key)).fetchone()
            if (not recoverable and (not previous or previous[0] not in ("SUCCESS", "EMPTY", "REUSED"))
                    and new_requests >= page_limit):
                return True, None
            con.execute("""
                INSERT INTO api_sync_checkpoints (run_id, page_key, endpoint_id, request_json, status)
                VALUES (?, ?, 'stock-news', ?, 'PENDING') ON CONFLICT DO NOTHING
            """, (run_id, page_key, request))
        contacted, category = _collect_page(storage, run_id, "stock-news", params, symbol, fetch)
        new_requests += int(contacted)
        if not previous or previous[0] != "REUSED":
            reuse_at = None
        if category not in (None, "SUCCESS"):
            if cursor != "first" and category == "REQUEST_REJECTED":
                return True, "CURSOR_REJECTED_START_NEW_TASK"
            return True, category
        with storage.connect_read_only() as con:
            row = con.execute("""
                SELECT raw.response_json FROM api_sync_checkpoints page
                JOIN api_raw_responses raw ON page.raw_id = raw.raw_id
                WHERE page.run_id = ? AND page.page_key = ? AND page.status IN ('SUCCESS', 'EMPTY', 'REUSED')
            """, (run_id, page_key)).fetchone()
        if not row:
            return False, None
        data = json.loads(row[0])["data"]
        if not data["has_more"]:
            return False, None
        if not data["items"]:
            return True, "CURSOR_EMPTY"
        params = {**params, "offset": data["offset"]}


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
    tasks = storage.rows(con, """
        SELECT * FROM collection_task_definitions WHERE run_id = ?
    """, (run_id,)) if schema_version(con) >= 4 else []
    attempts = storage.rows(con, """
        SELECT attempt_id, page_key, status, started_at, finished_at, diagnostics, raw_id
        FROM collection_attempts WHERE run_id = ? ORDER BY started_at, attempt_id
    """, (run_id,)) if tasks and include_quality else []
    if tasks:
        tasks[0]["definition"] = json.loads(tasks[0]["definition"])
    for attempt in attempts:
        if attempt["diagnostics"]:
            attempt["diagnostics"] = json.loads(attempt["diagnostics"])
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
                "reused_pages": sum(page["status"] == "REUSED" for page in selected),
                "unfinished_pages": sum(page["status"] not in ("SUCCESS", "EMPTY", "REUSED") for page in selected),
                "observed_records": sum(page["row_count"] or 0 for page in selected
                                        if page["status"] == "SUCCESS"),
                "coverage_status": "UNVERIFIED",
            }
            if endpoint == "stock-news":
                published = con.execute("""
                    SELECT min(n.published_at), max(n.published_at)
                    FROM api_sync_checkpoints p JOIN api_record_observations o ON o.raw_id = p.raw_id
                    JOIN api_normalized_records n ON n.source = o.source AND n.endpoint_id = o.endpoint_id
                      AND n.symbol = o.symbol AND n.record_key = o.record_key AND n.content_hash = o.content_hash
                    WHERE p.run_id = ? AND p.endpoint_id = 'stock-news' AND p.status IN ('SUCCESS', 'REUSED')
                """, (run_id,)).fetchone() if tasks else (None, None)
                coverage["earliest_publication"], coverage["latest_publication"] = published
                last = con.execute("""
                    SELECT json_extract(r.response_json, '$.data.has_more')
                    FROM api_sync_checkpoints p JOIN api_raw_responses r USING (raw_id)
                    WHERE p.run_id = ? AND p.endpoint_id = 'stock-news'
                      AND p.status IN ('SUCCESS', 'EMPTY', 'REUSED')
                    ORDER BY p.updated_at DESC, r.fetched_at DESC LIMIT 1
                """, (run_id,)).fetchone()
                terminal = last and last[0] == "false" and not coverage["unfinished_pages"]
                coverage["pagination_status"] = ("TERMINAL" if terminal else "INCOMPLETE"
                                                 if coverage["observed_records"] else "UNKNOWN")
                if coverage["pagination_status"] == "INCOMPLETE":
                    coverage["coverage_status"] = "PARTIAL"
                elif terminal and published[0] and (
                    published[0].astimezone(MARKET_TZ).date() >
                    date.fromisoformat(tasks[0]["definition"]["start"])
                ):
                    coverage["coverage_status"] = "SOURCE_LIMITED"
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
                                           first, last, as_of or utc_now(), version=str(run_id),
                                           api_confirmation=True)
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
    return {**runs[0], "pages": pages, "task_coverage": task_coverage, "database_coverage": dates,
            "task_definition": tasks[0] if tasks else None, "attempts": attempts}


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
