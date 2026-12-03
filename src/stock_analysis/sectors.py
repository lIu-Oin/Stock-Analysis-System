"""Compare a sector, a benchmark and covered current constituents."""

from datetime import datetime

from .models import MARKET_TZ, DataError, number, stock_code


def _return_pct(first, last):
    if first <= 0 or last <= 0:
        raise DataError("收益率计算要求正数收盘价")
    return (last / first - 1) * 100


def _index_series(service, code, start, end, dates):
    response = service.query("index-daily", {"thscode": code, "start": start, "end": end})
    try:
        data = response["data"]
        if data["adjust"] is not None:
            raise DataError("指数行情复权口径不符")
        observed = [datetime.fromtimestamp(row["date_ms"] / 1000, MARKET_TZ).date()
                    for row in data["item"]]
        if observed != dates:
            raise DataError(f"{code} 指数行情与交易日历不一致")
        bars = data["item"]
        change = _return_pct(number(bars[0]["close_price"]), number(bars[-1]["close_price"]))
        turnover = number(bars[-1]["turnover"])
        if turnover < 0:
            raise DataError("指数成交额为负数")
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        raise DataError(f"{code} 指数行情字段无效") from None
    return {"return_pct": change, "last_turnover": turnover, "source_data": response}


def prepare_sector(service, sector, benchmark, start, end, *, as_of=None):
    local_only = as_of is not None or service.mode == "offline"
    if local_only or service.mode == "auto":
        cutoff = as_of or service.clock()
        if cutoff.utcoffset() is None or cutoff > service.clock() or end > cutoff.astimezone(MARKET_TZ).date():
            raise DataError("板块观察时点须含时区、不得晚于当前，也不得早于基准日")
        with service.storage.connect_read_only() as con, service.storage.transaction(con):
            metrics = stored_sector_metrics(service.storage, con, sector, benchmark, None,
                                            service.source, start, end, cutoff)
        if local_only or metrics["status"] != "UNKNOWN":
            payload = {"sector": sector, "benchmark": benchmark, "start": start, "end": end,
                       "as_of": cutoff, "comparison_version": "2.0.0", **metrics}
            return service.storage.freeze_evidence("sector_research", sector, service.source, end,
                                                   metrics["status"], payload)
    dates = service.closed_trade_dates(start, end)
    if len(dates) < 2 or dates[-1] != end:
        raise DataError("板块比较需要至少两个交易日，且截止日须为已结束的交易日")
    sector_series = _index_series(service, sector, start, end, dates)
    benchmark_series = _index_series(service, benchmark, start, end, dates)
    members = service.query("sector-members", {"thscode": sector})
    try:
        codes = sorted({stock_code(row["thscode"]) for row in members["data"]["item"]})
        membership_time = datetime.fromtimestamp(members["data"]["timestamp"] / 1000, MARKET_TZ)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        raise DataError("板块成分字段无效") from None
    if not codes:
        raise DataError("板块成分为空")

    ranked, missing = [], []
    for code in codes:
        bars = service.daily(code, start, end, "forward")
        if [bar["trade_date"] for bar in bars] != dates or any(bar["close"] <= 0 or bar.get("quality_status") == "UNVERIFIED" for bar in bars):
            missing.append(code)
            continue
        change = _return_pct(bars[0]["close"], bars[-1]["close"])
        ranked.append({"symbol": code, "return_pct": change,
                       "relative_sector_pct_points": change - sector_series["return_pct"],
                       "last_day_return_pct": _return_pct(bars[-2]["close"], bars[-1]["close"]),
                       "last_turnover": bars[-1]["turnover"],
                       "price_evidence": [bars[0], bars[-2], bars[-1]]})
    ranked.sort(key=lambda row: (-row["relative_sector_pct_points"], row["symbol"]))
    payload = {
        "comparison_version": "1.0.0", "sector": sector, "benchmark": benchmark,
        "start": start, "end": end, "sector_series": sector_series, "benchmark_series": benchmark_series,
        "relative_benchmark_pct_points": sector_series["return_pct"] - benchmark_series["return_pct"],
        "membership_basis": "current_membership_snapshot", "membership_time": membership_time,
        "historical_membership_confirmed": False,
        "breadth_denominator": len(ranked),
        "coverage_ratio": len(ranked) / len(codes),
        "membership_source": members, "ranked": ranked, "missing": missing,
        "coverage": {"available": len(ranked), "total": len(codes)},
        "breadth": {"up": sum(row["last_day_return_pct"] > 0 for row in ranked),
                    "down": sum(row["last_day_return_pct"] < 0 for row in ranked),
                    "flat": sum(row["last_day_return_pct"] == 0 for row in ranked)},
    }
    return service.storage.freeze_evidence("sector_research", sector, service.source, end,
                                           "PARTIAL" if missing else "COMPLETE", payload)


