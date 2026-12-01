import argparse
import json
import logging
import platform
import sys
from datetime import date, datetime
from uuid import UUID

import duckdb

from .collection import (
    ENDPOINTS, collect_stock, collection_status, five_year_start, migrate_database,
    read_collected, read_raw_response,
)
from .models import MarketError, iso_date
from .providers.hithink import HiThinkProvider
from .queries import QUERIES, _index_code, query_params, register_queries
from .research import prepare_research
from .sectors import prepare_sector
from .services import MarketService
from .storage import MarketStorage


def _parse_date(value):
    try:
        return iso_date(value)
    except MarketError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _parser():
    parser = argparse.ArgumentParser(description="本地 A 股行情系统")
    parser.add_argument("--db", default="data/market.duckdb", help="DuckDB 文件路径")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="初始化数据库")
    commands.add_parser("doctor", help="检查运行环境、SDK、数据库和真实鉴权")
    commands.add_parser("status", help="查看数据库状态")
    commands.add_parser("migrate-db", help="升级已备份的 DuckDB，请显式指定 --db")
    collect = commands.add_parser("collect-stock", help="采集单股数据并保存 API 原文和规范化记录")
    collect.add_argument("symbol")
    collect.add_argument("--start", type=_parse_date)
    collect.add_argument("--end", type=_parse_date, required=True)
    collect.add_argument("--endpoint", choices=ENDPOINTS, action="append", required=True)
    collect.add_argument("--index", action="append", default=[], help="显式指定关联板块或指数，最多五个")
    collect.add_argument("--news-pages", type=int, default=20, help="个股新闻每次最多请求 1 至 20 页")
    collect.add_argument("--resume", type=UUID)
    collection = commands.add_parser("collection-status", help="回读采集任务和页面检查点")
    collection.add_argument("run_id", type=UUID)
    collected = commands.add_parser("collected-data", help="从 DuckDB 回读规范化采集记录")
    collected.add_argument("endpoint", choices=ENDPOINTS)
    collected.add_argument("symbol")
    collected.add_argument("--start", type=_parse_date)
    collected.add_argument("--end", type=_parse_date)
    collected.add_argument("--adjust", choices=("none", "forward"))
    collected.add_argument("--limit", type=int, default=50)
    raw_response = commands.add_parser("collection-raw", help="凭原文 ID 回读采集响应")
    raw_response.add_argument("raw_id", type=UUID)
    search = commands.add_parser("search", help="远程搜索股票")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=10)
    quote = commands.add_parser("quote", help="获取并保存最新行情快照")
    quote.add_argument("symbol")
    research = commands.add_parser("prepare-research", help="核验并冻结个股研判输入")
    research.add_argument("symbol")
    research.add_argument("--start", type=_parse_date, required=True)
    research.add_argument("--end", type=_parse_date, required=True)
    research.add_argument("--sync", action="store_true", help="按本次范围同步目标日行情和前复权历史")
    sector = commands.add_parser("prepare-sector", help="比较板块与基准，并按本地成分股表现排序")
    sector.add_argument("sector", type=_index_code)
    sector.add_argument("benchmark", type=_index_code)
    sector.add_argument("--start", type=_parse_date, required=True)
    sector.add_argument("--end", type=_parse_date, required=True)
    for name, help_text in (
        ("sync", "同步单股历史日K"),
        ("daily", "查询本地日K"),
        ("indicators", "计算本地日K指标"),
        ("technical-indicators", "计算研判使用的前复权日线和周线指标"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("symbol")
        command.add_argument("--start", type=_parse_date, required=True)
        command.add_argument("--end", type=_parse_date, required=True)
        if name != "technical-indicators":
            command.add_argument("--adjust", choices=("none", "forward"), default="none")
        else:
            command.add_argument("--latest", action="store_true", help="每个周期仅返回最近两根K的指标")
        if name in ("indicators", "technical-indicators"):
            command.add_argument("--verify-calendar", action="store_true",
                                 help="获取交易所日历并核验本地日K覆盖；无法确认时停算")
        if name == "sync":
            command.add_argument("--refresh", action="store_true", help="刷新整个指定窗口")
    register_queries(commands, _parse_date)
    return parser


def _doctor(storage, provider):
    checks = {"python": {"ok": sys.version_info >= (3, 11), "version": platform.python_version()}}
    try:
        with storage.connect() as con:
            con.execute("SELECT 1").fetchone()
            checks["database"] = {"ok": True, "version": duckdb.__version__}
    except (duckdb.Error, OSError) as exc:
        checks["database"] = {"ok": False, "error": type(exc).__name__}
    try:
        checks["sdk"] = {"ok": True, **provider.sdk_status()}
    except MarketError as exc:
        checks["sdk"] = {"ok": False, "error": str(exc)}
    try:
        hits = provider.search_symbol("002938.SZ", limit=1)
        if not hits or hits[0].symbol != "002938.SZ":
            raise MarketError("鉴权探测未返回预期股票")
        checks["authentication"] = {"ok": True}
    except MarketError as exc:
        checks["authentication"] = {"ok": False, "error": str(exc)}
    return checks


def _json_default(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    raise TypeError(f"无法序列化 {type(value).__name__}")


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = _parser().parse_args(argv)
    storage = MarketStorage(args.db)
    remote = args.command in QUERIES or args.command in (
        "doctor", "search", "quote", "sync", "prepare-research", "prepare-sector",
    )
    remote = remote or getattr(args, "verify_calendar", False)
    provider = HiThinkProvider() if remote else None
    service = MarketService(storage, provider)
    exit_code = 0
    try:
        if args.command == "migrate-db":
            if args.db == "data/market.duckdb":
                raise MarketError("迁移请显式指定已备份的数据库路径")
            result = migrate_database(storage)
        elif args.command == "collect-stock":
            if args.db == "data/market.duckdb":
                raise MarketError("采集请显式指定已完成迁移的数据库路径")
            result = collect_stock(storage, args.symbol, args.start or five_year_start(args.end),
                                   args.end, args.endpoint, indices=args.index, news_pages=args.news_pages,
                                   run_id=args.resume)
            exit_code = int(result["status"] != "COMPLETE_REQUESTS")
        elif args.command == "collection-status":
            with storage.connect_read_only() as con:
                result = collection_status(storage, con, args.run_id)
        elif args.command == "collected-data":
            result = read_collected(storage, args.endpoint, args.symbol, limit=args.limit,
                                    adjustment=args.adjust, start=args.start, end=args.end)
        elif args.command == "collection-raw":
            result = read_raw_response(storage, args.raw_id)
        elif args.command == "doctor":
            result = _doctor(storage, provider)
            exit_code = int(any(not check["ok"] for check in result.values()))
        elif args.command == "init":
            with storage.connect():
                result = {"path": str(storage.path.resolve()), "initialized": True}
        elif args.command == "status":
            result = service.status()
        elif args.command == "search":
            result = service.search(args.query, args.limit)
        elif args.command == "quote":
            result = service.quote(args.symbol)
        elif args.command == "prepare-research":
            result = prepare_research(service, args.symbol, args.start, args.end, sync=args.sync)
            exit_code = int(result["quality_status"] == "D")
        elif args.command == "prepare-sector":
            result = prepare_sector(service, args.sector, args.benchmark, args.start, args.end)
        elif args.command == "technical-indicators":
            result = service.technical_indicators(
                args.symbol, args.start, args.end, verify_calendar=args.verify_calendar,
            )
            if args.verify_calendar and not result["calendar_verified"]:
                exit_code = 1
            if args.latest:
                for period in ("daily", "weekly"):
                    result[period]["rows"] = result[period]["rows"][-2:]
        elif args.command in QUERIES:
            result = service.query(args.command, query_params(args))
        else:
            operation = getattr(service, args.command)
            params = {"refresh": args.refresh} if args.command == "sync" else {}
            if args.command == "indicators":
                params["verify_calendar"] = args.verify_calendar
            result = operation(args.symbol, args.start, args.end, args.adjust, **params)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, default=_json_default))
    except MarketError as exc:
        logging.error("%s", exc)
        return 1
    except (duckdb.Error, OSError) as exc:
        logging.error("数据库操作失败（%s）", type(exc).__name__)
        return 1
    return exit_code
