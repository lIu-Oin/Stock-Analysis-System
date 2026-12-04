"""Offline regression checks for the V3.0 packet report gates."""

import re
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from stock_analysis import workflow
from stock_analysis.archive import history_refs
from stock_analysis.automatic_research import run as prepare_agent
from stock_analysis.evidence import encode_evidence
from stock_analysis.models import DataError
from stock_analysis.packet_report import process_report, report_readiness
from stock_analysis.quality import GRADE_SCHEME
from stock_analysis.report_evidence import report_template
from stock_analysis.services import MarketService
from stock_analysis.storage import MarketStorage
from stock_analysis.web_sources import SOURCE_ENTRIES, website_publisher

NOW = datetime(2026, 1, 6, 8, tzinfo=timezone.utc)
PUBLIC_SOURCE = "https://data.eastmoney.com/zjlx/"
OFFICIAL_SOURCE = "https://www.cninfo.com.cn/"


def packet(grade="A"):
    body = {
        "end": "2026-01-06", "source": "hithink", "security": {"symbol": "002938.SZ", "name": "离线样本"},
        "target_daily": {"trade_date": "2026-01-06", "adjust": "none", "open": 10, "high": 11, "low": 9,
                         "close": 10, "volume": 1_000_000, "turnover": 10_000_000},
        "previous_daily": {"trade_date": "2026-01-05", "adjust": "none"},
        "market_phase": "CLOSED_CONFIRMED", "as_of": "2026-01-06T07:30:00+00:00",
        "data_quality": {"grade": grade, "grade_scheme": GRADE_SCHEME, "policy_version": "3.0"},
        "indicators": {"calculation_version": "test"},
        "analysis_modules": {"report_raw": {"facts": {"current.turnover_rate": {"value": 0, "unit": "%"}}}},
    }
    return {"packet": body, "data_version": encode_evidence(body)[0], "symbol": "002938.SZ"}


def confirmed_gaps(item):
    return {
        "data_version": item["data_version"],
        "resolutions": [
            {"task_id": task["task_id"], "status": "UNAVAILABLE", "reason_code": "NO_MATCH",
             "reason": "No matching observations in the offline fixture",
             "urls": [OFFICIAL_SOURCE if task["module"] == "announcements" else PUBLIC_SOURCE]}
            for task in report_readiness(item)["pending_tasks"]
        ],
    }


def offline_report(item):
    template = report_template(item["packet"])
    text = re.sub(r"<!-- template-only.*?-->", "", template, flags=re.S)
    text = re.sub(r"\[基准值\] \[变化百分比\]", "[ ]", text)
    text = re.sub(r"\[[^\[\]\n]*\]", "N/A（离线样本缺项）", text)
    values = {
        "股票名称": "离线样本", "股票代码": "002938.SZ", "所属交易所": "深圳证券交易所",
        "行情状态": "正式收盘", "数据截止时间": "2026-01-06 15:00",
        "报告生成时间": "2026-01-06 15:45", "分析周期": "波段",
        "数据质量评级": "B", "主要数据来源": "hithink",
        "开盘价": "10元", "最高价": "11元", "最低价": "9元", "收盘价/最新价": "10元",
        "成交量": "1万", "成交额": "0.1亿", "换手率": "0%", "P 当前收盘价": "10元",
        "当日": "0.0123万元",
    }
    return "\n".join(
        re.sub(r"^\|([^|]+)\|[^|]+\|", lambda match: f"| {match[1].strip()} | {values[match[1].strip()]} |",
               line, count=1) if line.startswith("|") and line.split("|")[1].strip() in values else line
        for line in text.splitlines()
    )


