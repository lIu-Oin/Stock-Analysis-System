"""Validate and archive a report against the caller's temporary research packet."""

import re
from datetime import date

import duckdb

from .archive import archive_packet_report
from .evidence import encode_evidence
from .models import DataError, stock_code
from .quality import FORMAL_GRADES, TRADE_PLAN_GRADES, effective_report_grade
from .report_evidence import report_section
from .report_readiness import evidence_readiness, report_review_token
from .report_validation import validate_report


def _packet_inputs(packet):
    try:
        payload = packet["packet"]
        digest = packet["data_version"]
        if encode_evidence(payload)[0] != digest:
            raise DataError("研判数据包摘要不一致")
        symbol = stock_code(packet["symbol"])
        day = date.fromisoformat(str(payload["end"]))
        grade = payload["data_quality"]["grade"]
        scheme = payload["data_quality"].get("grade_scheme")
        effective_grade = effective_report_grade(grade, scheme)
        if effective_grade in FORMAL_GRADES and payload["security"]["symbol"] != symbol:
            raise DataError("研判数据包的证券身份不一致")
        source = payload["source"]
    except (AttributeError, KeyError, TypeError, ValueError):
        raise DataError("研判数据包字段无效") from None
    return {"payload": payload, "symbol": symbol, "source": source, "data_date": day,
            "data_version": digest, "quality_status": grade}


def report_readiness(packet, checks=None):
    inputs = _packet_inputs(packet)
    return evidence_readiness(inputs["payload"], inputs["data_version"], checks)


def process_report(packet, markdown, *, now, archive_root=None, revision=None, checks=None, reviewed=None):
    inputs = _packet_inputs(packet)
    payload, digest = inputs["payload"], inputs["data_version"]
    quality = payload["data_quality"]
    effective_grade = effective_report_grade(quality["grade"], quality.get("grade_scheme"))
    execution = evidence_readiness(payload, digest, checks)
    if not execution["ready_for_report"]:
        return {"valid": False, "data_version": digest, "state": execution["stage"],
                "execution": execution, "manual_review": [],
                "issues": execution["issues"] + ["必要取证未完成或核心数据不满足正式交付条件"]}
    manifest = {"schema_version": 1, "data_version": digest,
                "policy_version": payload["data_quality"]["policy_version"],
                "calculation_version": payload["indicators"]["calculation_version"],
                "review": {name: [] for name in ("facts", "calculations", "assumptions", "judgments")}}
    validation = validate_report(inputs, markdown, manifest, now=now, packet_mode=True)
    validation.update(data_version=digest, execution=execution)
    if not validation["valid"]:
        return {**validation, "state": "VALIDATION_FAILED"}
    token = report_review_token(digest, markdown, checks)
    if archive_root is None:
        return {**validation, "state": "REPORT_VALIDATED", "review_token": token}
    if reviewed != token:
        return {**validation, "valid": False, "state": "REPORT_VALIDATED", "review_token": token,
                "issues": ["请先完成 manual_review，并为相同数据包、取证记录和正文提供 --reviewed"]}

    summary = {}
    for name, title in (("conclusion", "核心结论摘要"), ("risk", "消息面及风险结论"), ("observation", "历史追踪及验证")):
        section = report_section(markdown, title)
        lines = (line.strip() for line in section.splitlines()[1:])
        summary[name] = next((line[:200] for line in lines
                              if line and not re.match(r"^(?:#|\||---|>)", line)), "见正文")
    history = payload.get("historical_verification") or {}
    if history.get("status") == "COMPLETE" and history.get("events"):
        event = history["events"][0]
        labels = {"UNTOUCHED": "未触及", "HELD": "触及后守住", "REJECTED": "触及受阻",
                  "TESTING": "收盘在带内", "INVALIDATED": "越过容差失效",
                  "BOUNDARY_PENDING": "越界待确认"}
        details = "、".join(f"{key} {labels[item['status']]}" for key, item in event["levels"].items()
                            if item.get("status") in labels)
        if details:
            summary["observation"] = f"{event['trade_date']} 原价位验证 {details}"
    report = {
        **inputs,
        "payload": {"markdown": markdown, "manifest": {"tracking": summary}, "revision_reason": revision,
                    "core_close": payload["target_daily"]["close"],
                    "plan_levels": ({key: value for key, value in payload.get("price_levels", {}).get("levels", {}).items()
                                     if value} if effective_grade in TRADE_PLAN_GRADES else {})},
    }
    try:
        archived = archive_packet_report(report, archive_root)
    except (DataError, OSError, UnicodeError, duckdb.Error) as exc:
        return {**validation, "valid": False, "state": "ARCHIVE_FAILED", "issues": [str(exc)]}
    return {**archived, "data_version": digest, "review_token": token}
