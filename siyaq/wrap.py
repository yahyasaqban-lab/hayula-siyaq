"""Siyaq Wrap — launch any CLI coding agent routed through the local Siyaq proxy.

Usage:
    siyaq wrap claude -- ...
    siyaq wrap codex -- ...
    siyaq wrap gemini -- ...
    siyaq wrap agy -- ...
    siyaq wrap opencode -- ...
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import urllib.request
from typing import Any

from .proxy import create_proxy_server

AGENT_ENV_PROFILES: dict[str, dict[str, str]] = {
    "claude": {
        "ANTHROPIC_BASE_URL": "{base}/anthropic",
    },
    "codex": {
        "OPENAI_BASE_URL": "{base}/openai/v1",
    },
    "gemini": {
        "GEMINI_API_BASE_URL": "{base}/gemini",
        "GOOGLE_GEMINI_BASE_URL": "{base}/gemini",
    },
    "agy": {
        "ANTHROPIC_BASE_URL": "{base}/anthropic",
        "OPENAI_BASE_URL": "{base}/openai/v1",
        "GEMINI_API_BASE_URL": "{base}/gemini",
        "GOOGLE_GEMINI_BASE_URL": "{base}/gemini",
    },
    "default": {
        "ANTHROPIC_BASE_URL": "{base}/anthropic",
        "OPENAI_BASE_URL": "{base}/openai/v1",
        "GEMINI_API_BASE_URL": "{base}/gemini",
        "GOOGLE_GEMINI_BASE_URL": "{base}/gemini",
    },
}


def _proxy_alive(url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/health", timeout=0.5) as resp:
            return resp.status == 200
    except Exception:
        return False


def build_wrap_env(agent: str, proxy_base_url: str, base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Build environment variables pointing `agent` at `proxy_base_url`."""
    env = dict(base_env if base_env is not None else os.environ)
    key = agent.strip().lower()
    profile = AGENT_ENV_PROFILES.get(key, AGENT_ENV_PROFILES["default"])
    base = proxy_base_url.rstrip("/")
    for env_k, tpl in profile.items():
        env[env_k] = tpl.format(base=base)
    env["SIYAQ_PROXY_URL"] = base
    return env


def run_wrapped_agent(
    agent: str,
    agent_args: list[str],
    mode: str = "compress",
    proxy_url: str | None = None,
) -> int:
    """Ensure a local Siyaq proxy is running, launch `agent`, and return its exit code."""
    exe = shutil.which(agent)
    if not exe:
        sys.stderr.write(f"[siyaq wrap] Agent binary not found on PATH: {agent}\n")
        return 127

    target_url = proxy_url or os.environ.get("SIYAQ_PROXY_URL")
    ephemeral_server = None
    thread = None

    if target_url and _proxy_alive(target_url):
        base_url = target_url.rstrip("/")
    else:
        ephemeral_server = create_proxy_server(host="127.0.0.1", port=0, mode=mode)
        port = ephemeral_server.server_address[1]
        base_url = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=ephemeral_server.serve_forever, daemon=True)
        thread.start()

    env = build_wrap_env(agent, base_url)
    try:
        proc = subprocess.run([exe, *agent_args], env=env)
        return proc.returncode
    finally:
        if ephemeral_server is not None:
            ephemeral_server.shutdown()
            ephemeral_server.server_close()
