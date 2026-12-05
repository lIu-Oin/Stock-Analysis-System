"""Offline regression checks for the V3.0 packet report gates."""

import json
from copy import deepcopy
import re
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from shutil import copyfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, mock

import duckdb

from stock_analysis import workflow
from stock_analysis.archive import TRACKING, _atomic_write, _index_entry, archive_packet_report, history_refs
from stock_analysis.cli import _parser
from stock_analysis.collection import ENDPOINTS, collect_stock, migrate_database, read_collected, read_raw_response
from stock_analysis.config import Settings
from stock_analysis.automatic_research import run as prepare_agent
from stock_analysis.evidence import encode_evidence
from stock_analysis.evaluation import price_level_stats
from stock_analysis.migrations import migrate, schema_version
from stock_analysis.models import MARKET_TZ, DataError
from stock_analysis.packet_report import process_report, report_readiness
from stock_analysis.quality import GRADE_SCHEME
from stock_analysis.quant_results import query_results
from stock_analysis.raw_report import KIND as RAW_KIND, verify_report_raw
from stock_analysis.research import grade_research
from stock_analysis.rules import REPORT_RULES, validate_field_rules, validate_quality_rules
from stock_analysis.report_evidence import report_protocol, report_template
from stock_analysis.services import MarketService
from stock_analysis.storage import SCHEMA, MarketStorage
from stock_analysis.web_moneyflow import verify_moneyflow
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
        "report_protocol": report_protocol(),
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


def market_fixture(first, last):
    days = [first + timedelta(days=offset) for offset in range((last - first).days + 1)]
    sessions = {day: int(datetime.combine(day, datetime.min.time(), MARKET_TZ).timestamp() * 1000)
                for day in days if day.weekday() < 5}
    observed = NOW - timedelta(minutes=5)

    def fetch(path, params):
        if path == ENDPOINTS["calendar"]:
            data = {"timestamp": int(observed.timestamp() * 1000), "item": [
                {"date": day.strftime("%Y%m%d"), "date_ms": stamp} for day, stamp in sessions.items()]}
        elif path == ENDPOINTS["corporate-actions"]:
            data = {"thscode": params["thscode"], "item": []}
        else:
            if path != ENDPOINTS["daily"]:
                raise AssertionError(f"Unexpected request: {path}")
            bars = [{"date_ms": stamp, "open_price": 10, "high_price": 11, "low_price": 9, "close_price": 10,
                     "volume": 1_000_000, "turnover": 10_000_000}
                    for stamp in sessions.values() if params["start"] <= stamp <= params["end"]]
            data = {"interval": "1d", "adjust": params["adjust"], "item": [
                {"thscode": params["thscodes"], "item": bars}]}
        response = {"code": 0, "data": data}
        return 200, response, json.dumps(response), observed

    return fetch


