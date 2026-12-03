"""Deterministic support and resistance from verified daily and weekly bars."""

from dataclasses import asdict, dataclass
from statistics import median


@dataclass(frozen=True)
class LevelParameters:
    # Heuristic parameters pending historical validation.
    lookback: int = 120
    pivot_radius: int = 2
    cluster_atr: float = 0.35
    breakout_atr: float = 0.5
    recent_days: int = 20
    platform_days: int = 10
    platform_atr: float = 3.0
    volume_multiple: float = 1.5
    retest_days: int = 8
    reversal_atr: float = 0.75
    far_distance_atr: float = 2.0

    @property
    def weekly_window(self):
        return max(12, 2 * self.pivot_radius + 1)


PARAMETERS = LevelParameters()
VERSION = "1.3.3"


def scenario_facts(levels, close):
    """Build the report's deterministic section 10.2 fields."""
    def edge(label, index):
        level = levels.get(label)
        return level["range"][index] if level else None

    def span(low, high):
        return [low, high] if low is not None and high is not None and low <= high else None

    support, resistance = edge("S1", 0), edge("R1", 1)
    upper = span(edge("R1", 0), resistance)
    lower = span(support, edge("S1", 1))
    return {
        "明日参考运行区间": (span(support, resistance), "CNY"),
        "强势观察区间": (span(resistance, edge("R2", 0)), "CNY"),
        "弱势观察区间": (span(edge("S2", 1), support), "CNY"),
        "多空转换参考位置": (resistance, "CNY"),
        "趋势失效位置": (support, "CNY"),
        "潜在上行空间": ([(edge / close - 1) * 100 for edge in upper] if upper and close > 0 else None, "%"),
        "潜在下行风险": ([(edge / close - 1) * 100 for edge in lower] if lower and close > 0 else None, "%"),
    }


def _zone_evidence(sample, first_date, bounds, side, ratio, width, limit):
    lower, upper = bounds
    boundary = upper if side == "S" else lower
    status = "pending"
    last_break = reclaimed = last_confirmation = None
    tests = []
    in_test = False
    sign = 1 if side == "S" else -1
    failure_edge = lower if side == "S" else upper
    for bar in sample:
        day = bar["trade_date"]
        if day < first_date:
            continue
        close = bar["close"] * ratio
        if sign * (close - failure_edge) < -limit:
            status, last_break, reclaimed = "failed", day, None
            tests.clear()
            in_test = False
            last_confirmation = None
            continue
        outside = sign * (close - boundary) > 0
        touched = bar["low"] * ratio <= upper + width and bar["high"] * ratio >= lower - width
        if last_break is not None and reclaimed is None:
            if outside:
                status, reclaimed = "pending", day
            continue
        if not touched:
            in_test = False
        elif outside:
            if not in_test:
                tests.append(bar)
                in_test = True
            last_confirmation = day
            status = "confirmed"
    return status, tests, last_confirmation, last_break, reclaimed


