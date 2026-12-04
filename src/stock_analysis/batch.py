"""Bounded collection for a watchlist, with shared request budgets."""

from .collection import collect_stock
from .endpoint_registry import REGISTRY
from .evidence import encode_evidence
from .models import DataError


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
