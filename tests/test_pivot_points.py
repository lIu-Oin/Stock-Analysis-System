import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from stock_analysis.pivot_points import METRIC, calculate_pivots, cross_checks
from stock_analysis.quant_results import persist_results, query_results, research_pivots
from stock_analysis.storage import MarketStorage


class TraditionalPivotTests(unittest.TestCase):
    day = "2026-12-02"
    bar = {"trade_date": day, "adjust": "none", "high": 54.55, "low": 52.20, "close": 52.98}

    def test_verified_prices_and_full_precision_distance(self):
        result = calculate_pivots(self.bar, self.day)
        expected = {"P": 53.24, "S1": 51.94, "S2": 50.89, "S3": 49.59,
                    "R1": 54.29, "R2": 55.59, "R3": 56.64}
        for label, value in expected.items():
            self.assertEqual(round(result["levels"][label]["price"], 2), value)
        self.assertAlmostEqual(result["levels"]["R3"]["distance_pct"], 6.9019755883)
        self.assertEqual(result["close_vs_pivot"], "下方")
        self.assertTrue(all(level["reachability"] == "待核实" for level in result["levels"].values()))
        auxiliary = cross_checks(result, {}, [])
        self.assertIsNone(auxiliary["moving_averages"]["MA60"]["price"])
        self.assertIsNone(auxiliary["s1_near_low"])

    def test_zero_range_boundaries_and_close_at_daily_low(self):
        flat = {**self.bar, "high": 10, "low": 10, "close": 10}
        result = calculate_pivots(flat, self.day, next_session_limits=(10, 11))
        self.assertTrue(result["zero_spread"])
        self.assertIsNone(result["close_range_position"])
        self.assertTrue(all(level["reachability"] == "位于涨跌停边界"
                            for level in result["levels"].values()))
        result = calculate_pivots({**self.bar, "close": 52.20}, self.day,
                                  next_session_limits=(50, 54))
        self.assertLess(result["levels"]["S1"]["distance_pct"], 0)
        self.assertGreater(result["levels"]["R1"]["distance_pct"], 0)
        self.assertEqual(result["levels"]["R3"]["reachability"], "超出涨跌停范围")

    def test_wrong_date_adjustment_and_prices(self):
        for changes in ({"trade_date": "2026-12-01"}, {"adjust": "forward"}, {"close": 60},
                        {"high": float("inf")}, {"low": None}):
            with self.subTest(changes=changes):
                result = calculate_pivots({**self.bar, **changes}, self.day)
                self.assertIn("reason", result)
                self.assertTrue(all(level is None for level in result["levels"].values()))

    def test_same_day_reuse_and_revision(self):
        day = date.fromisoformat(self.day)
        payload = {"security": {"symbol": "002938.SZ"}, "source": "fixture", "end": day,
                   "data_quality": {"grade": "C"}, "analysis_modules": {}, "analysis_version": "1",
                   "target_daily": dict(self.bar)}
        with TemporaryDirectory() as directory:
            storage = MarketStorage(Path(directory) / "quant.duckdb")
            storage.initialize()
            payload["traditional_pivots"] = first = research_pivots(storage, payload)
            persist_results(storage, payload)
            with patch("stock_analysis.quant_results.calculate_pivots", side_effect=AssertionError):
                payload["quote"] = {"close": 48}
                self.assertEqual(research_pivots(storage, payload), payload["traditional_pivots"])
                persist_results(storage, payload)
            self.assertEqual(len(query_results(storage, "002938.SZ", day, metric=METRIC)), 1)
            payload["target_daily"]["high"] = 54.65
            payload["traditional_pivots"] = research_pivots(storage, payload)
            self.assertNotEqual(payload["traditional_pivots"]["levels"], first["levels"])
            persist_results(storage, payload)
            self.assertEqual(len(query_results(storage, "002938.SZ", day, metric=METRIC)), 2)
