import argparse
import json
import logging
import platform
import sys
from datetime import date, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from uuid import UUID

import duckdb

from .collection import (
    ENDPOINTS, collect_stock, collection_status, five_year_start, migrate_database,
    read_collected, read_raw_response,
)
from .models import DataError, MarketError, iso_date
from .config import MODES, Settings
from .evaluation import price_level_stats
from .automatic_research import STOCK_INPUT, handoff, resolve, run as prepare_agent
from .archive import REPO
from .batch import collect_watchlist, plan_batch
from .operational_log import configure as configure_operation_log
from .operations import backup_database, health_details, restore_drill, space_status
from .packet_report import process_report, report_readiness
from .raw_report import verify_report_raw
from .web_moneyflow import verify_moneyflow
from .repository import inspect_data
from .providers.hithink import HiThinkProvider, SDK_COMMIT, SDK_ROOT
from .quality_store import dispatch_import as import_quality, register_import as register_quality_import
from .quant_results import query_results
from .queries import QUERIES, _index_code, query_params, register_queries
from .research import build_research_inputs, prepare_research
from .sectors import prepare_sector
from .services import MarketService
from .storage import MarketStorage
from .workflow import _read_json, _read_text, dispatch as dispatch_workflow, register_commands as register_workflow


def _parse_date(value):
    try:
        return iso_date(value)
    except MarketError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        print(json.dumps({"status": "INVALID_ARGUMENTS", "error": message}, ensure_ascii=False))
        super().error(message)


