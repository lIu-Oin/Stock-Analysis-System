"""Prepare the temporary research packet for the calling agent."""

import json
import re
from datetime import timedelta
from uuid import uuid4

import duckdb

from .archive import REPO, history_refs, sync_history_tracking
from .collection import collect_stock, five_year_start
from .config import Settings
from .endpoint_registry import authorized_endpoints
from .evidence import encode_evidence
from .evaluation import evaluate_history_report
from .models import MARKET_TZ, DataError, MarketError
from .migrations import schema_version
from .quality import release_cutoff
from .quant_results import persist_linked_verification, persist_results
from .repository import calendar_quality
from .report_evidence import report_data_cutoff, report_protocol
from .report_readiness import evidence_readiness
from .research import build_research_inputs

HISTORY_ROOT = REPO / "doc/个股"
STOCK_INPUT = re.compile(r"[0-9]{6}(?:\.(?:SH|SZ|BJ))?", re.IGNORECASE)


def resolve(service, query):
    query = query.strip()
    if not query:
        raise DataError("请输入 A 股名称或代码")
    code = query.upper()
    by_code = STOCK_INPUT.fullmatch(code)
    with service.storage.connect_read_only() as con:
        local = service.storage.rows(con, """
            SELECT symbol, name FROM stock_info WHERE source = ?
              AND (symbol = ? OR split_part(symbol, '.', 1) = ? OR name = ?)
        """, (service.source, code, code, query))
    matches = local or (service.search(query, limit=50, use_local=False) if service.mode != "offline" else ())
    keys = {row["symbol"] for row in matches if (
        row["symbol"] == code or row["symbol"].split(".")[0] == code
        if by_code else row["name"] == query
    )}
    if len(keys) != 1:
        raise DataError("无法唯一确认证券代码和交易所")
    return keys.pop()


def _collection_run(storage, symbol, first, end, endpoints, transport, indices):
    with storage.connect_read_only() as con:
        rows = storage.rows(con, """
            SELECT r.run_id
            FROM api_sync_runs r JOIN collection_task_definitions t USING (run_id)
            WHERE r.symbol = ? AND r.source = 'hithink' AND r.status <> 'COMPLETE_REQUESTS'
              AND json_extract_string(t.definition, '$.start') = ?
              AND json_extract_string(t.definition, '$.end') = ?
              AND json_extract_string(t.definition, '$.transport') = ?
              AND json_extract(t.definition, '$.endpoints')::VARCHAR = ?
              AND json_extract_string(t.definition, '$.refresh') = 'false'
              AND json_extract_string(t.definition, '$.statement_period') = 'both'
              AND json_extract(t.definition, '$.adjustments')::VARCHAR = '["forward","none"]'
              AND json_extract(t.definition, '$.indices')::VARCHAR = ?
            ORDER BY r.started_at DESC, r.run_id DESC LIMIT 1
        """, (symbol, str(first), str(end), transport,
              json.dumps(sorted(endpoints), separators=(",", ":")),
              json.dumps(sorted(indices), separators=(",", ":"))))
    return rows[0]["run_id"] if rows else uuid4()


def run(service, query, *, fetch=None, settings=None, budget=None):
    settings = settings or Settings()
    budget = settings.request_budget if budget is None else budget
    if type(budget) is not int or not 1 <= budget <= 500:
        raise DataError("请求预算须为 1 至 500")
    storage = service.storage
    if not storage.path.exists():
        storage.initialize()
    with storage.connect_read_only() as con:
        if schema_version(con) < 6:
            raise DataError("临时研判流程需要 V6 量化结果表")
    with storage._lock("automatic-research"):
        return _run(service, query, fetch=fetch, settings=settings, budget=budget)


