import io
import json
import re
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import duckdb

from stock_analysis import automatic_research, workflow
from stock_analysis.collection import _ms, collect_stock, collection_status, normalize_page
from stock_analysis.cli import main
from stock_analysis.endpoint_registry import REGISTRY, authorized_endpoints
from stock_analysis.config import Settings
from stock_analysis.models import MARKET_TZ, DataError
from stock_analysis.providers.raw_hithink import fetch_raw
from stock_analysis.services import MarketService
from stock_analysis.storage import MarketStorage

import test_stage_five


class AutomaticResearchTests(unittest.TestCase):
    def test_default_cli_handoff_validation_and_private_archive_without_model(self):
        fixture = test_stage_five.StageFiveTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.seed(manual_confirmation=False)
        base = ["--mode", "offline", "--db", str(fixture.storage.path)]

        def invoke(*args, expected=0, stdin=""):
            output = io.StringIO()
            with redirect_stdout(output), patch("sys.stdin", io.StringIO(stdin)):
                self.assertEqual(main([*base, *args]), expected)
            return json.loads(output.getvalue())

        with patch("stock_analysis.cli.MarketService", return_value=fixture.service), \
                patch("stock_analysis.cli.REPO", fixture.root.parent), \
                patch.object(automatic_research, "generate_report") as model:
            self.assertEqual(invoke("resolve", "合成样本")["symbol"], fixture.symbol)
            packet_run = invoke("002938")
            self.assertEqual(packet_run["status"], "EVIDENCE_READY")
            self.assertEqual(packet_run["packet"]["data_quality"]["grade"], "C")
            self.assertEqual(packet_run["packet"]["report_data_cutoff"], f"{fixture.day} 15:00")
            with fixture.storage.connect_read_only() as con:
                for table in ("research_workflow_tasks", "research_evidence"):
                    self.assertEqual(con.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
            prepared = invoke("analyze", "002938", "--legacy")
            self.assertEqual(prepared["status"], "EVIDENCE_READY")
            task_id = prepared["task_id"]
            evidence = invoke("workflow", "evidence", task_id)["payload"]
            self.assertEqual(evidence["target_coverage"]["release_evidence"][0]["confirmation_method"],
                             "API_HISTORICAL_DAILY_V1")
            self.assertFalse(evidence["history_coverage"]["formal_ready"])
            packet = invoke("workflow", "packet", task_id)
            self.assertEqual(packet["data_version"], prepared["data_version"])
            self.assertEqual(invoke("analyze", "--task-id", task_id)["status"], "EVIDENCE_READY")
            self.assertEqual(invoke("analyze", "未知股票", expected=1)["status"], "IDENTIFICATION_FAILED")
            task = workflow.status(fixture.storage, task_id)
            _, manifest = fixture.draft(task)
            markdown_path = fixture.storage.path.with_suffix(".md")
            manifest_path = fixture.storage.path.with_suffix(".json")
            markdown_path.write_text("无效报告", encoding="utf-8")
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            arguments = ("--markdown", str(markdown_path), "--manifest", str(manifest_path))
            self.assertFalse(invoke("workflow", "validate-report", task_id, *arguments, expected=1)["valid"])
            markdown, manifest = fixture.draft(task)
            markdown = markdown.replace(fixture.cutoff.isoformat(), packet["as_of"])
            markdown_path.write_text(markdown, encoding="utf-8")
            self.assertTrue(invoke("workflow", "validate-report", task_id, *arguments)["valid"])
            packet_args = ("--packet", "-", "--markdown", str(markdown_path))
            packet_json = json.dumps(packet_run, ensure_ascii=False)
            self.assertFalse(invoke("report", *packet_args, expected=1, stdin=packet_json)["valid"])
            packet_markdown = markdown.replace("100 股", "0.00 万").replace("1100 CNY", "0.00 亿")
            for field, value in (("K线实体", "1 元"), ("上影线", "1 元"), ("下影线", "1 元"),
                                 ("收盘区间位置", "0.67")):
                packet_markdown = packet_markdown.replace(
                    f"| {field} | N/A（隔离样本未提供） |", f"| {field} | {value} |",
                )
            pivots = packet_run["packet"]["traditional_pivots"]
            packet_markdown = packet_markdown.replace("测算依据 | 参考强度", "测算依据 | 涨跌停可达性")
            packet_markdown = packet_markdown.replace("| P 当前收盘价 |", "| C 实际收盘价 |")
            packet_markdown = packet_markdown.replace("| C 实际收盘价 |",
                "| P 枢轴点 | 待填 | 待填 | 传统枢轴点 | 待核实 |\n| C 实际收盘价 |")
            for label, value in pivots["levels"].items():
                packet_markdown = re.sub(
                    rf"(?m)^(\| {label} [^|]+\|).*$",
                    lambda match: f"{match[1]} {value['price']:.2f} 元 | {value['distance_pct']:+.2f}%"
                                  f" | 传统枢轴点 | {value['reachability']} |", packet_markdown, count=1,
                )
            packet_markdown = packet_markdown.replace("| 强势观察区间 |",
                "| 综合观察区间 | N/A（隔离样本未提供） | N/A（隔离样本未提供） |\n| 强势观察区间 |")
            for label, (value, unit) in pivots["scenario_facts"].items():
                if value is None:
                    continue
                if isinstance(value, list):
                    number = f"{value[0]:.2f}–{value[1]:.2f} 元"
                elif unit == "%":
                    number = f"{value:+.2f}%"
                else:
                    number = f"{value:.2f} 元"
                packet_markdown = re.sub(
                    rf"(?m)^\| {label} \|.*$", f"| {label} | {number} | 枢轴点区间 |", packet_markdown,
                )
            markdown_path.write_text(packet_markdown, encoding="utf-8")
            self.assertTrue(invoke("report", *packet_args, stdin=packet_json)["valid"])
            markdown_path.write_text(packet_markdown.replace("0.00 亿", "0.22 亿"), encoding="utf-8")
            self.assertFalse(invoke("report", *packet_args, expected=1, stdin=packet_json)["valid"])
            markdown_path.write_text(packet_markdown, encoding="utf-8")
            with patch("stock_analysis.cli.REPO", fixture.root.parent / "packet-output"):
                report = invoke("report", *packet_args, "--archive", stdin=packet_json)
                self.assertEqual(report["state"], "COMPLETE")
                self.assertEqual(invoke("report", *packet_args, "--archive", stdin=packet_json)["path"], report["path"])
            markdown_path.write_text(markdown, encoding="utf-8")
            with patch("stock_analysis.archive._atomic_write", side_effect=OSError):
                pending = invoke("workflow", "archive", task_id, *arguments, expected=1)
            self.assertEqual(pending["state"], "ARCHIVE_PENDING")
            self.assertEqual(pending["task_id"], task_id)
            archived = invoke("workflow", "archive", task_id)
            self.assertEqual(archived["state"], "COMPLETE")
            self.assertEqual(archived["visibility"], "private")
            self.assertNotIn("manifest_path", archived)
            self.assertFalse(Path(archived["path"]).with_suffix(".json").exists())
            self.assertEqual(workflow.evidence(fixture.storage, task_id, "stock_report")["payload"]["manifest"],
                             manifest)
            self.assertTrue(Path(archived["tracking_file"]).read_bytes().startswith(b"\xef\xbb\xbf"))
            self.assertEqual(invoke("workflow", "archive", task_id)["path"], archived["path"])
            self.assertEqual(invoke("analyze", "--task-id", task_id)["status"], "COMPLETE")
            model.assert_not_called()

    def test_api_confirmation_respects_observation_time_and_status_conflict(self):
        fixture = test_stage_five.StageFiveTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.seed(manual_confirmation=False)
        windows = fixture.service.research_windows(fixture.symbol, fixture.day, fixture.day, fixture.cutoff,
                                                   api_confirmation=True)
        self.assertTrue(windows["history"]["formal_ready"])
        early = fixture.observed - timedelta(seconds=1)
        windows = fixture.service.research_windows(fixture.symbol, fixture.day, fixture.day, early,
                                                   api_confirmation=True)
        self.assertFalse(windows["target"]["formal_ready"])
        fixture.import_evidence("security-status", fixture.observed, "fixture",
                                "--start", fixture.day.isoformat(), "--end", fixture.day.isoformat(),
                                "--version", "conflicting", "--symbol", fixture.symbol, "--status", "SUSPENDED")
        windows = fixture.service.research_windows(fixture.symbol, fixture.day, fixture.day, fixture.cutoff,
                                                   api_confirmation=True)
        self.assertFalse(windows["target"]["formal_ready"])
        self.assertEqual(windows["target"]["status_conflicts"], [fixture.day])

    def test_verified_forward_covering_response_is_reused_without_refetch(self):
        fixture = test_stage_five.StageFiveTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.seed()
        first = fixture.day - timedelta(days=1)
        window = ("--start", first.isoformat(), "--end", fixture.day.isoformat(), "--version", "covering")
        fixture.import_evidence("calendar", fixture.observed, "fixture", *window,
                                "--trade-date", first.isoformat(), "--trade-date", fixture.day.isoformat(),
                                "--storage-permission", "VERIFIED")
        fixture.import_evidence("security-status", fixture.observed, "fixture",
                                "--start", first.isoformat(), "--end", first.isoformat(), "--version", "suspended",
                                "--symbol", fixture.symbol, "--status", "SUSPENDED")
        observed = fixture.observed + timedelta(minutes=1)
        payload = {"code": 0, "data": {"adjust": "forward", "interval": "1d", "item": [
            {"thscode": fixture.symbol, "item": [
                {"date_ms": _ms(fixture.day), "open_price": 10, "low_price": 9, "high_price": 12,
                 "close_price": 11, "volume": 100, "turnover": 1100}
            ]}
        ]}}
        wider = collect_stock(fixture.storage, fixture.symbol, first, fixture.day, ["daily"],
                              adjustments=("forward",), clock=lambda: observed,
                              fetch=lambda *_: (200, payload, json.dumps(payload), observed))
        raw_id = wider["pages"][0]["raw_id"]
        fixture.import_evidence("daily-release", fixture.cutoff, "hithink", "--symbol", fixture.symbol,
                                "--day", fixture.day.isoformat(), "--adjust", "forward", "--raw-id", str(raw_id))
        fetch = Mock(side_effect=AssertionError("verified covering series should be reused"))
        result = collect_stock(fixture.storage, fixture.symbol, fixture.day, fixture.day, ["daily"],
                               adjustments=("forward",), clock=lambda: fixture.now, fetch=fetch)
        page, = result["pages"]
        self.assertEqual(page["status"], "REUSED")
        self.assertEqual(page["raw_id"], raw_id)
        fetch.assert_not_called()

    def test_settings_endpoint_declarations_and_environment_override(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "stock-analysis.toml"
            path.write_text('[collection]\npersist_endpoints = ["calendar"]\nrequest_budget = 7\n',
                            encoding="utf-8")
            settings = Settings.load(path)
            self.assertEqual(settings.request_budget, 7)
            with patch.dict("os.environ", clear=True):
                self.assertEqual(authorized_endpoints(settings.persist_endpoints), {"calendar"})
            with patch.dict("os.environ", {"STOCK_ANALYSIS_PERSIST_ENDPOINTS": ""}):
                self.assertFalse(authorized_endpoints(settings.persist_endpoints))

    def test_real_storage_resumes_failed_page_then_reuses_fresh_snapshot(self):
        with TemporaryDirectory() as folder:
            storage = MarketStorage(Path(folder) / "isolated.duckdb")
            storage.initialize()
            now = datetime(2025, 12, 1, 16, tzinfo=MARKET_TZ)
            provider = Mock(source="hithink")
            service = MarketService(storage, provider, clock=lambda: now)
            with storage.connect() as con:
                con.execute("INSERT INTO stock_info VALUES ('002938.SZ', '合成样本', 'hithink', ?)", (now,))

            def response(data):
                body = {"code": 0, "data": data}
                return 200, body, json.dumps(body), now

            def fetch(path, params):
                if "valuation" in path:
                    self.assertEqual(params, {"thscodes": "002938.SZ"})
                    return response({"timestamp": int(now.timestamp() * 1000), "item": [
                        {"thscode": "002938.SZ", "pe_ttm": 20, "pe_mrq": None,
                         "pb_mrq": 3, "ps_ttm": 2, "pcf_ttm": None}
                    ]})
                return response({"item": [{"date_ms": _ms(now.date()), "date": "20251201"}]})

            valuation_path = REGISTRY["valuation"].path
            with patch.dict("os.environ", {"STOCK_ANALYSIS_PERSIST_ENDPOINTS": "calendar,valuation"}):
                first_fetch = Mock(side_effect=lambda path, params: fetch(path, params)
                                   if path == valuation_path else response({}))
                model = Mock()
                first = automatic_research.run(service, "002938", fetch=first_fetch, analyze=model)
                self.assertEqual(first["status"], "BLOCKED_DATA_QUALITY")
                context = first["packet"]["collection"]
                self.assertEqual(context["status"], "PARTIAL")
                coverage = {item["endpoint_id"]: item["successful_pages"] for item in context["task_coverage"]}
                self.assertEqual(coverage, {"calendar": 0, "valuation": 1})
                self.assertEqual(context["requested_start"], "2020-12-01")
                self.assertEqual(context["unsuccessful_pages"][0]["error"], "SCHEMA_MISMATCH")
                resumed_fetch = Mock(side_effect=fetch)
                second = automatic_research.run(service, "002938.SZ", fetch=resumed_fetch, analyze=model)
                self.assertEqual(second["packet"]["collection"]["run_id"], context["run_id"])
                resumed_fetch.assert_called_once()
                self.assertEqual(resumed_fetch.call_args.args[0], REGISTRY["calendar"].path)
                warm_fetch = Mock()
                restarted = MarketService(MarketStorage(storage.path), provider, clock=lambda: now)
                third = automatic_research.run(restarted, "002938", fetch=warm_fetch, analyze=model)
                self.assertEqual(third["packet"]["collection"]["status"], "COMPLETE_REQUESTS")
                self.assertNotIn("readback_issues", third["packet"]["collection"])
                warm_fetch.assert_not_called()
                model.assert_not_called()
            provider.search_symbol.assert_not_called()
            with storage.connect_read_only() as con:
                raw = con.execute("SELECT count(*) FROM api_raw_responses").fetchone()[0]
                rows, first_date, last_date = con.execute("""
                    SELECT count(*), min(data_date), max(data_date) FROM api_normalized_records
                """).fetchone()
                self.assertEqual((raw, rows, first_date, last_date), (3, 2, now.date(), now.date()))
                print(f"fixture: raw={raw} records={rows} span={first_date}/{last_date} "
                      "failed=SCHEMA_MISMATCH resumed_requests=1 warm_requests=0")

    def test_json_with_invalid_envelope_is_kept_out_of_normalized_records(self):
        with TemporaryDirectory() as folder:
            storage = MarketStorage(Path(folder) / "isolated.duckdb")
            storage.initialize()
            now = datetime(2025, 12, 1, 16, tzinfo=MARKET_TZ)
            sdk = Mock()
            response = sdk._session.return_value.get.return_value
            response.status_code = 200
            response.headers = {}
            response.iter_content.return_value = [b'{"unexpected":true}']

            def fetch(path, params):
                return fetch_raw(path, params, sdk=sdk, key="fixture-credential",
                                 clock=lambda: now, preserve_invalid_envelope=True)

            result = collect_stock(storage, "002938.SZ", now.date(), now.date(), ["valuation"],
                                   fetch=fetch, clock=lambda: now)
            self.assertEqual(result["pages"][0]["error"], "SCHEMA_MISMATCH")
            with storage.connect_read_only() as con:
                self.assertEqual(con.execute("SELECT response_json FROM api_raw_responses").fetchone(),
                                 ('{"unexpected":true}',))
                self.assertEqual(con.execute("SELECT count(*) FROM api_normalized_records").fetchone(), (0,))

    def test_fresh_news_pagination_is_reused(self):
        with TemporaryDirectory() as folder:
            storage = MarketStorage(Path(folder) / "isolated.duckdb")
            storage.initialize()
            now = datetime(2025, 12, 1, 16, tzinfo=MARKET_TZ)

            def fetch(_, params):
                first = params["offset"] == "first"
                data = {"has_more": first, "items": [
                    {"id": "fixture-1" if first else "fixture-2", "title": "合成新闻",
                     "publish_time_ms": _ms(now.date())}
                ]}
                if first:
                    data["offset"] = "opaque-next"
                body = {"code": 0, "data": data}
                return 200, body, json.dumps(body), now

            request = Mock(side_effect=fetch)
            args = (storage, "002938.SZ", now.date(), now.date(), ["stock-news"])
            first = collect_stock(*args, fetch=request, clock=lambda: now)
            self.assertEqual(first["status"], "COMPLETE_REQUESTS")
            request.reset_mock()
            second = collect_stock(*args, fetch=request, clock=lambda: now, reuse_news=True)
            request.assert_not_called()
            self.assertEqual([page["status"] for page in second["pages"]], ["REUSED", "REUSED"])

    def test_duckdb_constraint_failure_replays_committed_raw_without_refetch(self):
        with TemporaryDirectory() as folder:
            storage = MarketStorage(Path(folder) / "isolated.duckdb")
            storage.initialize()
            now = datetime(2025, 12, 1, 16, tzinfo=MARKET_TZ)
            response = {"code": 0, "data": {"timestamp": int(now.timestamp() * 1000), "item": [
                {"thscode": "002938.SZ", "pe_ttm": 20, "pe_mrq": None,
                 "pb_mrq": 3, "ps_ttm": 2, "pcf_ttm": None}
            ]}}
            fetch = Mock(return_value=(200, response, json.dumps(response), now))
            args = (storage, "002938.SZ", now.date(), now.date(), ["valuation"])

            def invalid_row(*args):
                row, = normalize_page(*args)
                return [(row[0], None, *row[2:])]

            with patch("stock_analysis.collection.normalize_page", side_effect=invalid_row):
                with self.assertRaises(duckdb.ConstraintException):
                    collect_stock(*args, fetch=fetch, clock=lambda: now)
            with storage.connect_read_only() as con:
                run_id = con.execute("SELECT run_id FROM api_sync_runs").fetchone()[0]
                state = collection_status(storage, con, run_id)
                self.assertEqual(state["attempts"][0]["status"], "RAW_SAVED")
                self.assertEqual(con.execute("SELECT count(*) FROM api_normalized_records").fetchone(), (0,))
            recovered = collect_stock(*args, fetch=fetch, clock=lambda: now, run_id=run_id)
            self.assertEqual(recovered["pages"][0]["row_count"], 1)
            fetch.assert_called_once()
            print("fixture: database_write=CONSTRAINT_FAILURE raw_saved=1 records_before=0 records_after=1 requests=1")

    def test_model_failure_retries_from_frozen_packet_and_archives(self):
        fixture = test_stage_five.StageFiveTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.seed()
        day = date(2025, 9, 30)
        payload = {"code": 0, "data": {"item": [{
            "thscode": fixture.symbol, "period": "quarterly", "currency": "CNY",
            "period_end_ms": _ms(day), "report_date_ms": _ms(day + timedelta(days=20)),
            "fiscal_year": 2025, "fiscal_period": "Q3", "value_basis": "single_quarter",
            "operating_income": 1000, "net_profit": 100,
        }]}}
        collect_stock(fixture.storage, fixture.symbol, day, fixture.day,
                      ["income-statement"], fetch=lambda *_: (200, payload, json.dumps(payload), fixture.observed),
                      clock=lambda: fixture.observed)
        task = fixture.start()
        run = task["task_id"]
        reject = Mock(side_effect=DataError("AI_NETWORK_ERROR"))
        first = automatic_research.analyze_task(fixture.storage, run, now=lambda: fixture.now, analyze=reject)
        self.assertEqual(first["status"], "AI_FAILED")
        self.assertEqual(workflow.status(fixture.storage, run)["last_error"], "AI_NETWORK_ERROR")
        markdown, manifest = fixture.draft(task)
        model = Mock(return_value={"markdown": markdown, "manifest": manifest})
        with patch.object(automatic_research, "ARCHIVE_ROOT", fixture.root), \
                patch.object(automatic_research, "collect_stock") as collect:
            recovered = automatic_research.analyze_task(fixture.storage, run, now=lambda: fixture.now, analyze=model)
            self.assertEqual(recovered["status"], "COMPLETE", recovered.get("archive"))
            self.assertTrue(Path(recovered["archive"]["path"]).is_file())
            self.assertTrue(Path(recovered["archive"]["tracking_file"]).is_file())
            self.assertEqual(recovered["packet"]["data_version"], first["packet"]["data_version"])
            collect.assert_not_called()
            model.assert_called_once()
