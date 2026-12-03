"""Strict report validation for the automated archive path."""

import re
from datetime import datetime
from decimal import Decimal, InvalidOperation

from .models import MARKET_TZ, DataError
from .report_evidence import HEADINGS, _table_headers, report_data_cutoff, report_template
from .price_levels import scenario_facts

CORE_CELLS = {
    "开盘价": ("open", "CNY"), "最高价": ("high", "CNY"), "最低价": ("low", "CNY"),
    "收盘价/最新价": ("close", "CNY"), "成交量": ("volume", "股"), "成交额": ("turnover", "CNY"),
}
NUMBER = re.compile(r"([-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*(CNY|万元|亿元|元|万股|万|亿|股|%|倍|百分点|家|交易日|指标值)?$")
DISPLAY_SCALE = {("万", "股"): 1_000_000, ("万股", "股"): 10_000, ("万元", "CNY"): 10_000,
                 ("亿", "CNY"): 100_000_000, ("亿元", "CNY"): 100_000_000}
PRICE_EXPLANATION = "当日显示实际成交价 / 历史比较剔除分红送转造成的价格跳变"
LEVEL_RANGE = re.compile(r"([\d.]+)\s*[~～–至]\s*([\d.]+)\s*(?:元|CNY)?")
PERCENT_RANGE = re.compile(r"([-+]?\d+(?:\.\d+)?)\s*%\s*[~～–至]\s*([-+]?\d+(?:\.\d+)?)\s*%")
COMPOSITE_INDICATORS = {
    "MACD": ("macd_dif", "macd_dea", "macd_histogram"),
    "KDJ": ("kdj_k", "kdj_d", "kdj_j"),
    "RSI": ("rsi6", "rsi12", "rsi24"),
    "BOLL": ("boll_upper", "boll_middle", "boll_lower"),
    "成交量均线": ("volume_ma5", "volume_ma10", "volume_ma20"),
}
NA = re.compile(r"N/A\s*[（(][^()（）\n]+[）)]", re.I)
ACTIVE = re.compile(r"(?is)<\s*/?\s*(?:script|iframe|object|embed|style|img|a)\b|!\[|\]\s*\(\s*(?:javascript|data|file):")
HEADER_SEPARATOR = re.compile(r"^\|[ :|\-]+\|$")


def tables(text):
    lines = text.splitlines()
    for index in range(len(lines) - 1):
        if not lines[index].startswith("|") or not HEADER_SEPARATOR.fullmatch(lines[index + 1].strip()):
            continue
        rows = []
        for line in lines[index + 2:]:
            if not line.startswith("|"):
                break
            rows.append(tuple(cell.strip() for cell in line.strip("|").split("|")))
        yield rows


def metadata(text):
    first = next(tables(text), [])
    return {row[0]: row[1] for row in first if len(row) == 2}


def source_facts(inputs, plan=None):
    payload = inputs["payload"]
    facts = {}
    target = payload.get("target_daily") or {}
    previous = payload.get("previous_daily") or {}
    for key, unit in CORE_CELLS.values():
        facts[f"core.{key}"] = {"value": target.get(key), "unit": unit, "adjustment": "none"}
        facts[f"previous.{key}"] = {"value": previous.get(key), "unit": unit, "adjustment": "none"}
    for name, module in payload.get("analysis_modules", {}).items():
        for key, fact in module.get("facts", {}).items():
            facts[f"{name}.{key}"] = {
                **fact, "adjustment": fact.get("price_adjustment", "none"),
            }
    if plan:
        for label in ("support", "resistance"):
            facts[f"plan.{label}"] = {"value": plan["payload"]["plan"][label]["price"],
                                     "unit": "CNY", "adjustment": "none"}
    return facts


def _time(value):
    try:
        result = datetime.fromisoformat(value)
        return result if result.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def _generated_in_window(value, cutoff, now):
    if cutoff is None or now < cutoff or not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", value):
        return False
    try:
        minute = datetime.fromisoformat(value).replace(tzinfo=MARKET_TZ)
    except ValueError:
        return False
    first = cutoff.astimezone(MARKET_TZ).replace(second=0, microsecond=0)
    last = now.astimezone(MARKET_TZ).replace(second=0, microsecond=0)
    return first <= minute <= last


