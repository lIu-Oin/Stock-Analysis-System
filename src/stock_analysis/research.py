"""Prepare and freeze the verified core of an individual-stock research input."""

from datetime import datetime

from .models import MARKET_TZ, MarketError, stock_code, validate_window


def grade_research(modules):
    blockers = [name for name in ("security", "target_date", "target_daily")
                if modules[name]["status"] != "COMPLETE"]
    missing = [name for name, value in modules.items() if value["status"] != "COMPLETE"]
    if blockers:
        grade = "D"
    elif any(name in missing for name in ("history", "indicators")):
        grade = "C"
    else:
        grade = "B" if missing else "A"
    return {"grade": grade, "policy_version": "3.0", "missing_modules": missing,
            "blocking_issues": blockers, "reasons": {name: modules[name]["reason"] for name in missing},
            "allowed_sections": ["data_verification"] if grade == "D" else
            ["data_verification", *(name for name in modules if name not in missing)]}


def prepare_research(service, symbol, start, end, *, sync=False):
    symbol = stock_code(symbol)
    validate_window(start, end)
    complete = {"status": "COMPLETE", "reason": None}
    modules = {}
    security = None
    try:
        security = next((row for row in service.search(symbol) if row["symbol"] == symbol), None)
        reason = None if security else "股票检索未返回精确匹配"
    except MarketError as exc:
        reason = str(exc)
    modules["security"] = complete if security else {"status": "UNKNOWN", "reason": reason}

    sync_errors = {}
    if sync and security and end < datetime.now(MARKET_TZ).date():
        for adjustment in ("none", "forward"):
            try:
                service.sync(symbol, end if adjustment == "none" else start, end, adjustment)
            except MarketError as exc:
                sync_errors[adjustment] = str(exc)
    indicators = service.technical_indicators(symbol, start, end, verify_calendar=True)
    market_dates = indicators["coverage"]
    target_date = market_dates["last_expected_date"] == end and end < datetime.now(MARKET_TZ).date()
    modules["target_date"] = complete if target_date else {
        "status": "UNKNOWN", "reason": "目标日期未确认为已结束的交易日",
    }
    try:
        bars = service.daily(symbol, end, end)
    except MarketError as exc:
        bars = []
        sync_errors["target_daily"] = str(exc)
    bar = bars[0] if (len(bars) == 1 and bars[0]["close"] > 0
                      and (bars[0]["volume"] or bars[0]["turnover"])) else None
    modules["target_daily"] = complete if bar and bar.get("quality_status") != "UNVERIFIED" else {
        "status": "UNKNOWN", "reason": "目标日K的正式版本待核验" if bar else "缺少有效不复权目标日K",
    }
    modules["history"] = complete if indicators["calendar_verified"] and indicators.get("quality_status") != "UNVERIFIED" else {
        "status": "UNKNOWN", "reason": market_dates["reason"] or "历史交易日或复权版本未核验",
    }
    daily = indicators["daily"]["rows"]
    weekly = indicators["weekly"]["rows"]
    warmed = (daily and weekly and daily[-1]["values"]["expma120"] is not None
              and weekly[-1]["values"]["expma50"] is not None)
    modules["indicators"] = complete if warmed and indicators.get("quality_status") != "UNVERIFIED" else {
        "status": "UNKNOWN", "reason": "日线或周线关键指标、复权版本或预热窗口未满足要求",
    }
    for name in ("sector", "financials", "valuation", "moneyflow", "news"):
        modules[name] = {"status": "UNKNOWN", "reason": "本数据包未取得经核验的辅助模块"}
    quality = grade_research(modules)
    payload = {"security": security, "source": service.source, "start": start, "end": end,
               "target_daily": bar, "indicators": indicators, "modules": modules,
               "data_quality": quality, "sync_errors": sync_errors}
    return service.storage.freeze_evidence("stock_research", symbol, service.source, end,
                                           quality["grade"], payload)
