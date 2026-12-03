"""Validate report structure before freezing Markdown and its input references."""

import re
from pathlib import Path

from .models import DataError
from .quality import FORMAL_GRADES, effective_report_grade, release_cutoff
from .web_sources import unlisted_urls

TEMPLATE = Path(__file__).resolve().parents[2] / "skill" / "研判输出模版 V3.0.md"
HEADINGS = re.compile(r"^#{2,6} .+$", re.M)
TABLES = re.compile(r"(?m)^(\|[^\r\n]+\|)\s*\n\|[ :|\-]+\|[ \t]*$")


def report_section(text, title):
    """Return a report section by its title across numbering revisions."""
    headings = list(HEADINGS.finditer(text))
    for index, heading in enumerate(headings):
        marker, label = heading[0].split(" ", 1)
        label = re.sub(r"^(?:第[一二三四五六七八九十]+章：|\d+(?:\.\d+)+ )", "", label)
        if label.rstrip() != title:
            continue
        for following in headings[index + 1:]:
            if len(following[0].split(" ", 1)[0]) <= len(marker):
                return text[heading.end():following.start()]
        return text[heading.end():]
    return ""


def _table_headers(text):
    return [tuple(cell.strip() for cell in row.strip("|").split("|")) for row in TABLES.findall(text)]


NO_HISTORY = "未找到上一份原始报告，无法验证历史预案。"
HISTORY_TITLE = "历史追踪及验证"


def has_history_report(payload):
    history = payload.get("historical_research") or {}
    groups = (history, history.get("additional") or {}) if "reports" in history else history.values()
    return any(
        report.get("status") != "HASH_CONFLICT"
        for group in groups if isinstance(group, dict)
        for report in group.get("reports", ())
    )


def report_template(payload):
    template = TEMPLATE.read_text(encoding="utf-8")
    if has_history_report(payload):
        return template
    chapter = report_section(template, HISTORY_TITLE)
    return template.replace(chapter, f"\n\n{NO_HISTORY}\n\n", 1)


def valid_history_section(markdown, payload):
    return has_history_report(payload) or report_section(markdown, HISTORY_TITLE).strip() == NO_HISTORY


def report_data_cutoff(day):
    return release_cutoff(day).strftime("%Y-%m-%d %H:%M")


def freeze_report(storage, research, markdown, *, plan_version=None):
    key = (research["symbol"], research["source"], research["data_date"])
    inputs = storage.read_evidence("stock_research", *key, research["data_version"])
    scheme = inputs["payload"].get("data_quality", {}).get("grade_scheme") if inputs else None
    if inputs is None or effective_report_grade(inputs["quality_status"], scheme) not in FORMAL_GRADES:
        raise DataError("正式报告须引用已冻结的 SSS、A 或 B 级研判输入")
    if plan_version is not None:
        plan = storage.read_evidence("stock_plan", *key, plan_version)
        if plan is None or plan["payload"]["input_version"] != inputs["data_version"]:
            raise DataError("预案版本与报告输入版本不一致")
    if unlisted_urls(markdown):
        raise DataError("报告包含白名单以外的网页链接")
    template = report_template(inputs["payload"])
    if not valid_history_section(markdown, inputs["payload"]):
        raise DataError("未找到原始报告时，第六章须使用模版规定的一句说明")
    if HEADINGS.findall(markdown) != HEADINGS.findall(template):
        raise DataError("报告章节名称、层级或顺序与 V3.0 模版不一致")
    if _table_headers(markdown) != _table_headers(template):
        raise DataError("报告表头或表格顺序与 V3.0 模版不一致")
    if re.search(r"\[(填写|YYYY-MM-DD)[^\]\n]*\]", markdown):
        raise DataError("报告仍包含待填写字段")
    metadata = {}
    for row in report_section(markdown, "报告基本信息").splitlines():
        if row.startswith("|") and row.count("|") == 3:
            field, value = row.strip("|").split("|")
            metadata[field.strip()] = value.strip()
    expected = {"股票代码": key[0], "数据截止时间": report_data_cutoff(key[2]),
                "数据质量评级": inputs["quality_status"]}
    if any(metadata.get(name) != value for name, value in expected.items()):
        raise DataError("报告代码、行情基准日或评级与冻结输入不一致")
    if not metadata.get("报告生成时间"):
        raise DataError("报告缺少生成时间")
    payload = {"input_version": inputs["data_version"], "plan_version": plan_version,
               "template_version": "3.0", "grade_scheme": scheme, "calculation_version":
               inputs["payload"]["indicators"]["calculation_version"], "markdown": markdown}
    return storage.freeze_evidence("stock_report", *key, inputs["quality_status"], payload)