def _run(service, query, *, fetch, settings, budget):
    storage = service.storage
    try:
        symbol = resolve(service, query)
    except (MarketError, duckdb.Error, OSError) as exc:
        return {"status": "IDENTIFICATION_FAILED", "error": str(exc) if isinstance(exc, MarketError)
                else type(exc).__name__, "recovery": "检查证券名称或提供唯一的带交易所后缀代码"}
    protocol = report_protocol()
    now = service.clock()
    today = now.astimezone(MARKET_TZ).date()
    end = today if now >= release_cutoff(today) else today - timedelta(days=1)
    with storage.connect_read_only() as con:
        recent = calendar_quality(storage, con, service.source, end - timedelta(days=14), end, as_of=now)
    if recent["status"] == "COMPLETE" and recent["days"]:
        end = max(recent["days"])
    first = five_year_start(end, settings.history_years)
    allowed = authorized_endpoints(settings.persist_endpoints)
    watched = next((item for item in settings.watchlist if item.symbol == symbol), None)
    indices = tuple(dict.fromkeys(code for code in (watched.sector, watched.benchmark, watched.concept) if code)) if watched else ()
    board_endpoints = ("index-daily", "sector-members")
    wanted = tuple(dict.fromkeys((*settings.collection_endpoints, *board_endpoints))) if indices else tuple(
        name for name in settings.collection_endpoints if name not in board_endpoints
    )
    endpoints = tuple(name for name in wanted if name in allowed and service.mode != "offline")
    context = {"requested_start": first, "requested_end": end, "indices": indices,
               "unavailable_endpoints": sorted(set(wanted) - set(endpoints)),
               "unavailable_reason": "OFFLINE" if service.mode == "offline" else "PERSISTENCE_NOT_AUTHORIZED"}
    if endpoints:
        refresh = service.mode == "refresh"
        run_id = uuid4() if refresh else _collection_run(
            storage, symbol, first, end, endpoints, "fixture" if fetch else "live", indices,
        )
        context["run_id"] = run_id
        context.update(collection_start=first, collection_end=end)
        try:
            collected = collect_stock(
                storage, symbol, first, end, endpoints, indices=indices, fetch=fetch, run_id=run_id,
                clock=service.clock, request_budget=budget, statement_period="both", refresh=refresh,
                continue_on_rate_limit=True, reuse_news=settings.reuse_news,
                persist_endpoints=settings.persist_endpoints,
            )
        except (MarketError, duckdb.Error, OSError) as exc:
            return {"status": "COLLECTION_FAILED", "symbol": symbol, "collection": context,
                    "error": str(exc) if isinstance(exc, MarketError) else type(exc).__name__,
                    "recovery": "collection-status RUN_ID / collect-stock --resume RUN_ID"}
        context.update(status=collected["status"], coverage=collected["database_coverage"],
                       task_coverage=collected["task_coverage"],
                       page_counts={status: sum(p["status"] == status for p in collected["pages"])
                                    for status in sorted({p["status"] for p in collected["pages"]})},
                       unsuccessful_pages=[p for p in collected["pages"]
                                           if p["status"] not in ("SUCCESS", "EMPTY", "REUSED")])

    cutoff = service.clock()
    try:
        target = service.latest_confirmed_date(symbol, first, cutoff, api_confirmation=True)
    except DataError:
        target = end  # Retain the requested date for D-grade verification.
    if target < end:
        context["target_selection"] = "LATEST_VERIFIED_BEFORE_REQUESTED_END"
    archive_root = REPO / settings.private_archive_root
    payload = build_research_inputs(
        service, symbol, first, target, as_of=cutoff, persist=True, api_confirmation=True,
        allow_shorter_history=True, level_parameters=settings.price_levels,
        sector=watched.sector if watched else None, benchmark=watched.benchmark if watched else None,
        concept=watched.concept if watched else None,
    )
    grade = payload["data_quality"]["grade"]
    payload["historical_research"] = {
        str(root): history_refs(storage, root, symbol, target - timedelta(days=1), cutoff)
        for root in dict.fromkeys((HISTORY_ROOT, archive_root))
    } if grade != "D" else {}
    payload["collection"] = context
    payload["report_protocol"] = protocol
    tracking = None
    if grade != "D":
        payload["report_data_cutoff"] = report_data_cutoff(target)
        verification = evaluate_history_report(service, symbol, payload["historical_research"], target, cutoff)
        payload["historical_verification"] = verification
        if verification["status"] == "COMPLETE" and verification["report"].get("archive_id"):
            payload["historical_verification"] = persist_linked_verification(
                storage, symbol, service.source, verification, as_of=cutoff,
            )
        else:
            persist_results(storage, {**payload, "analysis_modules": {}, "price_levels": None})
        tracking = sync_history_tracking(storage, symbol, as_of=cutoff)
    for period in ("daily", "weekly"):
        payload["indicators"][period]["rows"] = []
    version = encode_evidence(payload)[0]
    return {"status": "BLOCKED_DATA_QUALITY" if grade == "D" else "EVIDENCE_READY",
            "symbol": symbol, "data_version": version, "packet": payload,
            "execution": evidence_readiness(payload, version), "history_tracking": tracking}
