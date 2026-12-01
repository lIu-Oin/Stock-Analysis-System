import json
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import duckdb

from stock_analysis import automatic_research, workflow
from stock_analysis.collection import _ms, collect_stock, collection_status, normalize_page
from stock_analysis.models import MARKET_TZ, DataError
from stock_analysis.providers.raw_hithink import fetch_raw
from stock_analysis.services import MarketService
from stock_analysis.storage import MarketStorage

import test_stage_five


class AutomaticResearchTests(unittest.TestCase):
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

            valuation_path = automatic_research.REGISTRY["valuation"].path
            with patch.dict("os.environ", {"STOCK_ANALYSIS_PERSIST_ENDPOINTS": "calendar,valuation"}):
                first_fetch = Mock(side_effect=lambda path, params: fetch(path, params)
                                   if path == valuation_path else response({}))
                model = Mock()
                first = automatic_research.run(service, "002938", fetch=first_fetch, analyze=model)
                self.assertEqual(first["status"], "BLOCKED_DATA_QUALITY")
                context = first["packet"]["collection"]
                self.assertEqual(context["status"], "PARTIAL")
                self.assertEqual(context["requested_start"], "2020-12-01")
                self.assertEqual(context["unsuccessful_pages"][0]["error"], "SCHEMA_MISMATCH")
                resumed_fetch = Mock(side_effect=fetch)
                second = automatic_research.run(service, "002938.SZ", fetch=resumed_fetch, analyze=model)
                self.assertEqual(second["packet"]["collection"]["run_id"], context["run_id"])
                resumed_fetch.assert_called_once()
                self.assertEqual(resumed_fetch.call_args.args[0], automatic_research.REGISTRY["calendar"].path)
                warm_fetch = Mock()
                restarted = MarketService(MarketStorage(storage.path), provider, clock=lambda: now)
                third = automatic_research.run(restarted, "002938", fetch=warm_fetch, analyze=model)
                self.assertEqual(third["packet"]["collection"]["status"], "COMPLETE_REQUESTS")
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
