"""Build verified research inputs and support the legacy evidence reader."""

from datetime import datetime, time
from functools import partial

import duckdb

from .analysis_metrics import (
    ANALYSIS_VERSION, auction_metrics, financial_metrics, module, news_metrics,
    price_behavior, technical_facts, valuation_metrics,
)
from .indicators import calculate_technical
from .models import MARKET_TZ, DataError, MarketError, stock_code, validate_window
from .price_levels import PARAMETERS
from .quality import GRADE_SCHEME
from .quant_results import persist_results, research_pivot_reference, research_price_levels, technical_series_cache
from .raw_report import stored_report_raw
from .repository import record_versions
from .sectors import report_sector_metrics, stored_sector_metrics
from .web_moneyflow import stored_moneyflow


def grade_research(modules):
    blockers = [name for name in ("security", "target_date", "target_daily")
                if modules[name]["status"] != "COMPLETE"]
    missing = [name for name, value in modules.items() if value["status"] != "COMPLETE"]
    if blockers:
        grade = "D"
    elif any(name in missing for name in ("history", "indicators")):
        grade = "B"
    else:
        grade = "A" if missing else "SSS"
    return {"grade": grade, "policy_version": "3.0", "grade_scheme": GRADE_SCHEME, "missing_modules": missing,
            "blocking_issues": blockers, "reasons": {name: modules[name]["reason"] for name in missing},
            "allowed_sections": ["data_verification"] if grade == "D" else
            ["data_verification", *(name for name in modules if name not in missing)]}


def _auxiliary(storage, symbol, source, start, end, cutoff, sector, benchmark, concept=None):
    with storage.connect_read_only() as con, storage.transaction(con):
        def visible(endpoint):
            return record_versions(storage, con, endpoint, symbol, source, mode="as_of", as_of=cutoff)

        def financial():
            return financial_metrics({
                name: [row for row in visible(name)
                       if row["data_date"] is not None and row["data_date"] <= end]
                for name in ("income-statement", "cash-flow-statement")
            }, as_of=cutoff)

        def valuation():
            return valuation_metrics([row for row in visible("valuation") if row["data_date"] <= end], as_of=cutoff)

        def news():
            return news_metrics([row for row in visible("stock-news")
                                 if row["published_at"].astimezone(MARKET_TZ).date() <= end], as_of=cutoff)

        loaders = {
            "financials": financial,
            "valuation": valuation,
            "news": news,
            "market_features": lambda: auction_metrics(visible("auction"), as_of=cutoff, end=end),
            "sector": lambda: stored_sector_metrics(storage, con, sector, benchmark, symbol, source,
                                                     start, end, cutoff) if sector and benchmark else
                      module({}, reason="未指定已核验的个股板块和比较基准"),
        }
        if sector or concept:
            loaders["sector_report"] = lambda: report_sector_metrics(
                storage, con, symbol, source, end, cutoff,
                {"industry": sector, "benchmark": benchmark, "concept": concept},
            )
        results = {}
        for name, load in loaders.items():
            try:
                results[name] = load()
            except (MarketError, ArithmeticError, duckdb.Error, KeyError, ValueError, TypeError) as exc:
                results[name] = module({}, reason=f"模块回读或计算失败（{type(exc).__name__}）")
    return results


