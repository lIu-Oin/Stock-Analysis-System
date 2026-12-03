"""Validate report structure before freezing Markdown and its input references."""

import re
from pathlib import Path

from .models import DataError
from .quality import release_cutoff

TEMPLATE = Path(__file__).resolve().parents[2] / "skill" / "研判输出模版 V3.0.md"
HEADINGS = re.compile(r"^#{2,6} .+$", re.M)
TABLES = re.compile(r"(?m)^(\|[^\r\n]+\|)\s*\n\|[ :|\-]+\|[ \t]*$")


def _table_headers(text):
    return [tuple(cell.strip() for cell in row.strip("|").split("|")) for row in TABLES.findall(text)]


def report_template(*, traditional_pivots=False):
    template = TEMPLATE.read_text(encoding="utf-8")
    if traditional_pivots:
        return template
    return (template.replace("测算依据 | 涨跌停可达性", "测算依据 | 参考强度")
            .replace("| P 枢轴点 | [ ] | [ ] | [ ] | [ ] |\n", "")
            .replace("| C 实际收盘价 |", "| P 当前收盘价 |")
            .replace("| 综合观察区间 | [ ] | [ ] |\n", ""))


def report_data_cutoff(day):
    return release_cutoff(day).strftime("%Y-%m-%d %H:%M")


def freeze_report(storage, research, markdown, *, plan_version=None):
    key = (research["symbol"], research["source"], research["data_date"])
    inputs = storage.read_evidence("stock_research", *key, research["data_version"])
    if inputs is None or inputs["quality_status"] not in ("A", "B", "C"):
        raise DataError("正式报告须引用已冻结的 A、B 或 C 级研判输入")
    if plan_version is not None:
        plan = storage.read_evidence("stock_plan", *key, plan_version)
        if plan is None or plan["payload"]["input_version"] != inputs["data_version"]:
            raise DataError("预案版本与报告输入版本不一致")
    template = report_template()
    if HEADINGS.findall(markdown) != HEADINGS.findall(template):
        raise DataError("报告章节名称、层级或顺序与 V3.0 模版不一致")
    if _table_headers(markdown) != _table_headers(template):
        raise DataError("报告表头或表格顺序与 V3.0 模版不一致")
    if re.search(r"\[(填写|YYYY-MM-DD)[^\]\n]*\]", markdown):
        raise DataError("报告仍包含待填写字段")
    metadata = {}
    for row in markdown.split("## 报告基本信息", 1)[1].split("## 第一章", 1)[0].splitlines():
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
               "template_version": "3.0", "calculation_version":
               inputs["payload"]["indicators"]["calculation_version"], "markdown": markdown}
    return storage.freeze_evidence("stock_report", *key, inputs["quality_status"], payload)
