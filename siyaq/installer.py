"""Siyaq Multi-Agent Installer — detects, installs, and cleanly uninstalls Siyaq across coding agents.

Supported targets:
  - codex            : Codex CLI (skills + SessionStart hook in hooks.json + MCP in config.toml)
  - claude           : Claude Code (skills + SessionStart/PostToolUse hooks in settings.json + MCP)
  - antigravity-cli  : Antigravity CLI (`agy plugin install` with skills + always-on rules/AGENTS.md)
  - antigravity      : Antigravity IDE (`~/.gemini/antigravity/skills` + `mcp_config.json`)
  - gemini           : Gemini CLI (`~/.gemini/skills` + MCP in `~/.gemini/settings.json`)
  - cursor           : Cursor (`~/.cursor/skills` + `~/.cursor/mcp.json`)
  - opencode         : OpenCode (`~/.config/opencode/skills` + fenced AGENTS.md + `opencode.json`)
  - windsurf         : Windsurf (`~/.codeium/windsurf/skills`)
  - cline            : Cline (`~/.cline/skills`)

Every edit is idempotent, preserves user-authored config, and supports `--dry-run` & `--uninstall`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

SKILL_NAMES = ("siyaq", "siyaq-memory", "siyaq-review")

RULE_BEGIN = "<!-- siyaq-begin -->"
RULE_END = "<!-- siyaq-end -->"
TOML_BEGIN = "# siyaq-begin"
TOML_END = "# siyaq-end"

ALWAYS_ON_RULE = """# Siyaq Active Rules

