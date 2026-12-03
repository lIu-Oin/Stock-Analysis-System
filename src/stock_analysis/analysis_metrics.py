"""Deterministic facts for the research evidence packet."""

from decimal import Decimal, InvalidOperation, localcontext
from math import isfinite, sqrt
from statistics import stdev

from .indicators import calculate
from .quality import snapshot_quality

ANALYSIS_VERSION = "1.0.0"
RETURN_WINDOWS = (5, 10, 20, 60, 120, 250)


def fact(value, unit, basis, *, inputs=(), reason=None, **context):
    if isinstance(value, float) and not isfinite(value):
        value, reason = None, "结果不是有限数值"
    return {"value": value, "unit": unit, "basis": basis, "inputs": list(inputs),
            "status": "AVAILABLE" if value is not None else "UNAVAILABLE",
            "reason": None if value is not None else (reason or "输入不足或口径未经核验"), **context}


def module(facts, *, reason=None, coverage=None, freshness="UNKNOWN", complete=False, conflicts=()):
    missing = [key for key, item in facts.items() if item["value"] is None]
    status = "COMPLETE" if complete and facts and not missing else (
        "PARTIAL" if any(item["value"] is not None for item in facts.values()) else "UNKNOWN"
    )
    return {"status": status, "reason": None if status == "COMPLETE" else (reason or "模块覆盖或证据不足"),
            "facts": facts, "missing_fields": missing, "coverage": coverage,
            "freshness": freshness, "conflicts": list(conflicts), "analysis_version": ANALYSIS_VERSION}


