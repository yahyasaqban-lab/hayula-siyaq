"""Siyaq MCP Server — zero-egress stdio JSON-RPC 2.0 server.

Exposes 5 tight, low-prefix-cost tools to any MCP host (Codex CLI, Claude Code,
Antigravity CLI/IDE, Gemini CLI, Cursor, OpenCode, Windsurf, Cline):
  1. siyaq_compress  — safe, content-aware compression with CCR persistence
  2. siyaq_retrieve  — byte-exact or query-narrowed CCR recovery (size-cap exempt)
  3. siyaq_recall    — BM25 x feedback-weighted, token-budgeted memory recall
  4. siyaq_remember  — record/merge a durable lesson bullet
  5. siyaq_feedback  — mark helpful/harmful, supersede, or forget a bullet

Invariants:
  - Zero egress: this module imports no networking or subprocess libraries.
  - stdout is strictly the JSON-RPC channel; diagnostics write to stderr only.
  - Resilient loop: malformed JSON returns -32700 and continues until EOF.
  - Tool exceptions never crash the server.
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from typing import Any, TextIO

from . import __version__
from .ccr import CCRStore
from .compress import Compress
from .remember import DEFAULT_TOKEN_BUDGET, Remember, detect_repo_scope

PROTOCOL_VERSION = "2024-11-05"
MAX_MESSAGE_BYTES = 16 * 1024 * 1024  # 16 MiB cap (exempt for siyaq_retrieve)

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "siyaq_compress",
        "description": (
            "Compress noisy CLI, test, log, diff, JSON, table, or HTML output while "
            "persisting the byte-exact original in CCR. Returns compressed text plus "
            "a recovery_handle (or original unchanged if not smaller in tokens)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Payload to compress."},
                "content_type": {
                    "type": "string",
                    "description": "Optional forced type: json, git-diff, test-report, traceback, docker, table, html, log, text.",
                },
                "max_tokens": {
                    "type": "integer",
                    "description": "Optional approximate token cap (only applied with CCR recovery).",
                },
            },
            "required": ["text"],
        },
    },
    {
        "name": "siyaq_retrieve",
        "description": (
            "Recover the byte-exact original payload for a CCR recovery_handle "
            "(e.g. ccr_...), or return a query-narrowed view of whole records/rows/lines."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "handle": {"type": "string", "description": "CCR recovery handle (ccr_...)."},
                "query": {"type": "string", "description": "Optional query to narrow returned whole units."},
                "verify_only": {
                    "type": "boolean",
                    "description": "If true, verify handle existence and return metadata only.",
                },
            },
            "required": ["handle"],
        },
    },
    {
        "name": "siyaq_recall",
        "description": (
            "Recall learned bullet memory entries ranked by BM25 relevance x helpful/harmful "
            "feedback score, packed strictly within token_budget."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query (empty returns top bullets by feedback)."},
                "category": {"type": "string", "description": "Optional category filter (e.g. coding, ops, testing)."},
                "scope": {
                    "type": "string",
                    "description": "Scope filter (default auto-detects repo:<name> + global; pass 'global' or 'all').",
                },
                "token_budget": {
                    "type": "integer",
                    "description": f"Max inferred tokens to return (default {DEFAULT_TOKEN_BUDGET}; 0 = unlimited).",
                },
                "limit": {"type": "integer", "description": "Max bullets to return (default 10)."},
            },
        },
    },
    {
        "name": "siyaq_remember",
        "description": (
            "Store a concise, reusable lesson in bullet memory. Automatically "
            "deduplicates near-identical lessons and reinforces helpful_count on merge."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "Concise actionable lesson to remember."},
                "category": {"type": "string", "description": "Category (default: general)."},
                "scope": {
                    "type": "string",
                    "description": "Scope: 'repo' (auto-detect current repo), 'global', or explicit 'repo:<name>'.",
                },
                "source": {"type": "string", "description": "Optional source context (tool, PR, task)."},
                "tags": {"type": "string", "description": "Optional comma-separated tags."},
            },
            "required": ["content"],
        },
    },
    {
        "name": "siyaq_feedback",
        "description": (
            "Give feedback on a recalled bullet: mark helpful/harmful, supersede "
            "with updated text (keeping audit history), or forget it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "bullet_id": {"type": "string", "description": "Target bullet_id."},
                "helpful": {"type": "boolean", "description": "True to upvote, False to downvote."},
                "supersede_content": {
                    "type": "string",
                    "description": "If provided, replaces bullet content while preserving history.",
                },
                "forget": {"type": "boolean", "description": "If true, soft-deletes the bullet."},
            },
            "required": ["bullet_id"],
        },
    },
]


def _tool_result(payload: Any, is_error: bool = False) -> dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2)
    return {
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }


class SiyaqMCPServer:
    """In-process JSON-RPC 2.0 MCP server handler."""

    def __init__(
        self,
        compressor: Compress | None = None,
        memory: Remember | None = None,
        ephemeral: bool | None = None,
    ):
        if ephemeral is None:
            ephemeral = os.environ.get("SIYAQ_MCP_EPHEMERAL", "").strip() in ("1", "true", "yes")
        if compressor is not None:
            self.compressor = compressor
        else:
            ccr = CCRStore(ephemeral=ephemeral)
            self.compressor = Compress(ccr=ccr)
        if memory is not None:
            self.memory = memory
        else:
            self.memory = Remember({"memory_db": ":memory:"} if ephemeral else None)

    def handle_message(self, raw_msg: Any) -> Any:
        """Process a decoded JSON-RPC request or batch; returns response dict/list or None for notifications."""
        if isinstance(raw_msg, list):
            if not raw_msg:
                return self._error(None, -32600, "Invalid Request: empty batch")
            responses = []
            for item in raw_msg:
                res = self._handle_single(item)
                if res is not None:
                    responses.append(res)
            return responses if responses else None
        return self._handle_single(raw_msg)

    def _handle_single(self, req: Any) -> dict[str, Any] | None:
        if not isinstance(req, dict):
            return self._error(None, -32600, "Invalid Request")

        req_id = req.get("id")
        is_notification = "id" not in req
        method = req.get("method")
        params = req.get("params") or {}

        if not isinstance(method, str):
            return None if is_notification else self._error(req_id, -32600, "Missing method")

        try:
            if method == "initialize":
                result = {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "siyaq", "version": __version__},
                }
                return None if is_notification else self._ok(req_id, result)

            if method in ("notifications/initialized", "notifications/cancelled"):
                return None

            if method == "ping":
                return None if is_notification else self._ok(req_id, {})

            if method == "tools/list":
                return None if is_notification else self._ok(req_id, {"tools": TOOL_DEFINITIONS})

            if method == "tools/call":
                if not isinstance(params, dict):
                    return None if is_notification else self._error(req_id, -32602, "Invalid params")
                name = params.get("name")
                args = params.get("arguments") or {}
                if not isinstance(name, str) or not isinstance(args, dict):
                    return None if is_notification else self._error(req_id, -32602, "Invalid tool call params")
                tool_res = self._call_tool(name, args)
                if not is_notification and name != "siyaq_retrieve":
                    encoded_len = len(json.dumps(tool_res, ensure_ascii=False).encode("utf-8"))
                    if encoded_len > MAX_MESSAGE_BYTES:
                        tool_res = _tool_result(
                            {"error_code": "siyaq_payload_too_large", "error": "Tool output exceeds 16 MiB cap."},
                            is_error=True,
                        )
                return None if is_notification else self._ok(req_id, tool_res)

            return None if is_notification else self._error(req_id, -32601, f"Method not found: {method}")
        except Exception as exc:
            sys.stderr.write(f"[siyaq-mcp] internal error in {method}: {exc}\n")
            return None if is_notification else self._error(req_id, -32603, f"siyaq_internal_error: {exc}")

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            if name == "siyaq_compress":
                text = args.get("text")
                if not isinstance(text, str):
                    return _tool_result(
                        {"error_code": "siyaq_invalid_args", "error": "'text' must be a string"},
                        is_error=True,
                    )
                res = self.compressor.compress(
                    text,
                    content_type=args.get("content_type"),
                    max_tokens=args.get("max_tokens"),
                )
                return _tool_result(res, is_error=False)

            if name == "siyaq_retrieve":
                handle = args.get("handle")
                if not isinstance(handle, str) or not handle.strip():
                    return _tool_result(
                        {"error_code": "siyaq_invalid_args", "error": "'handle' must be a non-empty string"},
                        is_error=True,
                    )
                res = self.compressor.retrieve(
                    handle=handle,
                    query=args.get("query"),
                    verify_only=bool(args.get("verify_only", False)),
                )
                if not res.get("found"):
                    return _tool_result(res, is_error=True)
                return _tool_result(res, is_error=False)

            if name == "siyaq_recall":
                raw_scope = args.get("scope")
                if raw_scope == "all":
                    scope = None
                    include_global = True
                elif raw_scope in (None, "", "auto", "repo"):
                    scope = detect_repo_scope()
                    include_global = True
                else:
                    scope = str(raw_scope)
                    include_global = scope != "global"

                budget = args.get("token_budget", DEFAULT_TOKEN_BUDGET)
                limit = args.get("limit", 10)
                res = self.memory.recall(
                    query=str(args.get("query") or ""),
                    category=args.get("category"),
                    scope=scope,
                    include_global=include_global,
                    token_budget=int(budget),
                    limit=int(limit),
                )
                return _tool_result(res, is_error=False)

            if name == "siyaq_remember":
                content = args.get("content")
                if not isinstance(content, str) or not content.strip():
                    return _tool_result(
                        {"error_code": "siyaq_invalid_args", "error": "'content' must be a non-empty string"},
                        is_error=True,
                    )
                raw_scope = args.get("scope") or "repo"
                scope = detect_repo_scope() if raw_scope in ("repo", "auto") else str(raw_scope)
                res = self.memory.add_bullet(
                    category=str(args.get("category") or "general"),
                    content=content,
                    source=str(args.get("source") or "mcp"),
                    tags=str(args.get("tags") or ""),
                    scope=scope,
                )
                is_err = res.get("status") == "error"
                return _tool_result(res, is_error=is_err)

            if name == "siyaq_feedback":
                bullet_id = args.get("bullet_id")
                if not isinstance(bullet_id, str) or not bullet_id.strip():
                    return _tool_result(
                        {"error_code": "siyaq_invalid_args", "error": "'bullet_id' is required"},
                        is_error=True,
                    )
                if args.get("forget"):
                    res = self.memory.forget(bullet_id)
                elif args.get("supersede_content"):
                    res = self.memory.supersede(bullet_id, str(args["supersede_content"]))
                elif "helpful" in args:
                    res = self.memory.mark(bullet_id, helpful=bool(args["helpful"]))
                else:
                    return _tool_result(
                        {
                            "error_code": "siyaq_invalid_args",
                            "error": "Provide 'helpful', 'supersede_content', or 'forget=true'.",
                        },
                        is_error=True,
                    )
                is_err = res.get("status") in ("error", "not_found")
                return _tool_result(res, is_error=is_err)

            return _tool_result(
                {"error_code": "siyaq_unknown_tool", "error": f"Unknown tool: {name}"},
                is_error=True,
            )
        except Exception as exc:
            sys.stderr.write(f"[siyaq-mcp] tool {name} failed: {traceback.format_exc()}\n")
            return _tool_result(
                {"error_code": "siyaq_tool_panicked", "error": str(exc)},
                is_error=True,
            )

    @staticmethod
    def _ok(req_id: Any, result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _error(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    def serve_stdio(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
        """Run the stdio JSON-RPC loop until EOF (supports NDJSON and Content-Length framing)."""
        inp = stdin or sys.stdin
        out = stdout or sys.stdout

        while True:
            line = inp.readline()
            if not line:
                break
            stripped = line.strip()
            if not stripped:
                continue

            # Support Content-Length framed messages if a client uses LSP framing
            if stripped.lower().startswith("content-length:"):
                try:
                    length = int(stripped.split(":", 1)[1].strip())
                except ValueError:
                    self._write_response(out, self._error(None, -32700, "Invalid Content-Length"))
                    continue
                # Consume headers until blank line
                while True:
                    hdr = inp.readline()
                    if not hdr or hdr.strip() == "":
                        break
                if length > MAX_MESSAGE_BYTES:
                    inp.read(length)
                    self._write_response(out, self._error(None, -32600, "siyaq_payload_too_large"))
                    continue
                payload_str = inp.read(length)
                if not payload_str:
                    break
                use_content_length = True
            else:
                if len(line.encode("utf-8")) > MAX_MESSAGE_BYTES:
                    self._write_response(out, self._error(None, -32600, "siyaq_payload_too_large"))
                    continue
                payload_str = stripped
                use_content_length = False

            try:
                decoded = json.loads(payload_str)
            except json.JSONDecodeError as exc:
                self._write_response(
                    out,
                    self._error(None, -32700, f"Parse error: {exc.msg}"),
                    content_length=use_content_length,
                )
                continue

            resp = self.handle_message(decoded)
            if resp is not None:
                self._write_response(out, resp, content_length=use_content_length)

    @staticmethod
    def _write_response(out: TextIO, payload: Any, content_length: bool = False) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if content_length:
            byte_len = len(raw.encode("utf-8"))
            out.write(f"Content-Length: {byte_len}\r\n\r\n{raw}")
        else:
            out.write(raw + "\n")
        out.flush()


def run_mcp_server(ephemeral: bool | None = None) -> None:
    """Entry point for `siyaq mcp`."""
    server = SiyaqMCPServer(ephemeral=ephemeral)
    server.serve_stdio()
