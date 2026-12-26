#!/usr/bin/env python3
"""Siyaq SessionStart hook for Claude Code and Codex CLI.

Invariants:
  - Never blocks a session: silent-fails with exit 0 on any error.
  - Reads stdin non-destructively (does not hang on open pipes).
  - Injects concise Siyaq rules plus top repo/global bullet memory entries within a strict token cap.
"""

from __future__ import annotations

import argparse
import json
import os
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
        parser.add_argument("--subagent", action="store_true")
        parser.add_argument("--budget", type=int, default=400)
        args, _ = parser.parse_known_args()

        payload = _read_hook_stdin()
        cwd = payload.get("cwd") or os.getcwd()

        _bootstrap_import()
        from siyaq.remember import Remember, detect_repo_scope

        scope = detect_repo_scope(cwd)
        mem = Remember()
        recalled = mem.recall(query="", scope=scope, include_global=True, token_budget=args.budget, limit=8)

        lines = [
            "Siyaq active: concise technical prose (answer first; keep code, paths, numbers, errors verbatim).",
            "For folded CCR handles (`ccr_...`), call `siyaq_retrieve(handle, query?)` instead of re-running commands.",
        ]
        if recalled["bullets"]:
            lines.append(f"Top learned bullets ({scope} + global):")
            for b in recalled["bullets"]:
                snippet = b["content"].replace("\n", " ").strip()
                lines.append(
                    f"- [{b['category']}] ({b['bullet_id'][:8]}, +{b['helpful_count']}/-{b['harmful_count']}) {snippet}"
                )

        context_text = "\n".join(lines)
        event_name = "SubagentStart" if args.subagent else "SessionStart"
        out = {
            "hookSpecificOutput": {
                "hookEventName": event_name,
                "additionalContext": context_text,
            }
        }
        sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    except Exception:
        # Hooks must never block a session
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