def build_research_inputs(service, symbol, start, end=None, *, sync=False, as_of=None,
                          sector=None, benchmark=None, concept=None, api_confirmation=False, persist=False,
                          allow_shorter_history=False, level_parameters=PARAMETERS):
    symbol = stock_code(symbol)
    now = service.clock()
    if as_of is not None and (as_of.utcoffset() is None or as_of > now):
        raise DataError("研判时点须包含时区且不能晚于当前时点")
    today = now.astimezone(MARKET_TZ).date()
    cutoff = as_of or (datetime.combine(end, time.max, MARKET_TZ) if end and end < today else now)
    explicit_date = end is not None
    if end is None:
        end = service.latest_confirmed_date(symbol, start, cutoff, api_confirmation=api_confirmation)
    validate_window(start, end)
    if end > cutoff.astimezone(MARKET_TZ).date():
        raise DataError("行情基准日不能晚于研判时点")
    complete = {"status": "COMPLETE", "reason": None}
    modules = {}
    sync_errors = {}

    try:
        if cutoff == now and as_of is None:
            security = next((row for row in service.search(symbol) if row["symbol"] == symbol), None)
        else:
            security = service.security_as_of(symbol, cutoff)
        reason = None if security else "缺少在研判时点可证明的证券身份"
    except MarketError as exc:
        security, reason = None, str(exc)
    modules["security"] = complete if security else {"status": "UNKNOWN", "reason": reason}

    if sync and security and explicit_date and as_of is None and cutoff == now:
        for adjustment in ("none", "forward"):
            try:
                service.sync(symbol, end if adjustment == "none" else start, end, adjustment)
            except MarketError as exc:
                sync_errors[adjustment] = str(exc)
        cutoff = service.clock()

    try:
        windows = service.research_windows(symbol, start, end, cutoff, api_confirmation=api_confirmation,
                                           allow_shorter_history=allow_shorter_history)
        verification_error = None
    except MarketError as exc:
        windows = {"target": {}, "target_bars": [], "history": {}, "history_bars": [], "market_phase": "UNKNOWN"}
        verification_error = str(exc)
    target, history = windows["target"], windows["history"]
    target_ready = target.get("formal_ready", False) and windows["market_phase"] == "CLOSED_CONFIRMED"
    history_ready = history.get("formal_ready", False)
    modules["target_date"] = complete if target_ready else {
        "status": "UNKNOWN", "reason": verification_error or "目标日期、证券交易状态或日K发布证据不足",
    }
    target_bars = windows["target_bars"]
    bar = target_bars[0] if len(target_bars) == 1 else None
    modules["target_daily"] = complete if target_ready and bar and bar["close"] > 0 else {
        "status": "UNKNOWN", "reason": "未取得时点内已核验的不复权目标日K",
    }
    modules["history"] = complete if history_ready else {
        "status": "UNKNOWN", "reason": verification_error or "历史交易日、证券状态、发布或前复权一致性证据不足",
    }
    forward = windows["history_bars"]
    expected = set(history.get("expected_dates", []))
    accepted_forward = [row for row in forward if row["trade_date"] in expected] if history_ready else []
    technical_sample = history.get("technical_sample")
    observed_before = technical_sample["calendar_verified_from"] if technical_sample else None
    technical_rows = forward if observed_before else accepted_forward
    technical_dates = expected | {row["trade_date"] for row in technical_rows
                                  if observed_before and row["trade_date"] < observed_before}
    cache = (partial(technical_series_cache, service.storage, symbol, service.source,
                     weekly_count=level_parameters.weekly_window)
             if persist and all(modules[key]["status"] == "COMPLETE"
                                for key in ("security", "target_date", "target_daily")) else None)
    indicators = calculate_technical(
        technical_rows, symbol=symbol, source=service.source,
        start=technical_sample["start"] if technical_sample else history.get("start", start), end=end,
        expected_dates=technical_dates, calendar_evidence=history.get("week_calendar_evidence"),
        load_error=None if history_ready else modules["history"]["reason"],
        series_cache=cache,
        observed_before=observed_before,
    )
    if technical_sample:
        indicators["technical_sample"] = technical_sample
    indicators["series"] = history.get("series")
    daily = indicators["daily"]["rows"]
    weekly = indicators["weekly"]["rows"]
    warmed = (daily and weekly and daily[-1]["values"]["expma120"] is not None
              and weekly[-1]["values"]["expma50"] is not None)
    modules["indicators"] = complete if warmed else {
        "status": "UNKNOWN", "reason": "日线或周线关键指标缺失或未达到预热窗口",
    }
    analytics = {}
    if all(modules[name]["status"] == "COMPLETE" for name in ("security", "target_date", "target_daily")):
        analytics = _auxiliary(service.storage, symbol, service.source, start, end, cutoff, sector, benchmark, concept)
        analytics["moneyflow"] = stored_moneyflow(
            service.storage, symbol, end, expected if history_ready else (), cutoff,
        )
        try:
            analytics["price_behavior"] = price_behavior(accepted_forward, bar, indicators,
                                                          series=history.get("series"), as_of=cutoff,
                                                          previous_daily=windows.get("previous_daily"))
        except ArithmeticError:
            analytics["price_behavior"] = module({}, reason="量价浮点运算超出有效范围")
        analytics["technical_facts"] = technical_facts(indicators, as_of=cutoff)
        try:
            analytics["report_raw"] = stored_report_raw(
                service.storage, symbol, end, windows.get("previous_daily"), cutoff,
                source=service.source, current=bar,
            )
        except (MarketError, duckdb.Error, KeyError, ValueError, TypeError) as exc:
            analytics["report_raw"] = module({}, reason=f"报告原值回读失败（{type(exc).__name__}）")
    else:
        analytics = {name: module({}, reason="核心证据未通过，仅交付数据核验")
                     for name in ("sector", "financials", "valuation", "moneyflow", "news")}
    for name in ("sector", "financials", "valuation", "moneyflow", "news"):
        modules[name] = {key: value for key, value in analytics[name].items() if key != "facts"}
    indicators["requested_start"] = start
    for period in ("daily", "weekly"):
        data = indicators[period]
        data["rows"] = [row for row in data["rows"] if row["trade_date"] >= start]
        data["displayed_count"] = len(data["rows"])
    quality = grade_research(modules)
    payload = {"security": security, "source": service.source, "start": start, "end": end,
               "as_of": cutoff, "market_phase": windows["market_phase"],
               "target_daily": bar, "previous_daily": windows.get("previous_daily"),
               "previous_daily_reason": windows.get("previous_daily_reason"),
               "indicators": indicators, "modules": modules,
               "target_coverage": target, "history_coverage": history,
               "data_quality": quality, "sync_errors": sync_errors,
               "analysis_version": ANALYSIS_VERSION, "analysis_modules": analytics}
    if persist and quality["grade"] != "D":
        payload["price_levels"] = research_price_levels(
            service.storage, payload, accepted_forward, indicators, parameters=level_parameters,
        )
        reference = research_pivot_reference(service.storage, payload, parameters=level_parameters)
        analytics["pivot_reference"] = {
            "status": "AVAILABLE" if reference["value"] is not None else "UNAVAILABLE",
            "reason": reference["reason"], "facts": {"candidates": reference},
        }
        persist_results(service.storage, payload)
        if reference["value"] is not None:
            payload["price_levels"]["pivot_reference"] = reference["value"]
    return payload


def prepare_research(service, symbol, start, end=None, *, sync=False, as_of=None,
                     sector=None, benchmark=None, concept=None, workflow_id=None, historical_research=None,
                     api_confirmation=False):
    symbol = stock_code(symbol)
    payload = build_research_inputs(
        service, symbol, start, end, sync=sync, as_of=as_of,
        sector=sector, benchmark=benchmark, concept=concept, api_confirmation=api_confirmation,
    )
    if workflow_id is not None:
        payload.update(workflow_id=workflow_id, historical_research=historical_research)
    return service.storage.freeze_evidence(
        "stock_research", symbol, service.source, payload["end"],
        payload["data_quality"]["grade"], payload,
    )
