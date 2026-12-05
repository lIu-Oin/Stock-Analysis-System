import ast
import json
from collections import Counter
from pathlib import Path
from unittest import TestCase, mock

from stock_analysis.batch import plan_batch
from stock_analysis.config import WatchedSecurity
from stock_analysis.price_levels import _zone_evidence


class RuleMatrixTests(TestCase):
    def test_matrix_references_and_coverage(self):
        root = Path(__file__).resolve().parents[1]
        matrix = json.loads((root / "skill/refactor-rule-map.json").read_text(encoding="utf-8"))
        rows = matrix["rules"]
        self.assertEqual(len(rows), 61)
        self.assertEqual(len({row["id"] for row in rows}), len(rows))
        parsed = {}
        for row in rows:
            with self.subTest(rule=row["id"]):
                status = row["verification_status"]
                self.assertIn(status, {"MANUAL", "PARTIAL", "VERIFIED", "UNTESTED"})
                self.assertEqual(bool(row["implementation_files"]), status != "MANUAL")
                self.assertEqual(bool(row["test_cases"]), status in {"PARTIAL", "VERIFIED"})
                self.assertEqual(bool(row["verification_gap"]), status != "VERIFIED")
                if row["conflict"]:
                    self.assertTrue(row["conflict_resolution"])
                commit = row["last_verified_commit"]
                if commit is not None:
                    self.assertRegex(commit, r"^[0-9a-f]{40}$")
                for file in row["implementation_files"]:
                    path = (root / file).resolve()
                    self.assertTrue(path.is_relative_to(root / "src") and path.is_file(), file)
                for ref in row["test_cases"]:
                    path = (root / ref["file"]).resolve()
                    self.assertTrue(path.is_relative_to(root / "tests") and path.is_file())
                    if path not in parsed:
                        tree = ast.parse(path.read_text(encoding="utf-8"))
                        parsed[path] = {f"{cls.name}.{case.name}" for cls in tree.body if isinstance(cls, ast.ClassDef)
                                        for case in cls.body if isinstance(case, ast.FunctionDef)
                                        and case.name.startswith("test_")}
                    self.assertIn(ref["case"], parsed[path])
        counts = Counter(row["verification_status"] for row in rows)
        self.assertEqual(matrix["coverage"], {"total": len(rows), "programmatic": len(rows) - counts["MANUAL"],
                                               "with_test": counts["VERIFIED"] + counts["PARTIAL"],
                                               **{key: counts[key] for key in ("MANUAL", "PARTIAL", "VERIFIED", "UNTESTED")}})

    def test_support_requires_retest_after_reclaim(self):
        bars = [{"trade_date": day, "close": close, "low": low, "high": high}
                for day, close, low, high in [(1, 8, 7, 10), (2, 12, 10, 13), (3, 12, 10, 13)]]
        status, tests, confirmed, broken, reclaimed = _zone_evidence(bars, 1, (9, 11), "S", 1, 0, 0.5)
        self.assertEqual((status, confirmed, broken, reclaimed), ("confirmed", 3, 1, 2))
        self.assertEqual(tests, bars[2:])

    def test_batch_plan_counts_shared_market_request_once(self):
        service = mock.Mock(mode="auto")
        plan = {"pages": [{"decision": "REQUEST", "endpoint": "calendar", "params": {}}],
                "blocked_endpoints": []}
        watchlist = (WatchedSecurity("002938.SZ"), WatchedSecurity("002709.SZ"))
        with mock.patch("stock_analysis.batch.collect_stock", return_value=plan) as collect:
            result = plan_batch(service, watchlist, None, None, ("calendar",), budget=2)
        self.assertEqual(collect.call_count, 2)
        self.assertTrue(all(call.kwargs["dry_run"] for call in collect.call_args_list))
        self.assertEqual(result["minimum_request_pages"], 1)
        self.assertEqual(result["max_http_attempts"], 2)
        self.assertEqual(result["securities"][1]["pages"][0]["decision"], "SHARED_IN_BATCH")