def stored_sector_metrics(storage, con, sector, benchmark, symbol, source, start, end, as_of):
    """Compare single observed index windows and an exact-date membership snapshot."""
    from .analysis_metrics import fact, module, observation_refs
    from .repository import calendar_quality, daily_quality, record_versions

    facts = {}
    calendar = calendar_quality(storage, con, source, start, end, as_of=as_of)
    dates = calendar["days"]
    membership = record_versions(storage, con, "sector-members", sector, source, mode="as_of", as_of=as_of)
    membership = [row for row in membership if row["data_date"] == end]
    latest = max(((row["data_time"], item) for row in membership for item in row["observations"]),
                 key=lambda pair: (pair[0], pair[1]["fetched_at"], str(pair[1]["raw_id"])), default=None)
    members = {}
    if latest:
        for row in membership:
            if any(item["raw_id"] == latest[1]["raw_id"] for item in row["observations"]):
                try:
                    members[stock_code(row["fields"]["thscode"])] = row
                except (DataError, KeyError):
                    return module({}, reason="当期板块成分存在无效证券身份")
    coverage = {"membership_basis": "target_date_observed", "total": len(members),
                "available": 0, "missing": sorted(members), "breadth_denominator": 0}
    if calendar["status"] != "COMPLETE" or len(dates) < 2 or dates[-1] != end:
        return module(facts, reason="缺少同区间市场交易日证据", coverage=coverage)
    changes = {}
    for label, code in (("sector", sector), ("benchmark", benchmark)):
        rows = record_versions(storage, con, "index-daily", code, source, mode="all_versions", as_of=as_of)
        pages = {}
        for row in rows:
            if row["data_date"] not in dates:
                continue
            for observation in row["observations"]:
                pages.setdefault(observation["raw_id"], []).append(row)
        complete = [sorted(page, key=lambda row: row["data_date"]) for page in pages.values()
                    if sorted(row["data_date"] for row in page) == dates]
        candidates = max(complete, key=lambda page: max(row["last_confirmed_at"] for row in page), default=[])
        value = None
        if candidates:
            try:
                value = _return_pct(float(candidates[0]["fields"]["close_price"]),
                                    float(candidates[-1]["fields"]["close_price"]))
            except (KeyError, ValueError, TypeError, DataError, OverflowError):
                candidates = []
        changes[label] = value
        facts[f"{label}_return"] = fact(value, "%", "相同交易日历首尾指数收盘价收益",
                                        inputs=[observation_refs(row) for row in candidates],
                                        start=dates[0], end=end, sample_count=len(candidates), as_of=as_of)
    left, right = changes["sector"], changes["benchmark"]
    facts["relative_benchmark"] = fact(left - right if left is not None and right is not None else None,
                                      "百分点", "板块收益率减基准指数收益率",
                                      inputs=["sector_return", "benchmark_return"], as_of=as_of)

    breadth = {"up": 0, "down": 0, "flat": 0}
    ranked = []
    for code in sorted(members):
        quality, bars = daily_quality(storage, con, code, source, "forward", start, end, as_of,
                                       api_confirmation=True)
        bars = [bar for bar in bars if bar["trade_date"] in quality["expected_dates"]]
        if (not quality["formal_ready"] or [bar["trade_date"] for bar in bars] != dates
                or min(bars[0]["close"], bars[-2]["close"], bars[-1]["close"]) <= 0):
            continue
        change = _return_pct(bars[0]["close"], bars[-1]["close"])
        last = _return_pct(bars[-2]["close"], bars[-1]["close"])
        breadth["up" if last > 0 else "down" if last < 0 else "flat"] += 1
        ranked.append({"symbol": code, "return_pct": change,
                       "relative_sector_pct_points": change - left if left is not None else None,
                       "inputs": [quality["series"]["series_version"], observation_refs(members[code])]})
    ranked.sort(key=lambda row: (-row["return_pct"], row["symbol"]))
    ranked_symbols = {row["symbol"] for row in ranked}
    coverage.update(available=len(ranked), missing=sorted(set(members) - ranked_symbols),
                    breadth_denominator=len(ranked), ratio=len(ranked) / len(members) if members else None)
    facts["constituent_breadth"] = fact(breadth if ranked else None, "家", "当期成分的同日期、已核验可比样本",
                                      inputs=[item["inputs"] for item in ranked], as_of=as_of,
                                      denominator=len(ranked))
    facts["constituent_returns"] = fact(ranked if ranked else None, "条目", "同日期的成分股收益与板块超额收益",
                                      inputs=[item["inputs"] for item in ranked], as_of=as_of)
    if symbol:
        facts["subject_relative_sector"] = fact(
            next((item["relative_sector_pct_points"] for item in ranked if item["symbol"] == symbol), None),
            "百分点", "目标证券与板块收益率之差", inputs=["constituent_returns", "sector_return"], as_of=as_of,
        )
    return module(facts, coverage=coverage, complete=bool(members) and not coverage["missing"],
                  reason="缺少当期成分、同窗口指数或部分成分可比样本")