def price_behavior(rows, target, indicators, *, series, as_of, previous_daily=None):
    """Use only the independently gated adjusted history and unadjusted target."""
    refs = [series["series_version"]] if series and series.get("series_version") else []
    facts = {}

    def add(key, value, unit, basis, *, window=None, **details):
        sample = rows[-window:] if window else rows
        facts[key] = fact(value, unit, basis, inputs=refs, price_adjustment="forward",
                          sample_count=len(sample), window=window,
                          start=sample[0]["trade_date"] if sample else None,
                          end=sample[-1]["trade_date"] if sample else None,
                          source=sample[-1]["source"] if sample else None, as_of=as_of, **details)

    closes = [row["close"] for row in rows]
    last = closes[-1] if closes else None
    prior_volume = previous_daily.get("volume") if previous_daily else None
    facts["volume_vs_previous_session_pct"] = fact(
        (target["volume"] / prior_volume - 1) * 100 if target and prior_volume and prior_volume > 0 else None,
        "%", "当天实际成交量 / 上一交易日实际成交量 − 1",
        inputs=[bar.get("observation_raw_id") for bar in (previous_daily, target) if bar],
        price_adjustment="none", start=previous_daily["trade_date"] if previous_daily else None,
        end=target["trade_date"] if target else None, as_of=as_of,
        reason="上一交易日实际成交量未取得或为零",
    )
    for window in (1, 3, *RETURN_WINDOWS):
        ready = len(closes) > window and min(closes[-(window + 1)], last) > 0
        add(f"return_{window}", (last / closes[-(window + 1)] - 1) * 100 if ready else None,
            "%", "末端收盘价 / N 个有效交易日前收盘价 − 1", window=window + 1)
    for suffix, offset in (("current", 1), ("previous", 2)):
        comparable = len(rows) >= offset + 1 and rows[-offset - 1]["close"] > 0
        reference = rows[-offset - 1]["close"] if comparable else None
        bar = rows[-offset] if comparable else None
        add(f"session_return_{suffix}", (bar["close"] / reference - 1) * 100 if bar else None,
            "%", "该交易日收盘价 / 前一有效交易日收盘价 − 1", window=offset + 1)
        add(f"session_amplitude_{suffix}", (bar["high"] - bar["low"]) / reference * 100 if bar else None,
            "%", "该交易日高低价差 / 前一有效交易日收盘价", window=offset + 1)
    if target and all(target.get(key) is not None for key in ("open", "high", "low", "close")):
        opening, high, low, close = (target[k] for k in ("open", "high", "low", "close"))
        for key, value, unit, basis in (
            ("candle_body", abs(close - opening), "CNY", "收盘与开盘的绝对价差"),
            ("upper_shadow", high - max(opening, close), "CNY", "最高价减去开盘和收盘中的较高值"),
            ("lower_shadow", min(opening, close) - low, "CNY", "开盘和收盘中的较低值减去最低价"),
            ("candle_close_position", (close - low) / (high - low) if high > low else None,
             "比值", "收盘与最低的价差 / 最高与最低的价差"),
        ):
            facts[key] = fact(value, unit, basis, inputs=[target.get("observation_raw_id")],
                              price_adjustment="none", start=target["trade_date"], end=target["trade_date"],
                              source=target.get("source"), as_of=as_of)
    for window in (1, 3, 5, 10, 20):
        for field in ("volume", "turnover"):
            prior = sum(row[field] for row in rows[-2 * window:-window])
            current = sum(row[field] for row in rows[-window:])
            change = (current / prior - 1) * 100 if len(rows) >= 2 * window and prior > 0 else None
            add(f"{field}_window_change_{window}", change, "%",
                "最近窗口合计 / 紧接其前的等长交易日窗口合计 − 1", window=2 * window)
    recent = rows[-20:]
    hi = max(recent, key=lambda row: row["high"]) if len(recent) == 20 else None
    lo = min(recent, key=lambda row: row["low"]) if len(recent) == 20 else None
    add("high_20", hi["high"] if hi else None, "CNY", "最近 20 根日 K 最高价", window=20,
        occurrence=hi["trade_date"] if hi else None)
    add("low_20", lo["low"] if lo else None, "CNY", "最近 20 根日 K 最低价", window=20,
        occurrence=lo["trade_date"] if lo else None)
    add("high_20_volume", hi["volume"] if hi else None, "股", "最近 20 根前复权日 K 高点当日成交量",
        window=20, occurrence=hi["trade_date"] if hi else None)
    add("low_20_volume", lo["volume"] if lo else None, "股", "最近 20 根前复权日 K 低点当日成交量",
        window=20, occurrence=lo["trade_date"] if lo else None)
    add("distance_high_20", (last / hi["high"] - 1) * 100 if hi and min(last, hi["high"]) > 0 else None,
        "%", "收盘价 / 窗口最高价 − 1", window=20)
    add("distance_low_20", (last / lo["low"] - 1) * 100 if lo and min(last, lo["low"]) > 0 else None,
        "%", "收盘价 / 窗口最低价 − 1", window=20)
    width = hi["high"] - lo["low"] if hi and lo else 0
    add("range_position_20", 100 * (last - lo["low"]) / width if width > 0 else None,
        "%", "（收盘价 − 最低价）/（最高价 − 最低价）", window=20)

    risk = closes[-61:]
    drawdown = volatility = None
    if len(risk) == 61 and min(risk) > 0:
        peak = risk[0]
        drawdown = 0.0
        for close in risk:
            peak = max(peak, close)
            drawdown = max(drawdown, 100 * (1 - close / peak))
        returns = [current / previous - 1 for previous, current in zip(risk, risk[1:])]
        if all(isfinite(value) for value in returns):
            volatility = stdev(returns) * sqrt(250) * 100
    add("maximum_drawdown_60", drawdown, "%", "61 根收盘价中，相对运行峰值的最大跌幅", window=61)
    add("annualized_volatility_60", volatility, "%", "60 根日收益率样本标准差 × √250", window=61)
    technical = indicators["daily"]["rows"]
    values = technical[-1]["values"] if technical else {}
    atr = values.get("atr14")
    add("atr_price_pct", 100 * atr / last if atr is not None and last > 0 else None,
        "%", "ATR14 / 同口径收盘价")
    derived = calculate(rows) if rows else []
    prior_volume = [row["volume"] for row in rows[-22:-1]]
    ratio = derived[-1].get("volume_ratio_21") if target and rows and target["trade_date"] == rows[-1]["trade_date"] and (
        target["volume"] == rows[-1]["volume"]
    ) else None
    add("local_volume_ratio_21", ratio, "倍", "完整目标日成交量 / 前 21 根有效日 K 成交量均值",
        window=22, reason="缺目标日同口径完整成交量、前 21 根样本或前均量为零",
        target_raw_id=target.get("observation_raw_id") if target else None)
    previous_ratio = derived[-2].get("volume_ratio_21") if len(derived) >= 23 else None
    add("previous_local_volume_ratio_21", previous_ratio, "倍",
        "上一有效交易日成交量 / 该交易日前 21 根有效日 K 成交量均值", window=23)
    add("local_volume_ratio_day_change", ratio - previous_ratio
        if ratio is not None and previous_ratio is not None else None, "倍",
        "当日量比减去上一有效交易日同口径量比", window=23)
    add("average_volume_21", sum(prior_volume) / 21 if len(prior_volume) == 21 else None,
        "股", "前 21 根有效日 K 成交量算术平均，不含当日", window=22)
    for window in (5, 10, 20):
        mean = values.get(f"volume_ma{window}")
        change = (rows[-1]["volume"] / mean - 1) * 100 if len(rows) >= window and mean and mean > 0 else None
        add(f"volume_vs_ma{window}_pct", change, "%",
            "同口径当日成交量 / 含当日的对应窗口算术均量 − 1", window=window,
            reason="对应窗口样本不足或均量为零")
    for window in (1, 5, 10, 20):
        sample = rows[-2:-1] if window == 1 else rows[-window:]
        basis = "上一有效交易日原值" if window == 1 else "含基准日的有效交易日算术平均"
        for field, unit in (("close", "CNY"), ("turnover", "CNY")):
            reference = sum(row[field] for row in sample) / window if len(sample) == window else None
            add(f"comparison_{field}_{window}", reference, unit, basis,
                window=2 if window == 1 else window)
            comparison = (rows[-1][field] / reference - 1) * 100 if reference and reference > 0 else None
            add(f"comparison_{field}_{window}_pct", comparison, "%", "基准日数值 / 比较基准 − 1",
                window=2 if window == 1 else window)

    turnover = rows[-2]["turnover"] if len(rows) >= 2 else None
    add("turnover_change", (rows[-1]["turnover"] / turnover - 1) * 100 if turnover and turnover > 0 else None,
        "%", "当日成交额 / 前一有效日成交额 − 1", window=2)

    def direction(a, b):
        return (a > b) - (a < b)

    prior = technical[-2]["values"] if len(technical) >= 2 else {}
    short, long = values.get("expma12"), values.get("expma50")
    prev_short, prev_long = prior.get("expma12"), prior.get("expma50")
    add("expma12_slope", short - prev_short if short is not None and prev_short is not None else None,
        "CNY/交易日", "相邻两根日K的 EXPMA12 差")
    add("expma50_slope", long - prev_long if long is not None and prev_long is not None else None,
        "CNY/交易日", "相邻两根日K的 EXPMA50 差")
    cross = None
    if all(value is not None for value in (short, long, prev_short, prev_long)):
        before, after = direction(prev_short, prev_long), direction(short, long)
        cross = "上穿" if before <= 0 < after else "下穿" if before >= 0 > after else "无新交叉"
    add("expma12_50_cross", cross, "状态", "检查相邻两根日K的 EXPMA12 与 EXPMA50 排列")
    add("expma12_50_spread_change", abs(short - long) - abs(prev_short - prev_long) if cross is not None else None,
        "CNY", "今日双线绝对距离减去上一交易日双线绝对距离")
    for key, field in (("price_streak", "close"), ("volume_streak", "volume")):
        pairs = [(before[field], after[field]) for before, after in zip(rows, rows[1:])]
        trend = direction(pairs[-1][1], pairs[-1][0]) if pairs else 0
        length = 0
        for before, after in reversed(pairs):
            if not trend or direction(after, before) != trend:
                break
            length += 1
        add(key, trend * length if pairs else None, "交易日", "同方向连续变化次数，减少为负数")
    gap = None
    if len(rows) >= 2:
        before, current = rows[-2:]
        if current["low"] > before["high"]:
            gap = [before["high"], current["low"]]
        elif current["high"] < before["low"]:
            gap = [current["high"], before["low"]]
    add("last_gap_candidate", gap, "CNY", "相邻有效日K互不重叠的价格区间", window=2,
        reason="未见相邻有效日K价格缺口或样本不足")
    add("price_density", None, "CNY", "按成交价分布聚合", reason="日K无法证明成交价格分布")
    return module(facts, coverage={"bars": len(rows), "adjustment": "forward"}, freshness="FROZEN")


