"""Scope and persistence policy for supported collection endpoints."""

from dataclasses import dataclass
import os

from .models import DataError
from .queries import QUERIES


@dataclass(frozen=True)
class Endpoint:
    path: str
    scope: str
    history: str
    pagination: str = "none"
    key: str = ""
    interval: str | None = None
    snapshot_only: bool = False
    access: str = "public_documented"
    method: str = "GET"
    normalizer_version: int = 1
    persist_policy: str = "verify_permission_first"


def _query(name, scope, history, **options):
    return Endpoint(QUERIES[name][1], scope, history, **options)


STATEMENTS = ("income-statement", "balance-sheet", "cash-flow-statement")
RESEARCH_ENDPOINTS = ("calendar", "daily", *STATEMENTS, "corporate-actions",
                      "financial-indicators", "valuation", "quote", "auction", "stock-news")
REGISTRY = {
    "calendar": Endpoint("/api/a-share/calendar/trading-days", "market", "fixed_one_year", key="trade_date"),
    "daily": Endpoint("/api/a-share/prices/historical-batch", "security", "five_year_target",
                      key="symbol/date/adjustment", interval="1d"),
    "quote": Endpoint("/api/a-share/prices/snapshot", "security", "latest", key="symbol/time", snapshot_only=True),
    "corporate-actions": Endpoint("/api/a-share/corporate-actions/adjustment-factors", "security",
                                  "five_year_target", key="symbol/ex_date"),
    **{name: _query(name, "security", "latest", key="symbol/time", snapshot_only=True)
       for name in ("valuation", "auction")},
    **{name: _query(name, "security", "five_year_reporting_periods", key="symbol/period/report_type")
       for name in STATEMENTS},
    "financial-indicators": _query("financial-indicators", "security", "quarter_by_quarter",
                                   key="symbol/period/ability/indicator"),
    "index-daily": _query("index-daily", "index", "five_year_target", interval="1d", key="index/date"),
    "sector-members": _query("sector-members", "index", "latest", key="index/time/member", snapshot_only=True),
    "stock-news": _query("stock-news", "security", "available_timeline", pagination="opaque_cursor",
                         key="symbol/news_id"),
}


def authorized_endpoints(configured=()):
    env = os.getenv("STOCK_ANALYSIS_PERSIST_ENDPOINTS")
    names = (frozenset(configured) if env is None else
             frozenset(name.strip() for name in env.split(",") if name.strip()))
    if names - REGISTRY.keys():
        raise DataError("采集授权列表含未知或不支持持久化的端点")
    return names