def report_sector_metrics(storage, con, symbol, source, end, as_of, boards):
    """Build 1/5/20-session report fields from same-response index closes."""
    from datetime import timedelta
    from .analysis_metrics import fact, module, observation_refs
    from .quality import release_cutoff
    from .repository import calendar_quality, record_versions

    calendar = calendar_quality(storage, con, source, end - timedelta(days=50), end, as_of=as_of)
    dates = calendar["days"]
    usable_calendar = calendar["status"] == "COMPLETE" and dates and dates[-1] == end
    facts, coverage = {}, {}
    for label, code in boards.items():
        if not code:
            continue
        rows = record_versions(storage, con, "index-daily", code, source, mode="all_versions", as_of=as_of)
        pages = {}
        for row in rows:
            if row["data_date"] not in dates:
                continue
            for observed in row["observations"]:
                if observed["fetched_at"] >= release_cutoff(end):
                    pages.setdefault(observed["raw_id"], {})[row["data_date"]] = row
        members = record_versions(storage, con, "sector-members", code, source, mode="as_of", as_of=as_of)
        member_rows = [row for row in members
                       if row["data_date"] == end and row["fields"].get("thscode") == symbol]
        membership_required = label != "benchmark"
        coverage[label] = {"code": code, "member_confirmed": bool(member_rows)}
        reason = ("缺少完整交易日历" if not usable_calendar else
                  "未取得基准日成分中的目标证券证据" if membership_required and not member_rows else
                  "缺同一次响应的完整指数日K及盘后观测")
        if not usable_calendar or (membership_required and not member_rows):
            pages = {}
        for count in (1, 5, 20):
            window = dates[-count-1:]
            candidates = [page for page in pages.values()
                          if len(window) == count + 1 and all(day in page for day in window)]
            chosen = max(candidates,
                         key=lambda page: (page[end]["last_confirmed_at"], str(page[end]["content_hash"])),
                         default=None)
            refs = [observation_refs(chosen[day]) for day in (window[0], end)] if chosen else []
            try:
                result = (_return_pct(float(chosen[window[0]]["fields"]["close_price"]),
                                      float(chosen[end]["fields"]["close_price"])) if chosen else None)
            except (KeyError, ValueError, TypeError, DataError, OverflowError):
                result = None
            facts[f"{label}_return_{count}d"] = fact(
                result, "%", "同一板块日K响应的首尾收盘价比较", inputs=refs, code=code,
                end=end, start=window[0] if window else None, reason=reason,
            )
            if count == 1:
                latest = chosen[end]["fields"].get("turnover") if chosen else None
                previous = chosen[window[0]]["fields"].get("turnover") if chosen else None
                change = _return_pct(float(previous), float(latest)) if latest is not None and previous else None
                facts[f"{label}_turnover"] = fact(
                    latest, "CNY", "板块基准日成交额原值", inputs=refs, code=code, end=end, reason=reason)
                facts[f"{label}_turnover_change"] = fact(
                    change, "%", "基准日与上日板块成交额比较", inputs=refs, code=code, end=end,
                    reason="缺同口径上日成交额或上日成交额为零" if latest is not None else reason)
    return module(facts, coverage=coverage,
                  complete=bool(facts) and all(item["value"] is not None for item in facts.values()),
                  reason="部分板块日K或基准日成分未通过核验")
