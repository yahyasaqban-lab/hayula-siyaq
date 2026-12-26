"""End-to-end tests for Siyaq local HTTP proxy (Anthropic, OpenAI, Gemini, SSE, 0-cache-bust, 4xx retry)."""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from siyaq.ccr import CCRStore
from siyaq.compress import Compress
from siyaq.proxy import PrefixCacheStore, create_proxy_server


class TestSiyaqProxy(unittest.TestCase):
    def setUp(self) -> None:
        self.received_requests: list[dict] = []
        self.reject_compressed_once = False
        received = self.received_requests
        test_case = self

        class MockUpstream(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length)
                body = json.loads(raw.decode("utf-8"))
                received.append({"path": self.path, "body": body, "raw": raw})

                if test_case.reject_compressed_once and b"siyaq:" in raw:
                    test_case.reject_compressed_once = False
                    err = json.dumps({"error": "simulated 400 on transformed body"}).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return

                if body.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    for chunk in (b"data: {\"delta\":\"ok1\"}\n\n", b"data: {\"delta\":\"ok2\"}\n\n"):
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    return

                resp = json.dumps({"ok": True, "echo_path": self.path}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
        self.upstream_port = self.upstream.server_address[1]
        self.upstream_thread = threading.Thread(target=self.upstream.serve_forever, daemon=True)
        self.upstream_thread.start()

        up_url = f"http://127.0.0.1:{self.upstream_port}"
        self.ccr = CCRStore(ephemeral=True)
        self.comp = Compress(ccr=self.ccr)
        self.pcache = PrefixCacheStore(ephemeral=True)
        self.proxy = create_proxy_server(
            host="127.0.0.1",
            port=0,
            mode="compress",
            upstreams={"anthropic": up_url, "openai": up_url, "gemini": up_url},
            compressor=self.comp,
            prefix_cache=self.pcache,
        )
        self.proxy_port = self.proxy.server_address[1]
        self.proxy_thread = threading.Thread(target=self.proxy.serve_forever, daemon=True)
        self.proxy_thread.start()

    def tearDown(self) -> None:
        self.proxy.shutdown()
        self.proxy.server_close()
        self.upstream.shutdown()
        self.upstream.server_close()

    def _post(self, path: str, payload: dict, headers: dict | None = None) -> tuple[int, bytes]:
        url = f"http://127.0.0.1:{self.proxy_port}{path}"
        hdrs = {"Content-Type": "application/json"}
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=hdrs, method="POST")
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read()

    def test_anthropic_compress_cache_stability_and_recovery_exemption(self) -> None:
        noisy_log = "\n".join(
            f"2026-12-26 09:00:{i:02d} INFO req-abc123456789 handled GET /api/v1/items in {12 + i}ms"
            for i in range(30)
        )
        user_prompt = "Summarize any errors in the log."
        turn1 = {
            "model": "claude-sonnet-test",
            "system": "You are a helpful coding assistant.",
            "messages": [
                {"role": "user", "content": user_prompt},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "bash", "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": noisy_log}]},
            ],
        }
        status, _ = self._post("/v1/messages", turn1)
        self.assertEqual(status, 200)
        fwd1 = self.received_requests[-1]["body"]
        # User prompt and system prompt are never touched
        self.assertEqual(fwd1["messages"][0]["content"], user_prompt)
        self.assertEqual(fwd1["system"], "You are a helpful coding assistant.")
        compressed_t1 = fwd1["messages"][2]["content"][0]["content"]
        self.assertIn("retrieve(\"ccr_", compressed_t1)
        self.assertLess(len(compressed_t1), len(noisy_log))

        # Turn 2 resends turn 1 history + adds a recovery call (`siyaq_retrieve`) returning the full noisy_log!
        turn2 = {
            "model": "claude-sonnet-test",
            "system": "You are a helpful coding assistant.",
            "messages": turn1["messages"] + [
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t2", "name": "siyaq_retrieve", "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t2", "content": noisy_log}]},
            ],
        }
        status2, _ = self._post("/v1/messages", turn2)
        self.assertEqual(status2, 200)
        fwd2 = self.received_requests[-1]["body"]
        # Prompt-cache stability: turn 1 tool_result is BYTE-IDENTICAL in turn 2 (0 cache busts!)
        self.assertEqual(fwd2["messages"][2]["content"][0]["content"], compressed_t1)
        # Recovery exemption: siyaq_retrieve tool_result is forwarded VERBATIM!
        self.assertEqual(fwd2["messages"][4]["content"][0]["content"], noisy_log)

    def test_openai_responses_and_gemini_and_sse(self) -> None:
        noisy = "\n".join(f"tests/test_x.py::test_fn_{i} PASSED" for i in range(35))
        # OpenAI Responses API
        st, _ = self._post(
            "/v1/responses",
            {
                "model": "gpt-test",
                "input": [
                    {"type": "function_call", "call_id": "c1", "name": "shell"},
                    {"type": "function_call_output", "call_id": "c1", "output": noisy},
                ],
            },
        )
        self.assertEqual(st, 200)
        self.assertIn("siyaq", self.received_requests[-1]["body"]["input"][1]["output"])

        # Gemini GenerateContent
        st_g, _ = self._post(
            "/gemini/v1beta/models/gemini-2.5-pro:generateContent",
            {
                "contents": [
                    {
                        "role": "function",
                        "parts": [{"functionResponse": {"name": "run_tests", "response": {"output": noisy}}}],
                    }
                ]
            },
        )
        self.assertEqual(st_g, 200)
        self.assertIn(
            "siyaq",
            self.received_requests[-1]["body"]["contents"][0]["parts"][0]["functionResponse"]["response"]["output"],
        )

        # SSE streaming
        st_sse, body_sse = self._post("/v1/messages", {"model": "x", "stream": True, "messages": []})
        self.assertEqual(st_sse, 200)
        self.assertIn(b"ok1", body_sse)
        self.assertIn(b"ok2", body_sse)

    def test_4xx_raw_retry_and_session_pin(self) -> None:
        noisy = "\n".join(f"2026-12-26 10:00:{i:02d} INFO req-999999999999 ping {i}ms" for i in range(25))
        self.reject_compressed_once = True
        payload = {
            "model": "gpt-test",
            "messages": [
                {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "bash"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": noisy},
            ],
        }
        st, _ = self._post("/v1/chat/completions", payload, headers={"x-siyaq-session": "sess-pin-1"})
        self.assertEqual(st, 200)
        # Upstream saw transformed request (400) then raw retry (200)
        self.assertEqual(self.received_requests[-1]["body"]["messages"][1]["content"], noisy)

        # Subsequent request on same pinned session goes raw immediately
        st2, _ = self._post("/v1/chat/completions", payload, headers={"x-siyaq-session": "sess-pin-1"})
        self.assertEqual(st2, 200)
        self.assertEqual(self.received_requests[-1]["body"]["messages"][1]["content"], noisy)

    def test_non_loopback_requires_auth_token(self) -> None:
        with self.assertRaises(ValueError):
            create_proxy_server(host="0.0.0.0", port=0, auth_token="")


if __name__ == "__main__":
    unittest.main()
