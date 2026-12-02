import contextlib
import io
import json
import subprocess
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import UUID

import duckdb

from stock_analysis.cli import main
from stock_analysis.collection import _ms, collect_stock, migrate_database
from stock_analysis.models import MARKET_TZ, DailyPrice, DataError
from stock_analysis.research import prepare_research
from stock_analysis.services import MarketService
from stock_analysis.storage import MarketStorage, SCHEMA


class StageOneTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.storage = MarketStorage(self.folder / "market.duckdb")
        self.day = date(2025, 12, 30)
        self.symbol = "002938.SZ"

    def cli(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["--db", str(self.storage.path), *args])
        return code, json.loads(output.getvalue()) if output.getvalue() else None

    def test_read_only_health_and_existing_database_protection(self):
        with self.assertLogs(level="ERROR"):
            self.assertEqual(self.cli("status")[0], 1)
        self.assertFalse(self.storage.path.exists())
        with duckdb.connect(str(self.storage.path)) as con:
            con.execute(SCHEMA)
            con.execute("INSERT INTO stock_info VALUES (?, 'fixture', 'hithink', now())", (self.symbol,))
        before = self.storage.path.read_bytes()
        self.assertEqual(self.cli("status")[1]["schema_version"], 0)
        with patch("stock_analysis.cli.HiThinkProvider.search_symbol") as auth:
            self.assertEqual(self.cli("doctor")[1]["database"]["schema_version"], 0)
            auth.assert_not_called()
        self.assertFalse(self.cli("init")[1]["created"])
        with self.assertLogs(level="ERROR"):
            self.assertEqual(self.cli("migrate-db")[0], 1)
        self.assertEqual(self.storage.path.read_bytes(), before)
        backup = self.folder / "baseline.duckdb"
        copyfile(self.storage.path, backup)
        self.assertEqual(self.cli("migrate-db", "--allow-existing", "--backup", str(backup))[0], 0)
        self.assertEqual(self.cli("migrate-db")[0], 0)
        with MarketStorage(backup).connect_read_only() as con:
            self.assertEqual(con.execute("SELECT symbol FROM stock_info").fetchall(), [(self.symbol,)])
        with self.storage.connect_read_only() as con:
            self.assertEqual(con.execute("SELECT symbol FROM stock_info").fetchall(), [(self.symbol,)])

    def test_existing_migration_rejects_nonmatching_backup(self):
        with duckdb.connect(str(self.storage.path)) as con:
            con.execute(SCHEMA)
        backup = self.folder / "other.duckdb"
        MarketStorage(backup).initialize()
        with self.assertRaisesRegex(DataError, "摘要"):
            migrate_database(self.storage, backup=backup, authorized=True)

    def test_future_version_and_bad_checksum_rejected(self):
        self.storage.initialize()
        with self.storage.connect() as con:
            con.execute("UPDATE market_schema_version SET checksum = 'bad' WHERE version = 2")
        with self.assertRaisesRegex(DataError, "校验值"):
            with self.storage.connect_read_only():
                pass
        with duckdb.connect(str(self.storage.path)) as con:
            con.execute("INSERT INTO market_schema_version (version) VALUES (999)")
        with self.assertRaisesRegex(DataError, "版本未知"):
            migrate_database(self.storage)

    def test_writer_conflict_from_subprocess_using_path_alias(self):
        self.storage.initialize()
        code = (
            "import sys\nfrom stock_analysis.storage import MarketStorage\n"
            "with MarketStorage(sys.argv[1]).connect(): pass\n"
        )
        self.folder.joinpath("alias").mkdir()
        alias = str(self.folder / "alias" / ".." / "market.duckdb")
        with self.storage.connect():
            result = subprocess.run([sys.executable, "-X", "utf8", "-c", code, alias],
                                    capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("数据库锁冲突", result.stderr)

    def _fetch(self, _, params):
        if not params:
            data = {"item": [{"date_ms": _ms(self.day), "date": self.day.strftime("%Y%m%d")}]}
        else:
            price = 10 if params["adjust"] == "none" else 9
            data = {"interval": "1d", "adjust": params["adjust"], "item": [{
                "thscode": self.symbol, "item": [
                    {"date_ms": _ms(self.day), "open_price": price, "high_price": price,
                     "low_price": price, "close_price": price, "volume": 10, "turnover": 100},
                ],
            }]}
        body = {"code": 0, "data": data}
        return 200, body, json.dumps(body), datetime.now(timezone.utc)

    def test_collection_versions_are_reused_without_network(self):
        self.storage.initialize()
        args = (self.storage, self.symbol, self.day, self.day, ["calendar", "daily"])
        first = collect_stock(*args, fetch=self._fetch)
        second = collect_stock(*args, fetch=self._fetch)
        self.assertNotEqual(first["run_id"], second["run_id"])
        with self.storage.connect() as con:
            con.execute("INSERT INTO stock_info VALUES (?, 'fixture', 'hithink', now())", (self.symbol,))
            self.assertEqual(con.execute("SELECT count(*) FROM daily_prices").fetchone(), (0,))
            self.assertEqual(con.execute("""
                SELECT count(*) FROM api_normalized_records WHERE endpoint_id = 'daily'
            """).fetchone(), (2,))
        provider = Mock(source="hithink")
        with patch("stock_analysis.collection.fetch_raw", side_effect=AssertionError("联网")):
            for mode in ("auto", "offline"):
                service = MarketService(self.storage, provider, mode=mode)
                plain, = service.daily(self.symbol, self.day, self.day)
                self.assertEqual(plain["close"], 10)
                self.assertEqual(UUID(plain["data_version"]), second["run_id"])
                technical = service.technical_indicators(self.symbol, self.day, self.day, verify_calendar=True)
                self.assertTrue(technical["calendar_verified"])
                self.assertEqual(UUID(technical["data_version"]), second["run_id"])
                self.assertEqual(technical["daily"]["rows"][0]["close"], 9)
                record = prepare_research(service, self.symbol, self.day, self.day, sync=True,
                                          as_of=datetime.now(timezone.utc))
                self.assertEqual(record["quality_status"], "D")
                self.assertEqual(record["payload"]["target_daily"]["quality_status"], "UNVERIFIED")
                self.assertEqual(record["payload"]["sync_errors"], {})
        self.assertEqual(provider.mock_calls, [])
        _, result = self.cli("--mode", "offline", "data", "query", "daily", self.symbol,
                             "--version", str(first["run_id"]))
        self.assertEqual(result["versions"], [str(first["run_id"])])

    def test_offline_cli_missing_data_and_invalid_configuration(self):
        self.storage.initialize()
        with patch("stock_analysis.cli.HiThinkProvider", side_effect=AssertionError("构造联网 Provider")):
            code, report = self.cli("--mode", "offline", "prepare-research", self.symbol,
                                    "--start", self.day.isoformat(), "--end", self.day.isoformat())
            self.assertEqual(code, 1)
            self.assertEqual(report["quality_status"], "D")
            with self.assertLogs(level="ERROR"):
                self.assertEqual(self.cli("--mode", "offline", "doctor", "--online")[0], 1)
                self.assertEqual(self.cli("--mode", "offline", "collect-stock", self.symbol,
                                          "--endpoint", "daily", "--end", self.day.isoformat())[0], 1)
        settings = self.folder / "settings.toml"
        settings.write_text("version = true\n", encoding="utf-8")
        with self.assertLogs(level="ERROR") as logs:
            self.assertEqual(self.cli("--config", str(settings), "status")[0], 1)
        self.assertIn("version", logs.output[0])

    def test_refresh_only_requests_explicit_date_and_adjustment(self):
        self.storage.initialize()
        remote = Mock(side_effect=lambda path, params, **kwargs: self._fetch(path, params))
        service = MarketService(self.storage, mode="refresh")
        with patch("stock_analysis.collection.fetch_raw", remote), patch.dict(
            "os.environ", {"STOCK_ANALYSIS_PERSIST_ENDPOINTS": "daily"}
        ):
            result = service.sync(self.symbol, self.day, self.day, "forward")
        self.assertEqual(result["written_rows"], 1)
        remote.assert_called_once()
        params = remote.call_args.args[1]
        self.assertEqual(params["thscodes"], self.symbol)
        self.assertEqual(params["adjust"], "forward")
        self.assertEqual(params["start"], _ms(self.day))
        self.assertLess(params["end"], _ms(self.day) + 86_400_000)
        self.assertEqual(service.daily(self.symbol, self.day, self.day, "none"), [])

    def test_legacy_fixture_remains_readable_but_requires_formal_evidence(self):
        self.storage.initialize()
        collect_stock(self.storage, self.symbol, self.day, self.day, ["calendar"], fetch=self._fetch)
        with self.storage.connect() as con:
            con.execute("INSERT INTO stock_info VALUES (?, 'fixture', 'hithink', now())", (self.symbol,))
            now = datetime.now(timezone.utc)
            bars = [DailyPrice(self.symbol, self.day, datetime.fromtimestamp(_ms(self.day) / 1000, MARKET_TZ),
                               adjust, 10, 10, 10, 10, 5, 50, "CNY", "hithink", now)
                    for adjust in ("none", "forward")]
            self.storage.save_daily(con, bars)
        provider = Mock(source="hithink")
        service = MarketService(self.storage, provider)
        record = prepare_research(service, self.symbol, self.day, self.day, sync=True)
        self.assertEqual(record["quality_status"], "D")
        self.assertEqual(len(service.daily(self.symbol, self.day, self.day)), 1)
        self.assertEqual(record["payload"]["modules"]["target_daily"]["status"], "UNKNOWN")
        self.assertEqual(provider.mock_calls, [])

    def test_daily_does_not_merge_forward_runs_or_fall_back_across_sources(self):
        self.storage.initialize()
        first_day = self.day - timedelta(days=1)

        def fetch(endpoint, params):
            http, body, _, at = self._fetch(endpoint, params)
            bar = body["data"]["item"][0]["item"][0]
            if params["start"] == _ms(first_day):
                body["data"]["item"][0]["item"].insert(0, {**bar, "date_ms": _ms(first_day)})
            return http, body, json.dumps(body), at

        first = collect_stock(self.storage, self.symbol, first_day, self.day, ["daily"], fetch=fetch)
        last = collect_stock(self.storage, self.symbol, self.day, self.day, ["daily"], fetch=fetch)
        service = MarketService(self.storage, mode="offline")
        selected = service.daily(self.symbol, first_day, self.day, "forward")
        self.assertEqual([row["trade_date"] for row in selected], [self.day])
        self.assertEqual({row["data_version"] for row in selected}, {str(last["run_id"])})
        no_source = MarketService(self.storage, source="another_source", mode="offline")
        self.assertEqual(no_source.daily(self.symbol, first_day, self.day, "forward"), [])
        _, historical = self.cli("data", "query", "daily", self.symbol, "--adjust", "forward",
                                 "--version", str(first["run_id"]))
        self.assertEqual(len(historical["rows"]), 2)

    def test_config_path_and_mode_are_overridden_by_explicit_cli(self):
        config = self.folder / "settings.toml"
        config.write_text('version = 1\ndatabase = "other.duckdb"\nmode = "offline"\n', encoding="utf-8")
        code, info = self.cli("--config", str(config), "init")
        self.assertEqual(code, 0)
        self.assertEqual(info["path"], str(self.storage.path))
        with patch("stock_analysis.cli.HiThinkProvider", side_effect=AssertionError("离线构造 Provider")):
            self.assertIsNone(self.cli("--config", str(config), "doctor")[1].get("authentication"))
        provider = Mock()
        provider.sdk_status.return_value = {}
        provider.search_symbol.return_value = [Mock(symbol=self.symbol)]
        with patch("stock_analysis.cli.HiThinkProvider", return_value=provider):
            code, info = self.cli("--config", str(config), "--mode", "auto", "doctor", "--online")
        self.assertEqual(code, 0)
        self.assertTrue(info["authentication"]["ok"])

    def test_default_config_name_precedes_legacy_file(self):
        from contextlib import chdir
        from stock_analysis.config import Settings

        with chdir(self.folder):
            self.assertEqual(Settings.load(), Settings())
            Path("stock-analysis.toml").write_text('mode = "offline"\n', encoding="utf-8")
            self.assertEqual(Settings.load().mode, "offline")
            Path("config.toml").write_text('mode = "refresh"\n', encoding="utf-8")
            self.assertEqual(Settings.load().mode, "refresh")
            self.assertEqual(Settings.load("stock-analysis.toml").mode, "offline")

    def test_quote_and_data_inspections_read_normalized_cache(self):
        from decimal import Decimal

        self.storage.initialize()
        timestamp = datetime.now(timezone.utc)

        def fetch(_, params):
            body = {"code": 0, "data": {"timestamp": int(timestamp.timestamp() * 1000), "item": [{
                "thscode": params["thscodes"], "last_price": 10.25, "open_price": 10,
                "high_price": 11, "low_price": 9, "prev_price": 10,
                "price_change_ratio_pct": 2.5, "volume": 10, "turnover": 100,
            }]}}
            raw = json.dumps(body)
            return 200, json.loads(raw, parse_float=Decimal), raw, timestamp

        collect_stock(self.storage, self.symbol, self.day, self.day, ["quote"], fetch=fetch)
        provider = Mock(source="hithink")
        for mode in ("auto", "offline"):
            snapshot = MarketService(self.storage, provider, mode=mode).quote(self.symbol)
            self.assertEqual(snapshot["last"], 10.25)
            self.assertEqual(snapshot["quality_status"], "UNVERIFIED")
        self.assertEqual(provider.mock_calls, [])
        for operation in ("query", "coverage", "freshness", "conflicts"):
            code, data = self.cli("data", operation, "quote", self.symbol)
            self.assertEqual(code, 0)
            self.assertEqual(data["source"], "hithink")
            self.assertEqual(data["row_count"], 0 if operation == "conflicts" else 1)
