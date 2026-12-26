"""Siyaq CLI — unified interface for compression, CCR recovery, bullet memory, MCP, proxy, and agent installation."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from typing import Any

from . import __version__
from .ccr import CCRStore
from .compress import Compress
from .installer import AGENTS, detect_installed_agents, install_agents, resolve_siyaq_command, uninstall_agents
from .mcp_server import run_mcp_server
from .proxy import PrefixCacheStore, run_proxy
from .remember import DEFAULT_TOKEN_BUDGET, Remember, detect_repo_scope
from .tokens import token_counter_info
from .wrap import run_wrapped_agent


def _print_out(data: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    elif isinstance(data, str):
        print(data)
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))


def _cmd_run(args: argparse.Namespace) -> int:
    cmd = list(args.cmd)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        sys.stderr.write("siyaq run: missing command (usage: siyaq run -- <cmd> [args...])\n")
        return 2

    proc = subprocess.run(cmd, capture_output=True, text=True)
    combined = proc.stdout or ""
    if proc.stderr:
        if combined and not combined.endswith("\n"):
            combined += "\n"
        combined += proc.stderr

    comp = Compress()
    res = comp.compress(
        combined,
        content_type=args.type,
        max_tokens=args.max_tokens,
        metadata={"command": " ".join(cmd), "exit_code": proc.returncode},
    )
    if args.json:
        res["exit_code"] = proc.returncode
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        if res["text"]:
            sys.stdout.write(res["text"])
            if not res["text"].endswith("\n"):
                sys.stdout.write("\n")
    return proc.returncode


def _cmd_compress(args: argparse.Namespace) -> int:
    if args.file:
        with open(args.file, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    else:
        text = sys.stdin.read()

    comp = Compress()
    res = comp.compress(text, content_type=args.type, max_tokens=args.max_tokens)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        sys.stdout.write(res["text"])
        if res["text"] and not res["text"].endswith("\n"):
            sys.stdout.write("\n")
    return 0


def _cmd_retrieve(args: argparse.Namespace) -> int:
    ccr = CCRStore()
    res = ccr.retrieve(args.handle, query=args.query, verify_only=args.verify_only)
    if not res.get("found"):
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            sys.stderr.write(f"{res.get('error', 'Handle not found')}\n")
        return 1
    if args.json or args.verify_only:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        sys.stdout.write(res["text"])
        if res["text"] and not res["text"].endswith("\n"):
            sys.stdout.write("\n")
    return 0


def _cmd_remember(args: argparse.Namespace) -> int:
    content = sys.stdin.read().strip() if args.stdin else " ".join(args.text).strip()
    if not content:
        sys.stderr.write("siyaq remember: provide text or --stdin\n")
        return 2
    scope = detect_repo_scope() if args.scope in ("repo", "auto") else args.scope
    mem = Remember()
    res = mem.add_bullet(
        category=args.category,
        content=content,
        source=args.source,
        tags=args.tags,
        scope=scope,
    )
    _print_out(res, args.json)
    return 0 if res.get("status") != "error" else 1


def _cmd_recall(args: argparse.Namespace) -> int:
    query = " ".join(args.query).strip()
    if args.scope == "all":
        scope = None
        include_global = True
    elif args.scope in ("auto", "repo"):
        scope = detect_repo_scope()
        include_global = True
    else:
        scope = args.scope
        include_global = scope != "global"

    mem = Remember()
    res = mem.recall(
        query=query,
        category=args.category,
        scope=scope,
        include_global=include_global,
        token_budget=args.budget,
        limit=args.limit,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        if not res["bullets"]:
            print("No matching Siyaq bullets.")
        else:
            for b in res["bullets"]:
                print(
                    f"- [{b['category']}|{b['scope']}] ({b['bullet_id']}) "
                    f"(+{b['helpful_count']}/-{b['harmful_count']}) {b['content']}"
                )
            print(f"\n({res['count']} bullets, ~{res['tokens_used']}/{res['token_budget']} inferred tokens)")
    return 0


def _cmd_mark(args: argparse.Namespace) -> int:
    mem = Remember()
    if args.forget:
        res = mem.forget(args.bullet_id)
    elif args.supersede:
        res = mem.supersede(args.bullet_id, args.supersede)
    else:
        res = mem.mark(args.bullet_id, helpful=not args.harmful)
    _print_out(res, args.json)
    return 0 if res.get("status") not in ("error", "not_found") else 1


def _cmd_refine(args: argparse.Namespace) -> int:
    mem = Remember()
    res = mem.grow_and_refine(dedup_threshold=args.threshold, prune_helpful=args.prune)
    _print_out(res, args.json)
    return 0


def _cmd_mcp(args: argparse.Namespace) -> int:
    run_mcp_server(ephemeral=args.ephemeral)
    return 0


def _cmd_proxy(args: argparse.Namespace) -> int:
    upstreams: dict[str, str] = {}
    if args.anthropic_upstream:
        upstreams["anthropic"] = args.anthropic_upstream
    if args.openai_upstream:
        upstreams["openai"] = args.openai_upstream
    if args.gemini_upstream:
        upstreams["gemini"] = args.gemini_upstream
    if args.compat_upstream:
        upstreams["compat"] = args.compat_upstream
    run_proxy(host=args.host, port=args.port, mode=args.mode, upstreams=upstreams or None)
    return 0


def _cmd_wrap(args: argparse.Namespace) -> int:
    agent_args = list(args.agent_args)
    if agent_args and agent_args[0] == "--":
        agent_args = agent_args[1:]
    return run_wrapped_agent(args.agent, agent_args, mode=args.mode, proxy_url=args.proxy_url)


def _cmd_install(args: argparse.Namespace) -> int:
    targets: list[str] | None = None
    if args.only:
        targets = [t.strip() for chunk in args.only for t in chunk.split(",") if t.strip()]
    elif args.all:
        targets = list(AGENTS.keys())

    if args.uninstall:
        results = uninstall_agents(targets=targets, dry_run=args.dry_run)
    else:
        results = install_agents(targets=targets, dry_run=args.dry_run, with_hooks=not args.no_hooks)

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        if not results:
            print("No supported coding agents auto-detected. Use `--only codex,claude,agy,gemini,cursor` or `--all`.")
            return 0
        verb = "Uninstall" if args.uninstall else "Install"
        prefix = "[dry-run] " if args.dry_run else ""
        for r in results:
            print(f"{prefix}{verb} {r['agent']}: {r['status']}")
            for act in r.get("actions", []):
                print(f"  - {act}")
            if r.get("reason"):
                print(f"  ! {r['reason']}")
            if r.get("error"):
                print(f"  ERROR: {r['error']}")
    return 0 if all(r.get("status") != "error" for r in results) else 1


def _cmd_status(args: argparse.Namespace) -> int:
    ccr = CCRStore()
    mem = Remember()
    pcache = PrefixCacheStore()
    data = {
        "version": __version__,
        "repo_scope": detect_repo_scope(),
        "token_counter": token_counter_info(),
        "detected_agents": detect_installed_agents(),
        "mcp_command": list(resolve_siyaq_command()),
        "ccr": ccr.stats(),
        "memory": mem.status(),
        "proxy": pcache.stats(),
    }
    _print_out(data, args.json or True)
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    checks: list[dict[str, Any]] = []
    # 1. Python & SQLite FTS5
    fts_ok = False
    try:
        c = sqlite3.connect(":memory:")
        c.execute("CREATE VIRTUAL TABLE _t USING fts5(x)")
        c.close()
        fts_ok = True
    except Exception:
        pass
    checks.append({"check": "sqlite_fts5", "ok": fts_ok, "detail": sqlite3.sqlite_version})

    # 2. CCR store integrity
    ccr = CCRStore()
    ccr_ok = ccr.check_integrity()
    checks.append({"check": "ccr_store", "ok": ccr_ok, "detail": ccr.db_path})

    # 3. Memory store
    mem = Remember()
    mstat = mem.status()
    checks.append({"check": "memory_store", "ok": True, "detail": f"{mstat['total_bullets']} active bullets ({mstat['db_path']})"})

    # 4. Detected agents
    detected = detect_installed_agents()
    checks.append({"check": "detected_agents", "ok": True, "detail": ", ".join(detected) if detected else "none"})

    # 5. Token counter
    tc = token_counter_info()
    checks.append({"check": "token_counter", "ok": True, "detail": f"{tc['method']} ({tc['basis']})"})

    if args.json:
        print(json.dumps(checks, indent=2))
    else:
        for ch in checks:
            mark = "OK" if ch["ok"] else "FAIL"
            print(f"[{mark}] {ch['check']}: {ch['detail']}")
    return 0 if all(ch["ok"] for ch in checks) else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="siyaq",
        description="Siyaq — safe CCR context compression + adaptive bullet memory + MCP & cache-safe proxy for coding agents.",
    )
    p.add_argument("--version", action="version", version=f"siyaq {__version__}")
    sub = p.add_subparsers(dest="subcommand", required=True)

    # run / shrink
    p_run = sub.add_parser("run", aliases=["shrink"], help="Run a noisy command and compress its output with CCR recovery.")
    p_run.add_argument("--type", help="Force content type.")
    p_run.add_argument("--max-tokens", type=int, help="Optional approximate token cap.")
    p_run.add_argument("--json", action="store_true", help="Emit JSON result.")
    p_run.add_argument("cmd", nargs=argparse.REMAINDER, help="Command to run (prefix with `--`).")
    p_run.set_defaults(func=_cmd_run)

    # compress
    p_comp = sub.add_parser("compress", help="Compress stdin or a file with CCR recovery.")
    p_comp.add_argument("file", nargs="?", help="Optional file path (defaults to stdin).")
    p_comp.add_argument("--type", help="Force content type.")
    p_comp.add_argument("--max-tokens", type=int, help="Optional approximate token cap.")
    p_comp.add_argument("--json", action="store_true", help="Emit JSON result.")
    p_comp.set_defaults(func=_cmd_compress)

    # retrieve
    p_ret = sub.add_parser("retrieve", help="Recover byte-exact original or query-narrowed units from CCR.")
    p_ret.add_argument("handle", help="CCR handle (e.g. ccr_...).")
    p_ret.add_argument("--query", "-q", help="Optional query to narrow returned whole units.")
    p_ret.add_argument("--verify-only", action="store_true", help="Verify handle metadata only.")
    p_ret.add_argument("--json", action="store_true", help="Emit JSON result.")
    p_ret.set_defaults(func=_cmd_retrieve)

    # remember
    p_rem = sub.add_parser("remember", help="Store a reusable lesson bullet in bullet memory.")
    p_rem.add_argument("text", nargs="*", help="Lesson text.")
    p_rem.add_argument("--stdin", action="store_true", help="Read lesson text from stdin.")
    p_rem.add_argument("--category", "-c", default="general", help="Bullet category.")
    p_rem.add_argument("--scope", "-s", default="repo", help="Scope: repo (auto), global, or repo:<name>.")
    p_rem.add_argument("--source", default="cli", help="Source label.")
    p_rem.add_argument("--tags", default="", help="Comma-separated tags.")
    p_rem.add_argument("--json", action="store_true", help="Emit JSON result.")
    p_rem.set_defaults(func=_cmd_remember)

    # recall
    p_rec = sub.add_parser("recall", help="Recall BM25 + feedback-ranked bullets within a token budget.")
    p_rec.add_argument("query", nargs="*", help="Search query (empty = top bullets).")
    p_rec.add_argument("--category", "-c", help="Filter by category.")
    p_rec.add_argument("--scope", "-s", default="auto", help="Scope: auto, global, all, or repo:<name>.")
    p_rec.add_argument("--budget", "-b", type=int, default=DEFAULT_TOKEN_BUDGET, help="Token budget (0 = unlimited).")
    p_rec.add_argument("--limit", "-n", type=int, default=10, help="Max bullets.")
    p_rec.add_argument("--json", action="store_true", help="Emit JSON result.")
    p_rec.set_defaults(func=_cmd_recall)

    # mark
    p_mark = sub.add_parser("mark", help="Mark a bullet helpful/harmful, supersede it, or forget it.")
    p_mark.add_argument("bullet_id", help="Target bullet_id.")
    p_mark.add_argument("--harmful", action="store_true", help="Mark as harmful instead of helpful.")
    p_mark.add_argument("--supersede", help="Replace bullet content while keeping history.")
    p_mark.add_argument("--forget", action="store_true", help="Soft-delete the bullet.")
    p_mark.add_argument("--json", action="store_true", help="Emit JSON result.")
    p_mark.set_defaults(func=_cmd_mark)

    # refine
    p_ref = sub.add_parser("refine", help="Run grow-and-refine deduplication and negative-feedback pruning.")
    p_ref.add_argument("--threshold", type=float, default=0.80, help="Similarity threshold (0..1).")
    p_ref.add_argument("--prune", type=int, default=-3, help="Prune bullets with helpful - harmful <= value.")
    p_ref.add_argument("--json", action="store_true", help="Emit JSON result.")
    p_ref.set_defaults(func=_cmd_refine)

    # mcp
    p_mcp = sub.add_parser("mcp", help="Run the zero-egress stdio MCP server.")
    p_mcp.add_argument("--ephemeral", action="store_true", help="Use in-memory stores instead of ~/.siyaq/*.db.")
    p_mcp.set_defaults(func=_cmd_mcp)

    # proxy
    p_px = sub.add_parser("proxy", help="Run the cache-safe local HTTP proxy.")
    p_px.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1).")
    p_px.add_argument("--port", type=int, default=8787, help="Bind port (default 8787).")
    p_px.add_argument("--mode", choices=("compress", "record"), default="compress", help="Proxy mode.")
    p_px.add_argument("--anthropic-upstream", help="Override Anthropic upstream URL.")
    p_px.add_argument("--openai-upstream", help="Override OpenAI upstream URL.")
    p_px.add_argument("--gemini-upstream", help="Override Gemini upstream URL.")
    p_px.add_argument("--compat-upstream", help="Set OpenAI-compatible upstream URL for /compat/.")
    p_px.set_defaults(func=_cmd_proxy)

    # wrap
    p_wrap = sub.add_parser("wrap", help="Launch a coding agent (claude, codex, gemini, agy, opencode) via Siyaq proxy.")
    p_wrap.add_argument("agent", help="Agent CLI name (e.g. claude, codex, gemini, agy, opencode).")
    p_wrap.add_argument("--mode", choices=("compress", "record"), default="compress", help="Proxy mode.")
    p_wrap.add_argument("--proxy-url", help="Reuse an already-running Siyaq proxy URL.")
    p_wrap.add_argument("agent_args", nargs=argparse.REMAINDER, help="Arguments passed to the agent.")
    p_wrap.set_defaults(func=_cmd_wrap)

    # install / uninstall
    p_inst = sub.add_parser("install", help="Install Siyaq skills, hooks, and MCP config into coding agents.")
    p_inst.add_argument("--only", action="append", help=f"Comma-separated targets: {', '.join(AGENTS.keys())}.")
    p_inst.add_argument("--all", action="store_true", help="Install into all supported agents.")
    p_inst.add_argument("--no-hooks", action="store_true", help="Skip SessionStart/PostToolUse hooks.")
    p_inst.add_argument("--dry-run", action="store_true", help="Preview changes without writing files.")
    p_inst.add_argument("--uninstall", action="store_true", help="Remove Siyaq integrations instead of installing.")
    p_inst.add_argument("--json", action="store_true", help="Emit JSON result.")
    p_inst.set_defaults(func=_cmd_install)

    p_uninst = sub.add_parser("uninstall", help="Uninstall Siyaq integrations from coding agents.")
    p_uninst.add_argument("--only", action="append", help="Comma-separated targets.")
    p_uninst.add_argument("--dry-run", action="store_true", help="Preview removals without deleting files.")
    p_uninst.add_argument("--json", action="store_true", help="Emit JSON result.")
    p_uninst.set_defaults(func=lambda a: _cmd_install(argparse.Namespace(**vars(a), all=False, no_hooks=False, uninstall=True)))

    # status / stats
    p_st = sub.add_parser("status", aliases=["stats"], help="Show CCR, memory, proxy stats and detected agents.")
    p_st.add_argument("--json", action="store_true", help="Emit JSON.")
    p_st.set_defaults(func=_cmd_status)

    # doctor
    p_doc = sub.add_parser("doctor", help="Check Siyaq installation, SQLite FTS5, and store integrity.")
    p_doc.add_argument("--json", action="store_true", help="Emit JSON.")
    p_doc.set_defaults(func=_cmd_doctor)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