class ReportWorkflowTests(TestCase):
    def test_field_configuration_checks_references_and_units(self):
        for label, definition in (("开盘价", ["high", "CNY"]), ("开盘价", ["open", "股"]),
                                  ("开盘价", ["missing", "CNY"])):
            fields = deepcopy(REPORT_RULES["fields"])
            fields["core_market"][label] = definition
            with self.assertRaisesRegex(ValueError, "核心行情字段"):
                validate_field_rules(fields)

    def test_configured_quality_precedence_and_invalid_rules(self):
        rules = deepcopy(REPORT_RULES["quality"])
        modules = {name: {"status": "COMPLETE", "reason": None} for name in rules["required_modules"]}
        self.assertEqual(grade_research(modules)["grade"], "SSS")
        modules["moneyflow"] = {"status": "UNKNOWN", "reason": "缺证据"}
        self.assertEqual(grade_research(modules)["grade"], "A")
        rules["rating"][1]["missing_any"].append("moneyflow")
        validate_quality_rules(rules)
        with mock.patch.dict(REPORT_RULES, {"quality": rules}):
            self.assertEqual(grade_research(modules)["grade"], "B")
            del modules["security"]
            self.assertEqual(grade_research(modules)["grade"], "D")
        rules["rating"][1]["missing_any"].append("unknown_module")
        with self.assertRaisesRegex(ValueError, "quality.rating"):
            validate_quality_rules(rules)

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
        self.assertIn("moneyflow.net_1d_super_large", validation["verified_fields"])
        self.assertNotIn("moneyflow.net_1d_large", validation["verified_fields"])
        self.assertNotIn("report_raw.current.market_cap", validation["verified_fields"])
        for bad_draft in (draft.replace("0.0123万元", "1万元"), draft.replace("002938.SZ", "002938.SH"),
                          re.sub(r"(\| 总市值 \|)[^|]+", r"\1 99.99亿 ", draft, count=1),
                          re.sub(r"(\| 当日 \| 0.0123万元 \|)[^|]+", r"\1 99.99万元 ", draft, count=1),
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
            database = MarketStorage(Path(folder) / "fixture.duckdb")
            database.initialize()

            def fail_tracking(path, data, *, replace):
                if path.name == TRACKING:
                    raise OSError("跟踪档案暂时不可写")
                return _atomic_write(path, data, replace=replace)

            with mock.patch("stock_analysis.archive._atomic_write", side_effect=fail_tracking):
                pending = process_report(item, draft, now=NOW, checks=checks, storage=database, archive_root=root,
                                         reviewed=validation["review_token"])
            self.assertEqual(pending["state"], "ARCHIVE_FAILED")
            self.assertEqual(len(list(root.rglob("*.md"))), 1)
            self.assertEqual(history_refs(database, root, item["symbol"], date(2026, 1, 7), NOW)["reports"], [])
            with database.connect_read_only() as con:
                self.assertEqual(con.execute("SELECT archived_at FROM formal_report_archives").fetchall(), [(None,)])

            result = process_report(item, draft, now=NOW, checks=checks, storage=database, archive_root=root,
                                    reviewed=validation["review_token"])
            self.assertEqual(result["state"], "COMPLETE", result)
            self.assertEqual(Path(result["path"]).read_text(encoding="utf-8"), draft)
            self.assertTrue(Path(result["tracking_file"]).is_file())
            refs = history_refs(database, root, item["symbol"], date(2026, 1, 7), NOW)
            self.assertEqual(len(refs["reports"]), 1)
            self.assertEqual(refs["reports"][0]["status"], "VERIFIED")
            self.assertEqual(refs["reports"][0]["archive_id"], result["archive_id"])
            self.assertEqual(result["data_version"], item["data_version"])
            self.assertEqual(result["rules_fingerprint"], body["report_protocol"]["rules_fingerprint"])
            self.assertEqual(result["validation_status"], "REPORT_VALIDATED")
            self.assertEqual(history_refs(database, root, item["symbol"], date(2026, 1, 7),
                                          NOW - timedelta(seconds=1))["reports"], [])
            repeated = process_report(item, draft, now=NOW + timedelta(seconds=1), checks=checks,
                                      storage=database, archive_root=root,
                                      reviewed=validation["review_token"])
            self.assertEqual(repeated["path"], result["path"])
            self.assertEqual(repeated["archived_at"], NOW)
            self.assertEqual(Path(result["tracking_file"]).read_text(encoding="utf-8-sig").count("[报告]"), 1)

            revised = draft + "\n补充离线复核说明。"
            new_token = process_report(item, revised, now=NOW, checks=checks)["review_token"]
            failed = process_report(item, revised, now=NOW, checks=checks, storage=database,
                                    archive_root=root, reviewed=new_token)
            self.assertEqual(failed["state"], "ARCHIVE_FAILED")
            updated = process_report(item, revised, now=NOW, checks=checks, storage=database,
                                     archive_root=root, reviewed=new_token,
                                     revision="补充复核说明")
            self.assertEqual(updated["state"], "COMPLETE")
            self.assertIn("_修订02", updated["path"])
            self.assertEqual(Path(result["path"]).read_text(encoding="utf-8"), draft)
            refs = history_refs(database, root, item["symbol"], date(2026, 1, 7), NOW)
            self.assertEqual(len(refs["reports"]), 2)
            _atomic_write(Path(result["path"]), b"\xffmodified", replace=True)
            refs = history_refs(database, root, item["symbol"], date(2026, 1, 7), NOW)
            self.assertEqual([entry["status"] for entry in refs["reports"]], ["VERIFIED", "HASH_CONFLICT"])
            rejected = process_report(item, draft, now=NOW, checks=checks, storage=database, archive_root=root,
                                      reviewed=validation["review_token"])
            self.assertEqual(rejected["state"], "ARCHIVE_FAILED")
            self.assertEqual(Path(result["path"]).read_bytes(), b"\xffmodified")
            with database.connect_read_only() as con:
                self.assertEqual(con.execute("SELECT count(*) FROM formal_report_archives").fetchone()[0], 2)
                for table in ("research_workflow_tasks", "research_workflow_events", "report_archives"):
                    self.assertEqual(con.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)

    def test_offline_prepare_agent_blocks_incomplete_data_without_task_records(self):
        with TemporaryDirectory() as folder:
            database = MarketStorage(Path(folder) / "fixture.duckdb")
            database.initialize()
            with database.connect() as con:
                con.execute("INSERT INTO stock_info VALUES (?, ?, ?, ?)",
                            ("002938.SZ", "离线样本", "hithink", NOW))
            service = MarketService(database, mode="offline", clock=lambda: NOW)
            result = prepare_agent(service, "离线样本")
            self.assertEqual(result["status"], "BLOCKED_DATA_QUALITY")
            self.assertEqual(result["execution"]["stage"], "BLOCKED")
            with database.connect_read_only() as con:
                self.assertEqual(con.execute("SELECT count(*) FROM research_workflow_tasks").fetchone()[0], 0)
                self.assertEqual(con.execute("SELECT count(*) FROM research_workflow_events").fetchone()[0], 0)
                self.assertEqual(con.execute("SELECT count(*) FROM research_evidence").fetchone()[0], 0)

    def test_outdated_norms_require_new_packet_and_review(self):
        item = packet()
        checks = confirmed_gaps(item)
        with mock.patch("stock_analysis.report_readiness.report_protocol", return_value={"rules_fingerprint": "changed"}):
            result = process_report(item, "draft", now=NOW, checks=checks)
        self.assertEqual(result["state"], "BLOCKED")
        self.assertIn("重新运行 analyze", result["issues"][0])
        self.assertNotIn("review_token", result)

    def test_collection_resumes_and_analyze_reuses_evidence_and_quant_results(self):
        first, end = date(2025, 1, 6), date(2026, 1, 6)
        symbol = "002938.SZ"
        with TemporaryDirectory() as folder:
            database = MarketStorage(Path(folder) / "fixture.duckdb")
            database.initialize()
            with database.connect() as con:
                con.execute("INSERT INTO stock_info VALUES (?, ?, ?, ?)", (symbol, "离线样本", "hithink", NOW))
            service = MarketService(database, mode="auto", clock=lambda: NOW)
            settings = Settings(history_years=1, collection_endpoints=("calendar", "daily"),
                                persist_endpoints=("calendar", "daily"))
            fetch = mock.Mock(side_effect=market_fixture(first, end))
            with mock.patch.dict("os.environ", {"STOCK_ANALYSIS_PERSIST_ENDPOINTS": "calendar,daily"}):
                partial = prepare_agent(service, "离线样本", fetch=fetch, settings=settings, budget=1)
                self.assertEqual(partial["execution"]["stage"], "BLOCKED", partial["packet"]["data_quality"])
                self.assertEqual(fetch.call_count, 1)
                item = prepare_agent(service, symbol, fetch=fetch, settings=settings, budget=10)
            self.assertEqual(item["status"], "EVIDENCE_READY", item)
            self.assertEqual(item["execution"]["stage"], "EVIDENCE_VERIFYING")
            self.assertEqual(partial["packet"]["collection"]["run_id"], item["packet"]["collection"]["run_id"])
            self.assertEqual(fetch.call_count, 4)
            self.assertEqual(item["packet"]["end"], end)
            self.assertEqual(item["packet"]["indicators"]["daily"]["rows"], [])
            bar = read_collected(database, "daily", symbol, adjustment="none", limit=1)[0]
            self.assertEqual(bar["data_date"], end)
            self.assertEqual(bar["fields"]["close_price"], 10)
            self.assertEqual(read_raw_response(database, bar["raw_id"])["business_status"], 0)
            self.assertTrue(query_results(database, symbol, end, metric="price_levels.structure"))

            observed = "2026-01-06T15:30:00+08:00"
            market = {"symbol": symbol, "category": "market", "field": "turnover_rate", "data_date": end.isoformat(),
                      "observed_at": observed, "url": PUBLIC_SOURCE, "publisher": "东方财富",
                      "source_label": "换手率", "value": "1.00", "unit": "%", "session": "closed",
                      "quote_at": observed, "close": 10, "high": 11}
            official = {**market, "category": "announcement", "field": "other", "url": OFFICIAL_SOURCE,
                        "publisher": "巨潮资讯", "source_label": "公告样例", "value": "样例", "unit": "条目",
                        "published_at": end.isoformat(), "report_number": "2026-001"}
            verified = verify_report_raw(database, {"symbol": symbol, "observations": [market, official]},
                                         now=NOW, source="hithink", commit=True)
            self.assertEqual(verified["status"], "VERIFIED", verified)
            self.assertEqual(verified["accepted"][0]["source_evidence"], {
                "capture_kind": "MANUAL_TRANSCRIPTION", "observation_sha256": encode_evidence(market)[0]})
            self.assertEqual(verified["accepted"][1]["publication_precision"], "date")
            self.assertEqual(verified["accepted"][0]["normalized_value"], "1.00")
            cap = {**market, "field": "market_cap", "source_label": "总市值", "value": "1.23", "unit": "亿元",
                   "normalized_value": "1"}
            normalized = verify_report_raw(database, {"symbol": symbol, "observations": [cap]},
                                           now=NOW, source="hithink")
            self.assertEqual(normalized["accepted"][0]["normalized_value"], "123000000.00")
            bad_observations = [
                {**market, "url": "https://example.org/quote"},
                {**official, "url": PUBLIC_SOURCE},
                {key: value for key, value in market.items() if key != "value"},
                {**market, "high": "99"},
                {**market, "unit": "元"},
            ]
            for observation in bad_observations:
                with self.subTest(observation=observation):
                    rejected = verify_report_raw(database, {"symbol": symbol, "observations": [observation]},
                                                 now=NOW, source="hithink", commit=True)
                    self.assertEqual(rejected["status"], "UNVERIFIED")
                    self.assertFalse(rejected["written"])
            flow = {"symbol": symbol, "trade_date": end.isoformat(), "session": "closed", "observed_at": observed,
                    "url": PUBLIC_SOURCE, "publisher": "eastmoney", "upstream": "eastmoney", "methodology": "分单净额",
                    "methodology_evidence": "离线样例口径", "data_at": observed, "unit": "元", "net": {"large": 123}}
            self.assertTrue(verify_moneyflow(database, {"symbol": symbol, "trade_date": end.isoformat(),
                                                        "observations": [flow]}, now=NOW, commit=True)["written"])
            archive_root = Path(folder) / "private"
            previous = end - timedelta(days=1)
            old_report = ("| 项目 | 内容 |\n| --- | --- |\n| 股票名称 | 离线样本 |\n| 股票代码 | 002938.SZ |\n"
                          "| 所属交易所 | 深圳证券交易所 |\n| 数据截止时间 | 2026-01-05 15:00 |\n"
                          "| 报告生成时间 | 2026-01-05 15:45 |\n\n### 7.1 支撑位及压力位\n\n"
                          "| 价位 | 数值 |\n| --- | --- |\n| P 当前收盘价 | 10元 |\n| S1 第一支撑位 | 9元 |\n"
                          "| R1 第一压力位 | 11元 |\n")
            archive = archive_packet_report(database, {"symbol": symbol, "source": "hithink", "data_date": previous,
                "quality_status": "A", "data_version": "fixture-data-version",
                "rules_fingerprint": report_protocol()["rules_fingerprint"], "payload": {
                    "markdown": old_report, "core_close": 10, "plan_levels": {},
                    "manifest": {"tracking": {"conclusion": "样例", "risk": "样例", "observation": "样例"}},
                }}, archive_root, clock=lambda: NOW - timedelta(days=1))
            collect_stock(database, symbol, previous, end, ("corporate-actions",), clock=service.clock, fetch=fetch)
            # Align database-generated acquisition times with the synthetic fixture clock.
            with database.connect() as con:
                con.execute("UPDATE research_evidence SET fetched_at = ? WHERE kind = ?", (NOW, RAW_KIND))
                con.execute("UPDATE quant_results SET calculated_at = ? WHERE source = 'web'", (NOW,))
                con.execute("INSERT INTO corporate_action_coverage VALUES (?, 'hithink', 'scope', ?, ?, ?, 'fixture')",
                            (symbol, previous, end, NOW))
            offline = MarketService(database, mode="offline", clock=lambda: NOW)
            offline_settings = Settings(history_years=1, private_archive_root=str(archive_root))
            tracking_path = Path(archive["tracking_file"])
            original_tracking = tracking_path.read_bytes()
            with mock.patch("stock_analysis.archive._atomic_write", side_effect=OSError("盘符暂时不可写")):
                refreshed = prepare_agent(offline, symbol, settings=offline_settings)
            self.assertTrue(refreshed["history_tracking"]["issues"])
            self.assertEqual(tracking_path.read_bytes(), original_tracking)
            self.assertNotEqual(refreshed["data_version"], item["data_version"])
            modules = refreshed["packet"]["analysis_modules"]
            self.assertEqual(modules["report_raw"]["facts"]["current.turnover_rate"]["value"], "1.00")
            self.assertEqual(modules["moneyflow"]["facts"]["net_1d_large"]["value"], "123")
            self.assertEqual(modules["report_raw"]["facts"]["announcement.2026-01-06.other.2026-001"]
                             ["inputs"][0]["publication_precision"], "date")
            verification = refreshed["packet"]["historical_verification"]
            self.assertEqual(verification["status"], "COMPLETE", verification)
            self.assertEqual(verification["events"][0]["levels"]["S1"]["status"], "HELD")
            self.assertEqual(verification["report"]["archive_id"], archive["archive_id"])
            durable = query_results(database, symbol, end, metric="history.plan_verification")
            linked = [row["result"] for row in durable if row["result"] is not None]
            self.assertEqual(len(linked), 1)
            self.assertEqual(linked[0]["report"]["sha256"], archive["markdown_hash"])
            with mock.patch("stock_analysis.automatic_research.evaluate_history_report", return_value={
                "status": "UNKNOWN", "reason": "本次没有新的验证结果",
            }):
                repaired = prepare_agent(offline, symbol, settings=offline_settings)
            self.assertEqual(repaired["history_tracking"], {"updated": 1, "issues": []})
            tracking = tracking_path.read_text(encoding="utf-8-sig")
            self.assertIn("S1 触及后守住", tracking)
            self.assertIn("R1 触及受阻", tracking)
            self.assertEqual(tracking.count("history-verification:"), 1)
            self.assertEqual(Path(archive["path"]).read_text(encoding="utf-8"), old_report)
            repeated = prepare_agent(offline, symbol, settings=offline_settings)
            self.assertEqual(repeated["history_tracking"], {"updated": 0, "issues": []})
            self.assertEqual(tracking_path.read_text(encoding="utf-8-sig"), tracking)
            rows = query_results(database, symbol, end, metric="history.plan_verification")
            self.assertEqual(sum(row["result"] is not None for row in rows), 1)
            self.assertEqual(price_level_stats(database, symbol)["levels"]["S1"]["HELD"], 1)
            self.assertFalse(report_readiness(refreshed, confirmed_gaps(item))["ready_for_report"])
            with database.connect_read_only() as con:
                for table in ("research_workflow_tasks", "research_workflow_events", "report_archives"):
                    self.assertEqual(con.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
                self.assertEqual(con.execute("SELECT count(*) FROM research_evidence WHERE kind='stock_research'")
                                 .fetchone()[0], 0)

    def test_retired_cli_actions_are_unavailable(self):
        parser = _parser()
        for arguments in (["analyze", "002938.SZ", "--legacy"], ["analyze", "--retry-analysis", "old"],
                          ["analyze", "--task-id", "old"], ["prepare-research", "002938.SZ", "--start", "2026-01-05"],
                          *[["workflow", action, "old"] for action in
                            ("start", "resume", "freeze-plan", "validate-report", "archive")]):
            with self.subTest(arguments=arguments), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                with self.assertRaises(SystemExit) as error:
                    parser.parse_args(arguments)
                self.assertEqual(error.exception.code, 2)
        self.assertEqual(parser.parse_args(["workflow", "packet", "old"]).workflow_action, "packet")
        self.assertTrue(parser.parse_args([
            "prepare-research", "002938.SZ", "--start", "2026-01-05", "--quant"]).quant)

    def test_v5_historical_records_are_readable_and_plans_can_be_verified(self):
        symbol, source = "002938.SZ", "hithink"
        original_day, next_day = date(2026, 1, 5), date(2026, 1, 6)
        frozen_at = NOW - timedelta(days=1)
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve() / "archives"
            database = MarketStorage(Path(folder) / "v5.duckdb")
            with duckdb.connect(str(database.path)) as con, database.transaction(con):
                con.execute(SCHEMA)
                migrate(con, target=5)
            old_input = {**packet()["packet"], "end": original_day.isoformat(),
                         "as_of": (frozen_at - timedelta(minutes=30)).isoformat(), "historical_research": {},
                         "history_coverage": {}, "analysis_modules": {}}
            old_input["data_quality"] = {**old_input["data_quality"], "allowed_sections": []}
            old_input["indicators"] = {**old_input["indicators"], "input_hash": "old-technical-input"}
            inputs = database.freeze_evidence("stock_research", symbol, source, original_day, "A", old_input)
            legs = {"support": {"price": 9}, "resistance": {"price": 11}}
            plan = database.freeze_evidence("stock_plan", symbol, source, original_day, "A",
                                            {"input_version": inputs["data_version"], "plan": legs})
            markdown = ("| 项目 | 内容 |\n| --- | --- |\n| 股票代码 | 002938.SZ |\n"
                        "| 数据截止时间 | 2026-01-05 15:00 |\n| 报告生成时间 | 2026-01-05 15:45 |\n")
            report = database.freeze_evidence("stock_report", symbol, source, original_day, "A", {
                "input_version": inputs["data_version"], "plan_version": plan["data_version"],
                "markdown": markdown, "plan_levels": legs, "core_close": 10,
                "manifest": {"tracking": {"conclusion": "旧报告", "risk": "样例", "observation": "样例"}}})
            archived = root / "SZ002938_离线样本" / "SZ002938_离线样本 2026-01-05.md"
            tracking = archived.with_name(TRACKING)
            archived.parent.mkdir(parents=True)
            _atomic_write(archived, markdown.encode(), replace=False)
            _atomic_write(tracking, _index_entry(report, archived).encode("utf-8-sig"), replace=False)
            with database.connect() as con:
                con.execute("UPDATE research_evidence SET fetched_at = ?", (frozen_at,))
                con.execute("""
                    INSERT INTO research_workflow_tasks
                        (task_id, definition, symbol, source, state, input_version, data_date, report_version)
                    VALUES ('historical', ?, ?, ?, 'COMPLETE', ?, ?, ?)
                """, (json.dumps({"policy_version": "3.0", "normative_refs": {}}), symbol, source,
                      inputs["data_version"], original_day, report["data_version"]))
                con.execute("""
                    INSERT INTO research_workflow_events (event_id, task_id, state)
                    VALUES (uuid(), 'historical', 'COMPLETE')
                """)
                con.execute("""
                    INSERT INTO report_archives (report_version, task_id, symbol, source, data_date, archive_root,
                                                 report_path, tracking_path, markdown_hash, visibility, state)
                    VALUES (?, 'historical', ?, ?, ?, ?, ?, ?, sha256(?), 'private', 'COMPLETE')
                """, (report["data_version"], symbol, source, original_day, str(root),
                      archived.relative_to(root).as_posix(), tracking.relative_to(root).as_posix(), markdown))
                con.execute("INSERT INTO corporate_action_coverage VALUES (?, ?, 'scope', ?, ?, ?, 'fixture')",
                            (symbol, source, original_day, next_day, NOW))
            service = MarketService(database, mode="offline", clock=lambda: NOW)
            self.assertEqual(workflow.status(database, "historical")["events"][0]["state"], "COMPLETE")
            self.assertEqual(workflow.packet(database, "historical")["data_version"], inputs["data_version"])
            self.assertEqual(workflow.evidence(database, "historical", "stock_report")["payload"]["markdown"], markdown)
            refs = history_refs(database, root, symbol, original_day, NOW)
            self.assertEqual(refs["reports"][0]["status"], "VERIFIED")
            with self.assertRaisesRegex(DataError, "需要 V6"):
                prepare_agent(service, symbol)
            collect_stock(database, symbol, original_day, next_day, ("calendar", "daily", "corporate-actions"),
                          clock=service.clock, fetch=market_fixture(original_day, next_day))
            args = SimpleNamespace(task_id="historical", workflow_action="verify-plan", plan_version=plan["data_version"],
                                   start=next_day, end=next_day, as_of=NOW)
            verified, code = workflow.dispatch(service, args, evaluation_windows=(1,))
            self.assertEqual(code, 0)
            self.assertEqual(verified["payload"]["matches"]["support"], [next_day.isoformat()])
            args.workflow_action = "evaluate-plan"
            evaluated, code = workflow.dispatch(service, args, evaluation_windows=(1,))
            self.assertEqual(code, 0, evaluated)
            self.assertEqual(evaluated["tracking"], "UPDATED")
            self.assertIn(evaluated["data_version"], tracking.read_text(encoding="utf-8-sig"))
            self.assertEqual(archived.read_text(encoding="utf-8"), markdown)
            self.assertEqual(workflow.status(database, "historical")["state"], "COMPLETE")
            with database.connect_read_only() as con:
                self.assertEqual(schema_version(con), 5)
                for table in ("research_workflow_tasks", "research_workflow_events", "report_archives"):
                    self.assertEqual(con.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 1)

    def test_v6_requires_explicit_migration_for_archiving(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            storage = MarketStorage(root / "v6.duckdb")
            with duckdb.connect(str(storage.path)) as con, storage.transaction(con):
                con.execute(SCHEMA)
                migrate(con, target=6)
            evidence = storage.freeze_evidence("test_observation", "002938.SZ", "web", date(2026, 1, 6),
                                               "VERIFIED", {"value": 123})
            item = packet("B")
            draft = offline_report(item).replace("0.0123万元", "N/A（离线样本缺项）")
            checks = confirmed_gaps(item)
            review = process_report(item, draft, now=NOW, checks=checks)
            self.assertTrue(review["valid"], review)
            result = process_report(item, draft, now=NOW, checks=checks, storage=storage,
                                    archive_root=root / "archive", reviewed=review["review_token"])
            self.assertEqual(result["state"], "ARCHIVE_FAILED")
            self.assertIn("需要 V7", result["issues"][0])
            self.assertEqual(list((root / "archive").rglob("*.md")), [])
            backup = root / "backup.duckdb"
            copyfile(storage.path, backup)
            with self.assertRaises(DataError):
                migrate_database(storage, backup=backup)
            history = migrate_database(storage, backup=backup, authorized=True)
            self.assertEqual(history[-1]["version"], 7)
            self.assertEqual(storage.read_evidence("test_observation", "002938.SZ", "web", date(2026, 1, 6),
                                                   evidence["data_version"]), evidence)
            with MarketStorage(backup).connect_read_only() as con:
                self.assertEqual(schema_version(con), 6)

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
        updated = confirmed_gaps(item)
        updated["resolutions"][0]["reason"] = "Updated observation"
        changed = process_report(item, "draft", now=NOW, checks=updated, archive_root="unused", reviewed=token)
        self.assertFalse(changed["valid"])
        changed_version = packet()
        changed_version["packet"]["note"] = "Updated input"
        changed_version["data_version"] = encode_evidence(changed_version["packet"])[0]
        changed = process_report(changed_version, "draft", now=NOW, checks=confirmed_gaps(changed_version),
                                 archive_root="unused", reviewed=token)
        self.assertFalse(changed["valid"])
        archive.assert_not_called()

        archive.side_effect = OSError("disk fault")
        failed = process_report(item, "draft", now=NOW, checks=checks, storage=mock.Mock(),
                                archive_root="unused", reviewed=token)
        self.assertEqual(failed["state"], "ARCHIVE_FAILED")
        self.assertFalse(failed["valid"])
        archive.side_effect = None
        archive.return_value = {"state": "COMPLETE"}
        completed = process_report(item, "draft", now=NOW, checks=checks, storage=mock.Mock(),
                                   archive_root="unused", reviewed=token)
        self.assertEqual(completed["state"], "COMPLETE")
        self.assertEqual(completed["data_version"], item["data_version"])