def _parser():
    parser = JsonArgumentParser(description="本地 A 股行情系统")
    parser.add_argument("--db", help="DuckDB 文件路径")
    parser.add_argument("--config", help="项目 TOML 配置路径")
    parser.add_argument("--mode", choices=MODES, help="网络运行模式，默认 auto")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="初始化数据库")
    doctor = commands.add_parser("doctor", help="检查本地运行环境、SDK 和数据库")
    doctor.add_argument("--online", action="store_true", help="显式执行有限鉴权探测")
    commands.add_parser("status", help="查看数据库状态")
    register_quality_import(commands, _parse_date)
    automatic = commands.add_parser("analyze", help="准备个股盘后临时研判数据包")
    automatic.add_argument("symbol", nargs="?")
    automatic.add_argument("--retry-analysis", "--task-id", metavar="TASK_ID", help="回读既有冻结研究包")
    automatic.add_argument("--legacy", action="store_true", help=argparse.SUPPRESS)
    automatic.add_argument("--request-budget", type=int, help="本次 HTTP 请求预算")
    automatic.add_argument("--packet-out", type=Path, help="保存 UTF-8 临时 JSON 到新文件")
    report = commands.add_parser("report", help="使用同一数据包校验并可选归档 V3.0 报告")
    report.add_argument("--packet", required=True, help="传 - 从标准输入读取 analyze 的 UTF-8 JSON，也支持已有文件")
    report.add_argument("--markdown", help="报告草稿路径，省略时只检查取证覆盖")
    report.add_argument("--archive", action="store_true", help="校验通过后归入私有目录")
    report.add_argument("--checks", help="本次数据包的 JSON 取证记录文件")
    report.add_argument("--reviewed", help="完成校验所列人工复核后提供其复核标识")
    report.add_argument("--revision", help="同日修订原因")
    flow = commands.add_parser("verify-moneyflow", help="核对白名单网页的盘后资金流原值，核验通过后可入库")
    flow.add_argument("--evidence", required=True, help="证据 JSON 文件或 -（标准输入）")
    flow.add_argument("--commit", action="store_true", help="将核验通过的记录写入 DuckDB")
    raw = commands.add_parser("verify-report-raw", help="核验外部研判原值和来源，可写入证据库")
    raw.add_argument("--evidence", required=True, help="证据 JSON 文件或 -（标准输入）")
    raw.add_argument("--commit", action="store_true", help="写入通过核验的逐字段观测")
    commands.add_parser("resolve", help="唯一识别 A 股证券").add_argument("query")
    migration = commands.add_parser("migrate-db", help="显式升级已有 DuckDB")
    migration.add_argument("--allow-existing", action="store_true", help="授权升级当前解析出的已有库")
    migration.add_argument("--backup", help="无 WAL 且与当前数据库摘要一致的独立备份")
    data = commands.add_parser("data", help="查询本地数据及质量信息")
    inspections = data.add_subparsers(dest="inspection", required=True)
    for operation in ("query", "coverage", "freshness", "conflicts"):
        view = inspections.add_parser(operation)
        view.add_argument("endpoint", choices=(*ENDPOINTS, "security"))
        view.add_argument("symbol")
        view.add_argument("--source", default="hithink")
        view.add_argument("--adjust", choices=("none", "forward"), default="none")
        view.add_argument("--start", type=_parse_date)
        view.add_argument("--end", type=_parse_date)
        view.add_argument("--version", type=UUID)
        if operation == "query":
            view.add_argument("--versions", choices=("latest", "as_of", "all_versions", "by_run"))
        view.add_argument("--as-of", type=lambda value: datetime.fromisoformat(value))
        view.add_argument("--order", choices=("asc", "desc"), default="asc")
        view.add_argument("--limit", type=int, default=50)
        view.add_argument("--offset", type=int, default=0)
    collect = commands.add_parser("collect-stock", help="采集单股数据并保存 API 原文和规范化记录")
    collect.add_argument("symbol")
    collect.add_argument("--start", type=_parse_date)
    collect.add_argument("--end", type=_parse_date, required=True)
    collect.add_argument("--endpoint", choices=ENDPOINTS, action="append", required=True)
    collect.add_argument("--index", action="append", default=[], help="显式指定关联板块或指数，最多五个")
    collect.add_argument("--news-pages", type=int, default=20, help="个股新闻每次最多请求 1 至 20 页")
    collect.add_argument("--resume", type=UUID)
    collect.add_argument("--dry-run", action="store_true")
    collect.add_argument("--refresh", action="store_true")
    collect.add_argument("--request-budget", type=int)
    collect.add_argument("--statement-period", choices=("annual", "quarterly", "both"), default="quarterly")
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
    research.add_argument("--end", type=_parse_date, help="省略时选择最近已确认的有效交易日")
    research.add_argument("--as-of", type=datetime.fromisoformat, help="含时区的历史研判时点")
    research.add_argument("--sector", type=_index_code)
    research.add_argument("--benchmark", type=_index_code)
    research.add_argument("--sync", action="store_true", help="按本次范围同步目标日行情和前复权历史")
    research.add_argument("--quant", action="store_true", help="保存量化结果并输出研判输入")
    quant = commands.add_parser("quant-results", help="按证券及交易日查询量化结果")
    stats = commands.add_parser("price-level-stats", help="按档位统计原报告价位的次日验证")
    stats.add_argument("symbol")
    quant.add_argument("symbol")
    quant.add_argument("date", type=_parse_date)
    quant.add_argument("--metric")
    sector = commands.add_parser("prepare-sector", help="比较板块与基准，并按本地成分股表现排序")
    sector.add_argument("sector", type=_index_code)
    sector.add_argument("benchmark", type=_index_code)
    sector.add_argument("--start", type=_parse_date, required=True)
    sector.add_argument("--end", type=_parse_date, required=True)
    sector.add_argument("--as-of", type=datetime.fromisoformat, help="读取时点内本地行情和成分")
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
            command.add_argument("--formal", action="store_true", help="仅返回完成正式质量核验的指标")
            command.add_argument("--latest", action="store_true", help="每个周期仅返回最近两根K的指标")
        if name in ("indicators", "technical-indicators"):
            command.add_argument("--verify-calendar", action="store_true",
                                 help="获取交易所日历并核验本地日K覆盖；无法确认时停算")
        if name == "sync":
            command.add_argument("--refresh", action="store_true", help="刷新整个指定窗口")
    batch = commands.add_parser("batch", help="关注列表批量采集")
    batch.add_argument("--start", type=_parse_date, required=True)
    batch.add_argument("--end", type=_parse_date, required=True)
    batch.add_argument("--endpoint", choices=ENDPOINTS, action="append", default=[])
    batch.add_argument("--request-budget", type=int)
    batch.add_argument("--dry-run", action="store_true")
    backup = commands.add_parser("backup-db", help="一致性备份到一个新文件")
    backup.add_argument("--to")
    restore = commands.add_parser("restore-drill", help="核验备份并恢复到一个新文件")
    restore.add_argument("backup")
    restore.add_argument("--to")
    commands.add_parser("disk-space", help="只读查询存储占用与空闲空间")
    register_workflow(commands, _parse_date)
    register_queries(commands, _parse_date)
    return parser, automatic


