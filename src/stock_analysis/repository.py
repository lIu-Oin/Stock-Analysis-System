"""Read one observed collection series, with a legacy compatibility fallback."""

import json
from dataclasses import asdict
from datetime import date
from decimal import Decimal

from .collection import ENDPOINTS, _daily_bar, _stamp, normalize_page
from .models import MARKET_TZ, DataError, number, stock_code, validate_window
from .migrations import schema_version
from .quality import snapshot_quality, utc_now


def observations(storage, con, endpoint, symbol, source, *, as_of=None, include_reused=False):
    if schema_version(con) < 2:
        return []
    return storage.rows(con, """
        SELECT p.run_id, r.raw_id, r.fetched_at, r.response_json, p.request_json, runs.symbol AS run_symbol,
               runs.started_at
        FROM api_sync_checkpoints p
        JOIN api_raw_responses r ON r.raw_id = p.raw_id
        JOIN api_sync_runs runs ON runs.run_id = p.run_id
        WHERE p.endpoint_id = ? AND (? = 'A_SHARE' OR runs.symbol = ?
              OR (p.endpoint_id IN ('index-daily','sector-members')
                  AND json_extract_string(p.request_json, '$.params.thscode') = ?))
          AND runs.source = ?
          AND ((p.status IN ('SUCCESS', 'EMPTY') AND r.run_id = p.run_id)
               OR (? AND p.status = 'REUSED'))
          AND r.endpoint_id = p.endpoint_id
          AND r.http_status = 200 AND r.business_status = 0
          AND (CAST(? AS TIMESTAMPTZ) IS NULL OR (r.fetched_at <= ? AND runs.started_at <= ?))
        ORDER BY runs.started_at DESC, p.run_id DESC, r.fetched_at DESC, r.raw_id DESC
    """, (endpoint, symbol, symbol, symbol, source, include_reused, as_of, as_of, as_of))


