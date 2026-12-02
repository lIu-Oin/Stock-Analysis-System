import unittest
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from stock_analysis.models import MARKET_TZ
from stock_analysis.storage import MarketStorage
from stock_analysis.web_moneyflow import BANDS, stored_moneyflow, verify_moneyflow


class WebMoneyflowTests(unittest.TestCase):
    def test_fallback_is_stored_only_after_independent_agreement(self):
        day = date(2020, 1, 2)
        now = datetime.now(MARKET_TZ)
        row = {
            "symbol": "002709.SZ", "trade_date": day.isoformat(), "session": "closed",
            "observed_at": "2020-01-02T17:00:00+08:00",
            "methodology": "fixture", "methodology_evidence": "fixture",
            "publisher": "eastmoney", "upstream": "choice",
            "url": "https://data.eastmoney.com/zjlx/002709.html",
            "unit": "万元", "net": dict.fromkeys(BANDS, "1"),
        }
        other = {
            **row, "publisher": "sina", "url": "https://finance.sina.com.cn/",
            "unit": "元", "net": dict.fromkeys(BANDS, "10000"),
        }
        payload = {
            "symbol": row["symbol"], "trade_date": day.isoformat(),
            "checked_publishers": ["eastmoney", "10jqka", "sina"],
            "observations": [row, other],
        }
        with TemporaryDirectory() as folder:
            storage = MarketStorage(Path(folder) / "test.duckdb")
            storage.initialize()
            self.assertFalse(verify_moneyflow(storage, payload, now=now, commit=True)["written"])
            self.assertEqual(stored_moneyflow(storage, row["symbol"], day, [day], now)["facts"], {})
            other["upstream"] = "sina"
            self.assertTrue(verify_moneyflow(storage, payload, now=now, commit=True)["written"])
            facts = stored_moneyflow(storage, row["symbol"], day, [day], datetime.now(MARKET_TZ))["facts"]
            self.assertEqual(facts["net_1d_large"]["value"], "10000")
            self.assertNotIn("net_3d_large", facts)

    def test_primary_pair_wins_and_conflicting_primary_rows_are_not_written(self):
        now = datetime.now(MARKET_TZ)
        row = {
            "symbol": "002709.SZ", "trade_date": "2020-01-02", "session": "closed",
            "observed_at": "2020-01-02T17:00:00+08:00", "methodology": "fixture",
            "methodology_evidence": "fixture", "publisher": "eastmoney", "upstream": "choice",
            "url": "https://data.eastmoney.com/zjlx/002709.html",
            "unit": "元", "net": dict.fromkeys(BANDS, "0"),
        }
        other = {**row, "publisher": "10jqka", "upstream": "10jqka",
                 "url": "https://stockpage.10jqka.com.cn/002709/funds/"}
        fallback = {**row, "publisher": "sina", "upstream": "sina",
                    "url": "https://finance.sina.com.cn/"}
        payload = {
            "symbol": row["symbol"], "trade_date": row["trade_date"],
            "checked_publishers": ["eastmoney", "10jqka", "sina"],
            "observations": [row, other, fallback],
        }
        result = verify_moneyflow(None, payload, now=now)
        self.assertEqual(len(result["observations"]), 2)
        other["net"] = dict.fromkeys(BANDS, "1")
        result = verify_moneyflow(None, payload, now=now, commit=True)
        self.assertEqual(result["status"], "UNVERIFIED")
        self.assertFalse(result["written"])
