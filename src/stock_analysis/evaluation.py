"""Fixed, point-in-time evaluation of frozen stock plans."""

import json
from collections import Counter
from datetime import datetime, time, timedelta
from hashlib import sha256
from pathlib import Path

from .models import MARKET_TZ, DataError, stock_code, validate_window
from .report_evidence import report_section
from .report_validation import LEVEL_RANGE, NUMBER, tables
from .repository import daily_quality
from .quant_results import query_results

EVALUATION_VERSION = "1.0.0"
RULES = {"trend": "close_vs_initial", "scenario": "close_vs_levels", "risk": "close_below_support"}


def _original_tolerance(storage, symbol, source, day, prices):
    matches = set()
    for row in query_results(storage, symbol, day, metric="price_levels.structure"):
        result = row["result"]
        if row["source"] != source or not result or not result.get("atr14"):
            continue
        if "P" in prices and abs(result["close"] - prices["P"][0]) > 0.005:
            continue
        for label, bounds in prices.items():
            if label == "P":
                continue
            level = result["levels"].get(label)
            if not level:
                break
            original = level["range"] if bounds[0] != bounds[1] else [level["price"]] * 2
            if any(abs(a - b) > 0.005000001 for a, b in zip(bounds, original)):
                break
        else:
            matches.add(result["atr14"] * result["parameters"]["breakout_atr"])
    return next(iter(matches)) if len(matches) == 1 else None


def _observe_zone(bar, label, low, high, tolerance):
    close = bar["close"]
    touched = bar["low"] <= high and bar["high"] >= low
    resistance = label.startswith("R")
    excess = close - high if resistance else low - close
    if excess > 0:
        state = "INVALIDATED" if tolerance is not None and excess > tolerance else "BOUNDARY_PENDING"
    elif not touched:
        state = "UNTOUCHED"
    elif low <= close <= high:
        state = "TESTING"
    else:
        state = "REJECTED" if resistance else "HELD"
    return {"touched": touched, "close_crossed": excess > 0, "status": state}


def price_level_stats(storage, symbol):
    symbol = stock_code(symbol)
    with storage.connect_read_only() as con:
        rows = con.execute("""
            SELECT result FROM quant_results
            WHERE symbol = ? AND metric = 'history.plan_verification' AND result IS NOT NULL
            ORDER BY calculated_at DESC, input_hash
        """, (symbol,)).fetchall()
    counts = {label: Counter() for label in ("S1", "S2", "S3", "R1", "R2", "R3")}
    seen = set()
    for (raw,) in rows:
        result = json.loads(raw)
        original = result["report"]["sha256"]
        for event in result["events"][:1]:
            if not any(entry.get("status") for entry in event["levels"].values()):
                continue
            key = (original, event["trade_date"])
            if key in seen:
                continue
            seen.add(key)
            for label, entry in event["levels"].items():
                if label in counts and entry.get("status"):
                    counts[label][entry["status"]] += 1
    return {"symbol": symbol, "levels": counts}


def evaluate_history_report(service, symbol, references, end, cutoff):
    candidates = [(item, root) for root, group in references.items() for item in group["reports"]
                  if item["status"] != "HASH_CONFLICT" and item.get("source", service.source) == service.source]
    if not candidates:
        return {"status": "UNKNOWN", "reason": "缺少可核验的上一份原始报告"}
    previous, root = max(candidates, key=lambda pair: (pair[0]["date"], pair[0]["generated_at"]))
    start = previous["date"] + timedelta(days=1)
    if start > end:
        return {"status": "UNKNOWN", "report": previous, "reason": "报告生成后尚无可核验交易日"}
    try:
        raw = (Path(root) / previous["path"]).read_bytes()
        if sha256(raw).hexdigest() != previous["sha256"]:
            return {"status": "UNKNOWN", "report": previous, "reason": "原始报告内容已变化"}
        chapter = report_section(raw.decode("utf-8-sig"), "支撑位及压力位")
    except (OSError, UnicodeError):
        return {"status": "UNKNOWN", "report": previous, "reason": "原始报告无法读取"}
    prices = {}
    level_rows = next(tables(chapter), [])
    pivot_report = any(row and row[0] == "P 枢轴点" for row in level_rows)
    close_key = "C" if pivot_report else "P"
    for row in level_rows:
        if len(row) > 1 and row[0].split() and row[0].split()[0] in {close_key, "S1", "S2", "S3", "R1", "R2", "R3"}:
            match = NUMBER.fullmatch(row[1])
            if match and match[2] in (None, "元", "CNY"):
                price = float(match[1].replace(",", ""))
                prices[row[0].split()[0]] = [price, price]
            else:
                interval = LEVEL_RANGE.fullmatch(row[1])
                if interval:
                    low, high = map(float, interval.groups())
                    if 0 < low <= high:
                        prices[row[0].split()[0]] = [low, high]
    if not (set(prices) - {close_key}):
        return {"status": "UNKNOWN", "report": previous, "reason": "上份报告缺少可直接验证的价位"}
    with service.storage.connect_read_only() as con, service.storage.transaction(con):
        quality, bars = daily_quality(service.storage, con, symbol, service.source,
                                      "none", start, end, cutoff, api_confirmation=True)
    if not quality["formal_ready"] or not bars:
        return {"status": "UNKNOWN", "report": previous, "reason": "后续不复权行情覆盖或发布核验不足"}
    next_bar = min(bars, key=lambda bar: bar["trade_date"])
    first_visible = max(previous["generated_at"], previous.get("archived_at", previous["generated_at"]))
    if first_visible >= datetime.combine(next_bar["trade_date"], time(9, 15), MARKET_TZ):
        return {"status": "UNKNOWN", "report": previous,
                "reason": "原报告首次可核验的时点不早于次日集合竞价，无法用整根日 K 事前核验"}
    comparable = service.plan_price_comparability(symbol, previous["date"], next_bar["trade_date"], as_of=cutoff)
    if comparable["status"] != "COMPARABLE":
        return {"status": comparable["status"], "report": previous, "reason": comparable["reason"]}
    tolerance = None if pivot_report else _original_tolerance(
        service.storage, symbol, service.source, previous["date"], prices)
    observed = {label: _observe_zone(next_bar, label, low, high, tolerance)
                for label, (low, high) in prices.items() if label != close_key}
    scenario = None
    if "S1" in observed and "R1" in observed:
        scenario = ("strong" if observed["R1"]["close_crossed"] else
                    "weak" if observed["S1"]["close_crossed"] else "neutral")
    close = next_bar["close"]
    event = {"trade_date": next_bar["trade_date"], "close": close, "levels": observed,
             "scenario": scenario, "original_close_change_pct":
             (close / prices[close_key][0] - 1) * 100 if close_key in prices and prices[close_key][0] > 0 else None}
    return {"status": "COMPLETE", "report": previous, "start": start, "end": next_bar["trade_date"],
            "original_prices": prices, "original_atr_tolerance": tolerance, "events": [event],
            "source_refs": [next_bar.get("observation_raw_id")],
            "scope": "只核验下一有效交易日的日K触及和收盘状态，情景按原报告S1/R1区间判断"}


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
