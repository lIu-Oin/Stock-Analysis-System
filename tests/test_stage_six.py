import json
import stat
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from zipfile import ZipFile, ZipInfo

from stock_analysis.archive import archive_report, record_plan_evaluation
from stock_analysis.batch import plan_batch, run_batch
from stock_analysis.collection import _ms, collect_stock
from stock_analysis.config import Settings, WatchedSecurity
from stock_analysis.evaluation import evaluate_plan
from stock_analysis.models import MARKET_TZ, DataError
from stock_analysis.operational_log import configure, request_event
from stock_analysis.operations import backup_database, health_details, restore_drill
from stock_analysis.plans import freeze_plan
from stock_analysis.quality_store import (
    confirm_daily_release, save_calendar_evidence, save_corporate_action_coverage, save_security_status,
)
from stock_analysis.sdk_archive import archive_sha256, validate_members
from stock_analysis.services import MarketService
from stock_analysis.storage import MarketStorage


class StageSixTests(unittest.TestCase):
    day = date(2026, 1, 5)
    symbol = "002938.SZ"
    other = "000001.SZ"

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.storage = MarketStorage(self.root / "fixture.duckdb")

    @staticmethod
    def at(day, hour=16):
        return datetime.combine(day, time(hour), MARKET_TZ)

    def calendar(self, start, end, dates, observed):
        save_calendar_evidence(self.storage, source="fixture", version="fixture-calendar",
                               start=start, end=end, trade_dates=dates, observed_at=observed,
                               evidence_ref="fixture:calendar", storage_permission="VERIFIED")

    def test_watchlist_normalizes_duplicates_and_rejects_conflicts(self):
        path = self.root / "settings.toml"
        path.write_text('version = 1\nwatchlist = ["002938.sz", "002938.SZ"]\n'
                        'evaluation_windows = [5, 1, 5]\n[schedule]\nenabled = true\nafter = "16:30"\n',
                        encoding="utf-8")
        settings = Settings.load(path)
        self.assertEqual(settings.watchlist, (WatchedSecurity(self.symbol),))
        self.assertEqual(settings.evaluation_windows, (1, 5))
        self.assertTrue(settings.schedule_enabled)
        path.write_text('watchlist = [{symbol="002938.SZ",sector="886042.TI"}]\n', encoding="utf-8")
        with self.assertRaisesRegex(DataError, "一并"):
            Settings.load(path)

    def test_batch_dry_run_deduplicates_and_failure_recovers_per_security(self):
        self.storage.initialize()
        now = self.at(self.day)
        settings = Settings(watchlist=(WatchedSecurity(self.symbol), WatchedSecurity(self.other)))
        service = MarketService(self.storage, mode="auto", clock=lambda: now)
        planned = plan_batch(service, settings.watchlist, self.day, self.day, ("calendar", "valuation"))
        self.assertEqual(planned["minimum_request_pages"], 3)
        self.assertEqual(planned["shared_groups"], 1)
        calls = []

        def fetch(endpoint, params):
            calls.append((endpoint, params))
            if "calendar" in endpoint:
                data = {"item": [{"date_ms": _ms(self.day), "date": self.day.strftime("%Y%m%d")}]}
                code = 0
            else:
                code = 2004 if params["thscodes"] == self.symbol and len(calls) < 4 else 0
                data = {"item": []}
            body = {"code": code, "data": data}
            return 200, body, json.dumps(body), now

        def run():
            return run_batch(service, settings, self.day, self.day, ("calendar", "valuation"),
                             research=False, as_of=now, fetch=fetch)
        initial = run()
        self.assertEqual([item["status"] for item in initial["items"]], ["PARTIAL", "COMPLETE"])
        self.assertEqual(sum("calendar" in endpoint for endpoint, _ in calls), 1)
        self.assertEqual(len(calls), 3)
        recovered = run()
        self.assertEqual(recovered["status"], "COMPLETE")
        self.assertTrue(recovered["items"][1]["reused"])
        self.assertEqual(len(calls), 4)
        self.assertEqual(recovered["items"][0]["collection_run"], initial["items"][0]["collection_run"])

    def test_schedule_honors_toggle_calendar_release_and_lock(self):
        self.storage.initialize()
        now = self.at(self.day)
        service = MarketService(self.storage, mode="offline", clock=lambda: now)
        watchlist = (WatchedSecurity(self.symbol),)
        self.assertEqual(run_batch(service, Settings(watchlist=watchlist), self.day, self.day,
                                   scheduled=True)["status"], "DISABLED")
        settings = Settings(watchlist=watchlist, schedule_enabled=True)
        self.assertEqual(run_batch(service, settings, self.day, self.day,
                                   scheduled=True)["status"], "CALENDAR_UNVERIFIED")
        self.calendar(self.day, self.day, [], now)
        self.assertEqual(run_batch(service, settings, self.day, self.day,
                                   scheduled=True)["status"], "NON_TRADING")
        with self.storage._lock("batch"), self.assertRaisesRegex(DataError, "锁冲突"):
            run_batch(service, settings, self.day, self.day)
        next_day = self.day + timedelta(days=1)
        now = self.at(next_day)
        save_calendar_evidence(self.storage, source="fixture", version="next-day", start=next_day, end=next_day,
                               trade_dates=[next_day], observed_at=now, evidence_ref="fixture:next",
                               storage_permission="VERIFIED")
        waiting = run_batch(service, settings, next_day, next_day, scheduled=True)
        self.assertEqual(waiting["items"][0]["status"], "PENDING_RELEASE")
        self.assertNotIn("research_task", waiting["items"][0])

    def _frozen_plan(self):
        original_time = self.at(self.day)
        inputs = self.storage.freeze_evidence("stock_research", self.symbol, "hithink", self.day, "B",
                                             {"as_of": original_time, "target_daily": {"close": 10},
                                              "data_quality": {"policy_version": "3.0"},
                                              "indicators": {"calculation_version": "1.0.0"}})
        definition = {"trend": "测试趋势", "strong": "测试强", "neutral": "测试中", "weak": "测试弱",
                      "invalidation": "测试失效", "risk_reward": "测试风险",
                      "support": {"price": 9, "basis": "测试依据"},
                      "resistance": {"price": 12, "basis": "测试依据"},
                      "evaluation_rules": {"trend": "close_vs_initial", "risk": "close_below_support"},
                      "evaluation_predictions": {"trend": "up", "risk": False}}
        plan = freeze_plan(self.storage, inputs, definition)
        # Use a deterministic actual-freeze clock in the isolated fixture.
        with self.storage.connect() as con:
            con.execute("UPDATE research_evidence SET fetched_at = ? WHERE data_version = ?",
                        (self.at(self.day, 17), plan["data_version"]))
        return plan

    def test_fixed_evaluation_windows_block_missing_and_intraday_order(self):
        self.storage.initialize()
        plan = self._frozen_plan()
        first, suspended, second, missing = (self.day + timedelta(days=offset) for offset in range(1, 5))
        release_at, cutoff = self.at(missing), self.at(missing, 17)
        service = MarketService(self.storage, mode="offline", clock=lambda: cutoff)
        self.calendar(first, missing, [first, suspended, second, missing], release_at)
        for day in (first, suspended, second, missing):
            save_security_status(self.storage, symbol=self.symbol, source="fixture",
                                 version=f"fixture-{day}", start=day, end=day,
                                 status="SUSPENDED" if day == suspended else "TRADING",
                                 observed_at=release_at, evidence_ref="fixture:status")

        def reply(endpoint, params):
            if "corporate-actions" in endpoint:
                data = {"thscode": self.symbol, "item": []}
            else:
                data = {"adjust": "none", "interval": "1d", "item": [
                    {"thscode": self.symbol, "item": [
                        {"date_ms": _ms(day), "open_price": 10, "low_price": 8, "high_price": 13,
                         "close_price": 11, "volume": 100, "turnover": 1000}
                        for day in (first, second)
                    ]}
                ]}
            body = {"code": 0, "data": data}
            return 200, body, json.dumps(body), release_at

        run = collect_stock(self.storage, self.symbol, first, missing, ["daily"],
                            adjustments=("none",), fetch=reply, clock=lambda: cutoff)
        for day in (first, second):
            confirm_daily_release(self.storage, symbol=self.symbol, source="hithink", day=day, adjust="none",
                                  raw_id=run["pages"][0]["raw_id"], verified_at=release_at,
                                  evidence_ref="fixture:release")
        collect_stock(self.storage, self.symbol, self.day, missing, ["corporate-actions"],
                      fetch=reply, clock=lambda: cutoff)
        save_corporate_action_coverage(self.storage, symbol=self.symbol, source="fixture", version="events",
                                       start=self.day, end=missing, observed_at=release_at,
                                       evidence_ref="fixture:corporate")
        result = evaluate_plan(service, plan, missing, (1, 2, 3), as_of=cutoff)["payload"]
        one, two, three = result["windows"]
        self.assertEqual(one["events"][0]["intraday_order"], "UNKNOWN")
        self.assertEqual(one["comparison"]["trend"], "MATCH")
        self.assertEqual(one["rule_status"]["scenario"], "UNDEFINED")
        self.assertEqual([bar["trade_date"] for bar in two["bars"]], [first.isoformat(), second.isoformat()])
        self.assertEqual(three["status"], "UNKNOWN")
        with self.assertRaisesRegex(DataError, "观察时点"):
            evaluate_plan(service, plan, self.day, (1,), as_of=self.at(self.day))
        # A late-observed corporate action must not contaminate the earlier evaluation.
        future = self.at(missing, 18)
        later_service = MarketService(self.storage, mode="offline", clock=lambda: future)
        action = {"code": 0, "data": {"thscode": self.symbol, "item": [{
            "ticker": self.symbol[:6], "ex_date_ms": _ms(second),
            "dividend_per_share": 1, "per_share_bonus": 0,
        }]}}
        collect_stock(self.storage, self.symbol, self.day, missing, ["corporate-actions"], refresh=True,
                      fetch=lambda *_: (200, action, json.dumps(action), future), clock=lambda: future)
        self.assertEqual(evaluate_plan(later_service, plan, missing, (2,), as_of=cutoff)
                         ["payload"]["windows"][0]["status"], "COMPLETE")
        self.assertEqual(evaluate_plan(later_service, plan, missing, (2,), as_of=future)
                         ["payload"]["windows"][0]["status"], "INCOMPARABLE")

    def test_backup_restores_key_rows_and_rejects_wal_disk_full_and_overwrite(self):
        self.storage.initialize()
        with self.storage.connect() as con:
            con.execute("INSERT INTO stock_info VALUES (?, 'fixture', 'hithink', now())", (self.symbol,))
        record = backup_database(self.storage)
        self.assertEqual(record["summary"]["counts"]["stock_info"], 1)
        restored = restore_drill(record["path"])
        self.assertEqual(restored["summary"], record["summary"])
        with self.assertRaisesRegex(DataError, "覆盖"):
            restore_drill(record["path"], restored["path"])
        with self.storage.connect_read_only() as con:
            self.assertEqual(health_details(self.storage, con)["last_backup"]["state"], "MANIFEST_VERIFIED")
        with patch("stock_analysis.operations.shutil.disk_usage", return_value=Mock(free=0)):
            with self.assertRaisesRegex(DataError, "空闲"):
                backup_database(self.storage, self.root / "full.duckdb")
        wal = self.storage.path.with_name(self.storage.path.name + ".wal")
        # Simulate the read-only preflight without opening a deliberately invalid WAL.
        from stock_analysis.operations import _no_wal
        wal.write_bytes(b"fixture")
        with self.assertRaisesRegex(DataError, "WAL"):
            _no_wal(self.storage.path)
        wal.unlink()

    def test_rotating_log_contains_safe_request_metadata_only(self):
        path = self.root / "events.log"
        try:
            configure("INFO", path)
            request_event("fixture-id", "daily", self.symbol, "FAILED",
                          {"category": "SCHEMA_MISMATCH", "attempts": 2, "elapsed_ms": 42,
                           "raw_response": "fixture-secret", "authorization": "fixture-secret"})
        finally:
            configure("INFO", None)
        text = path.read_text(encoding="utf-8")
        self.assertIn("SCHEMA_MISMATCH", text)
        self.assertIn("elapsed_ms=42", text)
        self.assertNotIn("fixture-secret", text)

    def test_sdk_archive_rejects_changed_digest_and_unsafe_members(self):
        path = self.root / "sdk.zip"
        with ZipFile(path, "w") as archive:
            archive.writestr("fixture/python/client.py", "# fixture")
        digest = archive_sha256(path)
        self.assertEqual(archive_sha256(path, digest), digest)
        with ZipFile(path) as archive:
            validate_members(archive, "fixture", ("python/client.py",))
        with self.assertRaisesRegex(RuntimeError, "SHA-256"):
            archive_sha256(path, "0" * 64)
        with ZipFile(path, "a") as archive:
            symlink = ZipInfo("fixture/python/link")
            symlink.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(symlink, "client.py")
        with ZipFile(path) as archive, self.assertRaisesRegex(RuntimeError, "不安全"):
            validate_members(archive, "fixture", ("python/client.py",))

    def test_evaluation_index_is_idempotent_and_original_report_stays_immutable(self):
        self.storage.initialize()
        report = self.storage.freeze_evidence("stock_report", self.symbol, "hithink", self.day, "B", {
            "workflow_id": "fixture-task", "plan_version": "fixture-plan", "validation": {"valid": True},
            "markdown": "## 报告基本信息\n\n| 项目 | 内容 |\n|---|---|\n"
                        "| 股票名称 | 合成样本 |\n| 所属交易所 | 深圳证券交易所 |\n",
            "manifest": {"tracking": {"conclusion": "隔离验证", "risk": "隔离风险", "observation": "隔离条件"}},
            "revision_reason": None, "core_close": 10, "plan_levels": None,
        })
        task = {"task_id": "fixture-task", "symbol": self.symbol, "source": "hithink", "data_date": self.day,
                "report_version": report["data_version"]}
        archive = archive_report(self.storage, task, report, self.root / "private", "private")
        task["archive"] = archive
        evaluation = self.storage.freeze_evidence("stock_plan_evaluation", self.symbol, "hithink", self.day, "PARTIAL",
                                                   {"plan_version": "fixture-plan",
                                                    "windows": [{"window": 5, "sample_count": 2, "status": "UNKNOWN"}]})
        original = Path(archive["path"]).read_bytes()
        for _ in range(2):
            self.assertEqual(record_plan_evaluation(self.storage, task, evaluation), "UPDATED")
        self.assertEqual(Path(archive["path"]).read_bytes(), original)
        self.assertEqual(Path(archive["tracking_file"]).read_text(encoding="utf-8")
                         .count(evaluation["data_version"]), 1)
