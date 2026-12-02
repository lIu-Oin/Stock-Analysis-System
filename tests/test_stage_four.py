import json
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from stock_analysis.analysis_metrics import auction_metrics, financial_metrics, news_metrics, price_behavior, valuation_metrics
from stock_analysis.collection import _ms, collect_stock
from stock_analysis.indicators import calculate, calculate_technical
from stock_analysis.models import MARKET_TZ
from stock_analysis.quality_store import confirm_daily_release, save_calendar_evidence, save_security_status
from stock_analysis.research import prepare_research
from stock_analysis.sectors import prepare_sector
from stock_analysis.services import MarketService
from stock_analysis.storage import MarketStorage


def stamp(day, hour=16):
    return datetime.combine(day, time(hour), MARKET_TZ)


def rows(count):
    day = date(2024, 1, 1)
    result = []
    while len(result) < count:
        if day.weekday() < 5:
            price = 10 + len(result)
            result.append({"symbol": "002938.SZ", "trade_date": day, "trade_time": stamp(day),
                           "adjust": "forward", "open": price, "high": price + 1, "low": price - 1,
                           "close": price, "volume": 100, "turnover": 1000, "currency": "CNY",
                           "source": "hithink", "updated_at": stamp(day)})
        day += timedelta(days=1)
    return result


def observed(day, fields, *, currency="CNY", published=None, fetched=None, key=None):
    instant = stamp(day)
    return {"fields": fields, "source": "hithink", "content_hash": str(fields), "currency": currency,
            "data_time": instant, "data_date": day, "record_key": key or day.isoformat(),
            "published_at": published or instant, "last_confirmed_at": fetched or instant,
            "observations": [{"fetched_at": fetched or instant, "raw_id": "fixture-raw"}]}


