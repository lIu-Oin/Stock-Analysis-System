import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from stock_analysis.quant_results import (
    persist_results, query_results, research_price_levels, technical_series_cache,
)
from stock_analysis.storage import MarketStorage


class QuantResultsTests(unittest.TestCase):
    def test_technical_series_reuses_inputs_and_recalculates_revision(self):
        day = date(2026, 12, 1)
        with TemporaryDirectory() as directory:
            storage = MarketStorage(Path(directory) / "quant.duckdb")
            storage.initialize()
            bars = [{"trade_date": day, "close": 20}]

            def calculate(rows):
                return [{"values": {"close": rows[0]["close"]}, "na_reasons": {}, "sample_count": 1}]

            args = (storage, "002938.SZ", "fixture", "daily", bars, {}, "1")
            first = technical_series_cache(*args, calculate)
            self.assertEqual(technical_series_cache(*args, None), first)
            bars[0]["close"] = 21
            revised = technical_series_cache(*args, calculate)
            self.assertEqual(revised[0]["values"]["close"], 21)
            self.assertEqual(len(query_results(storage, "002938.SZ", day, metric="technical_series.tail")), 2)

    def test_price_structure_reuse_and_revised_input(self):
        day = date(2026, 12, 1)
        with TemporaryDirectory() as directory:
            storage = MarketStorage(Path(directory) / "quant.duckdb")
            storage.initialize()
            indicators = {"input_hash": "initial", "input_start": day, "calculation_version": "1",
                          "weekly": {"end_date": None}, "excluded_weeks": [],
                          "daily": {"rows": []}}
            payload = {"security": {"symbol": "002938.SZ"}, "source": "fixture", "end": day,
                       "data_quality": {"grade": "C"}, "analysis_modules": {}, "analysis_version": "1",
                       "history_coverage": {}, "indicators": indicators,
                       "target_daily": {"trade_date": day, "close": 20}}
            payload["price_levels"] = research_price_levels(storage, payload, [], indicators)
            persist_results(storage, payload)
            with patch("stock_analysis.quant_results.calculate_levels", side_effect=AssertionError):
                self.assertEqual(research_price_levels(storage, payload, [], indicators),
                                 payload["price_levels"])
            persist_results(storage, payload)
            self.assertEqual(len(query_results(storage, "002938.SZ", day)), 1)
            indicators["input_hash"] = "revised"
            payload["price_levels"] = research_price_levels(storage, payload, [], indicators)
            persist_results(storage, payload)
            results = query_results(storage, "002938.SZ", day, metric="price_levels.structure")
            self.assertEqual(len(results), 2)
            self.assertEqual(set(results[0]["result"]["missing"]), {"S1", "S2", "S3", "R1", "R2", "R3"})
