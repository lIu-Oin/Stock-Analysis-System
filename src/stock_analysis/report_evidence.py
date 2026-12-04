"""Shared template and report metadata helpers."""

import re
from hashlib import sha256
from pathlib import Path

from .models import DataError
from .quality import release_cutoff
from .rules import RULES_FINGERPRINT

REPO = Path(__file__).resolve().parents[2]
PROTOCOL_FILES = ("skill/研判执行原则 V3.0.md", "skill/研判执行工作流.md",
                  "skill/个股研判体系 V3.0.md", "skill/研判输出模版 V3.0.md")
TEMPLATE = REPO / PROTOCOL_FILES[-1]
HEADINGS = re.compile(r"^#{2,6} .+$", re.M)
TABLES = re.compile(r"(?m)^(\|[^\r\n]+\|)\s*\n\|[ :|\-]+\|[ \t]*$")


def report_protocol():
    refs = {}
    for path in PROTOCOL_FILES:
        try:
            refs[path] = sha256((REPO / path).read_bytes()).hexdigest()
        except OSError as exc:
            raise DataError(f"无法读取研判规范 {path}") from exc
    return {"rules_fingerprint": RULES_FINGERPRINT, "normative_refs": refs}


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
