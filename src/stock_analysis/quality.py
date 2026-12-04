"""Data-quality rules for dated, attributable market evidence."""

from calendar import isleap
from datetime import date, datetime, time, timedelta, timezone

from .models import MARKET_TZ, DataError, validate_window
from .rules import REPORT_RULES


GRADE_SCHEME = REPORT_RULES["quality"]["scheme"]
FORMAL_GRADES = frozenset(REPORT_RULES["quality"]["formal_grades"])
TRADE_PLAN_GRADES = frozenset(REPORT_RULES["quality"]["trade_plan_grades"])


def effective_report_grade(grade, scheme=None):
    """Interpret a frozen grade without changing its label or evidence hash."""
    if scheme is None:
        return {"A": "SSS", "B": "A", "C": "B", "D": "D"}.get(grade)
    if scheme == GRADE_SCHEME and grade in FORMAL_GRADES | {"D"}:
        return grade
    return None


def utc_now():
    return datetime.now(timezone.utc)


def prior_year(day):
    if day.month == 2 and day.day == 29 and not isleap(day.year - 1):
        return day.replace(year=day.year - 1, day=28)
    return day.replace(year=day.year - 1)


def assess_calendar(start, end, observations):
    """Combine independently authorized coverage intervals, checking overlaps."""
    validate_window(start, end)
    spans = []
    for item in observations:
        first, last = item["coverage_start"], item["coverage_end"]
        if first <= end and last >= start:
            spans.append((max(first, start), min(last, end), set(item["trade_dates"]), item))
    for i, (first, last, days, _) in enumerate(spans):
        for other_first, other_last, other_days, _ in spans[:i]:
            lo, hi = max(first, other_first), min(last, other_last)
            if any(lo <= day <= hi for day in days.symmetric_difference(other_days)):
                return {"status": "UNVERIFIED", "consistency": "CONFLICT", "days": [], "evidence": []}
    covered_to = start.toordinal() - 1
    for first, last, _, _ in sorted(spans, key=lambda span: span[:2]):
        if first.toordinal() > covered_to + 1:
            break
        covered_to = max(covered_to, last.toordinal())
    days = sorted({day for first, last, dates, _ in spans for day in dates if first <= day <= last})
    return {"status": "COMPLETE" if covered_to >= end.toordinal() else "SOURCE_LIMITED",
            "consistency": "VALID" if spans else "UNKNOWN", "days": days,
            "evidence": [item for _, _, _, item in spans]}


def market_phase(now, *, is_trade_day, released=False):
    now = now.astimezone(MARKET_TZ)
    clock = now.time()
    if is_trade_day is False:
        return "NON_TRADING"
    if is_trade_day is None:
        return "UNKNOWN"
    if clock < time(9, 15):
        return "PRE_OPEN"
    if time(9, 15) <= clock < time(9, 30) or time(14, 57) <= clock < time(15):
        return "AUCTION"
    if clock < time(15):
        return "INTRADAY"
    return "CLOSED_CONFIRMED" if released else "CLOSED_PENDING"


def release_cutoff(day):
    return datetime.combine(day, time(15), MARKET_TZ)


def expected_security_days(days, status_rows, observed=()):
    """A present bar is not a substitute for evidence about a missing day."""
    present = set(observed)
    expected, excluded, unknown, conflicts = [], {}, [], []
    for day in days:
        states = {row["status"] for row in status_rows
                  if row["effective_start"] <= day <= row["effective_end"]}
        if len(states) > 1 or (day in present and states and states != {"TRADING"}):
            conflicts.append(day)
        elif states == {"TRADING"}:
            expected.append(day)
        elif states:
            excluded[day] = next(iter(states))
        else:
            unknown.append(day)
    return expected, excluded, unknown, conflicts


def assess_daily(start, end, calendar, security, bars, *, adjust, series):
    dates = [row["trade_date"] for row in bars
             if row["volume"] != 0 or row["turnover"] != 0]
    expected, excluded, unknown, conflicts = expected_security_days(calendar["days"], security, dates)
    observed = set(dates)
    missing = sorted(set(expected) - observed)
    unexpected = sorted(observed - set(calendar["days"])) if calendar["status"] == "COMPLETE" else []
    consistency = ("CONFLICT" if conflicts or unexpected or calendar["consistency"] == "CONFLICT"
                   else "UNKNOWN" if unknown or calendar["status"] != "COMPLETE" else "VALID")
    if calendar["status"] != "COMPLETE":
        status = calendar["status"]
    elif consistency == "CONFLICT" or unknown:
        status = "UNVERIFIED"
    else:
        status = "PARTIAL" if missing else "COMPLETE"
    return {"start": start, "end": end, "adjust": adjust, "coverage_status": status,
            "consistency": consistency, "row_count": len(dates), "expected_dates": expected,
            "missing_dates": missing, "unknown_dates": unknown, "unexpected_dates": unexpected,
            "status_conflicts": conflicts, "excluded_dates": [
                {"trade_date": day, "status": state} for day, state in excluded.items()
            ], "calendar_evidence": calendar["evidence"], "security_evidence": security, "series": series}


def check_calendar_record(start, end, days):
    validate_window(start, end)
    if (any(type(day) is not date or day.weekday() >= 5 or not start <= day <= end for day in days)
            or days != sorted(set(days))):
        raise DataError("交易日历日期重复、无序或超出证据范围")

def snapshot_quality(timestamp, as_of, *, lifetime, release_status="UNVERIFIED"):
    expires_at = timestamp + timedelta(seconds=lifetime) if timestamp is not None else None
    if timestamp is None or timestamp > as_of:
        freshness = "UNKNOWN"
    elif as_of > expires_at:
        freshness = "STALE"
    else:
        freshness = "FRESH"
    return {"freshness_status": freshness, "expires_at": expires_at, "release_status": release_status}
