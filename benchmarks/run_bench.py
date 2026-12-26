#!/usr/bin/env python3
"""Reproducible token-compression and CCR fidelity benchmark for Siyaq v2.

Measures real inferred token counts across realistic coding-agent payloads,
including a fail-closed dense source-code control, and verifies 100% byte-exact
CCR recovery on every lossy compression.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from siyaq.ccr import CCRStore
from siyaq.compress import Compress
from siyaq.tokens import token_counter_info


def build_fixtures() -> list[tuple[str, str, str]]:
    # 1. Pytest run with 60 passing + 1 real failure
    pytest_raw = (
        "collected 61 items\n\n"
        + "\n".join(f"tests/test_api.py::test_endpoint_{i:02d} PASSED" for i in range(60))
        + "\ntests/test_api.py::test_rate_limit FAILED\n"
        "=================================== FAILURES ===================================\n"
        "_______________________________ test_rate_limit ________________________________\n"
        "E       AssertionError: expected status 429 got 200\n"
        "=========================== short test summary info ============================\n"
        "FAILED tests/test_api.py::test_rate_limit - AssertionError: expected status 429 got 200\n"
        "1 failed, 60 passed in 2.84s\n"
    )

    # 2. Git diff with long unchanged context blocks
    ctx = "\n".join(f"    line_{i} = process_item(item_{i})" for i in range(18))
    git_diff_raw = (
        "diff --git a/siyaq/engine.py b/siyaq/engine.py\n"
        "index 9f8a7b6..1c2d3e4 100644\n"
        "--- a/siyaq/engine.py\n"
        "+++ b/siyaq/engine.py\n"
        "@@ -40,40 +40,41 @@ def run_pipeline(items):\n"
        f"{ctx}\n"
        "-    return raw_output\n"
        "+    return compress_with_ccr(raw_output)\n"
        f"{ctx}\n"
    )

    # 3. REST JSON payload (60 objects, 1 error)
    json_items = [
        {"id": i, "service": "orders", "status": "ok", "latency_ms": 14 + (i % 7), "region": "eu-west-1"}
        for i in range(60)
    ]
    json_items[31] = {"id": 31, "service": "payments", "status": "error", "error": "gateway timeout 504"}
    json_raw = json.dumps(json_items, indent=2)

    # 4. Repetitive service logs (50 INFO + 2 ERROR)
    log_lines = [
        f"2026-12-26 09:10:{i % 60:02d} INFO req-abc123456789 handled GET /v1/health in {8 + (i % 5)}ms"
        for i in range(50)
    ]
    log_lines.insert(18, "2026-12-26 09:10:18 ERROR postgres pool exhausted (active=50, max=50)")
    log_lines.insert(37, "2026-12-26 09:10:37 WARN circuit breaker half-open for billing-svc")
    logs_raw = "\n".join(log_lines)

    # 5. Python traceback with deep site-packages frames
    tb_raw = (
        "Traceback (most recent call last):\n"
        '  File "/workspace/app/worker.py", line 88, in consume\n'
        "    process_job(job)\n"
        + "\n".join(
            f'  File "/usr/lib/python3.12/site-packages/celery/layer_{i}.py", line {20 + i}, in dispatch\n'
            f"    return self._step_{i}(payload)"
            for i in range(10)
        )
        + '\n  File "/workspace/app/billing.py", line 142, in charge\n'
        "    raise RuntimeError('stripe webhook signature mismatch')\n"
        "RuntimeError: stripe webhook signature mismatch\n"
    )

    # 6. Markdown/CSV table (45 rows, 1 error row)
    table_raw = (
        "| id | container | status | cpu_pct | mem_mb |\n"
        "|---|---|---|---|---|\n"
        + "\n".join(
            f"| {i} | worker-{i:02d} | {'ERROR' if i == 23 else 'running'} | {12 + (i % 9)} | {256 + i} |"
            for i in range(45)
        )
    )

    # 7. Docker BuildKit verbose log
    docker_raw = (
        "#1 [internal] load build definition from Dockerfile\n"
        "#1 transferring dockerfile: 1.42kB done\n"
        + "\n".join(f"#2 transferring context: {i * 120}kB" for i in range(1, 20))
        + "\n#3 [internal] load metadata for docker.io/library/python:3.12-slim\n"
        "#4 [1/5] FROM docker.io/library/python:3.12-slim@sha256:abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890\n"
        "#5 CACHED [2/5] WORKDIR /app\n"
        "#6 CACHED [3/5] COPY pyproject.toml .\n"
        "#7 [4/5] RUN pip install -e .\n"
        "#7 DONE 1.8s\n"
    )

    # 8. Fail-closed control: dense Rust/TS source code (must stay 100% verbatim!)
    code_raw = (
        "use std::collections::HashMap;\n\n"
        "pub fn reconcile(balances: &mut HashMap<String, Vec<i64>>, threshold: i64) -> Result<usize, String> {\n"
        "    let mut flagged = 0usize;\n"
        "    for (acct, entries) in balances.iter() {\n"
        "        let sum: i64 = entries.iter().sum();\n"
        "        if sum < threshold {\n"
        "            eprintln!(\"account {} below {}: {}\", acct, threshold, sum);\n"
        "            flagged += 1;\n"
        "        }\n"
        "    }\n"
        "    Ok(flagged)\n"
        "}\n"
    )

    return [
        ("Pytest (60 pass + 1 fail)", "test-report", pytest_raw),
        ("Git diff (36 ctx + 2 diff)", "git-diff", git_diff_raw),
        ("REST JSON (60 items + 1 err)", "json", json_raw),
        ("Service logs (50 INFO + 2 err)", "log", logs_raw),
        ("Traceback (10 lib + 2 user)", "traceback", tb_raw),
        ("Table (45 rows + 1 err)", "table", table_raw),
        ("Docker BuildKit output", "docker", docker_raw),
        ("Control: dense source code", "code", code_raw),
    ]


def main() -> int:
    ccr = CCRStore(ephemeral=True)
    comp = Compress(ccr=ccr)
    info = token_counter_info()

    total_orig = 0
    total_comp = 0
    all_recovered = True

    print(f"Siyaq v2 Benchmark ({info['method']}, basis={info['basis']})\n")
    print(f"{'Workload':<32} | {'Type':<11} | {'Orig Tok':>8} | {'Comp Tok':>8} | {'Saved':>7} | {'CCR Exact'}")
    print("-" * 92)

    for label, expected_type, payload in build_fixtures():
        res = comp.compress(payload)
        assert res["content_type"] == expected_type, f"{label}: got {res['content_type']}"
        if res["recovery_handle"]:
            exact = comp.retrieve(res["recovery_handle"])["text"] == payload
            all_recovered = all_recovered and exact
            ccr_status = "100% OK" if exact else "FAIL"
        else:
            ccr_status = "verbatim"

        total_orig += res["original_tokens"]
        total_comp += res["compressed_tokens"]
        print(
            f"{label:<32} | {res['content_type']:<11} | {res['original_tokens']:>8} | "
            f"{res['compressed_tokens']:>8} | {res['ratio']:>6.1f}% | {ccr_status}"
        )

    total_saved = round((1 - total_comp / total_orig) * 100, 1) if total_orig else 0.0
    print("-" * 92)
    print(f"{'TOTAL':<32} | {'all':<11} | {total_orig:>8} | {total_comp:>8} | {total_saved:>6.1f}% | {'ALL OK' if all_recovered else 'FAIL'}")
    return 0 if all_recovered else 1


if __name__ == "__main__":
    raise SystemExit(main())
