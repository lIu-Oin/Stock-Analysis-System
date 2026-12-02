"""Strict report validation for the automated archive path."""

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from .models import MARKET_TZ, DataError
from .report_evidence import HEADINGS, TEMPLATE, _table_headers

CORE_CELLS = {
    "开盘价": ("open", "CNY"), "最高价": ("high", "CNY"), "最低价": ("low", "CNY"),
    "收盘价/最新价": ("close", "CNY"), "成交量": ("volume", "股"), "成交额": ("turnover", "CNY"),
}
NUMBER = re.compile(r"([-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*(CNY|元|万股|股|%|倍|百分点|家|交易日|指标值)?$")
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
    for key, unit in CORE_CELLS.values():
        facts[f"core.{key}"] = {"value": target.get(key), "unit": unit, "adjustment": "none"}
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


def _report_date(value):
    return date.fromisoformat(value) if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) else None


def _matches_display_time(value, instant):
    if instant is None:
        return False
    try:
        day = _report_date(value)
    except ValueError:
        return False
    return day == instant.astimezone(MARKET_TZ).date() if day is not None else _time(value) == instant


def _generated_in_window(value, cutoff, now):
    if cutoff is None or now < cutoff:
        return False
    try:
        day = _report_date(value)
    except ValueError:
        return False
    if day is not None:
        return cutoff.astimezone(MARKET_TZ).date() <= day <= now.astimezone(MARKET_TZ).date()
    generated = _time(value)
    return generated is not None and cutoff <= generated <= now


def _check_number(cell, fact):
    if fact["value"] is None:
        return bool(NA.fullmatch(cell))
    number = NUMBER.fullmatch(cell)
    if not number:
        return False
    unit = "CNY" if number[2] == "元" or (number[2] is None and fact["unit"] == "CNY") else number[2]
    if unit == "万股" and fact["unit"] == "股":
        try:
            return abs(Decimal(number[1].replace(",", "")) - Decimal(str(fact["value"])) / 10000) <= Decimal("0.005")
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


def validate_report(inputs, markdown, manifest, *, plan=None, now):
    issues = []
    payload = inputs["payload"]
    if inputs["quality_status"] not in ("A", "B", "C"):
        return {"valid": False, "issues": ["核心数据评级不足，停止正式校验与归档"], "manual_review": []}
    if not isinstance(manifest, dict):
        return {"valid": False, "issues": ["报告清单必须是 JSON 对象"], "manual_review": []}
    if not isinstance(markdown, str) or len(markdown) > 1_000_000:
        return {"valid": False, "issues": ["报告正文必须为有界 UTF-8 Markdown"], "manual_review": []}
    markdown = markdown.replace("\r\n", "\n")
    template = TEMPLATE.read_text(encoding="utf-8")
    supported = {"schema_version", "data_version", "policy_version", "calculation_version",
                 "plan_version", "review", "bindings", "tracking", "public_data_reviewed"}
    if set(manifest) - supported:
        issues.append("报告清单含未定义字段")
    if HEADINGS.findall(markdown) != HEADINGS.findall(template):
        issues.append("章节标题、层级或顺序与 V3.0 模版不一致")
    if _table_headers(markdown) != _table_headers(template):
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
        "行情基准日": inputs["data_date"].isoformat(), "数据质量评级": inputs["quality_status"],
        "研判体系版本": "V3.0", "输出模板版本": "V3.0", "主要数据来源": inputs["source"],
    }
    for name, value in required.items():
        if not value or meta.get(name) != value:
            issues.append(f"报告基本信息与冻结数据不相符：{name}")
    for name in ("行情状态", "行情时间戳", "数据截止时间", "报告生成时间", "分析周期", "行情复权口径"):
        if not meta.get(name) or meta[name].upper().startswith("N/A"):
            issues.append(f"报告基本信息缺少 {name}")
    if payload.get("market_phase") != "CLOSED_CONFIRMED" or meta.get("行情状态") not in (
        "正式收盘", "最近已确认收盘的有效交易日"
    ):
        issues.append("报告行情状态须为已冻结的正式收盘")
    if not {"不复权", "前复权"} <= set(re.split(r"[ /、，；]+", meta.get("行情复权口径", ""))):
        issues.append("报告基本信息须注明实际行情和技术分析的复权口径")
    cutoff = _time(payload.get("as_of"))
    if not _generated_in_window(meta.get("报告生成时间"), cutoff, now) or not _matches_display_time(
        meta.get("数据截止时间"), cutoff,
    ):
        issues.append("数据截止或报告生成时间与冻结时点不一致，或属于未来时间")
    if not _matches_display_time(meta.get("行情时间戳"), _time((payload.get("target_daily") or {}).get("trade_time"))):
        issues.append("行情时间戳与基准日行情不符")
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
                bindings[(1, idx, 1)] = (f"core.{CORE_CELLS[row[0]][0]}", "none")
    chapter = markdown.partition("## 第十章：明日交易预案")[2]
    chapter_tables = list(tables(chapter))
    if chapter_tables:
        chapter_start = len(actual) - len(chapter_tables)
        for idx, row in enumerate(chapter_tables[0]):
            if not row:
                continue
            field = {"S1 第一支撑位": "plan.support", "R1 第一压力位": "plan.resistance",
                     "P 当前收盘价": "core.close"}.get(row[0])
            if field and (plan or field == "core.close"):
                bindings[(chapter_start, idx, 1)] = (field, "none")
        if not plan:
            if "N/A" not in chapter or any(
                len(row) > 1 and row[0] != "P 当前收盘价" and not NA.fullmatch(row[1])
                for index, table in enumerate(chapter_tables) for row in table if index < 2
            ):
                issues.append("缺少可信预案时，交易价位与区间须标记 N/A 并说明")
        elif len(chapter_tables) > 1:
            interval = next((row for row in chapter_tables[1] if row[0] == "明日参考运行区间"), ())
            if len(interval) < 3 or any(not value or NA.fullmatch(value) for value in interval[1:3]):
                issues.append("已有冻结预案，第10.2节须填写参考观察区间及依据")
            for label in ("触发条件", "观察区间", "走弱触发条件"):
                if not re.search(rf"(?mi)^- {label}：(?!N/A\b)\S[^\n]*", chapter):
                    issues.append(f"已有冻结预案，第十章须填写{label}")
            checklist = chapter.partition("### 10.6 明日重点观察清单")[2]
            if not re.search(r"(?mi)^\d+[.] (?!N/A\b)\S[^\n]*", checklist):
                issues.append("已有冻结预案，第10.6节须填写至少一项可执行观察")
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
                if NUMBER.fullmatch(value) and (t, r, c) not in bindings and value != static.get((t, r, c)):
                    issues.append(f"表格 {t} 第 {r} 行第 {c} 列数字缺少冻结事实绑定")
    return {"valid": not issues, "issues": list(dict.fromkeys(issues)),
            "verified_fields": sorted({value[0] for value in bindings.values()}),
            "manual_review": ["正文叙述及预测", "推断与事实是否区分", "披露范围与隐私", "复合数值或区间表述"]}