def _check_number(cell, fact):
    if fact["value"] is None:
        return bool(NA.fullmatch(cell))
    range_pattern = PERCENT_RANGE if fact["unit"] == "%" else LEVEL_RANGE
    interval = range_pattern.fullmatch(cell) if fact.get("range") else None
    if fact.get("require_range") and not interval:
        return False
    if interval:
        try:
            return all(abs(Decimal(actual) - Decimal(str(expected))) <= Decimal("0.005")
                       for actual, expected in zip(interval.groups(), fact["range"]))
        except InvalidOperation:
            return False
    number = NUMBER.fullmatch(cell)
    if not number:
        return False
    unit = "CNY" if number[2] == "元" or (number[2] is None and fact["unit"] == "CNY") else number[2]
    if unit is None and fact["unit"] == "比值":
        unit = "比值"
    scale = DISPLAY_SCALE.get((unit, fact["unit"]))
    if scale:
        try:
            return abs(Decimal(number[1].replace(",", "")) - Decimal(str(fact["value"])) / scale) <= Decimal("0.005")
        except InvalidOperation:
            return False
    if unit != fact["unit"]:
        return False
    try:
        actual = Decimal(number[1].replace(",", ""))
        expected = Decimal(str(fact["value"]))
        error = Decimal("0") if unit in ("股", "家", "交易日") else Decimal("0.005")
        return expected.is_finite() and abs(actual - expected) <= error
    except InvalidOperation:
        return False


