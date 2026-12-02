"""Bounded watchlist planning and independently recoverable per-security runs."""

from dataclasses import asdict

import duckdb

from .collection import collect_stock
from .endpoint_registry import REGISTRY
from .evidence import encode_evidence
from .models import MARKET_TZ, DataError, MarketError
from .repository import calendar_quality, daily_quality
from .workflow import protocol_refs, start as start_research


def _previous(storage, batch_id, symbol, source, day):
    with storage.connect_read_only() as con:
        rows = storage.rows(con, """
            SELECT data_version FROM research_evidence
            WHERE kind = 'watchlist_result' AND symbol = ? AND source = ? AND data_date = ?
              AND json_extract_string(payload, '$.batch_id') = ?
            ORDER BY fetched_at DESC, data_version DESC LIMIT 1
        """, (symbol, source, day, batch_id))
        return storage._read_evidence(con, ("watchlist_result", symbol, source, day,
                                           rows[0]["data_version"])) if rows else None


def _requests(entry, endpoints):
    indices = tuple(dict.fromkeys(code for code in (entry.sector, entry.benchmark) if code))
    names = tuple(name for name in endpoints
                  if REGISTRY[name].scope != "index" or indices)
    return indices, names


def plan_batch(service, watchlist, first, end, endpoints, *, budget=60, persist_endpoints=(), reuse_news=False):
    if not watchlist or type(budget) is not int or not 1 <= budget <= 500:
        raise DataError("批量任务须有关注项，请求总预算须为 1 至 500")
    if len(watchlist) > 30 or set(endpoints) - REGISTRY.keys():
        raise DataError("批量范围或端点不符合注册策略")
    rows, shared = [], set()
    total, bounded_pages = 0, 0
    for entry in watchlist:
        indices, names = _requests(entry, endpoints)
        plan = collect_stock(service.storage, entry.symbol, first, end, names,
                             indices=indices, request_budget=budget, dry_run=True, clock=service.clock,
                             persist_endpoints=persist_endpoints, reuse_news=reuse_news,
                             refresh=service.mode == "refresh") if names else None
        pages = []
        for page in plan["pages"] if plan else []:
            if page["decision"] == "REQUEST" and REGISTRY[page["endpoint"]].scope in ("market", "index"):
                key = encode_evidence({"endpoint": page["endpoint"], "params": page["params"]})[0]
                if key in shared:
                    page = {**page, "decision": "SHARED_IN_BATCH"}
                shared.add(key)
            pages.append(page)
        total += sum(page["decision"] == "REQUEST" for page in pages)
        bounded_pages += sum(20 if page["endpoint"] == "stock-news" else 1 for page in pages
                             if page["decision"] == "REQUEST")
        rows.append({"symbol": entry.symbol, "pages": pages,
                     "blocked_endpoints": plan["blocked_endpoints"] if plan else [],
                     "excluded_no_context": sorted(set(endpoints) - set(names))})
    return {"status": "DRY_RUN", "securities": rows, "minimum_request_pages": total,
            "potential_pages": bounded_pages, "max_http_attempts": min(budget, bounded_pages * 3),
            "blocked_endpoints": sorted({name for row in rows for name in row["blocked_endpoints"]}),
            "http_budget": budget, "budget_insufficient": total > budget, "shared_groups": len(shared)}


def collect_watchlist(service, settings, first, end, endpoints, *, budget, fetch=None):
    if service.mode == "offline" or not endpoints or not settings.watchlist:
        raise DataError("批量采集需要联网模式、关注列表和采集端点")
    if type(budget) is not int or not 1 <= budget <= 500:
        raise DataError("请求总预算须为 1 至 500")
    storage = service.storage
    items = []
    remaining = budget
    with storage._lock("batch"):
        for entry in settings.watchlist:
            indices, names = _requests(entry, endpoints)
            if not names or not remaining:
                items.append({"symbol": entry.symbol, "status": "SKIPPED",
                              "reason": "缺少端点上下文" if not names else "预算已用尽"})
                continue
            result = collect_stock(
                storage, entry.symbol, first, end, names, indices=indices, fetch=fetch,
                request_budget=remaining, clock=service.clock, refresh=service.mode == "refresh",
                persist_endpoints=settings.persist_endpoints, reuse_news=settings.reuse_news,
            )
            remaining = max(0, remaining - sum((attempt.get("diagnostics") or {}).get("attempts", 1)
                                               for attempt in result["attempts"]))
            reason = result["task_definition"]["stop_reason"]
            items.append({"symbol": entry.symbol, "status": result["status"], "run_id": result["run_id"],
                          "reason": reason})
            if reason in {"AUTH_FAILED", "SDK_UNAVAILABLE", "RATE_LIMITED"}:
                break
    complete = len(items) == len(settings.watchlist) and all(
        item["status"] == "COMPLETE_REQUESTS" for item in items)
    return {"status": "COMPLETE" if complete else "PARTIAL", "items": items,
            "remaining_budget": remaining}