def _doctor(storage, provider):
    checks = {"python": {"ok": sys.version_info >= (3, 11), "version": platform.python_version()}}
    try:
        with storage.connect_read_only() as con:
            checks["database"] = {"ok": True, "version": duckdb.__version__, **storage.status(con),
                                  "health": health_details(storage, con)}
    except (MarketError, duckdb.Error, OSError) as exc:
        checks["database"] = {"ok": False, "error": str(exc) if isinstance(exc, MarketError) else type(exc).__name__}
    checks["dependencies"] = {"ok": True, "versions": {}}
    for package in ("duckdb", "pandas", "pytz"):
        try:
            checks["dependencies"]["versions"][package] = version(package)
        except PackageNotFoundError:
            checks["dependencies"]["ok"] = False
            checks["dependencies"]["versions"][package] = None
    if provider is None:
        try:
            installed = version("marketdb")
        except PackageNotFoundError:
            installed = None
        available = installed is not None and (SDK_ROOT / "python/toolkit/fuyao/scripts/fuyao_client.py").is_file()
        checks["sdk"] = {"ok": True, "available": available, "version": installed, "commit": SDK_COMMIT}
        return checks
    try:
        checks["sdk"] = {"ok": True, "available": True, **provider.sdk_status()}
    except MarketError as exc:
        checks["sdk"] = {"ok": False, "available": False, "error": str(exc)}
        return checks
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
    parser, automatic = _parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    # Global options take one value and must precede the command or bare code.
    index = 0
    while index < len(argv) and argv[index].split("=", 1)[0] in ("--db", "--config", "--mode"):
        index += 1 if "=" in argv[index] else 2
    if index < len(argv) and STOCK_INPUT.fullmatch(argv[index]):
        argv.insert(index, "analyze")
    args = parser.parse_args(argv)
    if args.command == "analyze" and bool(args.symbol) == bool(args.retry_analysis):
        automatic.error("请选择股票代码或 --retry-analysis")
    exit_code = 0
    try:
        settings = Settings.load(args.config)
        configure_operation_log(settings.log_level, settings.log_file)
        mode = args.mode or settings.mode
        storage = MarketStorage(args.db if args.db is not None else settings.database)
        online = getattr(args, "online", False)
        if mode == "offline" and (online or (args.command == "collect-stock" and not args.dry_run)):
            raise DataError("离线模式禁止联网采集或鉴权")
        remote = mode != "offline" and (args.command in QUERIES or args.command in (
            "search", "resolve", "quote", "sync", "prepare-research", "prepare-sector", "analyze",
        ) or online or getattr(args, "verify_calendar", False))
        provider = HiThinkProvider() if remote else None
        service = MarketService(storage, provider, mode=mode)
        if args.command == "analyze":
            if args.retry_analysis:
                result = handoff(storage, args.retry_analysis)
            else:
                result = prepare_agent(service, args.symbol, settings=settings,
                                       budget=args.request_budget, temporary=not args.legacy)
            exit_code = int(result["status"] not in ("EVIDENCE_READY", "COMPLETE"))
            if args.packet_out and "packet" in result:
                with args.packet_out.open("x", encoding="utf-8") as stream:
                    json.dump(result, stream, ensure_ascii=False, allow_nan=False, default=_json_default)
        elif args.command == "report":
            if args.packet == "-" and hasattr(sys.stdin, "reconfigure"):
                sys.stdin.reconfigure(encoding="utf-8")
            packet = _read_json(args.packet, stdin=sys.stdin)
            checks = _read_json(args.checks) if args.checks else None
            if args.markdown is None:
                if args.archive or args.reviewed or args.revision:
                    raise DataError("归档、修订和复核确认需要 --markdown")
                result = report_readiness(packet, checks)
                exit_code = int(not result["ready_for_report"])
            else:
                result = process_report(packet, _read_text(args.markdown), now=service.clock(),
                                        archive_root=REPO / settings.private_archive_root if args.archive else None,
                                        revision=args.revision, checks=checks, reviewed=args.reviewed)
                exit_code = int(not result.get("valid") and result.get("state") != "COMPLETE")
        elif args.command == "verify-moneyflow":
            if args.evidence == "-" and hasattr(sys.stdin, "reconfigure"):
                sys.stdin.reconfigure(encoding="utf-8")
            result = verify_moneyflow(storage, _read_json(args.evidence, stdin=sys.stdin), now=service.clock(),
                                      commit=args.commit)
            exit_code = int(result["status"] not in ("VERIFIED", "PARTIAL"))
        elif args.command == "verify-report-raw":
            if args.evidence == "-" and hasattr(sys.stdin, "reconfigure"):
                sys.stdin.reconfigure(encoding="utf-8")
            result = verify_report_raw(storage, _read_json(args.evidence, stdin=sys.stdin),
                                       now=service.clock(), source=service.source, commit=args.commit)
            exit_code = int(result["status"] != "VERIFIED")
        elif args.command == "resolve":
            result = {"status": "IDENTIFIED", "symbol": resolve(service, args.query)}
        elif args.command == "workflow":
            result, exit_code = dispatch_workflow(service, args, evaluation_windows=settings.evaluation_windows,
                                                  private_root=REPO / settings.private_archive_root)
        elif args.command == "import-quality":
            result = import_quality(storage, args, now=service.clock())
        elif args.command == "batch":
            budget = settings.batch_budget if args.request_budget is None else args.request_budget
            if args.dry_run:
                result = plan_batch(service, settings.watchlist, args.start, args.end, args.endpoint,
                                    budget=budget, persist_endpoints=settings.persist_endpoints, reuse_news=settings.reuse_news)
            else:
                result = collect_watchlist(service, settings, args.start, args.end, args.endpoint, budget=budget)
                exit_code = int(result["status"] == "PARTIAL")
        elif args.command == "backup-db":
            result = backup_database(storage, args.to)
        elif args.command == "restore-drill":
            result = restore_drill(args.backup, args.to)
        elif args.command == "disk-space":
            result = space_status(storage)
        elif args.command == "migrate-db":
            result = migrate_database(storage, backup=args.backup, authorized=args.allow_existing)
        elif args.command == "data":
            result = inspect_data(
                storage, args.inspection, args.endpoint, args.symbol, source=args.source, adjust=args.adjust,
                start=args.start, end=args.end, version=args.version, as_of=args.as_of,
                order=args.order, limit=args.limit, offset=args.offset, version_mode=getattr(args, "versions", None),
            )
        elif args.command == "collect-stock":
            result = collect_stock(storage, args.symbol, args.start or five_year_start(args.end, settings.history_years),
                                   args.end, args.endpoint, indices=args.index, news_pages=args.news_pages,
                                   run_id=args.resume, dry_run=args.dry_run,
                                   request_budget=settings.request_budget if args.request_budget is None else args.request_budget,
                                   refresh=args.refresh or mode == "refresh", statement_period=args.statement_period,
                                   persist_endpoints=settings.persist_endpoints, reuse_news=settings.reuse_news)
            exit_code = int(result["status"] not in ("COMPLETE_REQUESTS", "DRY_RUN"))
        elif args.command == "collection-status":
            with storage.connect_read_only() as con:
                result = collection_status(storage, con, args.run_id)
        elif args.command == "collected-data":
            result = read_collected(storage, args.endpoint, args.symbol, limit=args.limit,
                                    adjustment=args.adjust, start=args.start, end=args.end)
        elif args.command == "collection-raw":
            result = read_raw_response(storage, args.raw_id)
        elif args.command == "doctor":
            result = _doctor(storage, provider if online else None)
            exit_code = int(any(not check["ok"] for check in result.values()))
        elif args.command == "init":
            created, version = storage.initialize()
            result = {"path": str(storage.path), "initialized": True, "created": created,
                      "schema_version": version}
        elif args.command == "status":
            with storage.connect_read_only() as con:
                result = {**storage.status(con), "health": health_details(storage, con)}
        elif args.command == "search":
            result = service.search(args.query, args.limit)
        elif args.command == "quote":
            result = service.quote(args.symbol)
        elif args.command == "prepare-research":
            if bool(args.sector) != bool(args.benchmark):
                raise DataError("板块与基准指数须同时指定")
            options = {"sync": args.sync or mode == "refresh", "as_of": args.as_of, "sector": args.sector,
                       "benchmark": args.benchmark, "api_confirmation": True}
            if args.quant:
                result = build_research_inputs(service, args.symbol, args.start, args.end,
                                               persist=True, level_parameters=settings.price_levels, **options)
                exit_code = int(result["data_quality"]["grade"] == "D")
            else:
                result = prepare_research(service, args.symbol, args.start, args.end, **options)
                exit_code = int(result["quality_status"] == "D")
        elif args.command == "quant-results":
            result = query_results(storage, args.symbol, args.date, metric=args.metric)
        elif args.command == "price-level-stats":
            result = price_level_stats(storage, args.symbol)
        elif args.command == "prepare-sector":
            result = prepare_sector(service, args.sector, args.benchmark, args.start, args.end, as_of=args.as_of)
        elif args.command == "technical-indicators":
            result = service.technical_indicators(
                args.symbol, args.start, args.end, verify_calendar=args.verify_calendar, formal=args.formal,
            )
            if args.verify_calendar and not result["calendar_verified"]:
                exit_code = 1
            if args.formal and not result["formal_ready"]:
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
        recovery = {"analyze": "doctor / status / analyze <代码>",
                    "resolve": "检查证券名称或提供带交易所后缀的代码",
                    "collect-stock": "collection-status RUN_ID / collect-stock --resume RUN_ID",
                    "workflow": "workflow status TASK_ID / workflow resume TASK_ID / workflow archive TASK_ID"}
        print(json.dumps({"status": "FAILED", "error": str(exc), "command": args.command,
                          "recovery": recovery.get(args.command), "task_id": getattr(args, "task_id", None)
                          or getattr(args, "retry_analysis", None)}, ensure_ascii=False))
        return 1
    except (duckdb.Error, OSError) as exc:
        logging.error("数据库操作失败（%s）", type(exc).__name__)
        print(json.dumps({"status": "FAILED", "error": type(exc).__name__, "command": args.command,
                          "task_id": getattr(args, "task_id", None) or getattr(args, "retry_analysis", None),
                          "recovery": "doctor / workflow status TASK_ID"}, ensure_ascii=False))
        return 1
    return exit_code
