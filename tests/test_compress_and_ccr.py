"""Tests for Siyaq safe content-aware compressors and CCR recovery invariants."""

from __future__ import annotations

import json
import unittest

from siyaq.ccr import CCRStore, normalize_handle
from siyaq.compress import Compress, detect_content_type


class TestCompressSafetyAndCCR(unittest.TestCase):
    def setUp(self) -> None:
        self.ccr = CCRStore(ephemeral=True)
        self.comp = Compress(ccr=self.ccr)

    def test_code_with_generics_numbers_ips_newlines_stays_verbatim(self) -> None:
        code = (
            "use std::collections::HashMap;\n\n"
            "pub fn fetch(hosts: Vec<String>, map: HashMap<String, Vec<u64>>) -> Result<u64, String> {\n"
            "    let ip = \"192.168.1.42\";\n"
            "    let expected: u64 = 1000000;\n"
            "    println!(\"{} -> {}\", ip, expected);\n"
            "    Ok(expected)\n"
            "}\n"
        )
        res = self.comp.compress(code)
        self.assertEqual(res["content_type"], "code")
        self.assertEqual(res["text"], code)
        self.assertIsNone(res["recovery_handle"])
        self.assertEqual(res["ratio"], 0.0)

    def test_git_diff_preserves_filenames_and_changes_and_recovers_exact(self) -> None:
        context_block = "\n".join(f" context_line_{i} = {i}" for i in range(12))
        diff = (
            "diff --git a/src/service/auth.py b/src/service/auth.py\n"
            "index 1234567..89abcdef 100644\n"
            "--- a/src/service/auth.py\n"
            "+++ b/src/service/auth.py\n"
            "@@ -10,16 +10,16 @@ def verify_token(tok: str) -> bool:\n"
            f"{context_block}\n"
            "-    return tok == 'old_secret'\n"
            "+    return hmac.compare_digest(tok, expected_secret)\n"
            f"{context_block}\n"
        )
        res = self.comp.compress(diff)
        self.assertEqual(res["content_type"], "git-diff")
        self.assertGreater(res["ratio"], 20.0)
        self.assertIn("src/service/auth.py", res["text"])
        self.assertIn("-    return tok == 'old_secret'", res["text"])
        self.assertIn("+    return hmac.compare_digest(tok, expected_secret)", res["text"])
        self.assertIsNotNone(res["recovery_handle"])

        rec = self.comp.retrieve(res["recovery_handle"])
        self.assertTrue(rec["found"])
        self.assertEqual(rec["text"], diff)

    def test_pytest_report_folds_passes_keeps_failures_verbatim(self) -> None:
        passes = "\n".join(f"tests/test_suite.py::test_case_{i} PASSED" for i in range(40))
        report = (
            "collected 41 items\n\n"
            f"{passes}\n"
            "tests/test_suite.py::test_edge_case FAILED\n"
            "=================================== FAILURES ===================================\n"
            "_______________________________ test_edge_case _________________________________\n"
            "E       AssertionError: expected 1000000 got 999999\n"
            "=========================== short test summary info ============================\n"
            "FAILED tests/test_suite.py::test_edge_case - AssertionError: expected 1000000 got 999999\n"
            "1 failed, 40 passed in 1.42s\n"
        )
        res = self.comp.compress(report)
        self.assertEqual(res["content_type"], "test-report")
        self.assertGreater(res["ratio"], 50.0)
        self.assertIn("AssertionError: expected 1000000 got 999999", res["text"])
        self.assertIn("1 failed, 40 passed", res["text"])
        self.assertNotIn("test_case_20 PASSED", res["text"])

        # Query-narrowed recovery pulls exact passing test line back
        narrow = self.comp.retrieve(res["recovery_handle"], query="test_case_20")
        self.assertTrue(narrow["found"])
        self.assertIn("test_case_20 PASSED", narrow["text"])

    def test_traceback_folds_library_frames_keeps_user_frames(self) -> None:
        tb = (
            "Traceback (most recent call last):\n"
            '  File "/app/main.py", line 42, in run_pipeline\n'
            "    result = engine.execute(payload)\n"
            '  File "/usr/lib/python3.12/site-packages/framework/router.py", line 101, in execute\n'
            "    return self._dispatch(req)\n"
            '  File "/usr/lib/python3.12/site-packages/framework/middleware.py", line 88, in _dispatch\n'
            "    return next_fn(req)\n"
            '  File "/usr/lib/python3.12/site-packages/framework/core.py", line 204, in _call\n'
            "    return handler(req)\n"
            '  File "/usr/lib/python3.12/site-packages/framework/validator.py", line 55, in validate\n'
            "    raise ValueError(msg)\n"
            '  File "/app/handlers/order.py", line 19, in handle_order\n'
            "    assert amount > 0\n"
            "ValueError: invalid order amount -5\n"
        )
        res = self.comp.compress(tb)
        self.assertEqual(res["content_type"], "traceback")
        self.assertIn("/app/main.py", res["text"])
        self.assertIn("/app/handlers/order.py", res["text"])
        self.assertIn("ValueError: invalid order amount -5", res["text"])
        self.assertIn("library/runtime frames folded", res["text"])
        self.assertEqual(self.comp.retrieve(res["recovery_handle"])["text"], tb)

    def test_json_array_folding_and_whole_record_query_recovery(self) -> None:
        items = [
            {"id": i, "status": "ok", "service": "api", "latency_ms": 12 + (i % 5)}
            for i in range(40)
        ]
        items[17] = {"id": 17, "status": "error", "service": "billing", "error": "timeout 504"}
        items[25] = {"id": 25, "status": "ok", "service": "search", "region": "kuwait-1"}
        raw = json.dumps(items, indent=2)

        res = self.comp.compress(raw)
        self.assertEqual(res["content_type"], "json")
        self.assertGreater(res["ratio"], 60.0)
        self.assertIn("timeout 504", res["text"])
        self.assertIsNotNone(res["recovery_handle"])

        # Query-narrowed recovery returns whole JSON object (never split fields)
        narrow = self.comp.retrieve(res["recovery_handle"], query="kuwait-1")
        self.assertTrue(narrow["found"])
        self.assertIn('"id": 25', narrow["text"])
        self.assertIn('"service": "search"', narrow["text"])
        self.assertEqual(self.comp.retrieve(res["recovery_handle"])["text"], raw)

    def test_logs_collapse_repetitive_info_keep_all_errors(self) -> None:
        lines = []
        for i in range(30):
            lines.append(f"2026-12-26 09:00:{i:02d} INFO req-abc123456 handled GET /health in {10 + i}ms")
        lines.insert(15, "2026-12-26 09:00:15 ERROR database connection refused on 10.0.0.5:5432")
        raw = "\n".join(lines)

        res = self.comp.compress(raw)
        self.assertEqual(res["content_type"], "log")
        self.assertGreater(res["ratio"], 65.0)
        self.assertIn("ERROR database connection refused on 10.0.0.5:5432", res["text"])
        self.assertIn("similar log lines folded", res["text"])
        self.assertEqual(self.comp.retrieve(res["recovery_handle"])["text"], raw)

    def test_table_folding_and_header_preserved_on_query(self) -> None:
        header = "| id | service | status | latency_ms |\n|---|---|---|---|"
        rows = [f"| {i} | svc-{i} | healthy | {10 + i} |" for i in range(30)]
        rows[14] = "| 14 | payments | ERROR | 5012 |"
        raw = header + "\n" + "\n".join(rows)

        res = self.comp.compress(raw)
        self.assertEqual(res["content_type"], "table")
        self.assertIn("| id | service | status | latency_ms |", res["text"])
        self.assertIn("| 14 | payments | ERROR | 5012 |", res["text"])

        narrow = self.comp.retrieve(res["recovery_handle"], query="svc-22")
        self.assertIn("| id | service | status | latency_ms |", narrow["text"])
        self.assertIn("| 22 | svc-22 | healthy | 32 |", narrow["text"])

    def test_html_compression_vs_generics_non_html(self) -> None:
        html = (
            "<!DOCTYPE html><html><head><title>Doc</title>"
            "<script>var huge = '" + ("x" * 600) + "';</script>"
            "<style>.a { color: red; margin: 0; }</style></head>"
            "<body><main><h1>API Reference</h1><p>Use GET /v1/items.</p></main></body></html>"
        )
        res = self.comp.compress(html)
        self.assertEqual(res["content_type"], "html")
        self.assertIn("API Reference", res["text"])
        self.assertIn("Use GET /v1/items.", res["text"])
        self.assertNotIn("var huge", res["text"])
        self.assertEqual(self.comp.retrieve(res["recovery_handle"])["text"], html)

    def test_fail_closed_without_ccr_for_lossy_input(self) -> None:
        no_ccr_comp = Compress(config={"ccr_enabled": False})
        passes = "\n".join(f"tests/test_a.py::test_{i} PASSED" for i in range(30))
        res = no_ccr_comp.compress(passes)
        # Must fail closed and emit original unchanged when CCR is unavailable
        self.assertEqual(res["text"], passes)
        self.assertIsNone(res["recovery_handle"])

    def test_handle_normalization(self) -> None:
        self.assertEqual(normalize_handle("ccr_0123456789abcdef"), "ccr_0123456789abcdef")
        self.assertEqual(normalize_handle("siyaq://ccr/ccr_0123456789abcdef"), "ccr_0123456789abcdef")
        self.assertEqual(normalize_handle("ccr://0123456789abcdef"), "ccr_0123456789abcdef")
        self.assertEqual(normalize_handle("<<ccr:ccr_0123456789abcdef>>"), "ccr_0123456789abcdef")


if __name__ == "__main__":
    unittest.main()