def validate_report(inputs, markdown, manifest, *, plan=None, now, packet_mode=False):
    issues = []
    payload = inputs["payload"]
    if inputs["quality_status"] not in ("A", "B", "C"):
        return {"valid": False, "issues": ["核心数据评级不足，停止正式校验与归档"], "manual_review": []}
    if not isinstance(manifest, dict):
        return {"valid": False, "issues": ["报告清单必须是 JSON 对象"], "manual_review": []}
    if not isinstance(markdown, str) or len(markdown) > 1_000_000:
        return {"valid": False, "issues": ["报告正文必须为有界 UTF-8 Markdown"], "manual_review": []}
    markdown = markdown.replace("\r\n", "\n")
    pivots = payload.get("traditional_pivots") if packet_mode else None
    template = report_template(traditional_pivots=pivots is not None)
    supported = {"schema_version", "data_version", "policy_version", "calculation_version",
                 "plan_version", "review", "bindings", "tracking", "public_data_reviewed"}
    if set(manifest) - supported:
        issues.append("报告清单含未定义字段")
    if HEADINGS.findall(markdown) != HEADINGS.findall(template):
        issues.append("章节标题、层级或顺序与 V3.0 模版不一致")
    report_headers = _table_headers(markdown)
    if report_headers != _table_headers(template):
        issues.append("表头或表格顺序与 V3.0 模版不一致")
    sections = list(HEADINGS.finditer(markdown))
    for index, section in enumerate(sections[:-1]):
        following = sections[index + 1]
        if (following[0].count("#", 0, following[0].index(" ")) <=
                section[0].count("#", 0, section[0].index(" "))
                and not markdown[section.end():following.start()].strip(" \t\r\n-")):
            issues.append("报告存在未填写的小节")
            break
    if (ACTIVE.search(markdown) or "<!--" in markdown or re.search(r"(?m)^\s*(?:```|~~~)", markdown)
            or re.search(r"\[[填写日期项\s]*\]|\[(填写|YYYY-MM-DD)[^\]\n]*\]", markdown)):
        issues.append("正文包含未填字段或主动嵌入内容")
    if re.search(r"(?mi)^\s*N/A\s*$", markdown):
        issues.append("正文 N/A 缺少具体原因")
    actual = list(tables(markdown))
    expected = list(tables(template))
    for index, (seen, needed) in enumerate(zip(actual, expected)):
        # Dynamic template rows still require the same number of cells and minimum row count.
        fixed = [row[0] for row in needed if not row[0].startswith("[")]
        fixed_set = set(fixed)
        if (len(seen) < len(needed) or [row[0] for row in seen if row and row[0] in fixed_set] != fixed
                or any(len(row) != len(needed[0]) or not all(row) for row in seen)):
            issues.append(f"表格 {index} 缺必填行、列、值或顺序不一致")
        if any(cell.upper().startswith("N/A") and not NA.fullmatch(cell) for row in seen for cell in row):
            issues.append(f"表格 {index} 的 N/A 缺少具体原因")
    meta = metadata(markdown)
    symbol = inputs["symbol"]
    exchange = {"SZ": "深圳证券交易所", "SH": "上海证券交易所", "BJ": "北京证券交易所"}[symbol.split(".")[1]]
    required = {
        "股票名称": (payload.get("security") or {}).get("name"), "股票代码": symbol,
        "所属交易所": exchange, "报告类型": "个股盘后分析",
        "数据截止时间": report_data_cutoff(inputs["data_date"]), "数据质量评级": inputs["quality_status"],
        "研判体系版本": "V3.0", "输出模板版本": "V3.0", "主要数据来源": inputs["source"],
    }
    for name, value in required.items():
        if not value or meta.get(name) != value:
            issues.append(f"报告基本信息与冻结数据不相符：{name}")
    for name in ("行情状态", "报告生成时间", "分析周期", "价格显示与比较"):
        if not meta.get(name) or meta[name].upper().startswith("N/A"):
            issues.append(f"报告基本信息缺少 {name}")
    if payload.get("market_phase") != "CLOSED_CONFIRMED" or meta.get("行情状态") not in (
        "正式收盘", "最近已确认收盘的有效交易日"
    ):
        issues.append("报告行情状态须为已冻结的正式收盘")
    if meta.get("价格显示与比较") != PRICE_EXPLANATION:
        issues.append("报告基本信息须说明实际成交价和历史价格比较的区别")
    cutoff = _time(payload.get("as_of"))
    if {"行情基准日", "行情时间戳"} & meta.keys():
        issues.append("报告基本信息包含已移除的行情基准日或行情时间戳")
    if not _generated_in_window(meta.get("报告生成时间", ""), cutoff, now):
        issues.append("报告生成时间须为本次数据包获取后实际成稿的北京时间，格式为 YYYY-MM-DD HH:mm")
    expected_manifest = {
        "schema_version": 1, "data_version": inputs["data_version"],
        "policy_version": payload.get("data_quality", {}).get("policy_version"),
        "calculation_version": payload.get("indicators", {}).get("calculation_version"),
        "plan_version": plan["data_version"] if plan else None,
    }
    if any(manifest.get(key) != value for key, value in expected_manifest.items()):
        issues.append("清单的输入、计算、政策或预案版本与冻结证据不一致")
    reviews = manifest.get("review")
    categories = {"facts", "calculations", "assumptions", "judgments"}
    if (not isinstance(reviews, dict) or set(reviews) != categories or
            any(not isinstance(items, list) or len(items) > 100 or
                any(not isinstance(item, str) or not item.strip() or len(item) > 500 for item in items)
                for items in reviews.values())):
        issues.append("清单须分列事实、计算结果、假设和判断")
    if plan and (inputs["quality_status"] == "C" or plan["payload"]["adjustment"] != "none"):
        issues.append("C 级或非实际价格口径的预案不可用于正式交易章节")
    facts = source_facts(inputs, plan)
    if packet_mode:
        levels = (pivots or payload.get("price_levels", {})).get("levels", {})
        for label, level in levels.items():
            for field, unit in (("price", "CNY"), ("distance_pct", "%")):
                bounds = (level["range"] if field == "price" else level.get("distance_range_pct")) if level else None
                facts[f"levels.{label}.{field}"] = {
                    "value": level[field] if level and (pivots or inputs["quality_status"] != "C") else None,
                    "unit": unit, "adjustment": "none",
                    "range": bounds,
                    "require_range": bool(bounds and f"{bounds[0]:.2f}" != f"{bounds[1]:.2f}"),
                }
    if isinstance(reviews, dict):
        for category in ("facts", "calculations"):
            references = reviews.get(category)
            if isinstance(references, list) and any(isinstance(ref, str) and
                    (ref not in facts or facts[ref]["value"] is None) for ref in references):
                issues.append("事实和计算结果只能引用冻结证据中可用的字段 ID")
    bindings = {}
    if len(actual) > 1:
        for idx, row in enumerate(actual[1]):
            if row and row[0] in CORE_CELLS:
                key = CORE_CELLS[row[0]][0]
                bindings[(1, idx, 1)] = (f"core.{key}", "none")
                has_previous = packet_mode and facts[f"previous.{key}"]["value"] is not None
                if has_previous:
                    bindings[(1, idx, 2)] = (f"previous.{key}", "none")
                if packet_mode and row[0] in {"成交量", "成交额"}:
                    unit = "万" if row[0] == "成交量" else "亿"
                    if any(len(row) <= column or not row[column].endswith(unit)
                           for column in ((1, 2) if has_previous else (1,))):
                        issues.append(f"{row[0]}须以{unit}填写")
    if packet_mode:
        for table, rows in enumerate(actual):
            header = report_headers[table] if table < len(report_headers) else ()
            intraday = header[:2] == ("指标", "当日数据")
            period_performance = header[:2] == ("周期", "价格表现")
            volume_table = header[:3] == ("指标", "数值", "当日成交量较比较基准")
            recent_performance = header[:2] == ("统计周期", "区间涨跌幅")
            for index, row in enumerate(rows):
                if not row:
                    continue
                label = row[0].replace("*", "")
                checks = {}
                if intraday and label in {"涨跌幅", "振幅"}:
                    metric = "return" if label == "涨跌幅" else "amplitude"
                    checks = {1: f"session_{metric}_current", 2: f"session_{metric}_previous"}
                if intraday and label == "量比":
                    checks = {1: "local_volume_ratio_21", 2: "previous_local_volume_ratio_21",
                              3: "local_volume_ratio_day_change"}
                if period_performance:
                    period = {"当日": 1, "近3日": 3, "近5日": 5, "近10日": 10, "近20日": 20}.get(label)
                    if period:
                        checks = {1: f"return_{period}", 2: f"volume_window_change_{period}",
                                  3: f"turnover_window_change_{period}"}
                average = re.fullmatch(r"(5|10|20)日均量", label) if volume_table else None
                if average:
                    checks = {2: f"volume_vs_ma{average[1]}_pct"}
                if volume_table and label == "当日成交量":
                    checks = {2: "volume_vs_previous_session_pct"}
                candle = {"当日振幅": "session_amplitude_current", "K线实体": "candle_body",
                          "上影线": "upper_shadow", "下影线": "lower_shadow",
                          "收盘区间位置": "candle_close_position"}
                if len(row) == 3 and label in candle:
                    checks = {1: candle[label]}
                for column, field in checks.items():
                    ref = f"price_behavior.{field}"
                    if ref in facts:
                        bindings[(table, index, column)] = (ref, facts[ref]["adjustment"])
                        if ((period_performance or volume_table) and facts[ref]["value"] is not None
                                and (len(row) <= column or not row[column].startswith(("+", "-")))):
                            issues.append(f"{label}的变化百分比须带正负号")
                match = re.fullmatch(r"(周线)?EXPMA(5|12|20|50|120)", label)
                if match and len(row) in (5, 7):
                    period = "weekly" if match[1] else "daily"
                    ref = f"technical_facts.{period}.expma{match[2]}"
                    if ref in facts:
                        bindings[(table, index, 1)] = (ref, "forward")
                        direction = facts.get(ref + "_direction", {}).get("value")
                        if direction is not None and row[2] != direction:
                            issues.append(f"{label} 的运行方向与数据包不符")
                        if len(row) == 7:
                            bindings[(table, index, 4)] = (ref + "_deviation_pct", "forward")
                if label == "ATR" and len(row) == 4 and "technical_facts.daily.atr14" in facts:
                    bindings[(table, index, 2)] = ("technical_facts.daily.atr14", "forward")
                if label in COMPOSITE_INDICATORS and len(row) == 4:
                    items = [facts.get(f"technical_facts.daily.{key}") for key in COMPOSITE_INDICATORS[label]]
                    cell = row[2]
                    if any(item and item["value"] is not None for item in items):
                        parts = re.split(r"\s*[/、；;]\s*", cell)
                        if len(parts) != len(items) or not all(
                            (label != "成交量均线" or part.endswith("万") or NA.fullmatch(part))
                            and _check_number(re.sub(r"^\s*[^=:：]+[=:：]\s*", "", part),
                                              item or {"value": None})
                            for part, item in zip(parts, items)
                        ):
                            issues.append(f"{label} 的分项数值与数据包不符")
                    elif not NA.fullmatch(cell):
                        issues.append(f"{label} 缺少可用指标，须说明原因")
                window = re.fullmatch(r"近(\d+)个交易日", label)
                if window and recent_performance and len(row) == 4:
                    ref = f"price_behavior.return_{window[1]}"
                    if ref in facts:
                        bindings[(table, index, 1)] = (ref, facts[ref]["adjustment"])
                    changes = [facts.get(f"price_behavior.{field}_window_change_{window[1]}")
                               for field in ("volume", "turnover")]
                    if any(item and item["value"] is not None for item in changes):
                        cells = re.split(r"\s*[/、；;]\s*", row[2])
                        if len(cells) != 2 or not all(
                            _check_number(re.sub(r"^[^=:：]*[=:：]\s*", "", cell), item or {"value": None})
                            for cell, item in zip(cells, changes)
                        ):
                            issues.append(f"{label}的成交量或成交额变化与等长窗口计算不符")
    chapter = markdown.partition("## 第十章：明日交易预案")[2]
    chapter_tables = list(tables(chapter))
    if chapter_tables:
        chapter_start = len(actual) - len(chapter_tables)
        for idx, row in enumerate(chapter_tables[0]):
            if not row:
                continue
            field = {"S1 第一支撑位": "plan.support", "R1 第一压力位": "plan.resistance",
                     "P 当前收盘价": "core.close", "C 实际收盘价": "core.close"}.get(row[0])
            if field and (plan or field == "core.close"):
                bindings[(chapter_start, idx, 1)] = (field, "none")
            level = row[0].split()[0] if row[0].strip() else ""
            if packet_mode and level in levels:
                for column, key in ((1, "price"), (2, "distance_pct")):
                    bindings[(chapter_start, idx, column)] = (f"levels.{level}.{key}", "none")
                if pivots and levels[level] and (len(row) < 5 or row[4] != levels[level]["reachability"]):
                    issues.append(f"{level} 的涨跌停可达性与数据包不符")
                if pivots and levels[level] and (len(row) < 3
                        or not re.fullmatch(r"[+-]?\d+\.\d{2}(?:\s*(?:元|CNY))?", row[1])
                        or not re.fullmatch(r"[+-]\d+\.\d{2}%", row[2])):
                    issues.append(f"{level} 的价格及距收盘价幅度须保留两位小数，幅度须带正负号")
        if not plan and (not packet_mode or (not pivots and inputs["quality_status"] == "C")):
            if "N/A" not in chapter or any(
                len(row) > 1 and row[0] != "P 当前收盘价" and not NA.fullmatch(row[1])
                for index, table in enumerate(chapter_tables) for row in table
                if index < 2
            ):
                issues.append("缺少可信预案时，交易价位与区间须标记 N/A 并说明")
        elif plan and len(chapter_tables) > 1:
            interval = next((row for row in chapter_tables[1] if row[0] == "明日参考运行区间"), ())
            if len(interval) < 3 or any(not value or NA.fullmatch(value) for value in interval[1:3]):
                issues.append("已有冻结预案，第10.2节须填写参考观察区间及依据")
            for label in ("触发条件", "观察区间", "走弱触发条件"):
                if not re.search(rf"(?mi)^- {label}：(?!N/A\b)\S[^\n]*", chapter):
                    issues.append(f"已有冻结预案，第十章须填写{label}")
            checklist = chapter.partition("### 10.6 明日重点观察清单")[2]
            if not re.search(r"(?mi)^\d+[.] (?!N/A\b)\S[^\n]*", checklist):
                issues.append("已有冻结预案，第10.6节须填写至少一项可执行观察")
        elif packet_mode and len(chapter_tables) > 1 and levels:
            structure = pivots or payload["price_levels"]
            expected_fields = structure["scenario_facts"] if pivots else (
                structure.get("scenario_facts") or scenario_facts(levels, structure["close"]))
            if pivots and pivots.get("reason"):
                expected_fields = {row[0]: (None, "CNY") for row in chapter_tables[1] if row}
            elif pivots:
                auxiliary = payload.get("price_levels", {}).get("scenario_facts", {})
                expected_fields = {**expected_fields, "综合观察区间": auxiliary.get(
                    "明日参考运行区间", (None, "CNY"))}
            for row in chapter_tables[1]:
                if len(row) != 3 or not row[0]:
                    continue
                if row[0] not in expected_fields:
                    continue
                value, unit = expected_fields[row[0]]
                is_range = isinstance(value, list) and f"{value[0]:.2f}" != f"{value[1]:.2f}"
                fact = {"value": value[0] if isinstance(value, list) else value, "unit": unit}
                if is_range:
                    fact.update(range=value, require_range=True)
                if not _check_number(row[1], fact) or (value is not None and NA.fullmatch(row[2])):
                    issues.append(f"10.2「{row[0]}」须填写与数据包一致的值及依据，无法计算时说明原因")
    if packet_mode:
        change = facts.get("price_behavior.volume_vs_previous_session_pct", {}).get("value")
        daily_return = facts.get("price_behavior.return_1", {}).get("value")
        if change is not None and daily_return is not None:
            section = markdown.partition("### 2.5 量价结构判断")[2].partition("\n### ")[0]
            for label, observed in (
                ("放量上涨", daily_return > 0 and change > 0),
                ("缩量上涨", daily_return > 0 and change < 0),
                ("放量下跌", daily_return < 0 and change > 0),
            ):
                answer = "是" if observed else "否"
                if not re.search(rf"(?m)^- 是否{label}：{answer}(?:[，。；、\s]|$)", section):
                    issues.append(f"2.5 {label}判断须按当日涨跌和相对上一交易日的成交量填写为「{answer}」")
    extra = manifest.get("bindings", [])
    if not isinstance(extra, list):
        issues.append("清单 bindings 必须是数组")
    else:
        for binding in extra:
            if (not isinstance(binding, dict) or
                    any(type(binding.get(name)) is not int or binding[name] < 0 for name in ("table", "row", "column"))
                    or not isinstance(binding.get("field_id"), str)):
                issues.append("数值绑定格式无效")
                continue
            key = tuple(binding[name] for name in ("table", "row", "column"))
            value = (binding["field_id"], binding.get("adjustment"))
            if key in bindings and bindings[key] != value:
                issues.append("数值绑定不得覆盖强制字段")
            else:
                bindings[key] = value
    for (table, row, column), (ref, adjust) in bindings.items():
        item = facts.get(ref)
        if (table >= len(actual) or row >= len(actual[table]) or column >= len(actual[table][row])
                or not item or item["adjustment"] != adjust or not _check_number(actual[table][row][column], item)):
            issues.append(f"字段 {ref} 的数值、单位、复权或引用与冻结证据不符")
    static = {(t, r, c): value for t, rows in enumerate(expected) for r, row in enumerate(rows)
              for c, value in enumerate(row) if NUMBER.fullmatch(value)}
    for t, rows in enumerate(actual[1:], 1):
        for r, row in enumerate(rows):
            for c, value in enumerate(row[1:], 1):
                if (not packet_mode and NUMBER.fullmatch(value) and (t, r, c) not in bindings
                        and value != static.get((t, r, c))):
                    issues.append(f"表格 {t} 第 {r} 行第 {c} 列数字缺少冻结事实绑定")
    return {"valid": not issues, "issues": list(dict.fromkeys(issues)),
            "verified_fields": sorted({value[0] for value in bindings.values()}),
            "manual_review": ["正文叙述及预测", "推断与事实是否区分", "披露范围与隐私", "复合数值或区间表述"]}
