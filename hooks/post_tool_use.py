#!/usr/bin/env python3
"""Siyaq PostToolUse hook for Claude Code.

Captures oversized tool outputs (> threshold tokens) into the CCR recovery store
and emits a lightweight advisory context note with the `ccr_...` handle so the
agent knows the exact payload is durably indexed for query-narrowed retrieval.

Invariants:
  - Silent-fails with exit 0 on any error; never blocks tool execution.
  - Skips recovery tools (`siyaq_retrieve`).
"""

from __future__ import annotations

import argparse
import json
import select
import sys
from pathlib import Path


def _read_hook_stdin(timeout: float = 0.2) -> dict:
    try:
        if sys.stdin.isatty():
            return {}
        ready, _, _ = select.select([sys.stdin], [], [], timeout)
        if not ready:
            return {}
        raw = sys.stdin.read()
        if not raw.strip():
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _bootstrap_import() -> None:
    try:
        import siyaq  # noqa: F401
        return
    except ImportError:
        pass
    here = Path(__file__).resolve()
    for candidate in (here.parent.parent, here.parent.parent.parent):
        if (candidate / "siyaq" / "__init__.py").exists():
            sys.path.insert(0, str(candidate))
            return


def main() -> int:
    try:
        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument("--agent", default="claude")
        parser.add_argument("--threshold", type=int, default=1200)
        args, _ = parser.parse_known_args()

        payload = _read_hook_stdin()
        tool_name = str(payload.get("tool_name") or "")
        if "siyaq_retrieve" in tool_name.lower():
            return 0

        resp = payload.get("tool_response")
        if isinstance(resp, dict):
            text = str(resp.get("stdout") or resp.get("output") or resp.get("content") or "")
        elif isinstance(resp, str):
            text = resp
        else:
            return 0

        if not text.strip():
            return 0

        _bootstrap_import()
        from siyaq.compress import Compress
        from siyaq.tokens import count_tokens

        toks = count_tokens(text)
        if toks < args.threshold:
            return 0

        comp = Compress()
        res = comp.compress(text, metadata={"source": f"hook:{args.agent}", "tool": tool_name})
        if res.get("recovery_handle"):
            note = (
                f"Siyaq CCR archived {tool_name} output (~{toks} inferred tokens, "
                f"compressible {res['ratio']}%) as {res['recovery_handle']}. "
                f"Use `siyaq_retrieve(\"{res['recovery_handle']}\", query=\"...\")` for targeted lookups "
                f"or wrap future noisy commands with `siyaq run -- <cmd>`."
            )
            out = {
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "additionalContext": note,
                }
            }
            sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
