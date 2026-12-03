"""Persist externally verified evidence through the shared database write lock."""

import json
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from .collection import normalize_page
from .migrations import schema_version
from .models import MARKET_TZ, DataError, stock_code, validate_window
from .quality import check_calendar_record, release_cutoff
from .web_sources import unlisted_urls


def _validate_evidence(reference, observed_at):
    if not isinstance(reference, str) or not reference.strip():
        raise DataError("必须提供可核验的证据引用")
    if unlisted_urls(reference):
        raise DataError("质量证据引用了白名单以外的网页")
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


def register_import(commands, parse_date):
    parser = commands.add_parser("import-quality", help="导入已核验的正式研判证据")
    kinds = parser.add_subparsers(dest="kind", required=True)
    for kind in ("calendar", "security-status", "daily-release", "corporate-actions"):
        command = kinds.add_parser(kind)
        command.add_argument("--source", required=True)
        command.add_argument("--observed-at", type=datetime.fromisoformat, required=True)
        command.add_argument("--evidence-ref", required=True, help="可追溯的原始证据引用")
        if kind != "calendar":
            command.add_argument("--symbol", required=True)
        if kind == "daily-release":
            command.add_argument("--day", type=parse_date, required=True)
            command.add_argument("--adjust", choices=("none", "forward"), required=True)
            command.add_argument("--raw-id", type=UUID, required=True)
            continue
        command.add_argument("--version", required=True)
        command.add_argument("--start", type=parse_date, required=True)
        command.add_argument("--end", type=parse_date, required=True)
        if kind == "calendar":
            command.add_argument("--trade-date", type=parse_date, action="append", default=[])
            command.add_argument("--storage-permission", choices=("VERIFIED",), required=True)
        if kind == "security-status":
            command.add_argument("--status", choices=("TRADING", "SUSPENDED", "NOT_LISTED", "DELISTED"),
                                 required=True)


def dispatch_import(storage, args, *, now):
    _validate_evidence(args.evidence_ref, args.observed_at)
    if args.observed_at > now:
        raise DataError("证据观察时间不能晚于当前时间")
    common = {"source": args.source, "evidence_ref": args.evidence_ref}
    if args.kind == "daily-release":
        confirm_daily_release(storage, **common, symbol=args.symbol, day=args.day,
                              adjust=args.adjust, raw_id=args.raw_id, verified_at=args.observed_at)
    else:
        coverage = dict(common, version=args.version, start=args.start, end=args.end,
                        observed_at=args.observed_at)
        if args.kind == "calendar":
            save_calendar_evidence(storage, **coverage, trade_dates=args.trade_date,
                                   storage_permission=args.storage_permission)
        elif args.kind == "security-status":
            if args.end > args.observed_at.astimezone(MARKET_TZ).date():
                raise DataError("证券状态覆盖终点晚于证据观察日")
            save_security_status(storage, **coverage, symbol=args.symbol, status=args.status)
        else:
            save_corporate_action_coverage(storage, **coverage, symbol=args.symbol)
    return {"status": "IMPORTED", "kind": args.kind, **common}
