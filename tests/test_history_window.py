import unittest
from datetime import date, datetime, timezone
from unittest.mock import Mock, patch

from stock_analysis.services import MarketService


class HistoryWindowTests(unittest.TestCase):
    def test_earlier_bars_extend_technical_sample_only_for_same_response(self):
        start = date(2023, 12, 4)
        usable = date(2025, 12, 2)
        end = date(2026, 12, 2)
        cutoff = datetime(2026, 12, 2, 14, tzinfo=timezone.utc)
        evidence = [{"coverage_start": usable}]
        series = {"run_id": "original", "request_windows": [{"start": start}],
                  "consistency": "SINGLE_RESPONSE", "observation_raw_ids": ["raw"]}
        prefix = {"trade_date": start, "volume": 100, "turnover": 1000}
        current = {"trade_date": end, "volume": 100, "turnover": 1000}
        service = MarketService(Mock(), mode="offline")
        for same_response in (True, False):
            with self.subTest(same_response=same_response):
                too_long = {"start": start, "series": series, "coverage_status": "SOURCE_LIMITED",
                            "formal_ready": False, "calendar_evidence": evidence}
                covered = {"start": usable, "series": {
                    **series, "observation_raw_ids": ["raw" if same_response else "different"],
                }, "coverage_status": "COMPLETE", "formal_ready": True}
                with patch("stock_analysis.services.daily_quality", side_effect=[
                    (too_long, [prefix, current]), (covered, [current]),
                ]), patch("stock_analysis.services.calendar_quality",
                           return_value={"status": "COMPLETE", "evidence": evidence}):
                    history, bars = service._indicator_window(
                        Mock(), "002185.SZ", start, end, cutoff, allow_shorter_history=True,
                    )
                self.assertEqual(history["start"], usable)
                self.assertEqual("technical_sample" in history, same_response)
                self.assertEqual(bars, [prefix, current] if same_response else [current])

    def test_shorter_window_retains_gate_and_reuses_original_response(self):
        start = date(2023, 12, 2)
        usable = date(2025, 12, 2)
        end = date(2026, 12, 2)
        cutoff = datetime(2026, 12, 2, 14, tzinfo=timezone.utc)
        evidence = [{"coverage_start": usable}]
        series = {"run_id": "original", "request_windows": [{"start": start}]}
        too_long = {"start": start, "series": series, "coverage_status": "SOURCE_LIMITED",
                    "formal_ready": False, "calendar_evidence": evidence}
        covered = {"start": usable, "series": series, "coverage_status": "COMPLETE",
                   "formal_ready": True, "calendar_evidence": evidence}
        service = MarketService(Mock(), mode="offline")
        with patch("stock_analysis.services.daily_quality", side_effect=[
            (too_long, []), (covered, ["usable bars"]),
        ]) as quality, patch("stock_analysis.services.calendar_quality",
                            return_value={"status": "COMPLETE", "evidence": evidence}):
            history, bars = service._indicator_window(
                Mock(), "002185.SZ", start, end, cutoff,
                api_confirmation=True, allow_shorter_history=True,
            )
        self.assertEqual(quality.call_count, 2)
        self.assertEqual(history["start"], usable)
        self.assertEqual(history["requested_start"], start)
        self.assertEqual(bars, ["usable bars"])