def run_batch(service, settings, first, end, endpoints=(), *, budget=60, scheduled=False,
              research=True, as_of=None, history_root="doc/个股", fetch=None):
    storage = service.storage
    if not endpoints and not research:
        raise DataError("批量执行至少选择采集端点或研判")
    if endpoints and service.mode == "offline":
        raise DataError("离线模式只能运行本地批量研判")
    plan_batch(service, settings.watchlist, first, end, endpoints, budget=budget,
               persist_endpoints=settings.persist_endpoints, reuse_news=settings.reuse_news)
    now = service.clock()
    cutoff = as_of or now
    if cutoff.utcoffset() is None or cutoff > now or end > cutoff.astimezone(MARKET_TZ).date():
        raise DataError("批量观察时点无效")
    if scheduled:
        local = now.astimezone(MARKET_TZ)
        if not settings.schedule_enabled:
            return {"status": "DISABLED", "items": []}
        if local.date() != end or local.time() < settings.schedule_after:
            return {"status": "NOT_DUE", "items": []}
        with storage.connect_read_only() as con:
            calendar = calendar_quality(storage, con, service.source, end, end, as_of=cutoff)
        if calendar["status"] != "COMPLETE":
            return {"status": "CALENDAR_UNVERIFIED", "items": []}
        if end not in calendar["days"]:
            return {"status": "NON_TRADING", "items": []}
    definition = {"watchlist": [asdict(entry) for entry in settings.watchlist], "start": first, "end": end,
                  "endpoints": sorted(set(endpoints)), "mode": service.mode, "research": research,
                  "as_of": as_of if as_of is not None else ("scheduled" if scheduled else cutoff),
                  "history_root": str(history_root), "protocol": protocol_refs() if research else None}
    batch_id = encode_evidence(definition)[0]
    items = []
    remaining = budget
    halt_transport = None
    with storage._lock("batch"):
        for entry in settings.watchlist:
            previous = _previous(storage, batch_id, entry.symbol, service.source, end)
            if previous and previous["quality_status"] == "COMPLETE":
                items.append({**previous["payload"], "reused": True})
                continue
            indices, names = _requests(entry, endpoints)
            result = {"batch_id": batch_id, "symbol": entry.symbol, "status": "COMPLETE",
                      "collection_run": previous["payload"].get("collection_run") if previous else None,
                      "collection_complete": previous["payload"].get("collection_complete", False) if previous else False,
                      "seen_attempts": previous["payload"].get("seen_attempts", []) if previous else [],
                      "excluded_no_context": sorted(set(endpoints) - set(names))}
            try:
                if endpoints and not names and not research:
                    result.update(status="BLOCKED_SCOPE", error="INDEX_CONTEXT_REQUIRED")
                if names and not result["collection_complete"]:
                    if halt_transport:
                        result.update(status="PENDING_TRANSPORT", error=halt_transport)
                        storage.freeze_evidence("watchlist_result", entry.symbol, service.source, end,
                                                result["status"], result)
                        items.append(result)
                        continue
                    if remaining <= 0:
                        raise DataError("BUDGET_EXHAUSTED")
                    known_attempts = set(previous["payload"].get("seen_attempts", [])) if previous else set()
                    collection = collect_stock(storage, entry.symbol, first, end, names, indices=indices,
                                               request_budget=remaining, clock=service.clock, fetch=fetch,
                                               run_id=result["collection_run"], refresh=service.mode == "refresh",
                                               persist_endpoints=settings.persist_endpoints, reuse_news=settings.reuse_news)
                    result["collection_run"] = collection["run_id"]
                    result["collection_complete"] = collection["status"] == "COMPLETE_REQUESTS"
                    result["seen_attempts"] = [str(item["attempt_id"]) for item in collection["attempts"]]
                    remaining -= sum((item.get("diagnostics") or {}).get("attempts", 1)
                                     for item in collection["attempts"] if str(item["attempt_id"]) not in known_attempts)
                    if not result["collection_complete"]:
                        result.update(status="PARTIAL", error=collection["status"])
                    reason = collection["task_definition"]["stop_reason"]
                    if reason in ("AUTH_FAILED", "SDK_UNAVAILABLE", "RATE_LIMITED"):
                        halt_transport = reason
                if research and (not names or result["collection_complete"]):
                    # Hold each actual observation cutoff once a research task starts.
                    selected = cutoff if as_of is not None or not endpoints else service.clock()
                    if scheduled:
                        with storage.connect_read_only() as con:
                            quality, _ = daily_quality(storage, con, entry.symbol, service.source,
                                                        "none", end, end, selected, api_confirmation=True)
                        if not quality["formal_ready"]:
                            result.update(status="PENDING_RELEASE", error="DATA_NOT_READY")
                    if result["status"] == "COMPLETE":
                        task = start_research(service, entry.symbol, first, end, selected, history_root=history_root,
                                              sector=entry.sector, benchmark=entry.benchmark, api_confirmation=True)
                        result["research_task"] = task["task_id"]
                        if task["state"] == "BLOCKED":
                            result.update(status="BLOCKED", error="RESEARCH_QUALITY")
            except (MarketError, duckdb.Error, OSError) as exc:
                code = "BUDGET_EXHAUSTED" if str(exc) == "BUDGET_EXHAUSTED" else type(exc).__name__
                result.update(status="FAILED", error=code)
            storage.freeze_evidence("watchlist_result", entry.symbol, service.source, end,
                                    result["status"], result)
            items.append(result)
    return {"status": "COMPLETE" if all(item["status"] == "COMPLETE" for item in items) else "PARTIAL",
            "batch_id": batch_id, "http_remaining": max(remaining, 0), "items": items}