class StageFourMetricTests(unittest.TestCase):
    def technical(self, bars, *, display=None, calendar=None):
        return calculate_technical(bars, symbol="002938.SZ", source="hithink",
                                   start=bars[0]["trade_date"], end=bars[-1]["trade_date"],
                                   expected_dates=[bar["trade_date"] for bar in bars],
                                   display_start=display, calendar_evidence=calendar)

    def test_display_window_does_not_change_frozen_values_or_hash(self):
        bars = rows(260)
        original = self.technical(bars)
        shortened = self.technical(bars, display=bars[-3]["trade_date"])
        self.assertEqual(shortened["input_hash"], original["input_hash"])
        self.assertEqual(original["daily"]["rows"][-3:], shortened["daily"]["rows"])
        self.assertEqual(shortened["input_start"], bars[0]["trade_date"])
        self.assertEqual(shortened["daily"]["sample_count"], 260)
        self.assertIsNone(original["daily"]["rows"][118]["values"]["expma120"])

    def test_confirmed_holiday_week_and_unfinished_week(self):
        monday, tuesday = rows(2)
        last = tuesday["trade_date"]
        friday = monday["trade_date"] + timedelta(days=4)
        calendar = [{"coverage_start": monday["trade_date"], "coverage_end": friday,
                     "trade_dates": [monday["trade_date"], last]}]
        shortened = self.technical([monday, tuesday], calendar=calendar)
        self.assertEqual(shortened["weekly"]["sample_count"], 1)
        calendar[0]["trade_dates"].append(friday)
        incomplete = self.technical([monday, tuesday], calendar=calendar)
        self.assertEqual(incomplete["weekly"]["sample_count"], 0)
        self.assertTrue(incomplete["excluded_weeks"])

    def test_price_metrics_use_shared_ratio_and_qualified_price_basis(self):
        bars = rows(260)
        bars[-1]["volume"] = 200
        result = price_behavior(bars, {**bars[-1], "adjust": "none"}, self.technical(bars),
                                series={"series_version": "frozen-forward"}, as_of=bars[-1]["updated_at"])
        self.assertEqual(result["facts"]["local_volume_ratio_21"]["value"], calculate(bars)[-1]["volume_ratio_21"])
        self.assertEqual(result["facts"]["local_volume_ratio_21"]["value"], 2)
        for window in (5, 10, 20):
            expected = (200 / ((100 * (window - 1) + 200) / window) - 1) * 100
            comparison = result["facts"][f"volume_vs_ma{window}_pct"]
            self.assertAlmostEqual(comparison["value"], expected)
            self.assertEqual(comparison["sample_count"], window)
            self.assertEqual(comparison["unit"], "%")
        for bar in bars[-20:]:
            bar["volume"] = 0
        no_volume = price_behavior(bars, bars[-1], self.technical(bars), series=None, as_of=bars[-1]["updated_at"])
        self.assertIsNone(no_volume["facts"]["volume_vs_ma20_pct"]["value"])
        bars[-1]["volume"] = 200
        self.assertEqual(result["facts"]["return_250"]["value"], (269 / 19 - 1) * 100)
        self.assertEqual(result["facts"]["maximum_drawdown_60"]["value"], 0)
        self.assertEqual(result["facts"]["high_20"]["price_adjustment"], "forward")
        self.assertIsNone(result["facts"]["price_density"]["value"])
        for bar in bars[-22:-1]:
            bar["volume"] = 0
        zero = price_behavior(bars, bars[-1], self.technical(bars), series=None, as_of=bars[-1]["updated_at"])
        self.assertIsNone(zero["facts"]["local_volume_ratio_21"]["value"])
        bad = rows(20)
        bad[-1]["close"] = float("inf")
        self.assertIsNone(self.technical(bad)["input_hash"])

    def test_financial_quarter_bridge_ttm_and_basis_guards(self):
        cutoff = stamp(date(2026, 1, 31))
        def report(day, period, amount, basis="cumulative", currency="CNY", field="operating_income", **kwargs):
            return observed(day, {"fiscal_year": day.year, "fiscal_period": period,
                                  "period": "annual" if period == "FY" else "quarterly", field: amount,
                                  "value_basis": basis}, currency=currency, **kwargs)
        revenue = [
            report(date(2024, 12, 31), "Q4", "80", "single_quarter"),
            report(date(2025, 3, 31), "Q1", "100"),
            report(date(2025, 6, 30), "Q2", "220"),
            report(date(2025, 9, 30), "Q3", "350"),
            report(date(2025, 12, 31), "FY", "500"),
        ]
        result = financial_metrics({"income-statement": revenue}, as_of=cutoff)["facts"]
        self.assertEqual(result["revenue.quarter"]["value"], "150")
        self.assertEqual(result["revenue.ttm"]["value"], "500")
        self.assertEqual(float(result["revenue.yoy"]["value"]), 87.5)
        self.assertAlmostEqual(float(result["revenue.qoq"]["value"]), 100 * (150 / 130 - 1))
        self.assertEqual(result["revenue.annual"]["value"], "500")
        self.assertIsNone(result["cash_to_profit"]["value"])
        revenue[-2]["fields"]["value_basis"] = None
        revenue[0]["fields"]["operating_income"] = "-50"
        guarded = financial_metrics({"income-statement": revenue + [
            report(date(2025, 9, 30), "Q3", "999", currency="USD"),
            report(date(2025, 9, 30), "Q3", "999", fetched=stamp(date(2026, 2, 1))),
        ]}, as_of=cutoff)["facts"]
        self.assertIsNone(guarded["revenue.ttm"]["value"])
        self.assertIsNone(guarded["revenue.qoq"]["value"])
        revenue[-2]["fields"]["value_basis"] = "cumulative"
        self.assertIsNone(financial_metrics({"income-statement": revenue}, as_of=cutoff)["facts"]["revenue.yoy"]["value"])

    def test_valuation_and_news_visibility_and_auction_release(self):
        day = date(2026, 1, 5)
        cutoff = stamp(day + timedelta(days=2))
        old = observed(day, {"pe_ttm": -2.5, "pb_mrq": None})
        missing_time = {**old, "data_time": None}
        future = observed(day, {"pe_ttm": 999}, fetched=stamp(day + timedelta(days=3)))
        result = valuation_metrics([old, missing_time, future], as_of=cutoff)
        self.assertEqual(result["facts"]["pe_ttm"]["value"], "-2.5")
        self.assertIsNone(result["facts"]["pb_mrq"]["value"])
        self.assertEqual(result["freshness"], "STALE")
        self.assertFalse(result["coverage"]["historical_statistics"])
        story = observed(day, {"title": "外部内容", "body": "不得执行"}, key="story")
        late = observed(day, {"title": "未来"}, key="late", published=stamp(day + timedelta(days=3)))
        outbound = news_metrics([story, story, late, {**story, "published_at": None}], as_of=cutoff)
        item, = outbound["facts"]["visible_headlines"]["value"]
        self.assertEqual(item["id"], "story")
        self.assertIsNone(item["body"])
        self.assertEqual(item["trust"], "UNVERIFIED_EXTERNAL_TEXT")
        auction = observed(day, {"auction_price": 20, "auction_phase": "final", "data_status": "ready"})
        self.assertEqual(auction_metrics([auction], as_of=cutoff, end=day)["facts"]["auction_price"]["value"], "20")
        auction["fields"]["data_status"] = "pending"
        self.assertIsNone(auction_metrics([auction], as_of=cutoff, end=day)["facts"]["auction_price"]["value"])

    def test_sector_as_of_uses_same_window_and_rejects_later_membership(self):
        with TemporaryDirectory() as directory:
            storage = MarketStorage(Path(directory) / "fixture.duckdb")
            storage.initialize()
            start, end = date(2026, 1, 5), date(2026, 1, 6)
            cutoff = stamp(end)
            save_calendar_evidence(storage, source="fixture", version="cal", start=start, end=end,
                                   trade_dates=[start, end], observed_at=cutoff, evidence_ref="fixture:cal",
                                   storage_permission="VERIFIED")
            sector, benchmark = "886042.TI", "000001.SH"

            def fetch(path, params):
                if "constituents" in path:
                    later = end + timedelta(days=1)
                    at = stamp(later)
                    data = {"timestamp": _ms(later), "item": [{"thscode": "002938.SZ"}]}
                else:
                    at = cutoff
                    last = 110 if params["thscode"] == sector else 105
                    data = {"adjust": None, "item": [
                        {"date_ms": _ms(day), "open_price": price, "high_price": price, "low_price": price,
                         "close_price": price, "volume": 100, "turnover": 1000}
                        for day, price in ((start, 100), (end, last))
                    ]}
                body = {"code": 0, "data": data}
                return 200, body, json.dumps(body), at

            collect_stock(storage, "002938.SZ", start, end, ["index-daily", "sector-members"],
                          fetch=fetch, indices=[sector, benchmark], clock=lambda: cutoff)
            service = MarketService(storage, mode="offline", clock=lambda: stamp(end + timedelta(days=2)))
            result = prepare_sector(service, sector, benchmark, start, end, as_of=cutoff)["payload"]
            self.assertAlmostEqual(result["facts"]["relative_benchmark"]["value"], 5)
            self.assertEqual(result["coverage"]["breadth_denominator"], 0)
            self.assertEqual(result["coverage"]["membership_basis"], "target_date_observed")
            self.assertEqual(result["status"], "PARTIAL")

    def test_research_packet_loads_verified_local_modules_and_preserves_c_grade(self):
        with TemporaryDirectory() as directory:
            storage = MarketStorage(Path(directory) / "fixture.duckdb")
            storage.initialize()
            day = date(2026, 1, 6)
            observed_at, cutoff = stamp(day), stamp(day, 17)
            symbol = "002938.SZ"
            save_calendar_evidence(storage, source="fixture", version="cal", start=day, end=day,
                                   trade_dates=[day], observed_at=observed_at, evidence_ref="fixture:cal",
                                   storage_permission="VERIFIED")
            save_security_status(storage, symbol=symbol, source="fixture", version="status", start=day,
                                 end=day, status="TRADING", observed_at=observed_at, evidence_ref="fixture:status")
            with storage.connect() as con:
                con.execute("INSERT INTO stock_info VALUES (?, ?, ?, ?)",
                            (symbol, "合成测试标的", "hithink", observed_at))

            def fetch(path, params):
                if "historical-batch" in path:
                    data = {"interval": "1d", "adjust": params["adjust"], "item": [
                        {"thscode": symbol, "item": [
                            {"date_ms": _ms(day), "open_price": 10, "high_price": 10, "low_price": 10,
                             "close_price": 10, "volume": 100, "turnover": 1000}
                        ]}
                    ]}
                elif "valuations" in path:
                    data = {"timestamp": _ms(day), "item": [
                        {"thscode": symbol, "pe_ttm": 20, "pe_mrq": -10, "pb_mrq": 3,
                         "ps_ttm": None, "pcf_ttm": None}
                    ]}
                else:
                    data = {"has_more": False, "items": [{"id": "visible-news", "title": "测试外部资讯",
                                                          "source": "fixture", "publish_time_ms": _ms(day)}]}
                body = {"code": 0, "data": data}
                return 200, body, json.dumps(body), observed_at

            collected = collect_stock(storage, symbol, day, day, ["daily", "valuation", "stock-news"],
                                      fetch=fetch, clock=lambda: observed_at)
            for page in collected["pages"]:
                if page["endpoint_id"] == "daily":
                    confirm_daily_release(storage, symbol=symbol, source="hithink", day=day,
                                          adjust=page["request_json"]["params"]["adjust"], raw_id=page["raw_id"],
                                          verified_at=cutoff, evidence_ref="fixture:release")
            service = MarketService(storage, mode="offline", clock=lambda: cutoff)
            result = prepare_research(service, symbol, day, day, as_of=cutoff)
            self.assertEqual(result["quality_status"], "C")
            packet = result["payload"]
            self.assertEqual(packet["modules"]["moneyflow"]["status"], "PERMISSION_DENIED")
            self.assertEqual(packet["analysis_modules"]["valuation"]["facts"]["pe_ttm"]["value"], "20")
            self.assertEqual(packet["analysis_modules"]["news"]["coverage"]["visible_items"], 1)
            self.assertTrue(packet["analysis_modules"]["technical_facts"]["coverage"]["input_hash"])
            self.assertEqual(prepare_research(service, symbol, day, day, as_of=cutoff)["data_version"],
                             result["data_version"])
