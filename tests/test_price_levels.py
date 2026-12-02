import unittest
from datetime import date, timedelta

from stock_analysis.price_levels import _zone_evidence, calculate_levels
from stock_analysis.report_validation import _check_number


class PriceLevelTests(unittest.TestCase):
    def test_distance_percent_requires_both_correct_edges(self):
        fact = {"value": -1.6, "unit": "%", "range": [-1.8, -1.4], "require_range": True}
        self.assertTrue(_check_number("-1.80% 至 -1.40%", fact))
        self.assertFalse(_check_number("-1.40% 至 -1.80%", fact))
        self.assertFalse(_check_number("-1.60%", fact))

    def test_comparison_merges_window_labels_and_requires_price_agreement(self):
        start = date(2025, 1, 1)
        bars = [{"trade_date": start + timedelta(days=i), "open": 11, "close": 11,
                 "high": 12, "low": 9 if i == 248 else 10, "volume": 100}
                for i in range(250)]
        indicators = {"daily": {"rows": [{"values": {
            "atr14": 1, "expma12": 10, "expma50": 11, "boll_lower": None, "boll_upper": None,
        }}]}, "weekly": {"rows": []}}
        result = calculate_levels(bars, bars[-1], indicators)
        anchors = [item for item in result["candidates"] if item["date"] == bars[-2]["trade_date"]
                   and item["price"] == 9]
        self.assertEqual(len(anchors), 1)
        self.assertTrue({"5日极值", "10日极值", "20日极值", "250日极值"} <= set(anchors[0]["sources"]))
        invalid = calculate_levels(bars, {**bars[-1], "high": 15}, indicators)
        self.assertTrue(all(value is None for value in invalid["levels"].values()))

    def test_break_requires_separate_reclaim_and_retest(self):
        start = date(2026, 1, 1)
        prices = [(9.9, 11.5, 11.2), (9.8, 10.2, 9.1), (9.1, 11.5, 11.2),
                  (10.7, 11.5, 11.3), (10.8, 11.6, 11.4), (11.8, 12, 11.9), (10.9, 11.6, 11.4)]
        bars = [{"trade_date": start + timedelta(days=i), "low": low, "high": high, "close": close}
                for i, (low, high, close) in enumerate(prices)]
        for count, expected in ((1, "confirmed"), (2, "failed"), (3, "pending"), (7, "confirmed")):
            status, tests, confirmed, _, _ = _zone_evidence(
                bars[:count], start, (10, 11), "S", 1, 0.1, 0.5,
            )
            self.assertEqual(status, expected)
        self.assertEqual([row["trade_date"] for row in tests], [start + timedelta(days=i) for i in (3, 6)])
        self.assertEqual(confirmed, bars[-1]["trade_date"])

    def test_breakout_retest_and_volume_reversal_are_candidates(self):
        start = date(2026, 1, 1)
        rows = [{"trade_date": start + timedelta(days=index), "open": 10, "high": 11, "low": 9,
                 "close": 10, "volume": 100} for index in range(21)]
        rows += [
            {"trade_date": start + timedelta(days=21), "open": 10, "high": 13, "low": 8.9,
             "close": 12, "volume": 300},
            {"trade_date": start + timedelta(days=22), "open": 12, "high": 12, "low": 11,
             "close": 11.8, "volume": 100},
        ]
        indicators = {"daily": {"rows": [{"values": {"atr14": 1, "expma12": None,
                      "expma50": None, "boll_lower": None, "boll_upper": None}}]},
                      "weekly": {"rows": []}}
        result = calculate_levels(rows, rows[-1], indicators)
        candidates = {(source, item["date"], item["price"]) for item in result["candidates"]
                      for source in item["sources"]}
        self.assertIn(("历史放量向上反转", rows[-2]["trade_date"], 8.9), candidates)
        self.assertIn(("向上突破后回踩", rows[-1]["trade_date"], 11), candidates)
