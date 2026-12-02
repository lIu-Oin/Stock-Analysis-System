"""Fixed, point-in-time evaluation of frozen stock plans."""

from datetime import datetime, timedelta

from .models import MARKET_TZ, DataError, validate_window
from .repository import daily_quality

EVALUATION_VERSION = "1.0.0"
RULES = {"trend": "close_vs_initial", "scenario": "close_vs_levels", "risk": "close_below_support"}


def _evaluate_bars(bars, plan, initial_close):
    support, resistance = (plan[name]["price"] for name in ("support", "resistance"))
    events = []
    for bar in bars:
        low, high, close = (bar[name] for name in ("low", "high", "close"))
        touch_low, touch_high = low <= support <= high, low <= resistance <= high
        events.append({
            "trade_date": bar["trade_date"], "support_touch": touch_low, "resistance_touch": touch_high,
            "resistance_close_breakout": close > resistance, "support_close_breakdown": close < support,
            "support_close_rebound": touch_low and close > support,
            "resistance_close_rejection": touch_high and close < resistance,
            "intraday_order": "UNKNOWN" if touch_low and touch_high else "NOT_APPLICABLE",
        })
    close = bars[-1]["close"]
    trend = "up" if close > initial_close else "down" if close < initial_close else "flat"
    scenario = "strong" if close > resistance else "weak" if close < support else "neutral"
    risk = any(event["support_close_breakdown"] for event in events)
    rules = plan.get("evaluation_rules") or {}
    definitions = (("trend", trend), ("scenario", scenario), ("risk", risk))
    observed = {key: value if rules.get(key) == RULES[key] else None for key, value in definitions}
    predictions = plan.get("evaluation_predictions") or {}
    return {"events": events, "observed": observed,
            "rule_status": {key: "EVALUATED" if observed[key] is not None else "UNDEFINED" for key in observed},
            "comparison": {key: ("MATCH" if value == predictions[key] else "MISMATCH")
                           if value is not None and key in predictions else "UNDEFINED"
                           for key, value in observed.items()},
            "events_are": "OHLC区间与收盘条件，盘中先后及实际成交未知"}


def evaluate_plan(service, frozen, end, windows, *, as_of=None):
    storage = service.storage
    plan = storage.read_evidence("stock_plan", frozen["symbol"], frozen["source"],
                                 frozen["data_date"], frozen["data_version"])
    if not plan or plan["source"] != service.source:
        raise DataError("未找到同来源冻结预案")
    inputs = storage.read_evidence("stock_research", plan["symbol"], plan["source"],
                                   plan["data_date"], plan["payload"]["input_version"])
    cutoff = as_of or service.clock()
    if cutoff.utcoffset() is None or cutoff > service.clock() or end > cutoff.astimezone(MARKET_TZ).date():
        raise DataError("评价观察时点无效")
    original = inputs["payload"].get("as_of") if inputs else None
    if not original:
        raise DataError("原始输入缺少可核验观察时点，不能作为事前评价")
    original = datetime.fromisoformat(original)
    frozen_at = plan["fetched_at"]
    if original.utcoffset() is None or original > frozen_at or frozen_at > cutoff:
        raise DataError("预案版本在观察时点不可见或存在未来输入")
    start = max(plan["data_date"], frozen_at.astimezone(MARKET_TZ).date()) + timedelta(days=1)
    if end < start:
        raise DataError("评价须从预案实际冻结后的首个有效交易日开始")
    validate_window(start, end)
    if not windows or any(type(window) is not int or not 1 <= window <= 250 for window in windows):
        raise DataError("评价窗口无效")
    with storage.connect_read_only() as con, storage.transaction(con):
        quality, bars = daily_quality(storage, con, plan["symbol"], plan["source"],
                                      "none", start, end, cutoff, api_confirmation=True)
    pending = set(quality["release_pending_dates"])
    blocked = set(quality["unknown_dates"]) | set(quality["status_conflicts"]) | set(quality["missing_dates"]) | pending
    if quality["coverage_status"] == "SOURCE_LIMITED" or not quality["calendar_evidence"] or quality["unexpected_dates"]:
        blocked.add(start)
    if quality["consistency"] == "CONFLICT" and not quality["status_conflicts"]:
        blocked.add(start)
    stop = min(blocked, default=None)
    indexed = {bar["trade_date"]: bar for bar in bars}
    contiguous = [indexed[day] for day in quality["expected_dates"] if day in indexed
                  and (stop is None or day < stop)]
    definition = plan["payload"]["plan"]
    results = []
    for window in sorted(set(windows)):
        subset = contiguous[:window]
        row = {"window": window, "sample_count": len(subset), "status": "UNKNOWN"}
        if len(subset) != window:
            row["reason"] = "缺少连续核验覆盖或不足指定有效交易日数量"
        else:
            comparable = service.plan_price_comparability(plan["symbol"], plan["data_date"],
                                                           subset[-1]["trade_date"], as_of=cutoff)
            if comparable["status"] != "COMPARABLE":
                row.update(status="INCOMPARABLE" if comparable["status"] == "INCOMPARABLE" else "UNKNOWN",
                           reason=comparable["reason"], comparability=comparable)
            else:
                row.update(status="COMPLETE", comparability=comparable, bars=subset,
                           **_evaluate_bars(subset, definition, inputs["payload"]["target_daily"]["close"]))
        results.append(row)
    payload = {"evaluation_version": EVALUATION_VERSION, "plan_version": plan["data_version"],
               "input_version": inputs["data_version"], "data_date": plan["data_date"],
               "as_of": cutoff, "original_as_of": original, "plan_frozen_at": frozen_at,
               "start": start, "end": end, "prediction_definition": definition, "adjustment": "none",
               "series": quality["series"], "windows": results, "blocked_from": stop,
               "scope": "事前冻结预案的路径观察，样本不用于胜率或实际成交推断"}
    grade = "COMPLETE" if all(row["status"] == "COMPLETE" for row in results) else "PARTIAL"
    return storage.freeze_evidence("stock_plan_evaluation", plan["symbol"], plan["source"], end, grade, payload)
