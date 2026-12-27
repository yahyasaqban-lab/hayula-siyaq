"""Unit tests for hayula-siyaq Compress (100+ patterns) and Remember."""

import os
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from compress import Compress  # noqa: E402
from remember import Remember  # noqa: E402


def test_pattern_catalog_count_and_compilation():
    c = Compress()
    st = c.status()
    assert c.patterns_loaded >= 100
    assert st["patterns"] == c.patterns_loaded
    assert st["active"] is True
    assert len(st["categories"]) >= 10
    for pattern, _rep, name in c.patterns:
        assert isinstance(pattern, str) and pattern
        assert isinstance(name, str) and name
        re.compile(pattern)


def test_ansi_build_docker_git_compression_preserves_newlines():
    c = Compress()
    sample = (
        "\x1b[32mINFO\x1b[0m\r\x1b[32mINFO\x1b[0m /data/data/com.termux/files/home/app.py\n"
        "Requirement already satisfied: requests in /usr/lib/python3.12/site-packages\n"
        "Collecting httpx\n"
        "[notice] A new release of pip is available\n"
        "npm WARN deprecated inflight@1.0.6\n"
        "   Compiling serde v1.0.210\n"
        "#4 CACHED\n"
        "a1b2c3d4e5f6: Pull complete\n"
        "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef\n"
        "commit 0123456789abcdef0123456789abcdef01234567\n"
        "Author: Dev User <dev@example.com>\n"
        "diff --git a/src/main.py b/src/main.py\n"
        "index 1111111..2222222 100644\n"
        "@@ -10,4 +10,5 @@ def main():\n"
        "+print('ok')\n"
    )
    res = c.compress(sample, preserve_newlines=True)
    out = res["text"]
    assert res["ratio"] >= 45.0
    assert "\x1b[" not in out
    assert "Requirement already satisfied" not in out
    assert "npm WARN deprecated" not in out
    assert "Compiling serde" not in out
    assert "#4 CACHED" not in out
    assert "Pull complete" not in out
    assert "~/app.py" in out
    assert "sha256:0123456789ab" in out
    assert "commit 01234567" in out
    assert "diff src/main.py" in out
    assert "+print('ok')" in out
    assert "\n" in out


def test_secrets_network_json_and_logs():
    c = Compress()
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF1234567890_-"
    sample = (
        f"Authorization: Bearer abcdefghijklmnopqrstuvwxyz123456\n"
        f"Token: {jwt}\n"
        f"Key: sk-1234567890abcdefghijklmno\n"
        f"URL: https://example.com/page?utm_source=x&a=1&verylongparam=0123456789abcdefghijklmnopqrstuvwxyz0123456789\n"
        f"Host: 192.168.1.42 MAC: aa:bb:cc:dd:ee:ff UUID: 123e4567-e89b-12d3-a456-426614174000\n"
        f'Payload: {{"id": "1", "empty": null, "arr": [], "obj": {{}}, "ts": "2026-12-27T14:30:00.123Z"}}\n'
    )
    res = c.compress(sample, preserve_newlines=True)
    out = res["text"]
    assert "Bearer [token]" in out
    assert "[jwt]" in out
    assert "[secret]" in out
    assert "[ip]" in out
    assert "[mac]" in out
    assert "[uuid]" in out
    assert "utm_source" not in out
    assert '"empty"' not in out
    assert '"arr"' not in out
    assert '"obj"' not in out


def test_repeated_lines_and_triplicate_words():
    c = Compress()
    noisy = ("INFO /home/y7/projects/very_long_repository_directory_name/file.py ok\n") * 12
    res = c.compress(noisy, preserve_newlines=True)
    assert res["ratio"] > 70.0
    assert "repeated 11 more times" in res["text"]
    assert "\n" in res["text"]

    prose = "hello hello hello world   <p>clean</p>"
    prose_res = c.compress(prose, preserve_newlines=False)
    assert "hello world clean" == prose_res["text"].strip()


def test_linear_performance_on_large_input():
    c = Compress()
    big = (
        "2026-12-27 12:00:00,123 INFO req-abcdef1234567890 /home/user/lib/python3.12/site-packages/pkg/mod.py "
        "0123456789abcdef0123456789abcdef01234567\n"
    ) * 500
    t0 = time.monotonic()
    res = c.compress(big, preserve_newlines=True)
    dt = time.monotonic() - t0
    assert dt < 1.5, f"Compression took too long: {dt:.2f}s"
    assert res["ratio"] > 80.0


def test_remember_add_dedup_and_feedback():
    with tempfile.TemporaryDirectory() as td:
        db = os.path.join(td, "mem.db")
        r = Remember({"memory_db": db})
        b1 = r.add_bullet("coding", "Always verify exit codes before parsing CLI output")
        b2 = r.add_bullet("coding", "Always verify exit codes before parsing CLI output")
        assert b1["bullet_id"] == b2["bullet_id"]


def test_memory_guard_blocks_secrets_and_audits_without_echoing():
    from guard import MemoryGuard

    g = MemoryGuard()
    secret_key = "sk-1234567890abcdefghijklmnop"
    res = g.check(f"Remember my OpenAI key is {secret_key}")
    assert res["blocked"] is True
    assert "api_key" in res["categories"]
    assert secret_key not in res["reason"]

    # IBAN (Kuwait format) and Arabic password blocked
    assert g.check("IBAN: KW81CBKU0000000000001234560101")["blocked"] is True
    assert g.check("كلمة المرور: MySecretPass99")["blocked"] is True

    # Normal numbers & safe durable preferences allowed
    assert g.check("Prefer Arabic reports and concise diffs")["allowed"] is True
    assert g.check("Project budget reference 1234567890123")["allowed"] is True

    # Redaction masks secret
    red = g.redact(f"Use {secret_key} for dev")
    assert secret_key not in red and "[REDACTED:api_key]" in red

    # Remember enforces guard by default and audits legacy entries cleanly
    with tempfile.TemporaryDirectory() as td:
        db = os.path.join(td, "guarded.db")
        r = Remember({"memory_db": db})
        blocked = r.add_bullet("secrets", f"My key is {secret_key}")
        assert blocked["status"] == "blocked"
        assert r.get_bullets() == []

        # Simulate legacy unsafe bullet + transient bullet
        r.add_bullet("legacy", f"Legacy token {secret_key}", enforce_guard=False)
        r.add_bullet("notes", "Today only test note")
        audit = r.audit_bullets()
        assert audit["p0_count"] == 1
        assert audit["p2_count"] >= 1
        assert secret_key not in str(audit)
