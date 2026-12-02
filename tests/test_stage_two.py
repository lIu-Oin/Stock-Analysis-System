import json
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import duckdb

from stock_analysis.collection import _ms, collect_stock, collection_pages, migrate_database
from stock_analysis.migrations import SCHEMA_VERSION, migrate
from stock_analysis.models import MARKET_TZ, DataError
from stock_analysis.providers.hithink import HiThinkProvider
from stock_analysis.quality import assess_calendar, assess_daily, market_phase
from stock_analysis.quality_store import (
    confirm_daily_release, save_calendar_evidence, save_corporate_action_coverage, save_security_status,
)
from stock_analysis.repository import calendar_quality, daily_quality, inspect_data, record_versions
from stock_analysis.research import prepare_research
from stock_analysis.services import MarketService
from stock_analysis.storage import MarketStorage, SCHEMA


class StageTwoTests(unittest.TestCase):
    symbol = "002938.SZ"
    first = date(2025, 12, 31)
    day = date(2026, 1, 5)

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.storage = MarketStorage(self.directory / "market.duckdb")

    @staticmethod
    def at(day, hour=16, minute=0):
        return datetime.combine(day, time(hour, minute), MARKET_TZ)

    def send(self, endpoints, at, factory, *, start=None, end=None, adjustments=("none", "forward"), run_id=None):
        def fetch(endpoint, params):
            body = {"code": 0, "data": factory(endpoint, params)}
            return 200, body, json.dumps(body), at
        return collect_stock(self.storage, self.symbol, start or self.day, end or self.day, endpoints,
                             fetch=fetch, clock=lambda: at, adjustments=adjustments, run_id=run_id, refresh=True)

    def daily(self, days, price=10, **fields):
        def response(_, params):
            rows = [{"date_ms": _ms(day), "open_price": price, "high_price": price,
                     "low_price": price, "close_price": price, "volume": 10, "turnover": 100,
                     **fields} for day in days if params["start"] <= _ms(day) <= params["end"]]
            return {"adjust": params["adjust"], "interval": "1d",
                    "item": [{"thscode": self.symbol, "item": rows}]}
        return response

    def calendar(self, days, start, end, at, version="calendar-fixture"):
        save_calendar_evidence(self.storage, source="authorized-fixture", version=version,
                               start=start, end=end, trade_dates=days, observed_at=at,
                               evidence_ref=f"fixture:{version}", storage_permission="VERIFIED")

    def status(self, start, end, state, at, version="security-fixture"):
        save_security_status(self.storage, symbol=self.symbol, source="authorized-fixture",
                             version=version, start=start, end=end, status=state,
                             observed_at=at, evidence_ref=f"fixture:{version}")

    def release(self, run, days, at):
        for page in run["pages"]:
            params = page["request_json"]["params"]
            for day in days:
                if params["start"] <= _ms(day) <= params["end"]:
                    confirm_daily_release(self.storage, symbol=self.symbol, source="hithink", day=day,
                                          adjust=params["adjust"], raw_id=page["raw_id"],
                                          verified_at=at, evidence_ref="fixture:official-close")

    def test_fixed_provider_calendar_has_no_params_and_marks_source_limited(self):
        now = self.at(self.day)
        provider = HiThinkProvider(clock=lambda: now)
        payload = {"timestamp": _ms(self.day),
                   "item": [{"date_ms": _ms(self.day), "date": "20260105"}]}
        with patch.object(provider, "_request", return_value=payload) as mock:
            self.assertEqual(provider.get_trade_calendar(self.day, self.day), [self.day])
            self.assertEqual(mock.call_args.args[3], {})
            with self.assertRaisesRegex(DataError, "SOURCE_LIMITED"):
                provider.get_trade_calendar(date(2021, 1, 5), self.day)
        self.storage.initialize()
        self.send(["calendar"], now, lambda *_: payload)
        with self.storage.connect_read_only() as con:
            check = calendar_quality(self.storage, con, "hithink", date(2021, 1, 5), self.day, as_of=now)
        self.assertEqual(check["status"], "SOURCE_LIMITED")
        self.assertEqual(check["evidence"][0]["coverage_start"], date(2025, 1, 5))

    def test_five_year_verified_spans_and_calendar_conflicts(self):
        self.storage.initialize()
        start = date(2021, 1, 5)
        now = self.at(self.day)
        self.calendar([self.first, self.day], start, self.day, now)
        with self.storage.connect_read_only() as con:
            self.assertEqual(calendar_quality(self.storage, con, "hithink", start, self.day,
                                              as_of=now)["status"], "COMPLETE")
        self.calendar([], self.day, self.day, now, version="conflicting-source")
        with self.storage.connect_read_only() as con:
            self.assertEqual(calendar_quality(self.storage, con, "hithink", start, self.day,
                                              as_of=now)["consistency"], "CONFLICT")

    def test_suspension_listing_delisting_unknown_missing_and_zero_volume(self):
        days = [date(2026, 1, day) for day in (5, 6, 7, 8, 9, 12)]
        calendar = assess_calendar(days[0], days[-1], [{
            "coverage_start": days[0], "coverage_end": days[-1], "trade_dates": days,
        }])
        def state(day, value):
            return {"effective_start": day, "effective_end": day, "status": value}
        rows = [{"trade_date": days[2], "volume": 10, "turnover": 100},
                {"trade_date": days[3], "volume": 0, "turnover": 0}]
        states = [state(days[0], "NOT_LISTED"), state(days[1], "SUSPENDED"),
                  state(days[2], "TRADING"), state(days[3], "TRADING"), state(days[5], "DELISTED")]
        result = assess_daily(days[0], days[-1], calendar, states, rows, adjust="none", series={})
        self.assertEqual(result["missing_dates"], [days[3]])
        self.assertEqual(result["unknown_dates"], [days[4]])
        self.assertEqual({item["status"] for item in result["excluded_dates"]},
                         {"NOT_LISTED", "SUSPENDED", "DELISTED"})
        result = assess_daily(days[0], days[-1], calendar, [*states, state(days[4], "SUSPENDED")],
                              rows, adjust="none", series={})
        self.assertEqual(result["coverage_status"], "PARTIAL")
        result = assess_daily(days[0], days[-1], calendar, [*states, state(days[2], "SUSPENDED")],
                              rows, adjust="none", series={})
        self.assertEqual(result["consistency"], "CONFLICT")
        excluded = state(days[0], "NOT_LISTED")
        one_day = {**calendar, "days": [days[0]]}
        result = assess_daily(days[0], days[0], one_day, [excluded], [], adjust="none", series={})
        self.assertEqual(result["coverage_status"], "COMPLETE")

    def test_today_requires_post_close_verified_release_and_holiday_lookback(self):
        self.storage.initialize()
        day, start = self.day, self.day
        early, after = self.at(day, 14), self.at(day, 16)
        holiday = day + timedelta(days=1)
        self.calendar([day], start, day, early)
        self.status(day, day, "TRADING", early)
        with self.storage.connect() as con:
            con.execute("INSERT INTO stock_info VALUES (?, 'fixture', 'hithink', ?)", (self.symbol, early))
        online = Mock(source="hithink")
        service = MarketService(self.storage, online, mode="offline", clock=lambda: self.at(holiday))
        self.assertEqual(market_phase(self.at(day, 8), is_trade_day=True), "PRE_OPEN")
        self.assertEqual(market_phase(self.at(day, 9, 20), is_trade_day=True), "AUCTION")
        with self.assertRaisesRegex(DataError, "收盘前"):
            self.send(["daily"], early, self.daily([day]))
        before = prepare_research(service, self.symbol, start, day, as_of=early)
        self.assertEqual(before["payload"]["market_phase"], "INTRADAY")
        self.assertEqual(before["quality_status"], "D")
        selected = self.send(["daily"], after, self.daily([day]))
        pending = prepare_research(service, self.symbol, start, day, as_of=after)
        self.assertEqual(pending["payload"]["market_phase"], "CLOSED_PENDING")
        self.assertEqual(pending["quality_status"], "D")
        confirmed = self.at(day, 16, 15)
        self.release(selected, [day], confirmed)
        ready = prepare_research(service, self.symbol, start, day, as_of=confirmed)
        self.assertEqual(ready["quality_status"], "C")
        self.assertEqual(ready["payload"]["market_phase"], "CLOSED_CONFIRMED")
        self.assertTrue(ready["payload"]["history_coverage"]["formal_ready"])
        self.calendar([day], start, holiday, self.at(holiday), version="holiday-fixture")
        self.assertEqual(service.latest_confirmed_date(self.symbol, start, self.at(holiday)), day)
        self.assertEqual(prepare_research(service, self.symbol, start)["data_date"], day)
        online.assert_not_called()

    def test_invalid_or_empty_daily_pages_are_scoped_to_their_task(self):
        self.storage.initialize()
        at = self.at(self.day)
        self.calendar([self.day], self.day, self.day, at)
        self.status(self.day, self.day, "TRADING", at)
        valid = self.send(["daily"], at, self.daily([self.day]), adjustments=("none",))
        empty = self.send(["daily"], at, self.daily([]), adjustments=("none",))
        self.assertEqual(empty["status"], "COMPLETE_REQUESTS")
        self.assertEqual(empty["task_coverage"][0]["observed_records"], 0)
        self.assertEqual(empty["task_coverage"][0]["missing_dates"], [self.day])
        self.assertEqual(empty["database_coverage"][0]["business_keys"], 1)
        self.assertEqual(valid["task_coverage"][0]["observed_records"], 1)
        for price, fields in ((-5, {}), (10, {"volume_unit": "lots"}), (float("inf"), {})):
            failed = self.send(["daily"], at, self.daily([self.day], price, **fields), adjustments=("none",))
            self.assertEqual(failed["status"], "FAILED")
            self.assertEqual(failed["task_coverage"][0]["observed_records"], 0)
        self.assertEqual(self.send(["daily"], at, self.daily([self.day], -5),
                                   adjustments=("forward",))["status"], "COMPLETE_REQUESTS")
        def double(endpoint, params):
            data = self.daily([self.day])(endpoint, params)
            rows = data["item"][0]["item"]
            rows.append({**rows[0], "close_price": 9, "low_price": 9})
            return data
        self.assertEqual(self.send(["daily"], at, double, adjustments=("none",))["status"], "FAILED")

    def test_financial_revisions_and_repeat_observations_respect_visibility(self):
        self.storage.initialize()
        later = self.day + timedelta(days=2)
        at = self.at(self.day)
        def financial(row_value, disclosure):
            return lambda *_: {"item": [{"thscode": self.symbol, "currency": "CNY", "period": "quarterly",
                                         "period_end_ms": _ms(self.first), "report_date_ms": _ms(disclosure),
                                         "net_profit": row_value, "unknown_amount": None}]}
        def statement_at(observation, value, disclosure):
            return self.send(["income-statement"], observation, financial(value, disclosure),
                             start=self.first, end=self.first)
        original = statement_at(at, "1.2500", self.day)
        duplicate = statement_at(self.at(self.day, 17), "1.2500", self.day)
        revision = statement_at(self.at(later), "2.2500", self.day)
        pending = statement_at(self.at(later, 17), "3.2500", later + timedelta(days=1))
        self.assertEqual([run["status"] for run in (original, duplicate, revision, pending)],
                         ["COMPLETE_REQUESTS"] * 4, [run["pages"] for run in (original, duplicate, revision, pending)])
        with self.storage.connect_read_only() as con:
            def get(**kwargs):
                return record_versions(self.storage, con, "income-statement", self.symbol, "hithink", **kwargs)
            row, = get(as_of=self.at(self.day, 18), mode="as_of")
            self.assertEqual(row["fields"]["net_profit"], "1.2500")
            self.assertIsNone(row["fields"]["unknown_amount"])
            self.assertEqual((row["first_seen_at"], row["last_confirmed_at"]), (at, self.at(self.day, 17)))
            self.assertEqual(len(row["observations"]), 2)
            self.assertEqual(get(as_of=self.at(later, 18), mode="as_of")[0]["fields"]["net_profit"], "2.2500")
            self.assertEqual(len(get(mode="all_versions")), 3)
            self.assertEqual(get(mode="by_run", run_id=original["run_id"])[0]["fields"]["net_profit"], "1.2500")

    def test_snapshot_news_and_members_are_not_backdated_and_quote_expires(self):
        self.storage.initialize()
        now = self.at(self.day)
        self.send(["valuation"], now, lambda *_: {"timestamp": None, "item": [{
            "thscode": self.symbol, "pe_ttm": 10, "pe_mrq": None, "pb_mrq": 2, "ps_ttm": 3, "pcf_ttm": None,
        }]})
        self.send(["stock-news"], now, lambda *_: {"has_more": False, "items": [
            {"id": "later", "title": "fixture", "publish_time_ms": _ms(self.day + timedelta(days=1))},
        ]})
        members = {"timestamp": _ms(self.day), "item": [{"thscode": self.symbol}]}
        def fetch(_, params):
            body = {"code": 0, "data": members}
            return 200, body, json.dumps(body), now
        collect_stock(self.storage, self.symbol, self.first, self.first, ["sector-members"],
                      indices=["885959.TI"], fetch=fetch, clock=lambda: now)
        self.send(["quote"], now, lambda *_: {"timestamp": int(now.timestamp() * 1000), "item": [{
            "thscode": self.symbol, "open_price": 10, "high_price": 10, "low_price": 10,
            "last_price": 10, "prev_price": 10, "price_change_ratio_pct": 0, "volume": 10, "turnover": 100,
        }]})
        with self.storage.connect_read_only() as con:
            for name, symbol in (("valuation", self.symbol), ("stock-news", self.symbol), ("sector-members", "885959.TI")):
                rows = record_versions(self.storage, con, name, symbol, "hithink", mode="as_of",
                                       as_of=self.at(self.day, 15))
                self.assertEqual(rows, [])
            self.assertEqual(record_versions(self.storage, con, "stock-news", self.symbol,
                                             "hithink", mode="as_of", as_of=now), [])
        quote = inspect_data(self.storage, "freshness", "quote", self.symbol, as_of=self.at(self.day, 16, 30))
        self.assertEqual(quote["freshness_status"], "STALE")

    def test_single_forward_request_across_years_and_frozen_version_survives_failed_refresh(self):
        self.storage.initialize()
        now = self.at(self.day)
        self.calendar([self.first, self.day], self.first, self.day, now)
        self.status(self.first, self.day, "TRADING", now)
        good = self.send(["daily"], now, self.daily([self.first, self.day]),
                         start=self.first, adjustments=("forward",))
        self.assertEqual(len(good["pages"]), 1)
        verify_at = self.at(self.day, 16, 1)
        self.release(good, [self.first, self.day], verify_at)
        def quality(con, as_of, version=None):
            return daily_quality(self.storage, con, self.symbol, "hithink", "forward",
                                 self.first, self.day, as_of, version=version)
        with self.storage.connect_read_only() as con:
            result, bars = quality(con, verify_at)
        self.assertTrue(result["formal_ready"])
        self.assertIsNone(result["series"]["factor_version"])
        evidence = self.storage.freeze_evidence("fixture", self.symbol, "hithink", self.day, "B", result)
        failed = self.send(["daily"], self.at(self.day, 17), lambda *_: {},
                           start=self.first, adjustments=("forward",))
        self.assertEqual(failed["status"], "FAILED")
        with self.storage.connect_read_only() as con:
            reread, reread_bars = quality(con, self.at(self.day, 18), str(good["run_id"]))
        self.assertEqual(reread["series"]["series_version"], evidence["payload"]["series"]["series_version"])
        self.assertEqual(reread_bars, bars)

    def test_company_action_is_incomparable_without_price_conversion(self):
        self.storage.initialize()
        now = self.at(self.day)
        save_corporate_action_coverage(self.storage, symbol=self.symbol, source="authorized-fixture",
                                       version="fixture", start=self.first, end=self.day, observed_at=now,
                                       evidence_ref="fixture:company-action-coverage")
        def actions(rows):
            return lambda *_: {"thscode": self.symbol, "item": rows}
        service = MarketService(self.storage, mode="offline", clock=lambda: now)
        self.send(["corporate-actions"], now, actions([]), start=self.first)
        self.assertEqual(service.plan_price_comparability(self.symbol, self.first, self.day)["status"],
                         "COMPARABLE")
        self.send(["corporate-actions"], now, actions([{"ticker": self.symbol[:6], "ex_date_ms": _ms(self.day),
                    "dividend_per_share": 1, "per_share_bonus": 0}]), start=self.first)
        self.assertEqual(service.plan_price_comparability(self.symbol, self.first, self.day)["status"],
                         "INCOMPARABLE")

    def test_v2_copy_upgrade_and_rollback_keep_existing_rows(self):
        with duckdb.connect(str(self.storage.path)) as con, self.storage.transaction(con):
            con.execute(SCHEMA)
            migrate(con, target=2)
            con.execute("INSERT INTO stock_info VALUES (?, 'fixture', 'hithink', now())", (self.symbol,))
        backup = self.directory / "v2-backup.duckdb"
        copyfile(self.storage.path, backup)
        plan = {"backup": backup, "authorized": True}
        with patch("stock_analysis.migrations.QUALITY_SCHEMA", "CREATE TABLE invalid_quality (x INT); SELECT missing;"):
            with self.assertRaises(duckdb.Error):
                migrate_database(self.storage, **plan)
        self.assertEqual(self.storage.path.read_bytes(), backup.read_bytes())
        self.assertEqual([row["version"] for row in migrate_database(self.storage, **plan)],
                         list(range(1, SCHEMA_VERSION + 1)))
        with self.storage.connect_read_only() as con:
            self.assertEqual(con.execute("SELECT name FROM stock_info").fetchall(), [("fixture",)])
        self.assertEqual(MarketStorage(backup).initialize(), (False, 2))

    def test_legacy_split_forward_cannot_pass_formal_quality(self):
        self.storage.initialize()
        now = self.at(self.day)
        self.calendar([self.first, self.day], self.first, self.day, now)
        self.status(self.first, self.day, "TRADING", now)
        def legacy_pages(*args, **kwargs):
            return collection_pages(*args)
        with patch("stock_analysis.collection.collection_pages", legacy_pages):
            split = self.send(["daily"], now, self.daily([self.first, self.day]),
                              start=self.first, adjustments=("forward",))
        self.assertEqual(len(split["pages"]), 2)
        checked_at = self.at(self.day, 16, 15)
        self.release(split, [self.first, self.day], checked_at)
        service = MarketService(self.storage, mode="offline", clock=lambda: checked_at)
        result = service.technical_indicators(self.symbol, self.first, self.day, formal=True)
        self.assertFalse(result["formal_ready"])
        self.assertEqual(result["daily"]["rows"], [])
        self.assertEqual(result["quality_evidence"]["series"]["consistency"], "UNVERIFIED")

    def test_truncated_news_pagination_is_not_complete_coverage(self):
        self.storage.initialize()
        now = self.at(self.day)
        def fetch(_, params):
            body = {"code": 0, "data": {"has_more": True, "offset": "next", "items": [
                {"id": "fixture-page-one", "title": "fixture"},
            ]}}
            return 200, body, json.dumps(body), now
        run = collect_stock(self.storage, self.symbol, self.day, self.day, ["stock-news"],
                            news_pages=1, fetch=fetch, clock=lambda: now)
        self.assertEqual(run["status"], "PARTIAL")
        self.assertEqual(run["task_coverage"][0]["pagination_status"], "INCOMPLETE")
        self.assertEqual(run["task_coverage"][0]["observed_records"], 1)