- **Concise technical prose**: Answer first, drop filler/pleasantries, keep code, commands, paths, numbers, and error messages 100% verbatim. Never rewrite the user's prompt.
- **Recoverable compression (CCR)**: When a tool output contains a `[siyaq: ... | retrieve("ccr_...")]` handle and you need omitted details, call `siyaq_retrieve(handle, query=...)` instead of re-running commands or guessing.
- **Noisy commands**: Prefer wrapping verbose test/build/log commands with `siyaq run -- <cmd>` when full raw stdout would flood context.
- **bullet memory**: At task start, recall relevant project lessons via `siyaq_recall`. When you discover a durable repo pitfall or fix, record one concise bullet via `siyaq_remember`. When a recalled bullet helps or misleads, rate it via `siyaq_feedback`.
"""


def find_repo_root() -> Path:
    """Locate the hayula-siyaq repo/package assets root containing `skills/` and `hooks/`."""
    here = Path(__file__).resolve()
    for candidate in (here.parent.parent, here.parent):
        if (candidate / "skills" / "siyaq" / "SKILL.md").exists():
            return candidate
    return here.parent.parent


def resolve_siyaq_command() -> tuple[str, list[str]]:
    """Return `(command, args)` to launch `siyaq mcp` reliably."""
    siyaq_bin = shutil.which("siyaq")
    if siyaq_bin:
        return siyaq_bin, ["mcp"]
    return sys.executable, ["-m", "siyaq", "mcp"]


def _home() -> Path:
    return Path(os.environ.get("HOME") or os.path.expanduser("~"))


def _codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or (_home() / ".codex"))


def _claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or (_home() / ".claude"))


def _xdg_config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or (_home() / ".config"))


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json(path: Path, data: dict[str, Any], dry_run: bool = False) -> None:
    if dry_run:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _copy_skills(repo_root: Path, target_skills_dir: Path, dry_run: bool = False) -> list[str]:
    copied: list[str] = []
    for name in SKILL_NAMES:
        src = repo_root / "skills" / name
        if not src.exists():
            continue
        dst = target_skills_dir / name
        if not dry_run:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(src, dst)
        copied.append(str(dst))
    return copied


def _remove_skills(target_skills_dir: Path, dry_run: bool = False) -> list[str]:
    removed: list[str] = []
    for name in SKILL_NAMES:
        dst = target_skills_dir / name
        if dst.exists():
            if not dry_run:
                shutil.rmtree(dst)
            removed.append(str(dst))
    return removed


def _merge_mcp_json(path: Path, key: str = "mcpServers", dry_run: bool = False) -> None:
    doc = _read_json(path)
    servers = doc.get(key)
    if not isinstance(servers, dict):
        servers = {}
        doc[key] = servers
    cmd, args = resolve_siyaq_command()
    servers["siyaq"] = {"command": cmd, "args": args}
    _write_json(path, doc, dry_run=dry_run)


def _strip_mcp_json(path: Path, key: str = "mcpServers", dry_run: bool = False) -> bool:
    if not path.exists():
        return False
    doc = _read_json(path)
    servers = doc.get(key)
    if not isinstance(servers, dict) or "siyaq" not in servers:
        return False
    del servers["siyaq"]
    _write_json(path, doc, dry_run=dry_run)
    return True


def _merge_fenced_block(path: Path, begin: str, end: str, body: str, dry_run: bool = False) -> None:
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    block = f"{begin}\n{body.strip()}\n{end}\n"
    pattern = re.compile(re.escape(begin) + r".*?" + re.escape(end) + r"\n?", re.DOTALL)
    if pattern.search(existing):
        updated = pattern.sub(block, existing)
    else:
        sep = "\n\n" if existing and not existing.endswith("\n\n") else ""
        updated = existing + sep + block
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(updated, encoding="utf-8")


def _strip_fenced_block(path: Path, begin: str, end: str, dry_run: bool = False) -> bool:
    if not path.exists():
        return False
    existing = path.read_text(encoding="utf-8")
    pattern = re.compile(r"\n*" + re.escape(begin) + r".*?" + re.escape(end) + r"\n?", re.DOTALL)
    if not pattern.search(existing):
        return False
    updated = pattern.sub("\n", existing).strip()
    if not dry_run:
        if updated:
            path.write_text(updated + "\n", encoding="utf-8")
        else:
            path.unlink()
    return True


def _merge_hook_entry(
    hooks_path: Path,
    event: str,
    command: str,
    marker: str,
    timeout: int = 10,
    dry_run: bool = False,
) -> None:
    doc = _read_json(hooks_path)
    hooks = doc.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
        doc["hooks"] = hooks
    groups = hooks.get(event)
    if not isinstance(groups, list):
        groups = []
        hooks[event] = groups

    # Remove any previous Siyaq entry for this event before appending fresh one
    cleaned: list[Any] = []
    for g in groups:
        if isinstance(g, dict) and isinstance(g.get("hooks"), list):
            kept_hooks = [
                h for h in g["hooks"]
                if not (isinstance(h, dict) and marker in str(h.get("command", "")))
            ]
            if kept_hooks:
                g2 = dict(g)
                g2["hooks"] = kept_hooks
                cleaned.append(g2)
        else:
            cleaned.append(g)

    cleaned.append(
        {
            "hooks": [
                {
                    "type": "command",
                    "command": command,
                    "timeout": timeout,
                }
            ]
        }
    )
    hooks[event] = cleaned
    _write_json(hooks_path, doc, dry_run=dry_run)


def _strip_hook_entries(hooks_path: Path, marker: str, dry_run: bool = False) -> bool:
    if not hooks_path.exists():
        return False
    doc = _read_json(hooks_path)
    hooks = doc.get("hooks")
    if not isinstance(hooks, dict):
        return False
    changed = False
    for event in list(hooks.keys()):
        groups = hooks.get(event)
        if not isinstance(groups, list):
            continue
        new_groups = []
        for g in groups:
            if isinstance(g, dict) and isinstance(g.get("hooks"), list):
                kept = [
                    h for h in g["hooks"]
                    if not (isinstance(h, dict) and marker in str(h.get("command", "")))
                ]
                if len(kept) != len(g["hooks"]):
                    changed = True
                if kept:
                    g2 = dict(g)
                    g2["hooks"] = kept
                    new_groups.append(g2)
            else:
                new_groups.append(g)
        if new_groups:
            hooks[event] = new_groups
        else:
            del hooks[event]
    if changed:
        if not hooks:
            del doc["hooks"]
        if not dry_run:
            if doc:
                _write_json(hooks_path, doc, dry_run=False)
            else:
                hooks_path.unlink()
    return changed


# ─── Agent Registry & Detection ──────────────────────────────────────────────

AGENTS = {
    "codex": "Codex CLI (skills + SessionStart hook + MCP config.toml)",
    "claude": "Claude Code (skills + SessionStart/PostToolUse hooks + MCP)",
    "antigravity-cli": "Antigravity CLI (`agy plugin install` with skills + always-on rule)",
    "antigravity": "Antigravity IDE (`~/.gemini/antigravity/skills` + MCP)",
    "gemini": "Gemini CLI (`~/.gemini/skills` + MCP in settings.json)",
    "cursor": "Cursor (`~/.cursor/skills` + `~/.cursor/mcp.json`)",
    "opencode": "OpenCode (skills + AGENTS.md rule + MCP in opencode.json)",
    "windsurf": "Windsurf (`~/.codeium/windsurf/skills`)",
    "cline": "Cline (`~/.cline/skills`)",
}


def detect_installed_agents() -> list[str]:
    """Return list of agent IDs detected on this machine."""
    found: list[str] = []
    if shutil.which("codex") or _codex_home().exists():
        found.append("codex")
    if shutil.which("claude") or _claude_home().exists():
        found.append("claude")
    if shutil.which("agy"):
        found.append("antigravity-cli")
    if (_home() / ".gemini" / "antigravity").exists():
        found.append("antigravity")
    if shutil.which("gemini") or (_home() / ".gemini").exists():
        found.append("gemini")
    if shutil.which("cursor") or (_home() / ".cursor").exists():
        found.append("cursor")
    if shutil.which("opencode") or (_xdg_config_home() / "opencode").exists():
        found.append("opencode")
    if shutil.which("windsurf") or (_home() / ".codeium" / "windsurf").exists():
        found.append("windsurf")
    if shutil.which("cline") or (_home() / ".cline").exists():
        found.append("cline")
    return found


# ─── Per-Agent Install / Uninstall Implementations ───────────────────────────


def _install_codex(repo_root: Path, dry_run: bool, with_hooks: bool) -> dict[str, Any]:
    c_home = _codex_home()
    actions: list[str] = []
    copied = _copy_skills(repo_root, c_home / "skills", dry_run=dry_run)
    actions.append(f"skills -> {c_home / 'skills'} ({len(copied)} skills)")

    # MCP server entry in $CODEX_HOME/config.toml
    cmd, args = resolve_siyaq_command()
    args_toml = ", ".join(json.dumps(a) for a in args)
    toml_block = (
        "[mcp_servers.siyaq]\n"
        f"command = {json.dumps(cmd)}\n"
        f"args = [{args_toml}]\n"
    )
    _merge_fenced_block(c_home / "config.toml", TOML_BEGIN, TOML_END, toml_block, dry_run=dry_run)
    actions.append(f"mcp -> {c_home / 'config.toml'}")

    # SessionStart hook in $CODEX_HOME/hooks.json
    if with_hooks:
        hook_src = repo_root / "hooks" / "session_start.py"
        hook_dst = c_home / "siyaq" / "hooks" / "session_start.py"
        if hook_src.exists():
            if not dry_run:
                hook_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(hook_src, hook_dst)
            hook_cmd = f'{json.dumps(sys.executable)} {json.dumps(str(hook_dst))} --agent codex'
            _merge_hook_entry(c_home / "hooks.json", "SessionStart", hook_cmd, "siyaq/hooks/session_start.py", dry_run=dry_run)
            actions.append(f"hook -> {c_home / 'hooks.json'} (SessionStart)")

    return {"agent": "codex", "status": "ok", "dry_run": dry_run, "actions": actions}


def _uninstall_codex(dry_run: bool) -> dict[str, Any]:
    c_home = _codex_home()
    actions: list[str] = []
    if _remove_skills(c_home / "skills", dry_run=dry_run):
        actions.append("removed skills")
    if _strip_fenced_block(c_home / "config.toml", TOML_BEGIN, TOML_END, dry_run=dry_run):
        actions.append("removed MCP block from config.toml")
    if _strip_hook_entries(c_home / "hooks.json", "siyaq/hooks/session_start.py", dry_run=dry_run):
        actions.append("removed SessionStart hook")
    payload_dir = c_home / "siyaq"
    if payload_dir.exists():
        if not dry_run:
            shutil.rmtree(payload_dir)
        actions.append(f"removed {payload_dir}")
    return {"agent": "codex", "status": "ok", "dry_run": dry_run, "actions": actions}


def _install_claude(repo_root: Path, dry_run: bool, with_hooks: bool) -> dict[str, Any]:
    cl_home = _claude_home()
    actions: list[str] = []
    copied = _copy_skills(repo_root, cl_home / "skills", dry_run=dry_run)
    actions.append(f"skills -> {cl_home / 'skills'} ({len(copied)} skills)")

    # MCP server in ~/.claude.json (Claude Code's global MCP config)
    mcp_path = _home() / ".claude.json"
    _merge_mcp_json(mcp_path, key="mcpServers", dry_run=dry_run)
    actions.append(f"mcp -> {mcp_path}")

    if with_hooks:
        settings_path = cl_home / "settings.json"
        for fname, event in (("session_start.py", "SessionStart"), ("post_tool_use.py", "PostToolUse")):
            src = repo_root / "hooks" / fname
            dst = cl_home / "siyaq" / "hooks" / fname
            if src.exists():
                if not dry_run:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
                cmd = f'{json.dumps(sys.executable)} {json.dumps(str(dst))} --agent claude'
                _merge_hook_entry(settings_path, event, cmd, f"siyaq/hooks/{fname}", dry_run=dry_run)
                actions.append(f"hook -> {settings_path} ({event})")

    return {"agent": "claude", "status": "ok", "dry_run": dry_run, "actions": actions}


def _uninstall_claude(dry_run: bool) -> dict[str, Any]:
    cl_home = _claude_home()
    actions: list[str] = []
    if _remove_skills(cl_home / "skills", dry_run=dry_run):
        actions.append("removed skills")
    if _strip_mcp_json(_home() / ".claude.json", key="mcpServers", dry_run=dry_run):
        actions.append("removed MCP from ~/.claude.json")
    if _strip_hook_entries(cl_home / "settings.json", "siyaq/hooks/", dry_run=dry_run):
        actions.append("removed hooks from settings.json")
    payload_dir = cl_home / "siyaq"
    if payload_dir.exists():
        if not dry_run:
            shutil.rmtree(payload_dir)
        actions.append(f"removed {payload_dir}")
    return {"agent": "claude", "status": "ok", "dry_run": dry_run, "actions": actions}


def _install_antigravity_cli(repo_root: Path, dry_run: bool) -> dict[str, Any]:
    actions: list[str] = []
    agy_bin = shutil.which("agy")
    if not agy_bin and not dry_run:
        return {
            "agent": "antigravity-cli",
            "status": "skipped",
            "reason": "`agy` binary not found on PATH",
            "actions": actions,
        }
    if dry_run:
        actions.append("would stage siyaq plugin (plugin.json + rules/AGENTS.md + 3 skills) and run `agy plugin install`")
        return {"agent": "antigravity-cli", "status": "ok", "dry_run": True, "actions": actions}

    staging = Path(tempfile.mkdtemp(prefix="siyaq-agy-"))
    try:
        pdir = staging / "siyaq"
        (pdir / "rules").mkdir(parents=True, exist_ok=True)
        (pdir / "plugin.json").write_text(
            json.dumps(
                {
                    "name": "siyaq",
                    "description": "Siyaq: safe CCR compression + adaptive bullet memory + concise output rules",
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        (pdir / "rules" / "AGENTS.md").write_text(ALWAYS_ON_RULE, encoding="utf-8")
        _copy_skills(repo_root, pdir / "skills", dry_run=False)
        proc = subprocess.run([agy_bin, "plugin", "install", str(pdir)], capture_output=True, text=True)
        if proc.returncode != 0:
            return {
                "agent": "antigravity-cli",
                "status": "error",
                "error": (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}",
                "actions": actions,
            }
        actions.append("installed native agy plugin `siyaq` (skills + rules/AGENTS.md)")
        return {"agent": "antigravity-cli", "status": "ok", "dry_run": False, "actions": actions}
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _uninstall_antigravity_cli(dry_run: bool) -> dict[str, Any]:
    agy_bin = shutil.which("agy")
    if dry_run:
        return {"agent": "antigravity-cli", "status": "ok", "dry_run": True, "actions": ["would run `agy plugin uninstall siyaq`"]}
    if not agy_bin:
        return {"agent": "antigravity-cli", "status": "skipped", "reason": "`agy` not found", "actions": []}
    proc = subprocess.run([agy_bin, "plugin", "uninstall", "siyaq"], capture_output=True, text=True)
    ok = proc.returncode == 0
    return {
        "agent": "antigravity-cli",
        "status": "ok" if ok else "error",
        "actions": ["uninstalled agy plugin `siyaq`"] if ok else [],
        "error": "" if ok else (proc.stderr or proc.stdout).strip(),
    }


def _install_antigravity_ide(repo_root: Path, dry_run: bool) -> dict[str, Any]:
    base = _home() / ".gemini" / "antigravity"
    actions: list[str] = []
    copied = _copy_skills(repo_root, base / "skills", dry_run=dry_run)
    actions.append(f"skills -> {base / 'skills'} ({len(copied)} skills)")
    _merge_mcp_json(base / "mcp_config.json", key="mcpServers", dry_run=dry_run)
    actions.append(f"mcp -> {base / 'mcp_config.json'}")
    return {"agent": "antigravity", "status": "ok", "dry_run": dry_run, "actions": actions}


def _uninstall_antigravity_ide(dry_run: bool) -> dict[str, Any]:
    base = _home() / ".gemini" / "antigravity"
    actions: list[str] = []
    if _remove_skills(base / "skills", dry_run=dry_run):
        actions.append("removed skills")
    if _strip_mcp_json(base / "mcp_config.json", key="mcpServers", dry_run=dry_run):
        actions.append("removed MCP from mcp_config.json")
    return {"agent": "antigravity", "status": "ok", "dry_run": dry_run, "actions": actions}


def _install_gemini(repo_root: Path, dry_run: bool) -> dict[str, Any]:
    base = Path(os.environ.get("GEMINI_CLI_HOME") or _home()) / ".gemini"
    actions: list[str] = []
    copied = _copy_skills(repo_root, base / "skills", dry_run=dry_run)
    actions.append(f"skills -> {base / 'skills'} ({len(copied)} skills)")
    _merge_mcp_json(base / "settings.json", key="mcpServers", dry_run=dry_run)
    actions.append(f"mcp -> {base / 'settings.json'}")
    return {"agent": "gemini", "status": "ok", "dry_run": dry_run, "actions": actions}


def _uninstall_gemini(dry_run: bool) -> dict[str, Any]:
    base = Path(os.environ.get("GEMINI_CLI_HOME") or _home()) / ".gemini"
    actions: list[str] = []
    if _remove_skills(base / "skills", dry_run=dry_run):
        actions.append("removed skills")
    if _strip_mcp_json(base / "settings.json", key="mcpServers", dry_run=dry_run):
        actions.append("removed MCP from settings.json")
    return {"agent": "gemini", "status": "ok", "dry_run": dry_run, "actions": actions}


def _install_cursor(repo_root: Path, dry_run: bool) -> dict[str, Any]:
    base = _home() / ".cursor"
    actions: list[str] = []
    copied = _copy_skills(repo_root, base / "skills", dry_run=dry_run)
    actions.append(f"skills -> {base / 'skills'} ({len(copied)} skills)")
    _merge_mcp_json(base / "mcp.json", key="mcpServers", dry_run=dry_run)
    actions.append(f"mcp -> {base / 'mcp.json'}")
    return {"agent": "cursor", "status": "ok", "dry_run": dry_run, "actions": actions}


def _uninstall_cursor(dry_run: bool) -> dict[str, Any]:
    base = _home() / ".cursor"
    actions: list[str] = []
    if _remove_skills(base / "skills", dry_run=dry_run):
        actions.append("removed skills")
    if _strip_mcp_json(base / "mcp.json", key="mcpServers", dry_run=dry_run):
        actions.append("removed MCP from mcp.json")
    return {"agent": "cursor", "status": "ok", "dry_run": dry_run, "actions": actions}


def _install_opencode(repo_root: Path, dry_run: bool) -> dict[str, Any]:
    base = _xdg_config_home() / "opencode"
    actions: list[str] = []
    copied = _copy_skills(repo_root, base / "skills", dry_run=dry_run)
    actions.append(f"skills -> {base / 'skills'} ({len(copied)} skills)")
    _merge_fenced_block(base / "AGENTS.md", RULE_BEGIN, RULE_END, ALWAYS_ON_RULE, dry_run=dry_run)
    actions.append(f"rules -> {base / 'AGENTS.md'}")

    # OpenCode uses `mcp.<name>` with `type: "local"` and `command: [cmd, ...args]`
    oc_path = base / "opencode.json"
    doc = _read_json(oc_path)
    mcp = doc.get("mcp")
    if not isinstance(mcp, dict):
        mcp = {}
        doc["mcp"] = mcp
    cmd, args = resolve_siyaq_command()
    mcp["siyaq"] = {"type": "local", "command": [cmd, *args], "enabled": True}
    _write_json(oc_path, doc, dry_run=dry_run)
    actions.append(f"mcp -> {oc_path}")
    return {"agent": "opencode", "status": "ok", "dry_run": dry_run, "actions": actions}


def _uninstall_opencode(dry_run: bool) -> dict[str, Any]:
    base = _xdg_config_home() / "opencode"
    actions: list[str] = []
    if _remove_skills(base / "skills", dry_run=dry_run):
        actions.append("removed skills")
    if _strip_fenced_block(base / "AGENTS.md", RULE_BEGIN, RULE_END, dry_run=dry_run):
        actions.append("removed AGENTS.md block")
    if _strip_mcp_json(base / "opencode.json", key="mcp", dry_run=dry_run):
        actions.append("removed MCP from opencode.json")
    return {"agent": "opencode", "status": "ok", "dry_run": dry_run, "actions": actions}


def _install_skills_only(agent: str, target_dir: Path, repo_root: Path, dry_run: bool) -> dict[str, Any]:
    copied = _copy_skills(repo_root, target_dir, dry_run=dry_run)
    return {
        "agent": agent,
        "status": "ok",
        "dry_run": dry_run,
        "actions": [f"skills -> {target_dir} ({len(copied)} skills)"],
    }


def _uninstall_skills_only(agent: str, target_dir: Path, dry_run: bool) -> dict[str, Any]:
    removed = _remove_skills(target_dir, dry_run=dry_run)
    return {
        "agent": agent,
        "status": "ok",
        "dry_run": dry_run,
        "actions": ["removed skills"] if removed else [],
    }


# ─── Public Entry Points ─────────────────────────────────────────────────────


def install_agents(
    targets: list[str] | None = None,
    dry_run: bool = False,
    with_hooks: bool = True,
    repo_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Install Siyaq into selected or auto-detected agents."""
    root = repo_root or find_repo_root()
    selected = targets if targets else detect_installed_agents()
    results: list[dict[str, Any]] = []

    for raw_agent in selected:
        agent = raw_agent.strip().lower()
        if agent == "agy":
            agent = "antigravity-cli"
        if agent == "codex":
            results.append(_install_codex(root, dry_run=dry_run, with_hooks=with_hooks))
        elif agent == "claude":
            results.append(_install_claude(root, dry_run=dry_run, with_hooks=with_hooks))
        elif agent == "antigravity-cli":
            results.append(_install_antigravity_cli(root, dry_run=dry_run))
        elif agent == "antigravity":
            results.append(_install_antigravity_ide(root, dry_run=dry_run))
        elif agent == "gemini":
            results.append(_install_gemini(root, dry_run=dry_run))
        elif agent == "cursor":
            results.append(_install_cursor(root, dry_run=dry_run))
        elif agent == "opencode":
            results.append(_install_opencode(root, dry_run=dry_run))
        elif agent == "windsurf":
            results.append(_install_skills_only("windsurf", _home() / ".codeium" / "windsurf" / "skills", root, dry_run))
        elif agent == "cline":
            results.append(_install_skills_only("cline", _home() / ".cline" / "skills", root, dry_run))
        else:
            results.append({"agent": raw_agent, "status": "error", "error": f"Unknown agent: {raw_agent}", "actions": []})
    return results


