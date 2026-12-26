"""Tests for Siyaq stdio MCP server (protocol, all 5 tools, resilience, zero-egress check)."""

from __future__ import annotations

import ast
import io
import json
from pathlib import Path
import unittest

from siyaq.mcp_server import SiyaqMCPServer


class TestMCPServer(unittest.TestCase):
    def setUp(self) -> None:
        self.server = SiyaqMCPServer(ephemeral=True)

    def test_zero_egress_no_network_imports(self) -> None:
        src_path = Path(__file__).resolve().parent.parent / "siyaq" / "mcp_server.py"
        tree = ast.parse(src_path.read_text(encoding="utf-8"))
        forbidden = {"urllib", "http", "socket", "ssl", "subprocess", "requests", "httpx", "aiohttp"}
        found: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    found.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                found.add(node.module.split(".")[0])
        self.assertEqual(found & forbidden, set(), f"Forbidden network/exec imports in mcp_server.py: {found & forbidden}")

    def test_initialize_and_tools_list(self) -> None:
        init_res = self.server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2026-01-01"}}
        )
        self.assertEqual(init_res["id"], 1)
        self.assertEqual(init_res["result"]["serverInfo"]["name"], "siyaq")

        list_res = self.server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [t["name"] for t in list_res["result"]["tools"]]
        self.assertEqual(
            names,
            ["siyaq_compress", "siyaq_retrieve", "siyaq_recall", "siyaq_remember", "siyaq_feedback"],
        )

    def test_compress_retrieve_and_memory_roundtrip(self) -> None:
        noisy = "\n".join(f"2026-12-26 09:00:{i:02d} INFO req-abcdef1234 OK {i}ms" for i in range(25))
        comp_res = self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "siyaq_compress", "arguments": {"text": noisy}},
            }
        )
        self.assertFalse(comp_res["result"]["isError"])
        payload = json.loads(comp_res["result"]["content"][0]["text"])
        handle = payload["recovery_handle"]
        self.assertIsNotNone(handle)

        ret_res = self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "siyaq_retrieve", "arguments": {"handle": handle}},
            }
        )
        self.assertFalse(ret_res["result"]["isError"])
        ret_payload = json.loads(ret_res["result"]["content"][0]["text"])
        self.assertEqual(ret_payload["text"], noisy)

        # Remember -> recall -> feedback
        rem_res = self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {
                    "name": "siyaq_remember",
                    "arguments": {
                        "content": "Always run python3 -m unittest discover before tagging",
                        "category": "testing",
                        "scope": "global",
                    },
                },
            }
        )
        bid = json.loads(rem_res["result"]["content"][0]["text"])["bullet_id"]

        fb_res = self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {"name": "siyaq_feedback", "arguments": {"bullet_id": bid, "helpful": True}},
            }
        )
        self.assertFalse(fb_res["result"]["isError"])

        rec_res = self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 14,
                "method": "tools/call",
                "params": {"name": "siyaq_recall", "arguments": {"query": "unittest", "scope": "global"}},
            }
        )
        recalled = json.loads(rec_res["result"]["content"][0]["text"])
        self.assertEqual(recalled["count"], 1)
        self.assertEqual(recalled["bullets"][0]["helpful_count"], 1)

    def test_stdio_resilience_malformed_json_and_batch(self) -> None:
        stream_in = io.StringIO(
            "not valid json\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
            + json.dumps([
                {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                {"jsonrpc": "2.0", "id": 2, "method": "unknown/method"},
            ]) + "\n"
        )
        stream_out = io.StringIO()
        self.server.serve_stdio(stdin=stream_in, stdout=stream_out)

        lines = [json.loads(ln) for ln in stream_out.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["error"]["code"], -32700)
        self.assertIsInstance(lines[1], list)
        self.assertEqual(lines[1][0]["result"], {})
        self.assertEqual(lines[1][1]["error"]["code"], -32601)


if __name__ == "__main__":
    unittest.main()
