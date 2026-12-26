"""Siyaq CCR — Content Compression & Recovery store.

Invariant:
    Before any lossy compression is emitted, the byte-exact original payload
    is durably persisted to SQLite (`~/.siyaq/ccr.db` by default). An agent can
    recover either the full original or a query-narrowed view of whole units
    (JSON records, CSV/table rows with headers, log lines, or paragraphs) via
    its handle (`ccr_<hex>`).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_CCR_DIR = os.path.expanduser("~/.siyaq")
DEFAULT_CCR_DB = os.path.join(DEFAULT_CCR_DIR, "ccr.db")

_HANDLE_PREFIX_RE = re.compile(
    r"^(?:<<ccr:|siyaq://ccr/|ccr://|ccr:)?(ccr_[a-fA-F0-9]{8,64}|[a-fA-F0-9]{8,64})>>?$"
)


def normalize_handle(handle: str) -> str:
    """Normalize agent-copied handle variants to canonical `ccr_<hex>`."""
    h = (handle or "").strip().strip("`\"'")
    if h.startswith("<<ccr:") and h.endswith(">>"):
        h = h[6:-2].strip()
    elif h.startswith("siyaq://ccr/"):
        h = h[len("siyaq://ccr/"):].strip()
    elif h.startswith("ccr://"):
        h = h[len("ccr://"):].strip()
    elif h.startswith("ccr:"):
        h = h[len("ccr:"):].strip()
    if h and not h.startswith("ccr_") and re.fullmatch(r"[a-fA-F0-9]{8,64}", h):
        h = f"ccr_{h}"
    return h


def _connect(db_path: str) -> sqlite3.Connection:
    parent = os.path.dirname(db_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _retry_on_busy(fn, retries: int = 8):
    delay = 0.02
    for attempt in range(retries):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            if attempt == retries - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.5)


class CCRStore:
    """Durable SQLite Content Compression & Recovery store."""

    def __init__(self, db_path: str | None = None, ephemeral: bool = False):
        self.ephemeral = ephemeral
        if ephemeral:
            self.db_path = ":memory:"
            self._mem_conn: sqlite3.Connection | None = sqlite3.connect(
                ":memory:", check_same_thread=False
            )
        else:
            env_path = os.environ.get("SIYAQ_CCR_DB")
            self.db_path = os.path.expanduser(db_path or env_path or DEFAULT_CCR_DB)
            self._mem_conn = None
        self._init_db()

    def _get_conn(self) -> tuple[sqlite3.Connection, bool]:
        if self._mem_conn is not None:
            return self._mem_conn, False
        return _connect(self.db_path), True

    def _init_db(self) -> None:
        def _setup():
            conn, close = self._get_conn()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS ccr_blobs (
                        handle TEXT PRIMARY KEY,
                        sha256 TEXT NOT NULL,
                        content_type TEXT NOT NULL DEFAULT 'text',
                        original_text TEXT NOT NULL,
                        original_bytes INTEGER NOT NULL,
                        original_tokens INTEGER NOT NULL DEFAULT 0,
                        compressed_tokens INTEGER NOT NULL DEFAULT 0,
                        metadata TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL,
                        last_accessed_at TEXT NOT NULL,
                        access_count INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ccr_sha256 ON ccr_blobs(sha256)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ccr_created ON ccr_blobs(created_at)"
                )
                conn.commit()
            finally:
                if close:
                    conn.close()

        _retry_on_busy(_setup)

    def store(
        self,
        original_text: str,
        content_type: str = "text",
        original_tokens: int = 0,
        compressed_tokens: int = 0,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        """Persist byte-exact original text and return its deterministic handle."""
        raw_bytes = original_text.encode("utf-8", errors="surrogatepass")
        digest = hashlib.sha256(raw_bytes).hexdigest()
        handle = f"ccr_{digest[:16]}"
        now = datetime.now(timezone.utc).isoformat()
        meta_json = json.dumps(metadata or {}, separators=(",", ":"))

        def _write():
            conn, close = self._get_conn()
            try:
                conn.execute(
                    """
                    INSERT INTO ccr_blobs (
                        handle, sha256, content_type, original_text, original_bytes,
                        original_tokens, compressed_tokens, metadata, created_at,
                        last_accessed_at, access_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                    ON CONFLICT(handle) DO UPDATE SET
                        last_accessed_at = excluded.last_accessed_at
                    """,
                    (
                        handle,
                        digest,
                        content_type,
                        original_text,
                        len(raw_bytes),
                        original_tokens,
                        compressed_tokens,
                        meta_json,
                        now,
                        now,
                    ),
                )
                conn.commit()
            finally:
                if close:
                    conn.close()

        _retry_on_busy(_write)
        return handle

    def get(self, handle: str) -> dict[str, Any] | None:
        """Fetch raw CCR record by handle (normalizes handle variants)."""
        norm = normalize_handle(handle)
        if not norm:
            return None

        def _read():
            conn, close = self._get_conn()
            try:
                row = conn.execute(
                    """
                    SELECT handle, sha256, content_type, original_text, original_bytes,
                           original_tokens, compressed_tokens, metadata, created_at, access_count
                    FROM ccr_blobs WHERE handle = ?
                    """,
                    (norm,),
                ).fetchone()
                if row is None:
                    return None
                now = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    "UPDATE ccr_blobs SET last_accessed_at = ?, access_count = access_count + 1 WHERE handle = ?",
                    (now, norm),
                )
                conn.commit()
                return {
                    "handle": row[0],
                    "sha256": row[1],
                    "content_type": row[2],
                    "text": row[3],
                    "original_bytes": row[4],
                    "original_tokens": row[5],
                    "compressed_tokens": row[6],
                    "metadata": json.loads(row[7]) if row[7] else {},
                    "created_at": row[8],
                    "access_count": row[9] + 1,
                }
            finally:
                if close:
                    conn.close()

        return _retry_on_busy(_read)

    def retrieve(
        self,
        handle: str,
        query: str | None = None,
        verify_only: bool = False,
        context_lines: int = 1,
    ) -> dict[str, Any]:
        """Recover the byte-exact original or a query-narrowed view of whole units."""
        rec = self.get(handle)
        if rec is None:
            return {
                "found": False,
                "error_code": "siyaq_unknown_handle",
                "error": f"Unknown CCR handle: {handle}",
            }

        if verify_only:
            return {
                "found": True,
                "handle": rec["handle"],
                "content_type": rec["content_type"],
                "original_bytes": rec["original_bytes"],
                "original_tokens": rec["original_tokens"],
                "sha256": rec["sha256"],
                "created_at": rec["created_at"],
            }

        if not query or not query.strip():
            return {
                "found": True,
                "handle": rec["handle"],
                "content_type": rec["content_type"],
                "narrowed": False,
                "text": rec["text"],
                "original_bytes": rec["original_bytes"],
            }

        narrowed_text, matched_units, total_units = _query_narrow_whole_units(
            rec["text"], rec["content_type"], query.strip(), context_lines=context_lines
        )
        return {
            "found": True,
            "handle": rec["handle"],
            "content_type": rec["content_type"],
            "narrowed": True,
            "query": query.strip(),
            "matched_units": matched_units,
            "total_units": total_units,
            "text": narrowed_text,
            "original_bytes": rec["original_bytes"],
        }

    def stats(self) -> dict[str, Any]:
        def _read():
            conn, close = self._get_conn()
            try:
                row = conn.execute(
                    """
                    SELECT COUNT(*),
                           COALESCE(SUM(original_bytes), 0),
                           COALESCE(SUM(original_tokens), 0),
                           COALESCE(SUM(compressed_tokens), 0),
                           COALESCE(SUM(access_count), 0)
                    FROM ccr_blobs
                    """
                ).fetchone()
                return {
                    "blobs": row[0],
                    "original_bytes": row[1],
                    "original_tokens": row[2],
                    "compressed_tokens": row[3],
                    "tokens_saved": max(0, row[2] - row[3]),
                    "retrievals": row[4],
                    "db_path": self.db_path,
                    "basis": "inferred",
                }
            finally:
                if close:
                    conn.close()

        return _retry_on_busy(_read)

    def check_integrity(self) -> bool:
        def _check():
            conn, close = self._get_conn()
            try:
                res = conn.execute("PRAGMA quick_check").fetchone()
                return bool(res and res[0] == "ok")
            finally:
                if close:
                    conn.close()

        return _retry_on_busy(_check)


def _tokenize_query(query: str) -> list[str]:
    terms = [t.lower() for t in re.findall(r"[A-Za-z0-9_./:-]{2,}", query)]
    return terms or [query.lower()]


def _unit_matches(unit: str, query_lower: str, terms: list[str]) -> bool:
    low = unit.lower()
    if query_lower in low:
        return True
    return all(t in low for t in terms)


def _query_narrow_whole_units(
    text: str, content_type: str, query: str, context_lines: int = 1
) -> tuple[str, int, int]:
    """Return whole matching units with explicit non-adjacent gap markers.

    Never splits inside a JSON object/array record or drops CSV/table headers.
    """
    q_low = query.lower()
    terms = _tokenize_query(query)
    gap = "... [siyaq: non-adjacent] ..."

    # 1. JSON array of records: match whole elements
    if content_type == "json":
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list) and parsed:
                matched_indices: list[int] = []
                for idx, item in enumerate(parsed):
                    serialized = json.dumps(item, ensure_ascii=False)
                    if _unit_matches(serialized, q_low, terms):
                        matched_indices.append(idx)
                if not matched_indices:
                    return f"[siyaq: 0/{len(parsed)} JSON items matched {query!r}]", 0, len(parsed)
                parts: list[str] = []
                prev = -1
                for idx in matched_indices:
                    if prev != -1 and idx > prev + 1:
                        parts.append(gap)
                    parts.append(f"[{idx}] {json.dumps(parsed[idx], ensure_ascii=False)}")
                    prev = idx
                return "\n".join(parts), len(matched_indices), len(parsed)
            if isinstance(parsed, dict):
                matched_keys = [
                    k
                    for k, v in parsed.items()
                    if _unit_matches(f"{k}: {json.dumps(v, ensure_ascii=False)}", q_low, terms)
                ]
                if matched_keys:
                    subset = {k: parsed[k] for k in matched_keys}
                    return json.dumps(subset, indent=2, ensure_ascii=False), len(matched_keys), len(parsed)
                return f"[siyaq: 0/{len(parsed)} JSON keys matched {query!r}]", 0, len(parsed)
        except Exception:
            pass

    lines = text.splitlines()
    if not lines:
        return text, 0, 0

    # 2. Tabular / CSV: preserve header row + matching full rows
    if content_type in ("table", "tabular") and len(lines) >= 2:
        header = lines[0]
        sep = lines[1] if re.match(r"^\s*[|+:-]+[\s|+:-]*$", lines[1]) else None
        body_start = 2 if sep is not None else 1
        matched_idx = [
            i for i in range(body_start, len(lines)) if _unit_matches(lines[i], q_low, terms)
        ]
        if not matched_idx:
            return f"[siyaq: 0/{len(lines) - body_start} rows matched {query!r}]", 0, len(lines) - body_start
        out = [header]
        if sep is not None:
            out.append(sep)
        prev = body_start - 1
        for i in matched_idx:
            if prev >= body_start and i > prev + 1:
                out.append(gap)
            out.append(lines[i])
            prev = i
        return "\n".join(out), len(matched_idx), len(lines) - body_start

    # 3. Line-oriented (logs, diffs, test reports, tracebacks, code, generic)
    matched_set: set[int] = set()
    for i, line in enumerate(lines):
        if _unit_matches(line, q_low, terms):
            lo = max(0, i - context_lines)
            hi = min(len(lines) - 1, i + context_lines)
            for j in range(lo, hi + 1):
                matched_set.add(j)

    if not matched_set:
        return f"[siyaq: 0/{len(lines)} lines matched {query!r}]", 0, len(lines)

    ordered = sorted(matched_set)
    out_lines: list[str] = []
    prev = -1
    for i in ordered:
        if prev != -1 and i > prev + 1:
            out_lines.append(gap)
        out_lines.append(f"L{i + 1}: {lines[i]}")
        prev = i
    return "\n".join(out_lines), len(ordered), len(lines)
