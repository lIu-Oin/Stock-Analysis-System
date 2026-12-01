"""Prepare and freeze the verified core of an individual-stock research input."""

from datetime import datetime, time

from .indicators import calculate_technical

from .models import MARKET_TZ, DataError, MarketError, stock_code, validate_window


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


def prepare_research(service, symbol, start, end=None, *, sync=False, as_of=None):
    symbol = stock_code(symbol)
    now = service.clock()
    if as_of is not None and (as_of.utcoffset() is None or as_of > now):
        raise DataError("研判时点须包含时区且不能晚于当前时点")
    today = now.astimezone(MARKET_TZ).date()
    cutoff = as_of or (datetime.combine(end, time.max, MARKET_TZ) if end and end < today else now)
    explicit_date = end is not None
    if end is None:
        end = service.latest_confirmed_date(symbol, start, cutoff)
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
        windows = service.research_windows(symbol, start, end, cutoff)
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
    indicators = calculate_technical(
        [row for row in forward if row["trade_date"] in expected] if history_ready else [],
        symbol=symbol, source=service.source, start=start, end=end, expected_dates=expected,
        load_error=None if history_ready else modules["history"]["reason"],
    )
    indicators["series"] = history.get("series")
    daily = indicators["daily"]["rows"]
    weekly = indicators["weekly"]["rows"]
    warmed = (daily and weekly and daily[-1]["values"]["expma120"] is not None
              and weekly[-1]["values"]["expma50"] is not None)
    modules["indicators"] = complete if warmed else {
        "status": "UNKNOWN", "reason": "日线或周线关键指标缺失或未达到预热窗口",
    }
    for name in ("sector", "financials", "valuation", "moneyflow", "news"):
        modules[name] = {"status": "UNKNOWN", "reason": "本数据包未取得经核验的辅助模块"}
    quality = grade_research(modules)
    payload = {"security": security, "source": service.source, "start": start, "end": end,
               "as_of": cutoff, "market_phase": windows["market_phase"],
               "target_daily": bar, "indicators": indicators, "modules": modules,
               "target_coverage": target, "history_coverage": history,
               "data_quality": quality, "sync_errors": sync_errors}
    return service.storage.freeze_evidence("stock_research", symbol, service.source, end,
                                           quality["grade"], payload)