def calculate_levels(rows, target, indicators, *, parameters=PARAMETERS, price_facts=None):
    labels = ("S1", "S2", "S3", "R1", "R2", "R3")
    result = {"parameters": asdict(parameters), "version": VERSION, "candidates": [],
              "clusters": [], "levels": dict.fromkeys(labels), "trade_date": target["trade_date"],
              "close": target["close"], "price_basis": "none"}
    daily = indicators["daily"]["rows"]
    atr = daily[-1]["values"]["atr14"] if daily else None
    if (not rows or not atr or atr <= 0 or rows[-1]["trade_date"] != target["trade_date"]
            or rows[-1]["close"] <= 0 or target["close"] <= 0):
        return {**result, "missing": dict.fromkeys(labels, "缺少同日有效前复权行情或 ATR14")}
    sample = rows[-parameters.lookback:]
    ratio = target["close"] / sample[-1]["close"]
    if any(
        field not in target or field not in sample[-1]
        or abs(sample[-1][field] * ratio - target[field]) > 0.020000001
        for field in ("open", "high", "low")
    ):
        return {**result, "missing": dict.fromkeys(labels, "基准日开高低价未通过同日价格口径比对")}
    width = atr * ratio * parameters.cluster_atr
    close = target["close"]
    result.update(adjustment_ratio=ratio, cluster_width=width, atr14=atr * ratio)
    seen = set()

    def add(row, field, source, period="daily"):
        price = row[field] * ratio
        identity = (row["trade_date"], period, source, price)
        if price > 0 and identity not in seen:
            seen.add(identity)
            result["candidates"].append({"price": price, "source": source, "period": period,
                                         "date": row["trade_date"], "side": "S" if price < close else "R"})

    for field in ("low", "high"):
        select = min if field == "low" else max
        add(sample[-1], field, "基准日")
        for size in (5, 10, 20, 60, 120, 250):
            if size == 20 and price_facts is not None:
                entry = price_facts.get("low_20" if field == "low" else "high_20", {})
                if entry.get("value") is not None:
                    add({"trade_date": entry["occurrence"], field: entry["value"]}, field, "20日极值")
                    continue
            if len(rows) >= size:
                add(select(rows[-size:], key=lambda row: row[field]), field, f"{size}日极值")
        radius = parameters.pivot_radius
        for index in range(radius, len(sample) - radius):
            row = sample[index]
            neighbors = sample[index - radius:index + radius + 1]
            if row[field] == select(bar[field] for bar in neighbors):
                add(row, field, "日线波段")
        weeks = indicators["weekly"]["rows"][-parameters.weekly_window:]
        if weeks:
            add(select(weeks[-12:], key=lambda row: row[field]), field, "近周线极值", "weekly")
        for index in range(radius, len(weeks) - radius):
            if weeks[index][field] == select(bar[field] for bar in weeks[index-radius:index+radius+1]):
                add(weeks[index], field, "周线波段", "weekly")

    for index, (previous, current) in enumerate(zip(sample, sample[1:]), 1):
        if current["low"] > previous["high"]:
            add(previous, "high", "向上缺口下沿")
            add(current, "low", "向上缺口上沿")
        if current["high"] < previous["low"]:
            add(previous, "low", "向下缺口上沿")
            add(current, "high", "向下缺口下沿")
        preceding = sample[max(0, index - 21):index]
        if len(preceding) == 21 and current["volume"] >= parameters.volume_multiple * median(
            bar["volume"] for bar in preceding
        ):
            move = current["close"] - previous["close"]
            if move >= atr * parameters.reversal_atr and current["low"] <= previous["low"]:
                add(current, "low", "历史放量向上反转")
            if move <= -atr * parameters.reversal_atr and current["high"] >= previous["high"]:
                add(current, "high", "历史放量向下反转")
    for index in range(parameters.platform_days, len(sample)):
        window = sample[index - parameters.platform_days:index]
        high = max(window, key=lambda bar: bar["high"])
        low = min(window, key=lambda bar: bar["low"])
        if high["high"] - low["low"] <= atr * parameters.platform_atr:
            add(high, "high", "历史震荡平台上沿")
            add(low, "low", "历史震荡平台下沿")
            current = sample[index]
            if current["close"] > high["high"] and window[-1]["close"] <= high["high"]:
                add(high, "high", "平台向上突破边界")
                for retest in sample[index + 1:index + 1 + parameters.retest_days]:
                    if retest["close"] <= high["high"]:
                        break
                    if retest["low"] <= high["high"] + width / ratio:
                        add({**retest, "boundary": high["high"]}, "boundary", "向上突破后回踩")
                        break
            if current["close"] < low["low"] and window[-1]["close"] >= low["low"]:
                add(low, "low", "平台向下突破边界")
                for retest in sample[index + 1:index + 1 + parameters.retest_days]:
                    if retest["close"] >= low["low"]:
                        break
                    if retest["high"] >= low["low"] - width / ratio:
                        add({**retest, "boundary": low["low"]}, "boundary", "向下跌破后反抽")
                        break
    for name in ("expma12", "expma50", "boll_lower", "boll_upper"):
        value = daily[-1]["values"][name]
        if value is not None:
            add({"trade_date": target["trade_date"], name: value}, name, name)

    result["auxiliary_expma"] = {
        f"daily.{name}": daily[-1]["values"][name] * ratio
        for name in ("expma5", "expma20", "expma120") if daily[-1]["values"].get(name) is not None
    }
    weekly = indicators["weekly"]["rows"]
    if weekly:
        result["auxiliary_expma"].update({
            f"weekly.{name}": weekly[-1]["values"][name] * ratio
            for name in ("expma5", "expma12", "expma20", "expma50", "expma120")
            if weekly[-1]["values"].get(name) is not None
        })
    unique = {}
    for item in result["candidates"]:
        key = (item["date"], item["price"], item["period"])
        anchor = unique.setdefault(key, {**item, "sources": []})
        anchor["sources"].append(item["source"])
    result["candidates"] = list(unique.values())
    positions = {bar["trade_date"]: index for index, bar in enumerate(rows)}
    for side in ("S", "R"):
        groups = []
        for candidate in sorted(result["candidates"], key=lambda item: item["price"]):
            if candidate["side"] != side:
                continue
            if not groups or candidate["price"] - groups[-1][0]["price"] > width:
                groups.append([])
            groups[-1].append(candidate)
        relevant = []
        for group in groups:
            price = median(sorted({item["price"] for item in group}))
            dates = {item["date"] for item in group}
            bounds = [group[0]["price"], group[-1]["price"]]
            limit = atr * ratio * parameters.breakout_atr
            tests = [bar for bar in sample if bar["trade_date"] >= min(dates)
                     and bar["low"] * ratio <= bounds[1] + width and bar["high"] * ratio >= bounds[0] - width]
            status, favorable, confirmed_at, broken_at, reclaimed_at = _zone_evidence(
                sample, min(dates), bounds, side, ratio, width, limit,
            )
            reversal = max((abs(bar["close"] * ratio - price) / (atr * ratio)
                            for bar in favorable), default=0)
            context = {"distinct_candidate_dates": len(dates), "tests": len(tests),
                       "favorable_tests": len(favorable),
                       "strongest_reversal_atr": reversal,
                       "sources": sorted({item["source"] for item in group}),
                       "recent": bool(confirmed_at and confirmed_at >= sample[-parameters.recent_days:][0]["trade_date"])}
            structural = any(not item["source"].startswith(("expma", "boll_")) for item in group)
            anchors = {(item["date"], item["price"]) for item in group
                       if not item["source"].startswith(("expma", "boll_"))}
            means = [daily[-1]["values"].get(key) for key in ("expma12", "expma50")]
            volume_flags = []
            for bar in favorable:
                index = positions[bar["trade_date"]]
                if index >= 21:
                    mean = sum(row["volume"] for row in rows[index-21:index]) / 21
                    if mean > 0:
                        volume_flags.append(bar["volume"] >= parameters.volume_multiple * mean)
            context["volume_tests"] = sum(volume_flags)
            age = len(rows) - 1 - positions[confirmed_at] if confirmed_at else None
            parts = {
                "structure": (12.5 * min(len(anchors), 2), 25),
                "tests": (20 * min(len(favorable), 3) / 3, 20),
                "reaction": (15 * min(reversal / 2, 1) if favorable else None, 15),
                "expma": (sum(7.5 for mean in means if mean is not None and bounds[0] <= mean * ratio <= bounds[1])
                          if any(mean is not None for mean in means) else None,
                          7.5 * sum(mean is not None for mean in means)),
                "volume": (15 * sum(volume_flags) / len(volume_flags) if volume_flags else None, 15),
                "recency": (None if age is None else 10 if age <= 20 else 5 if age <= 60 else 0, 10),
            }
            score = sum(points for points, _ in parts.values() if points is not None)
            context["components"] = {name: points for name, (points, _) in parts.items()}
            context["available_max"] = sum(maximum for points, maximum in parts.values() if points is not None)
            if status == "confirmed" and (not structural or price == close):
                status = "pending"
            valid = status == "confirmed"
            distance_atr = abs(price - close) / (atr * ratio)
            reasons = {"pending": "缺少独立结构依据、站回后确认，或代表价与收盘重合",
                       "failed": "收盘越过区间失效边界，尚未重新站回"}
            cluster = {"price": price, "range": bounds,
                       "distance_pct": (price / close - 1) * 100, "score": score,
                       "distance_range_pct": [(edge / close - 1) * 100 for edge in bounds],
                       "distance_atr": distance_atr, "far_reference": distance_atr >= parameters.far_distance_atr,
                       "status": status, "last_confirmation": confirmed_at,
                       "independent_test_dates": [bar["trade_date"] for bar in favorable],
                       "last_break": broken_at, "reclaimed_at": reclaimed_at,
                       "score_basis": context, "candidates": group, "valid": valid,
                       "reason": reasons.get(status)}
            result["clusters"].append(cluster)
            if valid:
                relevant.append(cluster)
        ranked = sorted(relevant, key=lambda item: (abs(item["distance_pct"]), -item["score"]))
        for number, cluster in enumerate(ranked[:3], 1):
            result["levels"][f"{side}{number}"] = cluster
    result["missing"] = {label: "有效价格结构不足" for label in labels if result["levels"][label] is None}
    result["scenario_facts"] = scenario_facts(result["levels"], close)
    return result
