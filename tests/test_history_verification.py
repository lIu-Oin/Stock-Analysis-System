import unittest
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from stock_analysis.evaluation import evaluate_history_report
from stock_analysis.models import MARKET_TZ


class HistoryVerificationTests(unittest.TestCase):
    def test_intervals_use_edges_for_close_crossing_and_overlap_for_touch(self):
        before = date(2026, 12, 1)
        after = date(2026, 12, 2)
        generated = datetime(2026, 12, 1, 16, tzinfo=MARKET_TZ)
        cutoff = datetime(2026, 12, 2, 16, tzinfo=MARKET_TZ)
        text = """### 10.1 支撑位及压力位

| 位置 | 价格 |
|---|---|
| P 当前收盘价 | 10 元 |
| S1 第一支撑位 | 8~9 元 |
| R1 第一压力位 | 11 至 12 元 |
"""
        service = MagicMock(source="fixture")
        service.plan_price_comparability.return_value = {"status": "COMPARABLE"}
        with TemporaryDirectory() as directory:
            report = Path(directory) / "prior.md"
            report.write_text(text, encoding="utf-8")
            references = {directory: {"reports": [{
                "date": before, "generated_at": generated, "path": report.name,
                "sha256": sha256(report.read_bytes()).hexdigest(), "status": "VERIFIED",
            }]}}
            bars = [{"trade_date": after, "low": 8.5, "high": 13, "close": 12.5}]
            with (
                patch("stock_analysis.evaluation.daily_quality", return_value=({"formal_ready": True}, bars)),
                patch("stock_analysis.evaluation._original_tolerance", return_value=0.25),
            ):
                result = evaluate_history_report(service, "002938.SZ", references, after, cutoff)
        self.assertEqual(result["status"], "COMPLETE")
        event = result["events"][0]
        self.assertEqual(event["levels"]["S1"], {"touched": True, "close_crossed": False, "status": "HELD"})
        self.assertEqual(event["levels"]["R1"], {"touched": True, "close_crossed": True, "status": "INVALIDATED"})
        self.assertEqual(event["scenario"], "strong")
        self.assertEqual(event["original_close_change_pct"], 25)
