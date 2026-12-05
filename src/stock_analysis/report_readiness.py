"""Derive report readiness from evidence in the current research packet."""

from .evidence import encode_evidence
from .models import DataError
from .quality import FORMAL_GRADES, effective_report_grade
from .raw_report import MARKET_FIELDS
from .report_evidence import report_protocol
from .rules import REPORT_RULES
from .web_moneyflow import BANDS, FLOW_WINDOWS
from .web_sources import MARKET_SOURCES, OFFICIAL_SOURCES, SOURCE_ENTRIES, website_publisher

WEB_QUERY_BUDGET = REPORT_RULES["evidence"]["max_urls_per_task"]
REASONS = frozenset(REPORT_RULES["evidence"]["unavailable_reasons"])
FIELDS = REPORT_RULES["fields"]


def report_tasks(payload):
    """Build field-level tasks without asserting that missing evidence was searched."""
    quality = payload["data_quality"]
    grade = effective_report_grade(quality["grade"], quality.get("grade_scheme"))
    if grade not in FORMAL_GRADES:
        return []
    modules = payload.get("analysis_modules", {})
    end = str(payload["end"])
    previous = (payload.get("previous_daily") or {}).get("trade_date")
    history_days = sorted(str(day) for day in (payload.get("history_coverage", {}).get("expected_dates") or ()))
    tasks = []

    def add(module, field, section, date, *, fact=None, period=None):
        block = modules.get(module, {})
        if fact is None:
            fact = block.get("facts", {}).get(field, {})
        verified = fact.get("value") is not None
        reason = None if verified else fact.get("reason") or block.get("reason") or "尚无可用的已核验证据"
        status = "VERIFIED" if verified else "NOT_CHECKED"
        if not verified and field in block.get("conflicts", ()):
            status = "MISSING_EVIDENCE"
        task = {
            "task_id": f"{module}:{field}", "module": module, "field": field, "section": section,
            "target_date": str(date) if date is not None else None, "period": period,
            "status": status, "required": True, "reason": reason,
            "evidence_phase": "STORED_PENDING_REPORT" if verified else "NOT_CHECKED",
            "next_action": ("填写当前数据包中的已核验值" if verified else "查询适用白名单入口，核验入库或记录确认缺项"),
        }
        tasks.append(task)

    for side, day in (("current", end), ("previous", previous)):
        for field in MARKET_FIELDS:
            add("report_raw", f"{side}.{field}", FIELDS["market_section"], day,
                period={"relative_session": side, "end": end} if day is None else None)
    for window in FLOW_WINDOWS:
        start = history_days[-window] if len(history_days) >= window else None
        for band in BANDS:
            add("moneyflow", f"net_{window}d_{band}", FIELDS["moneyflow_section"],
                end, period={"sessions": window, "start": start, "end": end})
    for kind in ("industry", "concept"):
        raw = modules.get("report_raw", {}).get("facts", {})
        memberships = [fact for key, fact in raw.items()
                       if key.startswith("sector.") and f".{kind}." in key
                       and str(fact.get("data_date")) == end and fact.get("value") is not None]
        coverage = modules.get("sector_report", {}).get("coverage") or {}
        membership = coverage.get(kind, {})
        add("sector_report", f"{kind}_membership", FIELDS["sector_membership_section"], end,
            fact=memberships[0] if memberships else
            {"value": membership.get("code") if membership.get("member_confirmed") else None})
    for field in (modules.get("sector_report", {}).get("facts") or {}):
        add("sector_report", field, FIELDS["sector_metrics_section"], end)

    # An announcement fact does not establish that the official list was searched.
    add("announcements", "official_list_and_originals", FIELDS["announcement_section"], end)
    return tasks


def evidence_readiness(payload, data_version, checks=None):
    """Checks record human observations. Only program-read evidence is VERIFIED."""
    quality = payload["data_quality"]
    grade = effective_report_grade(quality["grade"], quality.get("grade_scheme"))
    issues = []
    allowed = grade in FORMAL_GRADES
    if allowed:
        try:
            if payload.get("report_protocol") != report_protocol():
                issues.append("研判数据包的规范或规则版本与当前版本不一致，请重新运行 analyze")
        except DataError as exc:
            issues.append(str(exc))
        allowed = not issues
    tasks = report_tasks(payload) if allowed else []
    by_id = {item["task_id"]: item for item in tasks}
    resolutions = []
    if checks is not None:
        if (not isinstance(checks, dict) or checks.get("data_version") != data_version
                or not isinstance(checks.get("resolutions"), list)):
            issues.append("取证记录格式无效或与当前数据包不一致")
        else:
            resolutions = checks["resolutions"]
    seen = set()
    for row in resolutions:
        task_id = row.get("task_id") if isinstance(row, dict) else None
        task = by_id.get(task_id) if isinstance(task_id, str) else None
        if not task or not task["required"] or task["status"] == "VERIFIED" or task_id in seen:
            issues.append("取证记录包含无效、重复或已核验的任务编号")
            continue
        seen.add(task_id)
        status = row.get("status")
        reason = row.get("reason")
        code = row.get("reason_code")
        urls = row.get("urls")
        phase = row.get("evidence_phase")
        publishers = (OFFICIAL_SOURCES if task["module"] == "announcements"
                      else MARKET_SOURCES.keys() | OFFICIAL_SOURCES.keys())
        if (status not in ("UNAVAILABLE", "MISSING_EVIDENCE", "INCOMPLETE", "FAILED", "REVIEWED")
                or not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500
                or not isinstance(urls, list) or not 1 <= len(urls) <= WEB_QUERY_BUDGET
                or any(website_publisher(url) not in publishers for url in urls)
                or len(set(urls)) != len(urls)
                or (status == "REVIEWED" and task["module"] != "announcements")
                or (status == "INCOMPLETE" and phase not in ("COLLECTED", "VERIFIED_PENDING_STORAGE"))
                or (status == "UNAVAILABLE" and (not isinstance(code, str) or code not in REASONS))):
            issues.append(f"取证记录格式或来源无效：{task_id}")
            continue
        phases = {"MISSING_EVIDENCE": "QUERIED_NO_RESULT", "UNAVAILABLE": "CONFIRMED_UNAVAILABLE",
                  "REVIEWED": "MANUAL_REVIEWED", "FAILED": "QUERY_FAILED"}
        task.update(status=status, reason=reason, checked_urls=urls, reason_code=code,
                    evidence_phase=phases.get(status, phase))
        if status in ("UNAVAILABLE", "REVIEWED"):
            task["next_action"] = "按实际取证结果填写报告并复核"

    pending = [item for item in tasks if item["required"] and item["status"] not in
               ("VERIFIED", "UNAVAILABLE", "REVIEWED")]
    ready = allowed and not issues and not pending
    degraded = ready and any(item["status"] == "UNAVAILABLE" for item in tasks)
    return {
        "stage": ("BLOCKED" if not allowed else "EVIDENCE_VERIFYING" if not ready else
                  "DEGRADED" if degraded else "READY_FOR_ANALYSIS"),
        "data_quality": quality["grade"], "data_version": data_version, "ready_for_report": ready,
        "pending_tasks": pending, "checks": tasks, "issues": issues, "max_urls_per_task": WEB_QUERY_BUDGET,
        "source_entries": SOURCE_ENTRIES if pending else (),
    }


def report_review_token(data_version, markdown, checks):
    return encode_evidence({
        "data_version": data_version, "markdown": markdown, "checks": checks,
    })[0]
