"""Siyaq Proxy — prompt-cache-safe local HTTP proxy for coding agents.

Supports:
  - Anthropic Messages API (`/v1/messages`, `/anthropic/...`)
  - OpenAI Chat Completions & Responses API (`/v1/chat/completions`, `/v1/responses`, `/openai/...`)
  - Gemini GenerateContent API (`/v1beta/models/...`, `/gemini/...`)
  - OpenAI-compatible custom upstreams (`/compat/...`)

Invariants:
  1. Prompt-cache safety (0 cache busts): every tool-result block decision
     (compressed replacement text vs raw) is memoized by content SHA-256 in a
     durable SQLite WAL prefix cache (`~/.siyaq/proxy.db`). Future turns that
     resend the same block receive byte-identical output.
  2. Recovery-exempt: tool results answering `siyaq_retrieve` (or any recovery
     tool) are never compressed so the agent can always inspect full originals.
  3. User prompts and system prompts are never rewritten.
  4. Real-time SSE streaming: chunks flush immediately without buffering whole responses.
  5. Fail-open + 4xx raw retry: parse/transform errors forward original bytes;
     a 4xx on a transformed request (except 429) retries once with raw bytes.
  6. Loopback-only by default; non-loopback binds require `SIYAQ_AUTH_TOKEN`.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import sqlite3
import ssl
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from . import __version__
from .ccr import CCRStore
from .compress import Compress
from .tokens import count_tokens

DEFAULT_PROXY_DB = os.path.expanduser("~/.siyaq/proxy.db")
DEFAULT_UPSTREAMS = {
    "anthropic": "https://api.anthropic.com",
    "openai": "https://api.openai.com",
    "gemini": "https://generativelanguage.googleapis.com",
}

_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "host",
        "content-length",
    }
)

_RECOVERY_TOOL_NAMES = frozenset(
    {
        "siyaq_retrieve",
        "mcp__siyaq__siyaq_retrieve",
        "caveman_retrieve",
    }
)


def is_recovery_tool_name(name: str | None) -> bool:
    if not name:
        return False
    low = name.strip().lower()
    return low in _RECOVERY_TOOL_NAMES or low.endswith("__siyaq_retrieve") or low.endswith(":siyaq_retrieve")


class PrefixCacheStore:
    """Durable SQLite WAL store for deterministic block decisions and proxy stats."""

    def __init__(self, db_path: str | None = None, ephemeral: bool = False):
        self.ephemeral = ephemeral
        self.db_path = ":memory:" if ephemeral else os.path.expanduser(db_path or DEFAULT_PROXY_DB)
        self._lock = threading.Lock()
        self._mem_conn: sqlite3.Connection | None = (
            sqlite3.connect(":memory:", check_same_thread=False) if ephemeral else None
        )
        if not ephemeral:
            parent = os.path.dirname(self.db_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
        self._init_db()

    def _conn(self) -> tuple[sqlite3.Connection, bool]:
        if self._mem_conn is not None:
            return self._mem_conn, False
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn, True

    def _init_db(self) -> None:
        with self._lock:
            conn, close = self._conn()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS block_decisions (
                        content_hash TEXT PRIMARY KEY,
                        decision TEXT NOT NULL,
                        replacement_text TEXT NOT NULL,
                        recovery_handle TEXT DEFAULT '',
                        original_tokens INTEGER NOT NULL DEFAULT 0,
                        compressed_tokens INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS proxy_requests (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        provider TEXT NOT NULL,
                        path TEXT NOT NULL,
                        mode TEXT NOT NULL,
                        status_code INTEGER NOT NULL,
                        blocks_seen INTEGER NOT NULL DEFAULT 0,
                        blocks_compressed INTEGER NOT NULL DEFAULT 0,
                        cache_reused INTEGER NOT NULL DEFAULT 0,
                        original_tokens INTEGER NOT NULL DEFAULT 0,
                        compressed_tokens INTEGER NOT NULL DEFAULT 0,
                        raw_retry INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS raw_pins (
                        pin_key TEXT PRIMARY KEY,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                conn.commit()
            finally:
                if close:
                    conn.close()

    def get_decision(self, content_hash: str) -> dict[str, Any] | None:
        with self._lock:
            conn, close = self._conn()
            try:
                row = conn.execute(
                    """
                    SELECT decision, replacement_text, recovery_handle, original_tokens, compressed_tokens
                    FROM block_decisions WHERE content_hash = ?
                    """,
                    (content_hash,),
                ).fetchone()
                if not row:
                    return None
                return {
                    "decision": row[0],
                    "replacement_text": row[1],
                    "recovery_handle": row[2] or None,
                    "original_tokens": row[3],
                    "compressed_tokens": row[4],
                }
            finally:
                if close:
                    conn.close()

    def put_decision(
        self,
        content_hash: str,
        decision: str,
        replacement_text: str,
        recovery_handle: str | None,
        original_tokens: int,
        compressed_tokens: int,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn, close = self._conn()
            try:
                # First decision wins forever (INSERT OR IGNORE) for cache-prefix stability
                conn.execute(
                    """
                    INSERT OR IGNORE INTO block_decisions
                    (content_hash, decision, replacement_text, recovery_handle,
                     original_tokens, compressed_tokens, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        content_hash,
                        decision,
                        replacement_text,
                        recovery_handle or "",
                        original_tokens,
                        compressed_tokens,
                        now,
                    ),
                )
                conn.commit()
            finally:
                if close:
                    conn.close()

    def is_pinned_raw(self, pin_key: str) -> bool:
        if not pin_key:
            return False
        with self._lock:
            conn, close = self._conn()
            try:
                row = conn.execute("SELECT 1 FROM raw_pins WHERE pin_key = ?", (pin_key,)).fetchone()
                return row is not None
            finally:
                if close:
                    conn.close()

    def pin_raw(self, pin_key: str) -> None:
        if not pin_key:
            return
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn, close = self._conn()
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO raw_pins (pin_key, created_at) VALUES (?, ?)",
                    (pin_key, now),
                )
                conn.commit()
            finally:
                if close:
                    conn.close()

    def record_request(
        self,
        provider: str,
        path: str,
        mode: str,
        status_code: int,
        blocks_seen: int,
        blocks_compressed: int,
        cache_reused: int,
        original_tokens: int,
        compressed_tokens: int,
        raw_retry: bool = False,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn, close = self._conn()
            try:
                conn.execute(
                    """
                    INSERT INTO proxy_requests
                    (provider, path, mode, status_code, blocks_seen, blocks_compressed,
                     cache_reused, original_tokens, compressed_tokens, raw_retry, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        provider,
                        path,
                        mode,
                        status_code,
                        blocks_seen,
                        blocks_compressed,
                        cache_reused,
                        original_tokens,
                        compressed_tokens,
                        1 if raw_retry else 0,
                        now,
                    ),
                )
                conn.commit()
            finally:
                if close:
                    conn.close()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            conn, close = self._conn()
            try:
                row = conn.execute(
                    """
                    SELECT COUNT(*),
                           COALESCE(SUM(blocks_seen), 0),
                           COALESCE(SUM(blocks_compressed), 0),
                           COALESCE(SUM(cache_reused), 0),
                           COALESCE(SUM(original_tokens), 0),
                           COALESCE(SUM(compressed_tokens), 0),
                           COALESCE(SUM(raw_retry), 0)
                    FROM proxy_requests
                    """
                ).fetchone()
                decisions = conn.execute("SELECT COUNT(*) FROM block_decisions").fetchone()[0]
                return {
                    "requests": row[0],
                    "blocks_seen": row[1],
                    "blocks_compressed": row[2],
                    "cache_decisions_reused": row[3],
                    "original_tokens": row[4],
                    "compressed_tokens": row[5],
                    "tokens_saved": max(0, row[4] - row[5]),
                    "raw_retries": row[6],
                    "memoized_blocks": decisions,
                    "db_path": self.db_path,
                    "basis": "inferred",
                }
            finally:
                if close:
                    conn.close()


class PayloadTransformer:
    """Provider-aware, cache-prefix-stable request payload transformer."""

    def __init__(
        self,
        compressor: Compress,
        prefix_cache: PrefixCacheStore,
        mode: str = "compress",
    ):
        self.compressor = compressor
        self.prefix_cache = prefix_cache
        self.mode = mode if mode in ("compress", "record") else "record"

    def _transform_block(
        self,
        text: str,
        exempt: bool,
        metrics: dict[str, int],
        pinned_raw: bool,
    ) -> str:
        if not isinstance(text, str) or not text:
            return text

        metrics["blocks_seen"] += 1
        h = hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()

        # First-decision wins forever for prompt-cache stability!
        cached = self.prefix_cache.get_decision(h)
        if cached is not None:
            metrics["cache_reused"] += 1
            if cached["decision"] == "compressed" and not pinned_raw and not exempt:
                metrics["blocks_compressed"] += 1
                metrics["original_tokens"] += cached["original_tokens"]
                metrics["compressed_tokens"] += cached["compressed_tokens"]
                return cached["replacement_text"]
            tok = cached["original_tokens"] or count_tokens(text)
            metrics["original_tokens"] += tok
            metrics["compressed_tokens"] += tok
            return text

        orig_tok = count_tokens(text)
        if self.mode != "compress" or exempt or pinned_raw:
            self.prefix_cache.put_decision(h, "raw", "", None, orig_tok, orig_tok)
            metrics["original_tokens"] += orig_tok
            metrics["compressed_tokens"] += orig_tok
            return text

        res = self.compressor.compress(text, metadata={"source": "proxy"})
        if res["compressed_tokens"] < res["original_tokens"] and res["text"] != text:
            self.prefix_cache.put_decision(
                h,
                "compressed",
                res["text"],
                res.get("recovery_handle"),
                res["original_tokens"],
                res["compressed_tokens"],
            )
            metrics["blocks_compressed"] += 1
            metrics["original_tokens"] += res["original_tokens"]
            metrics["compressed_tokens"] += res["compressed_tokens"]
            return res["text"]

        self.prefix_cache.put_decision(h, "raw", "", None, orig_tok, orig_tok)
        metrics["original_tokens"] += orig_tok
        metrics["compressed_tokens"] += orig_tok
        return text

    def transform_json_body(
        self, provider: str, body_bytes: bytes, pin_key: str = ""
    ) -> tuple[bytes, dict[str, int], bool]:
        """Transform tool results in a provider request body. Never rewrites user/system prompts."""
        metrics = {
            "blocks_seen": 0,
            "blocks_compressed": 0,
            "cache_reused": 0,
            "original_tokens": 0,
            "compressed_tokens": 0,
        }
        try:
            payload = json.loads(body_bytes.decode("utf-8"))
        except Exception:
            return body_bytes, metrics, False

        if not isinstance(payload, dict):
            return body_bytes, metrics, False

        pinned_raw = self.prefix_cache.is_pinned_raw(pin_key)
        changed = False

        if provider == "anthropic":
            changed = self._transform_anthropic(payload, metrics, pinned_raw)
        elif provider in ("openai", "compat"):
            changed = self._transform_openai(payload, metrics, pinned_raw)
        elif provider == "gemini":
            changed = self._transform_gemini(payload, metrics, pinned_raw)

        if not changed:
            return body_bytes, metrics, False

        new_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return new_bytes, metrics, True

    def _transform_anthropic(
        self, payload: dict[str, Any], metrics: dict[str, int], pinned_raw: bool
    ) -> bool:
        messages = payload.get("messages")
        if not isinstance(messages, list):
            return False

        # Map tool_use id -> tool name so recovery tool outputs stay verbatim
        tool_names: dict[str, str] = {}
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if isinstance(content, list):
                for blk in content:
                    if isinstance(blk, dict) and blk.get("type") == "tool_use":
                        tid = blk.get("id")
                        tname = blk.get("name")
                        if isinstance(tid, str) and isinstance(tname, str):
                            tool_names[tid] = tname

        changed = False
        for msg in messages:
            if not isinstance(msg, dict) or msg.get("role") != "user":
                continue
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for blk in content:
                if not isinstance(blk, dict) or blk.get("type") != "tool_result":
                    continue
                tname = tool_names.get(str(blk.get("tool_use_id") or ""))
                exempt = is_recovery_tool_name(tname)
                tr_content = blk.get("content")
                if isinstance(tr_content, str):
                    new_txt = self._transform_block(tr_content, exempt, metrics, pinned_raw)
                    if new_txt != tr_content:
                        blk["content"] = new_txt
                        changed = True
                elif isinstance(tr_content, list):
                    for part in tr_content:
                        if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                            old_txt = part["text"]
                            new_txt = self._transform_block(old_txt, exempt, metrics, pinned_raw)
                            if new_txt != old_txt:
                                part["text"] = new_txt
                                changed = True
        return changed

    def _transform_openai(
        self, payload: dict[str, Any], metrics: dict[str, int], pinned_raw: bool
    ) -> bool:
        changed = False

        # 1. Chat Completions (`messages`)
        messages = payload.get("messages")
        if isinstance(messages, list):
            call_names: dict[str, str] = {}
            for msg in messages:
                if not isinstance(msg, dict):
                    continue
                tcalls = msg.get("tool_calls")
                if isinstance(tcalls, list):
                    for tc in tcalls:
                        if isinstance(tc, dict):
                            cid = tc.get("id")
                            fn = tc.get("function") or {}
                            fname = fn.get("name") if isinstance(fn, dict) else None
                            if isinstance(cid, str) and isinstance(fname, str):
                                call_names[cid] = fname

            for msg in messages:
                if not isinstance(msg, dict) or msg.get("role") != "tool":
                    continue
                cname = msg.get("name") or call_names.get(str(msg.get("tool_call_id") or ""))
                exempt = is_recovery_tool_name(str(cname) if cname else None)
                content = msg.get("content")
                if isinstance(content, str):
                    new_txt = self._transform_block(content, exempt, metrics, pinned_raw)
                    if new_txt != content:
                        msg["content"] = new_txt
                        changed = True

        # 2. Responses API (`input`)
        inp = payload.get("input")
        if isinstance(inp, list):
            resp_call_names: dict[str, str] = {}
            for item in inp:
                if isinstance(item, dict) and item.get("type") == "function_call":
                    cid = item.get("call_id") or item.get("id")
                    fname = item.get("name")
                    if isinstance(cid, str) and isinstance(fname, str):
                        resp_call_names[cid] = fname

            for item in inp:
                if not isinstance(item, dict) or item.get("type") != "function_call_output":
                    continue
                cid = str(item.get("call_id") or "")
                exempt = is_recovery_tool_name(resp_call_names.get(cid))
                output = item.get("output")
                if isinstance(output, str):
                    new_txt = self._transform_block(output, exempt, metrics, pinned_raw)
                    if new_txt != output:
                        item["output"] = new_txt
                        changed = True

        return changed

    def _transform_gemini(
        self, payload: dict[str, Any], metrics: dict[str, int], pinned_raw: bool
    ) -> bool:
        contents = payload.get("contents")
        if not isinstance(contents, list):
            return False

        changed = False
        for item in contents:
            if not isinstance(item, dict):
                continue
            parts = item.get("parts")
            if not isinstance(parts, list):
                continue
            for part in parts:
                if not isinstance(part, dict):
                    continue
                fr = part.get("functionResponse")
                if not isinstance(fr, dict):
                    continue
                exempt = is_recovery_tool_name(str(fr.get("name") or ""))
                resp_obj = fr.get("response")
                if isinstance(resp_obj, dict):
                    for key in ("output", "result", "content", "text", "stdout"):
                        val = resp_obj.get(key)
                        if isinstance(val, str):
                            new_txt = self._transform_block(val, exempt, metrics, pinned_raw)
                            if new_txt != val:
                                resp_obj[key] = new_txt
                                changed = True
        return changed


def resolve_route(
    path: str, upstreams: dict[str, str]
) -> tuple[str, str, str] | None:
    """Resolve incoming proxy path to `(provider, upstream_base_url, upstream_path)`."""
    if path.startswith("/anthropic/"):
        return "anthropic", upstreams["anthropic"], path[len("/anthropic"):]
    if path.startswith("/openai/"):
        return "openai", upstreams["openai"], path[len("/openai"):]
    if path.startswith("/gemini/"):
        return "gemini", upstreams["gemini"], path[len("/gemini"):]
    if path.startswith("/compat/"):
        base = upstreams.get("compat") or upstreams["openai"]
        return "compat", base, path[len("/compat"):]

    # Native drop-in paths (when agent sets ANTHROPIC_BASE_URL / OPENAI_BASE_URL / GEMINI_API_BASE_URL directly)
    if path.startswith("/v1/messages"):
        return "anthropic", upstreams["anthropic"], path
    if path.startswith(("/v1/chat/completions", "/v1/responses", "/v1/models", "/responses", "/chat/completions")):
        return "openai", upstreams["openai"], path
    if path.startswith("/v1beta/") or path.startswith("/v1/models/"):
        return "gemini", upstreams["gemini"], path
    if upstreams.get("compat"):
        return "compat", upstreams["compat"], path
    return None


def _is_loopback(host: str) -> bool:
    return host in ("127.0.0.1", "localhost", "::1")


def create_proxy_server(
    host: str = "127.0.0.1",
    port: int = 8787,
    mode: str = "compress",
    upstreams: dict[str, str] | None = None,
    compressor: Compress | None = None,
    prefix_cache: PrefixCacheStore | None = None,
    auth_token: str | None = None,
    response_header_timeout: float = 300.0,
) -> ThreadingHTTPServer:
    """Create a configured, cache-safe Siyaq ThreadingHTTPServer."""
    eff_token = auth_token if auth_token is not None else os.environ.get("SIYAQ_AUTH_TOKEN")
    if not _is_loopback(host) and not eff_token:
        raise ValueError("Non-loopback proxy bind requires SIYAQ_AUTH_TOKEN (fail-closed).")

    merged_upstreams = dict(DEFAULT_UPSTREAMS)
    if os.environ.get("SIYAQ_ANTHROPIC_UPSTREAM"):
        merged_upstreams["anthropic"] = os.environ["SIYAQ_ANTHROPIC_UPSTREAM"].rstrip("/")
    if os.environ.get("SIYAQ_OPENAI_UPSTREAM"):
        merged_upstreams["openai"] = os.environ["SIYAQ_OPENAI_UPSTREAM"].rstrip("/")
    if os.environ.get("SIYAQ_GEMINI_UPSTREAM"):
        merged_upstreams["gemini"] = os.environ["SIYAQ_GEMINI_UPSTREAM"].rstrip("/")
    if os.environ.get("SIYAQ_COMPAT_UPSTREAM"):
        merged_upstreams["compat"] = os.environ["SIYAQ_COMPAT_UPSTREAM"].rstrip("/")
    if upstreams:
        for k, v in upstreams.items():
            merged_upstreams[k] = v.rstrip("/")

    comp = compressor or Compress()
    pcache = prefix_cache or PrefixCacheStore()
    transformer = PayloadTransformer(comp, pcache, mode=mode)

    class SiyaqProxyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # Keep stdout completely clean; optional debug logging to stderr
            if os.environ.get("SIYAQ_PROXY_DEBUG"):
                super().log_message(format, *args)

        def _send_json(self, code: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            if not eff_token:
                return True
            hdr = self.headers.get("x-siyaq-auth") or ""
            return hdr == eff_token

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path in ("/health", "/health/ready"):
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "service": "siyaq-proxy",
                        "version": __version__,
                        "mode": transformer.mode,
                        "billing": "byok",
                    },
                )
                return
            if parsed.path == "/stats":
                if not self._check_auth():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                self._send_json(200, pcache.stats())
                return
            self._proxy_request("GET")

        def do_POST(self) -> None:
            self._proxy_request("POST")

        def do_PUT(self) -> None:
            self._proxy_request("PUT")

        def do_DELETE(self) -> None:
            self._proxy_request("DELETE")

        def _proxy_request(self, method: str) -> None:
            if not self._check_auth():
                self._send_json(401, {"error": "unauthorized"})
                return

            parsed_in = urllib.parse.urlsplit(self.path)
            route = resolve_route(parsed_in.path, merged_upstreams)
            if route is None:
                self._send_json(404, {"error": f"Unknown proxy route: {parsed_in.path}"})
                return

            provider, upstream_base, upstream_path = route
            if parsed_in.query:
                upstream_path = f"{upstream_path}?{parsed_in.query}"

            content_len = int(self.headers.get("Content-Length") or "0")
            raw_body = self.rfile.read(content_len) if content_len > 0 else b""

            passthrough_hdr = (self.headers.get("x-siyaq-passthrough") or "").strip().lower() in ("1", "true", "yes")
            content_encoding = (self.headers.get("Content-Encoding") or "").strip()
            content_type = (self.headers.get("Content-Type") or "").lower()
            pin_key = self.headers.get("x-siyaq-session") or ""

            send_body = raw_body
            metrics = {
                "blocks_seen": 0,
                "blocks_compressed": 0,
                "cache_reused": 0,
                "original_tokens": 0,
                "compressed_tokens": 0,
            }
            transformed = False

            if (
                method == "POST"
                and raw_body
                and not passthrough_hdr
                and not content_encoding
                and "json" in content_type
            ):
                send_body, metrics, transformed = transformer.transform_json_body(
                    provider, raw_body, pin_key=pin_key
                )

            out_headers = self._build_upstream_headers(len(send_body))

            # Forward upstream (with single raw-retry on 4xx != 429 when transformed)
            raw_retry = False
            try:
                conn, resp = self._send_upstream(upstream_base, method, upstream_path, send_body, out_headers)
                if transformed and 400 <= resp.status < 500 and resp.status != 429:
                    # Drain and retry once with exact original bytes
                    try:
                        resp.read()
                    finally:
                        conn.close()
                    raw_retry = True
                    retry_headers = self._build_upstream_headers(len(raw_body))
                    conn, resp = self._send_upstream(upstream_base, method, upstream_path, raw_body, retry_headers)
                    if 200 <= resp.status < 300 and pin_key:
                        pcache.pin_raw(pin_key)
            except Exception as exc:
                self._send_json(502, {"error": f"siyaq_upstream_error: {exc}"})
                return

            try:
                self.send_response(resp.status, resp.reason)
                is_sse = False
                has_length = False
                for k, v in resp.getheaders():
                    kl = k.lower()
                    if kl in _HOP_BY_HOP_HEADERS:
                        continue
                    if kl == "content-type" and "text/event-stream" in v.lower():
                        is_sse = True
                    if kl == "content-length":
                        has_length = True
                    self.send_header(k, v)
                if not has_length and not is_sse:
                    # Buffer non-streaming response to emit clean Content-Length for HTTP/1.1
                    payload = resp.read()
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    self.wfile.flush()
                elif is_sse:
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                    # Stream chunks immediately to client without buffering
                    while True:
                        chunk = resp.read(1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
                else:
                    self.end_headers()
                    while True:
                        chunk = resp.read(16384)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()

                pcache.record_request(
                    provider=provider,
                    path=parsed_in.path,
                    mode=transformer.mode,
                    status_code=resp.status,
                    blocks_seen=metrics["blocks_seen"],
                    blocks_compressed=metrics["blocks_compressed"],
                    cache_reused=metrics["cache_reused"],
                    original_tokens=metrics["original_tokens"],
                    compressed_tokens=metrics["compressed_tokens"],
                    raw_retry=raw_retry,
                )
            finally:
                conn.close()

        def _build_upstream_headers(self, body_len: int) -> dict[str, str]:
            hdrs: dict[str, str] = {}
            for k, v in self.headers.items():
                kl = k.lower()
                if kl in _HOP_BY_HOP_HEADERS or kl.startswith("x-siyaq-"):
                    continue
                hdrs[k] = v
            hdrs["Content-Length"] = str(body_len)
            return hdrs

        def _send_upstream(
            self,
            upstream_base: str,
            method: str,
            upstream_path: str,
            body: bytes,
            headers: dict[str, str],
        ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
            parsed = urllib.parse.urlsplit(upstream_base)
            scheme = parsed.scheme.lower()
            target_host = parsed.hostname or ""
            target_port = parsed.port or (443 if scheme == "https" else 80)
            base_prefix = parsed.path.rstrip("/")
            full_path = f"{base_prefix}{upstream_path}" if base_prefix else upstream_path

            if scheme == "https":
                ctx = ssl.create_default_context()
                conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                    target_host, target_port, timeout=response_header_timeout, context=ctx
                )
            else:
                conn = http.client.HTTPConnection(
                    target_host, target_port, timeout=response_header_timeout
                )

            hdrs = dict(headers)
            hdrs["Host"] = f"{target_host}:{target_port}" if parsed.port else target_host
            conn.request(method, full_path, body=body if body else None, headers=hdrs)
            resp = conn.getresponse()
            return conn, resp

    class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    server = _ReusableThreadingHTTPServer((host, port), SiyaqProxyHandler)
    server.siyaq_prefix_cache = pcache  # type: ignore[attr-defined]
    server.siyaq_compressor = comp  # type: ignore[attr-defined]
    server.siyaq_mode = transformer.mode  # type: ignore[attr-defined]
    return server


def run_proxy(
    host: str = "127.0.0.1",
    port: int = 8787,
    mode: str = "compress",
    upstreams: dict[str, str] | None = None,
) -> None:
    """Start the blocking Siyaq local proxy."""
    server = create_proxy_server(host=host, port=port, mode=mode, upstreams=upstreams)
    actual_port = server.server_address[1]
    print(f"Siyaq proxy listening on http://{host}:{actual_port} (mode={mode})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