def daily_series(storage, con, symbol, source, adjust, start, end, lookback=0,
                 *, version=None, as_of=None):
    pages = []
    for page in observations(storage, con, "daily", symbol, source, as_of=as_of, include_reused=True):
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
                if as_of and record[3] > as_of:
                    continue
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
                 start=None, end=None, version=None, as_of=None, order="asc", limit=50, offset=0,
                 version_mode=None):
    if operation not in ("query", "coverage", "freshness", "conflicts"):
        raise DataError("未知数据检查类型")
    if endpoint not in ENDPOINTS and endpoint != "security":
        raise DataError("未知数据类型")
    if endpoint in ("sector-members", "index-daily"):
        from .queries import _index_code
        symbol = _index_code(symbol)
    elif endpoint == "calendar":
        symbol = "A_SHARE"
    else:
        symbol = stock_code(symbol)
    start, end = start or date(1900, 1, 1), end or date(9999, 12, 31)
    validate_window(start, end)
    if not 1 <= limit <= 5000 or offset < 0:
        raise DataError("分页要求 limit 为 1 至 5000，offset 非负")
    if as_of and as_of.tzinfo is None:
        raise DataError("--as-of 须包含时区")
    if (operation == "conflicts" or endpoint == "security") and (version or as_of or version_mode):
        raise DataError("当前查询类型不支持版本或时点选择")
    if version_mode == "latest" and as_of is not None:
        raise DataError("指定时点时请使用 as_of 或 all_versions")
    if version_mode and operation != "query":
        raise DataError("显式版本视图仅支持 data query")
    coverage = None
    with storage.connect_read_only() as con:
        if operation == "coverage" and endpoint == "daily" and start != date(1900, 1, 1) and end != date(9999, 12, 31):
            coverage, rows = daily_quality(storage, con, symbol, source, adjust, start, end,
                                           as_of or utc_now(), version=str(version) if version else None)
            quality = "VERIFIED" if coverage["formal_ready"] else "UNVERIFIED"
        elif operation != "conflicts" and (version_mode or endpoint not in ("daily", "quote", "calendar", "security")
                                             or (endpoint != "daily" and (version or as_of))):
            rows = record_versions(storage, con, endpoint, symbol, source, as_of=as_of, run_id=version,
                                   mode=version_mode or ("by_run" if version else "as_of" if as_of else "latest"),
                                   adjustment=adjust if endpoint == "daily" else None)
            rows = [row for row in rows if row["data_date"] is None or start <= row["data_date"] <= end]
            rows.sort(key=lambda row: (row["data_date"] or date.min, row["record_key"], row["last_confirmed_at"]))
            quality = "UNVERIFIED"
            if operation == "coverage":
                coverage = {"coverage_status": "UNVERIFIED",
                            "visible_periods": sorted({row["period_end"] for row in rows if row["period_end"]}),
                            "pending_checks": ["缺少已核验的应披露范围、披露状态或完整分页证据"]}
        elif operation == "conflicts":
            rows = storage.rows(con, """
                SELECT record_key, min(data_date) AS data_date, count(*) AS distinct_versions,
                       list(content_hash ORDER BY content_hash) AS content_hashes,
                       '同业务键存在不同内容，须核对发布与修订证据' AS reason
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
    times = [stamp for row in rows if (stamp := row.get("last_confirmed_at", row.get("updated_at")))]
    freshness = {"freshness_status": "UNKNOWN"}
    if endpoint in ("quote", "auction") and rows:
        timestamp = rows[-1].get("trade_time", rows[-1].get("data_time"))
        state = rows[-1].get("fields", {}).get("data_status")
        freshness = snapshot_quality(
            timestamp, as_of or utc_now(), lifetime=300 if endpoint == "quote" else 60,
            release_status="CONFIRMED" if state in ("ready", "final") else "UNVERIFIED",
        )
    result = {"endpoint": endpoint, "symbol": symbol, "source": source,
              "quality_status": quality, "row_count": len(rows),
              "versions": sorted({row["data_version"] for row in rows if row.get("data_version")})}
    if operation == "coverage":
        return {**result, "start": min(dates, default=None), "end": max(dates, default=None),
                "coverage_status": "UNVERIFIED", **(coverage or {})}
    if operation == "freshness":
        return {**result, "last_observed_at": max(times, default=None), **freshness}
    if order == "desc":
        rows.reverse()
    return {**result, "offset": offset, "limit": limit,
            "rows": rows[offset:offset + limit]}


def record_versions(storage, con, endpoint, symbol, source, *, as_of=None, run_id=None,
                    mode="latest", adjustment=None):
    """Select observed versions. A historical cutoff needs both event and observation evidence."""
    if mode not in ("latest", "as_of", "all_versions", "by_run") or (mode == "by_run" and not run_id):
        raise DataError("版本模式无效或缺少采集任务 ID")
    if (mode == "as_of" and not as_of) or (as_of is not None and as_of.utcoffset() is None):
        raise DataError("as_of 查询需要含时区的时点")
    if mode == "by_run" and as_of is not None:
        raise DataError("by_run 与 as_of 不能同时使用")
    pages = observations(storage, con, endpoint, symbol, source, as_of=as_of)
    version3 = schema_version(con) >= 3
    versions = {}
    for page in pages:
        if run_id and str(page["run_id"]) != str(run_id):
            continue
        params = json.loads(page["request_json"])["params"]
        if adjustment and params.get("adjust") != adjustment:
            continue
        linked = storage.rows(con, """
            SELECT n.* FROM api_record_observations o JOIN api_normalized_records n
            USING (source, endpoint_id, symbol, record_key, content_hash)
            WHERE o.raw_id = ? AND o.symbol = ?
        """, (page["raw_id"], symbol)) if version3 else []
        if not linked:
            data = json.loads(page["response_json"], parse_float=Decimal)["data"]
            records = normalize_page(endpoint, params, page["run_symbol"], data, page["fetched_at"])
            for record in records:
                target, key, _, _, _, _, _, digest, _ = record
                if target == symbol:
                    linked.extend(storage.rows(con, """
                        SELECT * FROM api_normalized_records
                        WHERE source = ? AND endpoint_id = ? AND symbol = ? AND record_key = ? AND content_hash = ?
                    """, (source, endpoint, symbol, key, digest)))
        for row in linked:
            if as_of is not None:
                timestamp = row["published_at"] if endpoint in (
                    "income-statement", "balance-sheet", "cash-flow-statement", "stock-news"
                ) else row["data_time"]
                if timestamp is None or timestamp > as_of:
                    continue
                if endpoint in ("valuation", "sector-members", "quote", "auction"):
                    # Snapshot visibility begins with the observation, regardless of upstream metadata.
                    if page["fetched_at"] > as_of:
                        continue
            key = (row["record_key"], row["content_hash"])
            if key not in versions:
                versions[key] = {
                    **row, "fields": json.loads(row["fields"]), "observations": [],
                    "period_end": row["data_date"] if endpoint in (
                        "income-statement", "balance-sheet", "cash-flow-statement", "financial-indicators"
                    ) else None,
                    "source_updated_at": None,
                    "timestamp_semantics": "UPSTREAM_MAX_VALID_TIME" if endpoint == "valuation" else None,
                    "verified_at": None,
                }
            versions[key]["observations"].append({
                "run_id": page["run_id"], "raw_id": page["raw_id"], "fetched_at": page["fetched_at"],
            })
    rows = list(versions.values())
    for row in rows:
        row["observations"].sort(key=lambda item: (item["fetched_at"], str(item["raw_id"])))
        row["first_seen_at"] = row["observations"][0]["fetched_at"]
        row["last_confirmed_at"] = row["observations"][-1]["fetched_at"]
        row["as_of"] = as_of
    rows.sort(key=lambda row: (row["record_key"], row["last_confirmed_at"], row["content_hash"]), reverse=True)
    if mode in ("latest", "as_of"):
        unique = {}
        for row in rows:
            unique.setdefault(row["record_key"], row)
        rows = list(unique.values())
    return rows


def calendar_quality(storage, con, source, start, end, *, as_of=None):
    from .quality import assess_calendar, check_calendar_record, prior_year

    spans = []
    if schema_version(con) >= 3:
        spans.extend(storage.rows(con, """
            SELECT * FROM market_calendar_evidence
            WHERE storage_permission = 'VERIFIED'
              AND coverage_start <= ? AND coverage_end >= ?
              AND (CAST(? AS TIMESTAMPTZ) IS NULL OR fetched_at <= ?)
        """, (end, start, as_of, as_of)))
    for page in observations(storage, con, "calendar", "A_SHARE", source, as_of=as_of):
        data = json.loads(page["response_json"])["data"]
        if data.get("timestamp") is None:
            continue
        updated = _stamp(data["timestamp"])
        fetched = page["fetched_at"]
        first = prior_year(fetched.astimezone(MARKET_TZ).date())
        last = updated.date()
        if updated > fetched or last < first:
            continue
        records = normalize_page("calendar", {}, "A_SHARE", data, fetched)
        dates = [record[2] for record in records]
        if not dates:
            continue
        check_calendar_record(first, last, dates)
        spans.append({"source": source, "data_version": str(page["raw_id"]),
                      "coverage_start": first, "coverage_end": last, "trade_dates": dates,
                      "fetched_at": fetched, "source_updated_at": updated,
                      "evidence_ref": str(page["raw_id"]), "storage_permission": "EXISTING_OBSERVATION"})
    return assess_calendar(start, end, spans)


def security_evidence(storage, con, symbol, start, end, *, as_of=None):
    if schema_version(con) < 3:
        return []
    return storage.rows(con, """
        SELECT * FROM security_status_evidence WHERE symbol = ? AND effective_start <= ?
          AND effective_end >= ? AND (CAST(? AS TIMESTAMPTZ) IS NULL OR observed_at <= ?)
        ORDER BY effective_start, observed_at, source, data_version, status
    """, (symbol, end, start, as_of, as_of))


def released_daily(storage, con, symbol, source, rows, as_of, *, adjust):
    from .quality import release_cutoff

    if schema_version(con) < 3:
        return {}
    raw_ids = list({row["observation_raw_id"] for row in rows if row.get("observation_raw_id")})
    if not raw_ids:
        return {}
    stamps = storage.rows(con, """
        SELECT e.*, r.fetched_at FROM daily_release_evidence e
        JOIN api_raw_responses r USING (raw_id)
        WHERE e.symbol = ? AND e.source = ? AND e.adjustment = ?
          AND e.raw_id IN (SELECT unnest(?)) AND e.verified_at <= ?
    """, (symbol, source, adjust, raw_ids, as_of))
    releases = {(row["trade_date"], row["raw_id"]): row for row in stamps
                if release_cutoff(row["trade_date"]) <= row["fetched_at"] <= row["verified_at"]}
    return {row["trade_date"]: releases[(row["trade_date"], row["observation_raw_id"])]
            for row in rows if (row["trade_date"], row.get("observation_raw_id")) in releases}


def daily_quality(storage, con, symbol, source, adjust, start, end, as_of, *, version=None,
                  api_confirmation=False):
    from .evidence import encode_evidence
    from .quality import assess_daily

    bars = daily_series(storage, con, symbol, source, adjust, start, end, version=version, as_of=as_of)
    calendar = calendar_quality(storage, con, source, start, end, as_of=as_of)
    security = security_evidence(storage, con, symbol, start, end, as_of=as_of)
    selected_version = bars[0].get("data_version") if bars else version
    raw_ids = {row["observation_raw_id"] for row in bars if row.get("observation_raw_id")}
    pages = [page for page in observations(storage, con, "daily", symbol, source, as_of=as_of,
                                           include_reused=True)
             if page["raw_id"] in raw_ids and str(page["run_id"]) == selected_version]
    series = {"run_id": selected_version, "adjustment": adjust,
              "factor_version": None, "adjustment_base": None,
              "observation_raw_ids": sorted(map(str, raw_ids)),
              "generated_at": max((page["fetched_at"] for page in pages), default=None),
              "request_windows": [{"start": _stamp(params["start"]).date(),
                                   "end": _stamp(params["end"]).date()}
                                  for page in pages
                                  for params in [json.loads(page["request_json"])["params"]]],
              "consistency": "SINGLE_RESPONSE" if len(raw_ids) == 1 else
                             "NOT_APPLICABLE" if adjust == "none" else "UNVERIFIED"}
    series["series_version"] = encode_evidence(series)[0] if selected_version and raw_ids else None
    releases = released_daily(storage, con, symbol, source, bars, as_of, adjust=adjust)
    if api_confirmation:
        from .quality import release_cutoff

        # A successful historical API response can prove that a positive-volume
        # session took place. An absent or empty bar cannot prove suspension.
        market_days = set(calendar["days"])
        observed_raw_ids = {page["raw_id"] for page in pages}
        for bar in bars:
            day, raw_id = bar["trade_date"], bar.get("observation_raw_id")
            fetched_at = bar["updated_at"]
            if (calendar["consistency"] == "CONFLICT" or day not in market_days
                    or raw_id not in observed_raw_ids or bar["volume"] <= 0 or bar["turnover"] <= 0
                    or not release_cutoff(day) < fetched_at <= as_of):
                continue
            ref = {"source": source, "raw_id": raw_id, "evidence_ref": str(raw_id),
                   "confirmation_method": "API_HISTORICAL_DAILY_V1"}
            security.append({**ref, "effective_start": day, "effective_end": day,
                             "status": "TRADING", "observed_at": fetched_at,
                             "data_version": selected_version})
            releases.setdefault(day, {**ref, "symbol": symbol, "trade_date": day, "adjustment": adjust,
                                      "verified_at": fetched_at, "fetched_at": fetched_at})
    result = assess_daily(start, end, calendar, security, bars, adjust=adjust, series=series)
    result["release_evidence"] = [releases[day] for day in sorted(releases)]
    result["release_pending_dates"] = [day for day in result["expected_dates"] if day not in releases]
    result["formal_ready"] = (
        result["coverage_status"] == "COMPLETE" and bool(result["expected_dates"])
        and not result["release_pending_dates"] and series["consistency"] != "UNVERIFIED"
    )
    if result["formal_ready"]:
        bars = [{**row, "quality_status": "VERIFIED"} if row["trade_date"] in releases else row
                for row in bars]
    return result, bars
