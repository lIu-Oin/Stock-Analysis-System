"""Traditional pivot prices used as reference evidence for historical price bands."""

from fractions import Fraction


METRIC = "price_levels.pivot_reference"
VERSION = "1.0.0"


def pivot_reference(bar, day, structure):
    if not bar or str(bar.get("trade_date")) != str(day) or bar.get("adjust") != "none":
        return None, "缺少同一基准日的不复权日 K"
    try:
        high, low, close = (Fraction(str(bar[key])) for key in ("high", "low", "close"))
    except (KeyError, ValueError, ZeroDivisionError):
        return None, "最高价、最低价或收盘价缺失或异常"
    if not 0 < low <= close <= high:
        return None, "行情未满足 0 < 最低价 ≤ 收盘价 ≤ 最高价"

    pivot = (high + low + close) / 3
    spread = high - low
    prices = {
        "P": pivot,
        "S1": 2 * pivot - high, "S2": pivot - spread, "S3": low - 2 * (high - pivot),
        "R1": 2 * pivot - low, "R2": pivot + spread, "R3": high + 2 * (pivot - low),
    }
    candidates = [
        {"label": label, "price": float(price), "distance_pct": float((price - close) / close * 100),
         "date": day, "period": "daily", "source": "传统枢轴点", "reference_only": True}
        for label, price in prices.items()
    ]
    tolerance = structure.get("cluster_width")
    matches = {}
    for label, level in structure["levels"].items():
        if not level or tolerance is None:
            continue
        low_edge, high_edge = level["range"]
        nearby = []
        for candidate in candidates:
            if candidate["label"] == "P":
                continue
            price = candidate["price"]
            gap = max(low_edge - price, price - high_edge, 0)
            if gap <= tolerance:
                nearby.append({**candidate, "gap_to_band": gap, "offset_from_center": price - level["price"]})
        if nearby:
            matches[label] = nearby
    return {"method": "Traditional Pivot Points", "price_basis": "none", "trade_date": day,
            "high": float(high), "low": float(low), "close": float(close),
            "match_tolerance": tolerance, "reference_candidates": candidates, "matches": matches}, None
