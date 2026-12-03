"""Traditional daily pivots and independent technical cross-checks."""

from fractions import Fraction

from .price_levels import scenario_facts

VERSION = "1.0.0"
METRIC = "price_levels.traditional_pivot"
LABELS = ("S3", "S2", "S1", "P", "R1", "R2", "R3")


def _verified_bounds(values):
    if values is None:
        return None
    try:
        lower, upper = (Fraction(str(value)) for value in values)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return (lower, upper) if 0 < lower <= upper else None


def calculate_pivots(bar, day, *, next_session_limits=None):
    levels = dict.fromkeys(LABELS)
    result = {"version": VERSION, "method": "Traditional Pivot Points", "trade_date": day,
              "price_basis": "none", "levels": levels, "scenario_facts": {}}
    if not bar or str(bar.get("trade_date")) != str(day) or bar.get("adjust") != "none":
        return {**result, "reason": "缺少同一基准日的不复权日 K"}
    try:
        high, low, close = (Fraction(str(bar[key])) for key in ("high", "low", "close"))
    except (KeyError, ValueError, ZeroDivisionError):
        return {**result, "reason": "最高价、最低价或收盘价缺失或异常"}
    if not 0 < low <= close <= high:
        return {**result, "reason": "行情未满足 0 < 最低价 ≤ 收盘价 ≤ 最高价"}

    spread = high - low
    pivot = (high + low + close) / 3
    prices = (low - 2 * (high - pivot), pivot - spread, 2 * pivot - high,
              pivot, 2 * pivot - low, pivot + spread, high + 2 * (pivot - low))
    if tuple(sorted(prices)) != prices:
        raise ArithmeticError("传统枢轴点档位顺序异常")
    bounds = _verified_bounds(next_session_limits)
    for label, price in zip(LABELS, prices, strict=True):
        reachability = "待核实"
        if bounds:
            lower, upper = bounds
            if price < lower or price > upper:
                reachability = "超出涨跌停范围"
            else:
                reachability = "位于涨跌停边界" if price in bounds else "范围内"
        levels[label] = {"price": float(price), "range": [float(price)] * 2,
                         "distance_pct": float((price - close) / close * 100),
                         "reachability": reachability}
    facts = scenario_facts(levels, float(close))
    facts["多空转换参考位置"] = (float(pivot), "CNY")
    # A reference boundary alone does not establish trend invalidation.
    facts["趋势失效位置"] = (None, "CNY")
    for name, label, direction in (("潜在上行空间", "R1", 1), ("潜在下行风险", "S1", -1)):
        distance = levels[label]["distance_pct"]
        facts[name] = (distance if distance * direction >= 0 else None, "%")
    return {**result, "high": float(high), "low": float(low), "close": float(close),
            "spread": float(spread), "zero_spread": not spread, "scenario_facts": facts,
            "close_vs_pivot": "上方" if close > pivot else "下方" if close < pivot else "重合",
            "close_range_position": float((close - low) / spread) if spread else None,
            "s1_low_gap": float(abs(prices[2] - low)), "r1_high_gap": float(abs(prices[4] - high)),
            "next_session_limits": [float(value) for value in bounds] if bounds else None,
            "limit_reason": None if bounds else "现有数据未提供下一交易日已确认的涨跌停价格"}


def cross_checks(pivots, structure, rows):
    """Compare levels on the same price basis using the existing structure conversion."""
    ratio = structure.get("adjustment_ratio")
    atr = structure.get("atr14")
    width = structure.get("cluster_width")
    averages = {}
    for period in (5, 10, 20, 60):
        sample = rows[-period:]
        averages[f"MA{period}"] = {
            "price": sum(row["close"] for row in sample) / period * ratio
            if ratio and len(sample) == period else None,
            "reason": ("同日价格口径无法确认" if not ratio else "有效样本不足")
            if not ratio or len(sample) < period else None,
        }
    zones = {label: level["range"] for label, level in structure.get("levels", {}).items() if level}
    candidates = structure.get("candidates", [])
    checks = {}
    for label, level in pivots["levels"].items():
        if not level or label == "P":
            continue
        price = level["price"]
        checks[label] = {
            "distance_atr": abs(price - pivots["close"]) / atr if atr else None,
            "moving_average_matches": [name for name, item in averages.items()
                                       if width is not None and item["price"] is not None
                                       and abs(price - item["price"]) <= width],
            "structure_matches": [item for item in candidates if width is not None
                                  and abs(price - item["price"]) <= width],
        }
    return {"atr14": atr, "match_tolerance": width, "moving_averages": averages, "levels": checks,
            "structure_ranges": zones, "volume_profile_reason": "日 K 只有全天成交量，缺少按价成交分布",
            "s1_near_low": pivots["s1_low_gap"] <= width if width is not None else None,
            "r1_near_high": pivots["r1_high_gap"] <= width if width is not None else None}
