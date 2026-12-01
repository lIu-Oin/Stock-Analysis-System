import json
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from stock_analysis.collection import _ms, collect_stock, collection_status
from stock_analysis.models import DataError
from stock_analysis.providers.raw_hithink import TransportError, fetch_raw
from stock_analysis.quality_store import confirm_daily_release, save_calendar_evidence, save_security_status
from stock_analysis.services import MarketService
from stock_analysis.storage import MarketStorage


class StageThreeTests(unittest.TestCase):
    symbol = "002938.SZ"
    day = date(2025, 12, 31)
    now = datetime(2026, 1, 2, 8, tzinfo=timezone.utc)

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.storage = MarketStorage(Path(folder.name) / "isolated.duckdb")

    def response(self, data, code=0, http=200):
        body = {"code": code, "data": data}
        return http, body, json.dumps(body), self.now

    def run_collection(self, endpoints, fetch, **kwargs):
        return collect_stock(self.storage, self.symbol, kwargs.pop("start", self.day), self.day,
                             endpoints, fetch=fetch, clock=lambda: self.now, **kwargs)

    def test_plan_is_read_only_and_live_permission_stops_before_network(self):
        mock = Mock()
        with patch.dict("os.environ", {"STOCK_ANALYSIS_PERSIST_ENDPOINTS": ""}), patch(
            "stock_analysis.collection.fetch_raw", mock
        ):
            plan = self.run_collection(["calendar", "valuation"], None, dry_run=True, request_budget=1)
            self.assertEqual(plan["blocked_endpoints"], ["calendar", "valuation"])
            self.assertTrue(plan["budget_insufficient"])
            with self.assertRaisesRegex(DataError, "保存许可"):
                self.run_collection(["valuation"], None)
        self.assertFalse(self.storage.path.exists())
        mock.assert_not_called()

    def test_snapshot_window_and_configuration_changes_reject_resume(self):
        self.storage.initialize()
        fetch = Mock(return_value=self.response({"timestamp": None, "item": [{
            "thscode": self.symbol, "pe_ttm": 10, "pe_mrq": None, "pb_mrq": 2, "ps_ttm": 3, "pcf_ttm": None,
        }]}))
        run = self.run_collection(["valuation"], fetch, request_budget=1)
        with self.assertRaisesRegex(DataError, "窗口"):
            self.run_collection(["valuation"], fetch, start=self.day - timedelta(days=1), run_id=run["run_id"])
        with self.assertRaisesRegex(DataError, "配置"):
            self.run_collection(["valuation"], fetch, refresh=True, run_id=run["run_id"])
        completed = self.run_collection(["valuation"], fetch, request_budget=2, run_id=run["run_id"])
        self.assertEqual(completed["task_definition"]["invocations"], 2)
        fetch.assert_called_once()

    def test_news_resume_requests_page_twenty_one_and_repeated_cursor_stops(self):
        self.storage.initialize()
        calls = []

        def fetch(_, params):
            cursor = params["offset"]
            calls.append(cursor)
            number = 1 if cursor == "first" else int(cursor)
            return self.response({"items": [{"id": f"{number}", "title": "fixture"}],
                                  "has_more": number < 21, "offset": str(number + 1)})
        run = self.run_collection(["stock-news"], fetch)
        self.assertEqual((len(calls), run["status"]), (20, "PARTIAL"))
        resumed = self.run_collection(["stock-news"], fetch, news_pages=1, run_id=run["run_id"])
        self.assertEqual(calls[-1], "21")
        self.assertEqual(len(calls), 21)
        self.assertEqual(resumed["status"], "COMPLETE_REQUESTS")
        repeated = Mock(return_value=self.response({
            "items": [{"id": "same", "title": "fixture"}], "offset": "first", "has_more": True,
        }))
        result = self.run_collection(["stock-news"], repeated)
        repeated.assert_called_once()
        self.assertEqual(result["task_definition"]["stop_reason"], "CURSOR_REPEAT")

    def test_raw_saved_before_interruption_is_recovered_without_http(self):
        self.storage.initialize()
        fetch = Mock(return_value=self.response({"item": []}))
        with patch("stock_analysis.collection.normalize_page", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_collection(["calendar"], fetch)
        with self.storage.connect_read_only() as con:
            run_id = con.execute("SELECT run_id FROM api_sync_runs").fetchone()[0]
            state = collection_status(self.storage, con, run_id)
            self.assertEqual(state["attempts"][0]["status"], "RAW_SAVED")
            self.assertIsNotNone(state["attempts"][0]["raw_id"])
        result = self.run_collection(["calendar"], fetch, run_id=run_id)
        self.assertEqual(result["status"], "COMPLETE_REQUESTS")
        self.assertEqual(result["attempts"][0]["raw_id"], result["pages"][0]["raw_id"])
        fetch.assert_called_once()

    def test_auth_stops_task_and_endpoint_permission_does_not_stop_others(self):
        self.storage.initialize()
        auth = Mock(return_value=self.response(None, code=2001))
        run = self.run_collection(["calendar", "valuation"], auth)
        self.assertEqual(run["status"], "BLOCKED")
        self.assertEqual(run["task_definition"]["stop_reason"], "AUTH_FAILED")
        auth.assert_called_once()
        partial = Mock(side_effect=[self.response(None, code=2004), self.response({"item": []})])
        run = self.run_collection(["calendar", "valuation"], partial)
        self.assertEqual(run["status"], "PARTIAL")
        self.assertEqual(partial.call_count, 2)
        self.assertEqual({attempt["diagnostics"]["category"] for attempt in run["attempts"]},
                         {"PERMISSION_DENIED", "SUCCESS"})

    def test_budget_and_shared_market_page_are_bounded(self):
        self.storage.initialize()
        observed = {"item": [{"date_ms": int(self.now.timestamp() * 1000) - 86_400_000,
                              "date": "20260101"}]}
        fetch = Mock(return_value=self.response(observed))
        run = self.run_collection(["calendar", "valuation"], fetch, request_budget=1)
        self.assertEqual(run["status"], "PARTIAL")
        self.assertEqual(run["task_definition"]["stop_reason"], "BUDGET_EXHAUSTED")
        other = Mock()
        shared = collect_stock(self.storage, "000001.SZ", self.day, self.day, ["calendar"],
                               fetch=other, clock=lambda: self.now)
        self.assertEqual(shared["status"], "COMPLETE_REQUESTS")
        self.assertEqual(shared["pages"][0]["status"], "REUSED")
        self.assertEqual(shared["task_coverage"][0]["observed_records"], 0)
        other.assert_not_called()

    def test_annual_statement_plan_keeps_distinct_period(self):
        self.storage.initialize()
        fetch = Mock(return_value=self.response({"item": []}))
        first = self.run_collection(["income-statement"], fetch, statement_period="annual")
        self.assertEqual(fetch.call_args.args[1]["period"], "annual")
        with self.assertRaisesRegex(DataError, "配置"):
            self.run_collection(["income-statement"], fetch, run_id=first["run_id"])

    @staticmethod
    def http_response(status, payload, retry_after=None):
        response = Mock(status_code=status, headers={"Retry-After": retry_after})
        response.iter_content.return_value = [payload]
        return response

    def test_transport_retries_rate_limit_timeout_and_server_error_with_bounds(self):
        sdk = Mock()
        sdk.resolve_api_key.return_value = "fixture-secret"
        get = sdk._session.return_value.get
        sleep = Mock()
        get.side_effect = [self.http_response(429, b"limited", "2"), TimeoutError("secret"),
                           self.http_response(200, b'{"code":0,"data":{}}')]
        result = fetch_raw("/api/test", {}, sdk=sdk, sleep=sleep, jitter=lambda: 0)
        self.assertEqual(result.diagnostics["attempts"], 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [2, 0.5])
        get.reset_mock()
        get.side_effect = [self.http_response(500, b"failure")] * 3
        with self.assertRaises(TransportError) as error:
            fetch_raw("/api/test", {}, sdk=sdk, sleep=Mock(), jitter=lambda: 0)
        self.assertEqual(error.exception.category, "UPSTREAM_ERROR")
        self.assertEqual(error.exception.diagnostics["attempts"], 3)
        self.assertEqual(get.call_count, 3)

    def test_transport_classifies_auth_and_non_json_without_exposing_body(self):
        sdk = Mock()
        sdk.resolve_api_key.return_value = "fixture-secret"
        get = sdk._session.return_value.get
        for status, body, category in ((401, b"invalid", "AUTH_FAILED"),
                                       (403, b"denied", "PERMISSION_DENIED"),
                                       (200, b"\xff", "SCHEMA_MISMATCH"),
                                       (200, b'{"code":0,"token":"private"}', "SCHEMA_MISMATCH")):
            get.reset_mock()
            get.return_value = self.http_response(status, body)
            with self.assertRaises(TransportError) as error:
                fetch_raw("/api/test", {}, sdk=sdk, sleep=Mock())
            self.assertEqual(error.exception.category, category)
            self.assertEqual(error.exception.diagnostics["length"], len(body))
            self.assertNotIn("private", str(error.exception.diagnostics))
            get.assert_called_once()

    def test_incremental_daily_requests_only_new_tail_and_preserves_old_observation(self):
        self.storage.initialize()
        previous, final = date(2025, 12, 30), self.day
        save_calendar_evidence(self.storage, source="fixture", version="calendar", start=previous, end=final,
                               trade_dates=[previous, final], observed_at=self.now, evidence_ref="fixture:calendar",
                               storage_permission="VERIFIED")
        save_security_status(self.storage, symbol=self.symbol, source="fixture", version="status",
                             start=previous, end=final, status="TRADING", observed_at=self.now,
                             evidence_ref="fixture:security")

        def daily(_, params):
            bars = [{"date_ms": _ms(day), "open_price": 10, "high_price": 10, "low_price": 10,
                     "close_price": 10, "volume": 10, "turnover": 100}
                    for day in (previous, final) if params["start"] <= _ms(day) <= params["end"]]
            return self.response({"adjust": "none", "interval": "1d",
                                  "item": [{"thscode": self.symbol, "item": bars}]})

        original = collect_stock(self.storage, self.symbol, previous, previous, ["daily"],
                                 fetch=daily, adjustments=("none",), clock=lambda: self.now)
        old_raw = original["pages"][0]["raw_id"]
        confirm_daily_release(self.storage, symbol=self.symbol, source="hithink", day=previous, adjust="none",
                              raw_id=old_raw, verified_at=self.now, evidence_ref="fixture:release")
        extended_at = self.now + timedelta(minutes=1)
        tape = Mock(side_effect=daily)
        extended = collect_stock(self.storage, self.symbol, previous, final, ["daily"], fetch=tape,
                                 adjustments=("none",), clock=lambda: extended_at)
        self.assertEqual(extended["status"], "COMPLETE_REQUESTS")
        tape.assert_called_once()
        self.assertEqual(tape.call_args.args[1]["start"], _ms(final))
        self.assertEqual({page["status"] for page in extended["pages"]}, {"REUSED", "SUCCESS"})
        rows = MarketService(self.storage, mode="offline").daily(self.symbol, previous, final)
        self.assertEqual([row["trade_date"] for row in rows], [previous, final])
        self.assertEqual(rows[0]["observation_raw_id"], old_raw)
        replay = collect_stock(self.storage, self.symbol, previous, final, ["daily"], fetch=tape,
                               run_id=extended["run_id"], adjustments=("none",), clock=lambda: extended_at)
        self.assertEqual(replay["task_definition"]["plan_hash"], extended["task_definition"]["plan_hash"])
        tape.assert_called_once()

    def test_company_action_invalidates_cached_forward_window(self):
        self.storage.initialize()
        save_calendar_evidence(self.storage, source="fixture", version="calendar", start=self.day, end=self.day,
                               trade_dates=[self.day], observed_at=self.now, evidence_ref="fixture:calendar",
                               storage_permission="VERIFIED")
        save_security_status(self.storage, symbol=self.symbol, source="fixture", version="status",
                             start=self.day, end=self.day, status="TRADING", observed_at=self.now,
                             evidence_ref="fixture:security")
        bar = {"date_ms": _ms(self.day), "open_price": 10, "high_price": 10, "low_price": 10,
               "close_price": 10, "volume": 10, "turnover": 100}
        original = self.run_collection(["daily"], Mock(return_value=self.response({
            "adjust": "forward", "interval": "1d",
            "item": [{"thscode": self.symbol, "item": [bar]}],
        })), adjustments=("forward",))
        confirm_daily_release(self.storage, symbol=self.symbol, source="hithink", day=self.day, adjust="forward",
                              raw_id=original["pages"][0]["raw_id"], verified_at=self.now,
                              evidence_ref="fixture:release")
        first = self.run_collection(["daily"], None, dry_run=True, adjustments=("forward",))
        self.assertEqual(first["pages"][0]["decision"], "REUSE")
        self.now += timedelta(minutes=1)
        self.run_collection(["corporate-actions"], Mock(return_value=self.response({
            "thscode": self.symbol, "item": [{"ticker": self.symbol[:6], "ex_date_ms": _ms(self.day),
                                            "dividend_per_share": 1, "per_share_bonus": 0}],
        })))
        next_plan = self.run_collection(["daily"], None, dry_run=True, adjustments=("forward",))
        self.assertEqual(next_plan["pages"][0]["decision"], "REQUEST")
        self.assertEqual(next_plan["pages"][0]["params"]["start"], _ms(self.day))
