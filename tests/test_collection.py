import json
import shutil
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import duckdb

from stock_analysis.collection import collect_stock, five_year_start, migrate_database, read_collected
from stock_analysis.migrations import SCHEMA_VERSION, migrate
from stock_analysis.models import DataError, ProviderError
from stock_analysis.providers.raw_hithink import fetch_raw
from stock_analysis.storage import MarketStorage, SCHEMA


class CollectionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.storage = MarketStorage(Path(temp.name) / "isolated.duckdb")
        self.symbol = "002938.SZ"
        self.end = date(2025, 12, 31)

    def _legacy_v1(self):
        with duckdb.connect(str(self.storage.path)) as con, self.storage.transaction(con):
            con.execute(SCHEMA)
            migrate(con, target=1)

    def _upgrade(self):
        backup = self.storage.path.with_name("before.duckdb")
        shutil.copyfile(self.storage.path, backup)
        return migrate_database(self.storage, backup=backup, authorized=True)

    def test_upgrade_preserves_existing_evidence_and_is_repeatable(self):
        self._legacy_v1()
        first = self.storage.freeze_evidence("fixture", self.symbol, "hithink", self.end, "B", {"value": 7})
        versions = list(range(1, SCHEMA_VERSION + 1))
        self.assertEqual([row["version"] for row in self._upgrade()], versions)
        self.assertEqual([row["version"] for row in migrate_database(self.storage)], versions)
        self.assertEqual(self.storage.read_evidence("fixture", self.symbol, "hithink", self.end,
                                                   first["data_version"]), first)

    def test_failed_page_preserves_raw_and_resumes_without_refetching_success(self):
        self.storage.initialize()
        indicator = {"code": 0, "data": {"thscode": self.symbol, "report": "2025-4",
                     "abilities": [{"ability": "profitability", "indicators": [
                         {"index_id": "sale_gross_margin", "value": "19.0000"},
                     ]}]}}
        valuation = {"code": 0, "data": {"timestamp": None, "item": [
            {"thscode": self.symbol, "pe_ttm": 20, "pe_mrq": None, "pb_mrq": 3, "ps_ttm": 2, "pcf_ttm": None},
        ]}}
        def response(body):
            return 200, body, json.dumps(body), datetime.now(timezone.utc)

        fetch = Mock(side_effect=[response(valuation), response({"code": 0, "data": {}})])
        args = (self.storage, self.symbol, self.end, self.end, ["valuation", "financial-indicators"])
        first = collect_stock(*args, fetch=fetch)
        self.assertEqual(first["status"], "PARTIAL")
        with self.assertRaises(DataError):
            collect_stock(*args[:-1], ["valuation"], run_id=first["run_id"], fetch=fetch)
        fetch = Mock(return_value=response(indicator))
        resumed = collect_stock(*args, run_id=first["run_id"], fetch=fetch)
        self.assertEqual(resumed["status"], "COMPLETE_REQUESTS")
        fetch.assert_called_once()
        row, = read_collected(self.storage, "financial-indicators", self.symbol)
        self.assertEqual(row["fields"]["value"], "19.0000")
        with self.storage.connect_read_only() as con:
            self.assertEqual(con.execute("SELECT count(*) FROM api_raw_responses").fetchone()[0], 3)
        collect_stock(*args[:-1], ["valuation"], fetch=Mock(return_value=response(valuation)))
        self.assertEqual(len(read_collected(self.storage, "valuation", self.symbol)), 1)

    def test_raw_transport_preserves_numeric_text_and_rejects_credential_echo(self):
        sdk = Mock()
        sdk.resolve_api_key.return_value = "synthetic-placeholder-key"
        transport = sdk._session.return_value.get
        transport.return_value = Mock(status_code=200, headers={})
        transport.return_value.iter_content.return_value = [b'{"code":0,"data":{"amount":1.2300}}']
        with patch("stock_analysis.providers.raw_hithink._load_sdk", return_value=(sdk, "test")):
            self.assertIn("1.2300", fetch_raw("/api/endpoint", {})[2])
            transport.return_value.iter_content.return_value = [b'{"code":0,"data":{"value":"synthetic-placeholder-key"}}']
            with self.assertRaisesRegex(ProviderError, "未保存"):
                fetch_raw("/api/endpoint", {})

    def test_five_year_boundary_handles_leap_day(self):
        self.assertEqual(five_year_start(date(2024, 2, 29)), date(2019, 2, 28))

    def test_news_resumes_from_opaque_cursor_without_refetching_first_page(self):
        self.storage.initialize()
        first_page = {"code": 0, "data": {"items": [{"id": "a", "title": "fixture"}],
                      "has_more": True, "offset": "opaque-next"}}
        final_page = {"code": 0, "data": {"items": [{"id": "b", "title": "fixture"}],
                      "has_more": False}}

        def response(body):
            return 200, body, json.dumps(body), datetime.now(timezone.utc)

        fetch = Mock(side_effect=[response(first_page), ProviderError("temporary")])
        args = (self.storage, self.symbol, self.end, self.end, ["stock-news"])
        first = collect_stock(*args, fetch=fetch)
        self.assertEqual(first["status"], "PARTIAL")
        fetch = Mock(return_value=response(final_page))
        final = collect_stock(*args, run_id=first["run_id"], fetch=fetch)
        self.assertEqual(final["status"], "COMPLETE_REQUESTS")
        self.assertEqual(fetch.call_args.args[1]["offset"], "opaque-next")
        fetch.assert_called_once()
        self.assertEqual(len(read_collected(self.storage, "stock-news", self.symbol)), 2)

    def test_failed_migration_rolls_back_and_preserves_existing_evidence(self):
        self._legacy_v1()
        first = self.storage.freeze_evidence("fixture", self.symbol, "hithink", self.end, "B", {"value": 7})
        with self.storage.connect() as con:
            con.execute("CREATE TABLE api_sync_checkpoints (existing INTEGER)")
        with self.assertRaisesRegex(Exception, "api_sync_checkpoints"):
            self._upgrade()
        with self.storage.connect_read_only() as con:
            self.assertEqual(con.execute("SELECT max(version) FROM market_schema_version").fetchone(), (1,))
            tables = {name for name, in con.execute("SHOW TABLES").fetchall()}
            self.assertNotIn("api_raw_responses", tables)
        self.assertEqual(self.storage.read_evidence("fixture", self.symbol, "hithink", self.end,
                                                   first["data_version"]), first)