def uninstall_agents(
    targets: list[str] | None = None,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Cleanly remove Siyaq skills, hooks, and MCP entries from selected or all supported agents."""
    selected = targets if targets else list(AGENTS.keys())
    results: list[dict[str, Any]] = []
    for raw_agent in selected:
        agent = raw_agent.strip().lower()
        if agent == "agy":
            agent = "antigravity-cli"
        if agent == "codex":
            results.append(_uninstall_codex(dry_run=dry_run))
        elif agent == "claude":
            results.append(_uninstall_claude(dry_run=dry_run))
        elif agent == "antigravity-cli":
            results.append(_uninstall_antigravity_cli(dry_run=dry_run))
        elif agent == "antigravity":
            results.append(_uninstall_antigravity_ide(dry_run=dry_run))
        elif agent == "gemini":
            results.append(_uninstall_gemini(dry_run=dry_run))
        elif agent == "cursor":
            results.append(_uninstall_cursor(dry_run=dry_run))
        elif agent == "opencode":
            results.append(_uninstall_opencode(dry_run=dry_run))
        elif agent == "windsurf":
            results.append(_uninstall_skills_only("windsurf", _home() / ".codeium" / "windsurf" / "skills", dry_run))
        elif agent == "cline":
            results.append(_uninstall_skills_only("cline", _home() / ".cline" / "skills", dry_run))
        else:
            results.append({"agent": raw_agent, "status": "error", "error": f"Unknown agent: {raw_agent}", "actions": []})
    return results