class ReportWorkflowTests(TestCase):
    def test_source_policy_preserves_all_entries_and_disclosure_path(self):
        self.assertEqual(len(set(SOURCE_ENTRIES)), 19)
        self.assertTrue(all(website_publisher(link) for link in SOURCE_ENTRIES))
        self.assertEqual(website_publisher("https://static.cninfo.com.cn/finalpage/report.pdf"), "cninfo")
        self.assertIsNone(website_publisher("https://static.cninfo.com.cn/other/report.pdf"))
        self.assertIsNone(website_publisher("https://data.eastmoney.com.example.org/zjlx/"))

    def test_verified_zero_and_open_tasks_are_distinct(self):
        item = packet()
        result = report_readiness(item)
        self.assertEqual(result["stage"], "EVIDENCE_VERIFYING")
        self.assertFalse(result["ready_for_report"])
        self.assertIn("NOT_CHECKED", {row["status"] for row in result["pending_tasks"]})
        self.assertEqual(next(row for row in result["checks"] if row["field"] == "current.turnover_rate")["status"],
                         "VERIFIED")
        with mock.patch("stock_analysis.packet_report.validate_report") as validate:
            self.assertFalse(process_report(item, "draft", now=NOW)["valid"])
        validate.assert_not_called()

    def test_ready_after_evidence_readback_and_official_review(self):
        item = packet("SSS")
        sections = item["packet"]["analysis_modules"]
        sections["sector_report"] = {
            "coverage": {"industry": {"code": "IND", "member_confirmed": True},
                         "concept": {"code": "CON", "member_confirmed": True}},
        }
        item["data_version"] = encode_evidence(item["packet"])[0]
        for task in report_readiness(item)["pending_tasks"]:
            if task["module"] in ("report_raw", "moneyflow"):
                sections.setdefault(task["module"], {}).setdefault("facts", {})[task["field"]] = {"value": 1}
        item["data_version"] = encode_evidence(item["packet"])[0]
        checks = {"data_version": item["data_version"], "resolutions": [
            {"task_id": "announcements:official_list_and_originals", "status": "REVIEWED",
             "reason": "Official list and matching documents reviewed in the fixture", "urls": [OFFICIAL_SOURCE]},
        ]}
        result = report_readiness(item, checks)
        self.assertEqual(result["stage"], "READY_FOR_ANALYSIS")
        self.assertTrue(result["ready_for_report"])
        self.assertFalse(result["pending_tasks"])

    def test_d_grade_always_stops(self):
        self.assertEqual(process_report(packet("D"), "draft", now=NOW)["state"], "BLOCKED")

    def test_confirmed_gaps_degrade_and_unverified_evidence_blocks(self):
        item = packet()
        checks = confirmed_gaps(item)
        self.assertEqual(report_readiness(item, checks)["stage"], "DEGRADED")
        checks["resolutions"][0]["status"] = "MISSING_EVIDENCE"
        self.assertFalse(report_readiness(item, checks)["ready_for_report"])

    def test_incomplete_or_wrong_source_claims_do_not_resolve(self):
        item = packet()
        checks = confirmed_gaps(item)
        checks["resolutions"][0]["reason"] = ""
        checks["resolutions"][-1]["urls"] = [PUBLIC_SOURCE]
        result = report_readiness(item, checks)
        self.assertEqual(len(result["issues"]), 2)
        self.assertFalse(result["ready_for_report"])

    def test_rehashed_packet_requires_fresh_evidence_checks(self):
        item = packet()
        checks = confirmed_gaps(item)
        item["packet"]["target_daily"]["close"] = 11
        with self.assertRaises(DataError):
            report_readiness(item, checks)
        item["data_version"] = encode_evidence(item["packet"])[0]
        self.assertFalse(report_readiness(item, checks)["ready_for_report"])

    def test_real_validation_archive_and_history_against_temporary_storage(self):
        item = packet("B")
        body = item["packet"]
        body["analysis_modules"]["moneyflow"] = {"facts": {"net_1d_super_large": {"value": "123", "unit": "元"}}}
        item["data_version"] = encode_evidence(body)[0]
        checks = confirmed_gaps(item)
        draft = offline_report(item)
        validation = process_report(item, draft, now=NOW, checks=checks)
        self.assertTrue(validation["valid"], validation["issues"])
        for bad_draft in (draft.replace("0.0123万元", "1万元"), draft.replace("002938.SZ", "002938.SH"),
                          draft.replace("2026-01-06 15:00", "2026-01-05 15:00"),
                          draft.replace("N/A（离线样本缺项）", "N/A", 1),
                          draft.replace("1万 |", "1股 |", 1)):
            with self.subTest(report=bad_draft[:40]):
                self.assertEqual(process_report(item, bad_draft, now=NOW, checks=checks)["state"], "VALIDATION_FAILED")
        altered = packet("B")
        altered["packet"]["target_daily"]["adjust"] = "forward"
        altered["data_version"] = encode_evidence(altered["packet"])[0]
        mismatched = process_report(altered, draft, now=NOW, checks=confirmed_gaps(altered))
        self.assertIn("当日或上一日行情与数据包基准交易日或不复权口径不一致", mismatched["issues"])
        with TemporaryDirectory() as folder:
            root = Path(folder) / "archive"
            result = process_report(item, draft, now=NOW, checks=checks, archive_root=root,
                                    reviewed=validation["review_token"])
            self.assertEqual(result["state"], "COMPLETE", result)
            self.assertEqual(Path(result["path"]).read_text(encoding="utf-8"), draft)
            self.assertTrue(Path(result["tracking_file"]).is_file())
            database = MarketStorage(Path(folder) / "fixture.duckdb")
            database.initialize()
            refs = history_refs(database, root, item["symbol"], date(2026, 1, 7), NOW)
            self.assertEqual(len(refs["reports"]), 1)

    def test_offline_prepare_agent_and_persisted_workflow_block_incomplete_data(self):
        with TemporaryDirectory() as folder:
            database = MarketStorage(Path(folder) / "fixture.duckdb")
            database.initialize()
            with database.connect() as con:
                con.execute("INSERT INTO stock_info VALUES (?, ?, ?, ?)",
                            ("002938.SZ", "离线样本", "hithink", NOW))
            service = MarketService(database, mode="offline", clock=lambda: NOW)
            result = prepare_agent(service, "离线样本", temporary=True)
            self.assertEqual(result["status"], "BLOCKED_DATA_QUALITY")
            self.assertEqual(result["execution"]["stage"], "BLOCKED")
            task = workflow.start(service, "002938.SZ", date(2026, 1, 5), date(2026, 1, 6), NOW,
                                  history_root=Path(folder) / "archive", api_confirmation=True)
            self.assertEqual(task["state"], "BLOCKED")
            self.assertEqual(workflow.packet(database, task["task_id"])["execution"]["stage"], "BLOCKED")

    def test_persisted_review_token_requires_tracking_and_current_protocol(self):
        item = packet("B")
        inputs = {"payload": item["packet"], "data_version": item["data_version"]}
        definition = {
            "report_rules_version": workflow.RULES_VERSION,
            "report_rules_fingerprint": workflow.RULES_FINGERPRINT,
            "normative_refs": workflow.protocol_refs(),
        }
        manifest = {"evidence_checks": confirmed_gaps(item)}
        with TemporaryDirectory() as folder:
            database = MarketStorage(Path(folder) / "fixture.duckdb")
            database.initialize()
            with mock.patch.object(workflow, "evidence", return_value=inputs), \
                    mock.patch.object(workflow, "_get", return_value={"definition": definition}), \
                    mock.patch.object(workflow, "validate_report",
                                      side_effect=lambda *args, **kwargs: {"valid": True, "issues": []}):
                failed = workflow.validate(database, "test", "sample", manifest, now=NOW)
                self.assertFalse(failed["valid"])
                self.assertNotIn("review_token", failed)
                manifest["tracking"] = {"conclusion": "Observation", "risk": "Risk", "observation": "Follow-up"}
                passed = workflow.validate(database, "test", "sample", manifest, now=NOW)
                self.assertTrue(passed["valid"])
                self.assertIn("review_token", passed)
                definition["report_rules_fingerprint"] = "stale"
                blocked = workflow.validate(database, "test", "sample", manifest, now=NOW)
                self.assertEqual(blocked["execution"]["stage"], "BLOCKED")
                self.assertNotIn("review_token", blocked)

    def test_persisted_transition_rejects_skipped_phase(self):
        with TemporaryDirectory() as folder:
            database = MarketStorage(Path(folder) / "fixture.duckdb")
            database.initialize()
            with database.connect() as con:
                con.execute("""
                    INSERT INTO research_workflow_tasks (task_id, definition, symbol, source, state)
                    VALUES ('test', '{}', '002938.SZ', 'hithink', 'CREATED')
                """)
            with self.assertRaises(DataError):
                workflow._transition(database, "test", "COMPLETE")
            workflow._transition(database, "test", "DATA_CHECK")
            self.assertEqual(workflow.status(database, "test")["state"], "DATA_CHECK")

    @mock.patch("stock_analysis.packet_report.archive_packet_report")
    @mock.patch("stock_analysis.packet_report.validate_report")
    def test_validation_and_archive_transitions(self, validate, archive):
        item = packet()
        checks = confirmed_gaps(item)
        validate.return_value = {"valid": False, "issues": ["bad structure"], "manual_review": []}
        failed = process_report(item, "draft", now=NOW, checks=checks, archive_root="unused")
        self.assertEqual(failed["state"], "VALIDATION_FAILED")
        archive.assert_not_called()

        validate.side_effect = lambda *args, **kwargs: {"valid": True, "issues": [], "manual_review": ["semantic"]}
        result = process_report(item, "draft", now=NOW, checks=checks)
        self.assertEqual(result["state"], "REPORT_VALIDATED")
        token = result["review_token"]
        changed = process_report(item, "new draft", now=NOW, checks=checks, archive_root="unused", reviewed=token)
        self.assertFalse(changed["valid"])
        archive.assert_not_called()

        archive.side_effect = OSError("disk fault")
        failed = process_report(item, "draft", now=NOW, checks=checks, archive_root="unused", reviewed=token)
        self.assertEqual(failed["state"], "ARCHIVE_FAILED")
        self.assertFalse(failed["valid"])
        archive.side_effect = None
        archive.return_value = {"state": "COMPLETE"}
        completed = process_report(item, "draft", now=NOW, checks=checks, archive_root="unused", reviewed=token)
        self.assertEqual(completed["state"], "COMPLETE")
        self.assertEqual(completed["data_version"], item["data_version"])
