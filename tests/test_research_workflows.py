import re
import unittest
from datetime import date, datetime, time, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from stock_analysis.migrations import SCHEMA_VERSION
from stock_analysis.models import MARKET_TZ, DataError
from stock_analysis.plans import freeze_plan, verify_plan_touches
from stock_analysis.report_evidence import TEMPLATE, freeze_report
from stock_analysis.research import grade_research, prepare_research
from stock_analysis.sectors import prepare_sector
from stock_analysis.storage import MarketStorage


class ResearchWorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.storage = MarketStorage(Path(directory.name) / "isolated.duckdb")
        self.storage.initialize()
        self.service = Mock(source="hithink", storage=self.storage)
        self.start = date(2025, 1, 6)
        self.end = date(2025, 1, 7)
        self.symbol = "002938.SZ"

    def test_migration_preserves_legacy_tables_and_freezes_revisions(self):
        with self.storage.connect() as con:
            con.execute("INSERT INTO stock_info VALUES (?, ?, ?, now())",
                        (self.symbol, "Synthetic fixture", "hithink"))
        args = ("stock_research", self.symbol, "hithink", self.end, "B")
        first = self.storage.freeze_evidence(*args, {"close": 10})
        repeated = self.storage.freeze_evidence(*args, {"close": 10})
        revised = self.storage.freeze_evidence(*args, {"close": 11})
        self.assertEqual(first, repeated)
        self.assertNotEqual(first["data_version"], revised["data_version"])
        self.assertEqual(self.storage.read_evidence(*args[:-1], first["data_version"]), first)
        with self.storage.connect() as con:
            self.assertEqual(con.execute("SELECT version FROM market_schema_version ORDER BY version").fetchall(),
                             [(version,) for version in range(1, SCHEMA_VERSION + 1)])
            self.assertEqual(con.execute("SELECT count(*) FROM stock_info").fetchone(), (1,))

    def test_research_preserves_core_evidence_when_history_incomplete(self):
        self.service.clock.return_value = datetime(2025, 1, 8, tzinfo=MARKET_TZ)
        self.service.security_as_of.return_value = {"symbol": self.symbol, "name": "Synthetic fixture"}
        evidence = {
            "target": {"formal_ready": True},
            "target_bars": [{"trade_date": self.end, "close": 10, "volume": 5, "turnover": 50}],
            "history": {"formal_ready": False}, "history_bars": [], "market_phase": "CLOSED_CONFIRMED",
        }
        self.service.research_windows.return_value = evidence
        record = prepare_research(self.service, self.symbol, self.start, self.end)
        self.assertEqual(record["quality_status"], "C")
        self.assertEqual(record["payload"]["target_daily"]["close"], 10)
        self.service.research_windows.return_value = {
            **evidence, "target": {"formal_ready": False}, "target_bars": [], "market_phase": "UNKNOWN",
        }
        record = prepare_research(self.service, self.symbol, self.start, self.end)
        self.assertEqual(record["quality_status"], "D")
        self.assertEqual(record["payload"]["data_quality"]["allowed_sections"], ["data_verification"])
        with self.assertRaisesRegex(DataError, "A 或 B"):
            freeze_plan(self.storage, record, {})
        with self.assertRaisesRegex(DataError, "A、B 或 C"):
            freeze_report(self.storage, record, "")

    def test_report_freeze_rejects_missing_v3_sections(self):
        record = self.storage.freeze_evidence("stock_research", self.symbol, "hithink", self.end,
                                              "B", {"indicators": {"calculation_version": "1.0.0"}})
        with self.assertRaisesRegex(DataError, "报告章节"):
            freeze_report(self.storage, record, "## 报告基本信息\n")

        markdown = TEMPLATE.read_text(encoding="utf-8").split("## 报告基本信息", 1)[1]
        markdown = "## 报告基本信息" + markdown
        metadata = {"股票代码": self.symbol, "数据截止时间": f"{self.end} 15:00", "数据质量评级": "B"}
        for field, value in metadata.items():
            markdown = re.sub(rf"(?m)^\| {field} \| .* \|$", f"| {field} | {value} |", markdown)
        markdown = re.sub(r"\[[^\]\n]+\]", "Synthetic fixture", markdown)
        frozen = freeze_report(self.storage, record, markdown)
        self.assertEqual(frozen["payload"]["input_version"], record["data_version"])
        self.assertEqual(frozen["payload"]["markdown"], markdown)

    def test_quality_distinguishes_complete_and_missing_auxiliary_modules(self):
        complete = {"status": "COMPLETE", "reason": None}
        modules = dict.fromkeys(("security", "target_date", "target_daily", "history", "indicators",
                                 "moneyflow"), complete)
        self.assertEqual(grade_research(modules)["grade"], "A")
        modules["moneyflow"] = {"status": "UNKNOWN", "reason": "unavailable"}
        self.assertEqual(grade_research(modules)["grade"], "B")

    def test_plan_verification_uses_frozen_thresholds_and_later_bars(self):
        record = self.storage.freeze_evidence("stock_research", self.symbol, "hithink", self.start, "B", {
            "target_daily": {"close": 10}, "data_quality": {"policy_version": "3.0"},
            "indicators": {"calculation_version": "1.0.0"},
        })
        plan = dict.fromkeys(("trend", "strong", "neutral", "weak", "invalidation", "risk_reward"), "fixture")
        plan.update(support={"price": 9, "basis": "fixture"}, resistance={"price": 11, "basis": "fixture"})
        frozen = freeze_plan(self.storage, record, plan)
        plan["support"]["price"] = 8
        self.service.plan_price_comparability.return_value = {"status": "COMPARABLE"}
        self.service.verified_daily.return_value = [{"trade_date": self.end, "low": 8.5, "high": 10.5}]
        with self.assertRaises(DataError):
            verify_plan_touches(self.service, frozen, self.start, self.end)
        checked = verify_plan_touches(self.service, frozen, self.end, self.end)
        self.assertEqual(checked["payload"]["matches"], {"support": [self.end.isoformat()], "resistance": []})

    def test_sector_breadth_and_rank_exclude_uncovered_members(self):
        dates = [self.start, self.end]
        stamps = [int(datetime.combine(day, time(15), MARKET_TZ).timestamp() * 1000) for day in dates]
        fetched = datetime.now(timezone.utc)
        index = {"data": {"adjust": None, "item": [
            {"date_ms": stamp, "close_price": close, "turnover": 100}
            for stamp, close in zip(stamps, [100, 102])
        ]}, "fetched_at": fetched}
        members = {"data": {"timestamp": stamps[-1], "item": [
            {"thscode": self.symbol}, {"thscode": "600000.SH"},
        ]}, "fetched_at": fetched}
        self.service.closed_trade_dates.return_value = dates
        self.service.query.side_effect = [index, index, members]
        self.service.daily.side_effect = [
            [{"trade_date": day, "close": close, "turnover": 500}
             for day, close in zip(dates, [10, 11])],
            [],
        ]
        frozen = prepare_sector(self.service, "886042.TI", "000001.SH", self.start, self.end)
        payload = frozen["payload"]
        self.assertEqual(frozen["quality_status"], "PARTIAL")
        self.assertEqual(payload["missing"], ["600000.SH"])
        self.assertEqual(payload["breadth"], {"up": 1, "down": 0, "flat": 0})
        self.assertAlmostEqual(payload["ranked"][0]["relative_sector_pct_points"], 8)