FINANCIAL_FIELDS = {
    "revenue": ("income-statement", "operating_income"),
    "net_profit": ("income-statement", "net_profit"),
    "operating_cash_flow": ("cash-flow-statement", "act_cash_flow_net"),
}


def _decimal(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        converted = Decimal(str(value))
        return converted if converted.is_finite() and (converted == 0 or -100 <= converted.adjusted() <= 100) else None
    except InvalidOperation:
        return None


def observation_refs(row):
    return {"source": row["source"], "content_hash": row["content_hash"], "period_end": row["data_date"],
            "published_at": row["published_at"], "observations": row["observations"]}


def _visible(row, as_of, *, published=False):
    timestamp = row["published_at"] if published else row["data_time"]
    return bool(timestamp and timestamp <= as_of and
                any(observation["fetched_at"] <= as_of for observation in row["observations"]))


def _quarter_values(rows, field):
    usable = {}
    conflicts = set()
    reported = set()
    quarter_ends = {"Q1": (3, 31), "Q2": (6, 30), "Q3": (9, 30), "Q4": (12, 31), "FY": (12, 31)}
    for row in rows:
        fields = row["fields"]
        year, period = fields.get("fiscal_year"), fields.get("fiscal_period")
        amount = _decimal(fields.get(field))
        if (type(year) is not int or period not in quarter_ends or row["currency"] != "CNY"
                or fields.get("unit", "CNY") != "CNY" or fields.get("scope", "consolidated") != "consolidated"):
            continue
        endpoint_day = row["data_date"]
        if not endpoint_day or (endpoint_day.year, endpoint_day.month, endpoint_day.day) != (year, *quarter_ends[period]):
            continue
        ordinal = year * 4 + (4 if period == "FY" else int(period[1]))
        reported.add(ordinal)
        # FY is the whole year by definition. Quarterly endpoint does not document cumulative vs discrete.
        basis = ("cumulative" if fields.get("period") == "annual" and period == "FY"
                 else fields.get("value_basis"))
        if (amount is None or basis not in ("single_quarter", "cumulative")
                or (period == "FY" and basis != "cumulative")):
            continue
        key = ordinal, basis
        ref = {**observation_refs(row), "field": field, "raw_value": fields[field], "value_basis": basis}
        if key in usable:
            if usable[key][0] != amount:
                conflicts.add(ordinal)
            else:
                usable[key][1].append(ref)
        else:
            usable[key] = (amount, [ref])
    quarters = {}
    for ordinal in sorted({key[0] for key in usable} - conflicts):
        single = usable.get((ordinal, "single_quarter"))
        current = usable.get((ordinal, "cumulative"))
        previous = usable.get((ordinal - 1, "cumulative")) if ordinal % 4 != 1 else None
        inferred = current if ordinal % 4 == 1 else (
            (current[0] - previous[0], current[1] + previous[1])
            if current and previous and ordinal - 1 not in conflicts else None
        )
        if single and inferred and single[0] != inferred[0]:
            conflicts.add(ordinal)
        elif single or inferred:
            quarters[ordinal] = single or inferred
    return quarters, conflicts, max(reported, default=None)


def financial_metrics(records, *, as_of):
    facts = {}
    conflicts = set()
    recent = {}
    with localcontext() as context:
        context.prec = 34
        for label, (endpoint, field) in FINANCIAL_FIELDS.items():
            visible = [row for row in records.get(endpoint, []) if _visible(row, as_of, published=True)]
            series, problems, latest = _quarter_values(visible, field)
            conflicts.update(f"{label}:{period}" for period in problems)
            amount, refs = series.get(latest, (None, []))
            recent[label] = (latest, amount, refs)
            q_end = f"{(latest - 1) // 4}-Q{(latest - 1) % 4 + 1}" if latest is not None else None
            facts[f"{label}.quarter"] = fact(str(amount) if amount is not None else None, "CNY",
                                            "单季原值或同年相邻累计值差", inputs=refs, period=q_end, as_of=as_of)
            for suffix, offset in (("yoy", 4), ("qoq", 1)):
                baseline, base_refs = series.get(latest - offset, (None, [])) if latest is not None else (None, [])
                change = str((amount / baseline - 1) * 100) if amount is not None and baseline is not None and baseline > 0 else None
                facts[f"{label}.{suffix}"] = fact(change, "%", "（本单季 / 基期单季 − 1）× 100",
                                                   inputs=refs + base_refs, period=q_end, as_of=as_of,
                                                   reason="缺少可比基期或基期为零、负数")
            values = [series.get(latest - offset) for offset in range(4)] if latest is not None else []
            ttm = str(sum(value[0] for value in values)) if values and all(values) else None
            facts[f"{label}.ttm"] = fact(ttm, "CNY", "连续四个可比单季合计",
                                          inputs=[ref for value in values if value for ref in value[1]],
                                          period=q_end, as_of=as_of)
            annual = [row for row in visible if row["fields"].get("period") == "annual"
                      and row["fields"].get("fiscal_period") == "FY" and row["currency"] == "CNY"
                      and row["fields"].get("unit", "CNY") == "CNY"
                      and row["fields"].get("scope", "consolidated") == "consolidated"
                      and _decimal(row["fields"].get(field)) is not None]
            latest_annual = max(annual, key=lambda row: row["data_date"], default=None)
            facts[f"{label}.annual"] = fact(
                str(_decimal(latest_annual["fields"][field])) if latest_annual else None,
                "CNY", "已披露合并年度原值",
                inputs=[{**observation_refs(latest_annual), "field": field}] if latest_annual else [],
                as_of=as_of,
            )
        p, n, nr = recent["net_profit"]
        cp, cash, cr = recent["operating_cash_flow"]
        ratio = str(cash / n) if p == cp and cash is not None and n is not None and n > 0 else None
        facts["cash_to_profit"] = fact(ratio, "倍", "同报告期单季经营现金流净额 / 净利润",
                                       inputs=nr + cr, as_of=as_of,
                                       reason="报告期不一致、缺现金流或净利润非正")
        rp, revenue, rr = recent["revenue"]
        margin = str(n / revenue * 100) if rp == p and n is not None and revenue is not None and revenue > 0 else None
        facts["net_profit_margin"] = fact(margin, "%", "同报告期净利润 / 营收 × 100",
                                          inputs=nr + rr, as_of=as_of)
    return module(facts, conflicts=sorted(conflicts),
                  reason="季度累计或单季口径、合并报表范围和行业可比性须逐项核验",
                  coverage={key: len(value) for key, value in records.items()})


def valuation_metrics(rows, *, as_of):
    rows = [row for row in rows if _visible(row, as_of)]
    snapshot = max(rows, key=lambda row: (row["data_time"], row["last_confirmed_at"]), default=None)
    freshness = snapshot_quality(snapshot["data_time"] if snapshot else None, as_of, lifetime=86400)
    facts = {}
    for key in ("pe_ttm", "pe_mrq", "pb_mrq", "ps_ttm", "pcf_ttm"):
        amount = _decimal(snapshot["fields"].get(key)) if snapshot else None
        facts[key] = fact(str(amount) if amount is not None else None, "倍",
                          "上游快照字段原值，整体时间戳为最大有效时间",
                          inputs=[observation_refs(snapshot)] if snapshot else [],
                          observation_time=snapshot["data_time"] if snapshot else None,
                          field_updated_at=None, as_of=as_of)
    return module(facts, coverage={"visible_snapshots": len(rows), "historical_statistics": False},
                  freshness=freshness["freshness_status"], reason="快照整体时点不能证明各估值字段的新鲜度")


def news_metrics(rows, *, as_of):
    items = []
    seen = set()
    rows = [row for row in rows if _visible(row, as_of, published=True)]
    for row in sorted(rows, key=lambda record: (record["published_at"], record["last_confirmed_at"],
                                               record["record_key"]), reverse=True):
        if row["record_key"] in seen:
            continue
        seen.add(row["record_key"])
        fields = row["fields"]
        items.append({"id": row["record_key"], "title": fields.get("title"), "publisher": fields.get("source"),
                      "published_at": row["published_at"], "trust": "UNVERIFIED_EXTERNAL_TEXT",
                      "body": None, "evidence": observation_refs(row)})
    return module({"visible_headlines": fact(items if items else None, "条目", "按新闻 ID 去重并通过发布时间与观测截止",
                                             inputs=[item["evidence"] for item in items], as_of=as_of)},
                  coverage={"visible_items": len(items), "body_verified": 0},
                  reason="仅使用可见新闻列表，正文及消息事实未核验")


def auction_metrics(rows, *, as_of, end):
    latest = max((row for row in rows if row["data_date"] == end and _visible(row, as_of)
                  and (row["fields"].get("auction_phase"), row["fields"].get("data_status"))
                  in (("final", "ready"), ("closed", "final"))),
                 key=lambda row: (row["data_time"], row["last_confirmed_at"]), default=None)
    facts = {}
    for field, unit in (("auction_price", "CNY"), ("auction_pct", "%")):
        value = _decimal(latest["fields"].get(field)) if latest else None
        if field == "auction_price" and value is not None and value <= 0:
            value = None
        facts[field] = fact(str(value) if value is not None else None, unit,
                            "目标日期已确认竞价快照上游字段",
                            inputs=[observation_refs(latest)] if latest else [], as_of=as_of)
    return module(facts, reason="仅覆盖已取得的竞价字段，榜单、异动及涨跌停特征待授权数据",
                  coverage={"target_date": end, "confirmed_snapshot": latest is not None})


def technical_facts(indicators, *, as_of):
    result = {}
    for period in ("daily", "weekly"):
        rows = indicators[period]["rows"]
        if not rows:
            continue
        last = rows[-1]
        previous = rows[-2]["values"] if len(rows) >= 2 else {}
        for name, value in last["values"].items():
            unit = ("%" if name.endswith("_pct") else "股" if name.startswith("volume_")
                    else "指标值" if name.startswith(("rsi", "kdj_")) else "CNY")
            result[f"{period}.{name}"] = fact(
                value, unit, f"技术指标 {indicators['calculation_version']}，按冻结输入和周期参数计算",
                inputs=[indicators["input_hash"]], source=indicators["source"],
                as_of=as_of, data_date=last["trade_date"], sample_count=last["sample_count"],
                price_adjustment="forward", reason=last["na_reasons"].get(name),
            )
            if name.startswith("expma") and name[5:].isdigit():
                prior = previous.get(name)
                direction = None if value is None or prior is None else (
                    "向上" if value > prior else "向下" if value < prior else "走平"
                )
                result[f"{period}.{name}_direction"] = fact(
                    direction, "状态", "比较该周期最近两根已核验 K 线的同口径 EXPMA",
                    inputs=[indicators["input_hash"]], data_date=last["trade_date"],
                    price_adjustment="forward", as_of=as_of,
                )
    return module(result, reason="缺少有效交易周期或指标预热样本",
                  coverage={"input_start": indicators["input_start"], "input_hash": indicators["input_hash"]})
