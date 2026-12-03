import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from stock_analysis.pivot_points import METRIC, pivot_reference
from stock_analysis.quant_results import persist_results, query_results, research_pivot_reference
from stock_analysis.storage import MarketStorage


class PivotReferenceTests(unittest.TestCase):
    day = date(2026, 12, 2)
    bar = {"trade_date": day, "adjust": "none", "high": 54.55, "low": 52.20, "close": 52.98}

    def test_reference_matches_confirmed_band_without_changing_it(self):
        level = {"price": 54.15, "range": [54.00, 54.25], "score": 71}
        structure = {"levels": {"R1": level, "S1": None}, "cluster_width": 0.10}
        result, reason = pivot_reference(self.bar, self.day, structure)
        prices = {item["label"]: round(item["price"], 2) for item in result["reference_candidates"]}
        self.assertEqual(prices, {"P": 53.24, "S1": 51.94, "S2": 50.89, "S3": 49.59,
                                  "R1": 54.29, "R2": 55.59, "R3": 56.64})
        self.assertIsNone(reason)
        self.assertEqual(list(result["matches"]), ["R1"])
        self.assertAlmostEqual(result["matches"]["R1"][0]["gap_to_band"], 0.0366666667)
        self.assertEqual(structure["levels"], {"R1": {"price": 54.15, "range": [54.00, 54.25],
                                                      "score": 71}, "S1": None})
        self.assertIsNone(pivot_reference({**self.bar, "adjust": "forward"}, self.day, structure)[0])
        self.assertEqual(pivot_reference(self.bar, self.day, {"levels": {"S1": None}})[0]["matches"], {})

    def test_persists_once_and_reuses_same_input(self):
        payload = {
            "security": {"symbol": "002938.SZ"}, "source": "fixture", "end": self.day,
            "data_quality": {"grade": "B"}, "analysis_modules": {}, "analysis_version": "1",
            "history_coverage": {}, "target_daily": self.bar,
            "indicators": {"input_hash": "sample", "calculation_version": "1",
                           "input_start": self.day, "weekly": {"end_date": None}, "excluded_weeks": []},
            "price_levels": {"version": "1.3.3", "levels": {}},
        }
        with TemporaryDirectory() as folder:
            storage = MarketStorage(Path(folder) / "test.duckdb")
            storage.initialize()
            for _ in range(2):
                fact = research_pivot_reference(storage, payload)
                payload["analysis_modules"]["pivot_reference"] = {"facts": {"candidates": fact}}
                persist_results(storage, {**payload, "price_levels": None})
            rows = query_results(storage, "002938.SZ", self.day, metric=METRIC)
            self.assertEqual(len(rows), 1)
            self.assertEqual(len(rows[0]["result"]["reference_candidates"]), 7)
