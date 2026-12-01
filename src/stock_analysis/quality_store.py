"""Persist externally verified evidence through the shared database write lock."""

import json
from datetime import datetime
from decimal import Decimal

from .collection import normalize_page
from .migrations import schema_version
from .models import MARKET_TZ, DataError, stock_code, validate_window
from .quality import check_calendar_record, release_cutoff


def _validate_evidence(reference, observed_at):
    if not isinstance(reference, str) or not reference.strip():
        raise DataError("必须提供可核验的证据引用")
    if not isinstance(observed_at, datetime) or observed_at.utcoffset() is None:
        raise DataError("证据观察时间必须包含时区")


def _require_quality_schema(con):
    if schema_version(con) < 3:
        raise DataError("质量证据须先显式迁移至 schema V3")


def save_calendar_evidence(storage, *, source, version, start, end, trade_dates, observed_at,
                           evidence_ref, storage_permission):
    _validate_evidence(evidence_ref, observed_at)
    if storage_permission != "VERIFIED" or not source or not version:
        raise DataError("补充日历须验证来源、版本与保存许可")
    if end > observed_at.astimezone(MARKET_TZ).date():
        raise DataError("日历覆盖终点晚于证据观察日")
    check_calendar_record(start, end, trade_dates)
    with storage.connect() as con, storage.transaction(con):
        _require_quality_schema(con)
        con.execute("INSERT INTO market_calendar_evidence VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (source, version, start, end, trade_dates, observed_at, evidence_ref, storage_permission))


def save_security_status(storage, *, symbol, source, version, start, end, status, observed_at, evidence_ref):
    _validate_evidence(evidence_ref, observed_at)
    validate_window(start, end)
    if not source or not version or status not in ("TRADING", "SUSPENDED", "NOT_LISTED", "DELISTED"):
        raise DataError("证券状态、来源或版本无效")
    with storage.connect() as con, storage.transaction(con):
        _require_quality_schema(con)
        con.execute("INSERT INTO security_status_evidence VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (stock_code(symbol), source, version, start, end, status, observed_at, evidence_ref))


def confirm_daily_release(storage, *, symbol, source, day, adjust, raw_id, verified_at, evidence_ref):
    _validate_evidence(evidence_ref, verified_at)
    symbol = stock_code(symbol)
    with storage.connect() as con, storage.transaction(con):
        _require_quality_schema(con)
        observed = con.execute("""
            SELECT r.fetched_at, r.response_json, r.request_json
            FROM api_raw_responses r JOIN api_sync_runs runs USING (run_id)
            JOIN api_sync_checkpoints p ON p.raw_id = r.raw_id AND p.run_id = r.run_id
            WHERE r.raw_id = ? AND r.endpoint_id = 'daily' AND p.status = 'SUCCESS'
              AND r.http_status = 200 AND r.business_status = 0
              AND runs.source = ? AND runs.symbol = ?
        """, (raw_id, source, symbol)).fetchone()
        if not observed or not release_cutoff(day) <= observed[0] <= verified_at:
            raise DataError("发布证据须引用收盘后取得的成功日K原文")
        fetched, raw, request = observed
        params = json.loads(request)["params"]
        if params.get("adjust") != adjust:
            raise DataError("发布证据的复权口径与原文不符")
        records = normalize_page("daily", params, symbol, json.loads(raw, parse_float=Decimal)["data"], fetched)
        if not any(row[2] == day for row in records):
            raise DataError("发布证据引用的原文不含目标交易日")
        con.execute("INSERT INTO daily_release_evidence VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (symbol, source, day, adjust, raw_id, verified_at, evidence_ref))


def save_corporate_action_coverage(storage, *, symbol, source, version, start, end,
                                   observed_at, evidence_ref):
    _validate_evidence(evidence_ref, observed_at)
    validate_window(start, end)
    if not source or not version or end > observed_at.astimezone(MARKET_TZ).date():
        raise DataError("公司行动覆盖须有已观察的范围、来源及版本")
    with storage.connect() as con, storage.transaction(con):
        _require_quality_schema(con)
        con.execute("INSERT INTO corporate_action_coverage VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (stock_code(symbol), source, version, start, end, observed_at, evidence_ref))
