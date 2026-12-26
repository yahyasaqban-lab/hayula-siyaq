"""Tests for Siyaq CLI, hooks, and multi-agent installer/uninstaller idempotency."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from siyaq.installer import install_agents, uninstall_agents


class TestCLIAndInstaller(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.fake_home = Path(self.tmp.name)
        self.repo_root = Path(__file__).resolve().parent.parent
        self.old_env = {k: os.environ.get(k) for k in ("HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME", "SIYAQ_MEMORY_DB", "SIYAQ_CCR_DB")}
        os.environ["HOME"] = str(self.fake_home)
        os.environ["CODEX_HOME"] = str(self.fake_home / ".codex")
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.fake_home / ".claude")
        os.environ["XDG_CONFIG_HOME"] = str(self.fake_home / ".config")
        os.environ["SIYAQ_MEMORY_DB"] = str(self.fake_home / ".siyaq" / "memory.db")
        os.environ["SIYAQ_CCR_DB"] = str(self.fake_home / ".siyaq" / "ccr.db")

    def tearDown(self) -> None:
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_installer_preserves_user_config_and_uninstalls_cleanly(self) -> None:
        # Seed existing user configs across Codex, Claude, Antigravity IDE, Cursor, OpenCode
        codex_dir = self.fake_home / ".codex"
        codex_dir.mkdir(parents=True)
        (codex_dir / "config.toml").write_text('model = "gpt-5"\n', encoding="utf-8")
        (codex_dir / "hooks.json").write_text(
            json.dumps({"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo user-hook"}]}]}}),
            encoding="utf-8",
        )

        claude_dir = self.fake_home / ".claude"
        claude_dir.mkdir(parents=True)
        (claude_dir / "settings.json").write_text(json.dumps({"theme": "dark"}), encoding="utf-8")

        agy_dir = self.fake_home / ".gemini" / "antigravity"
        agy_dir.mkdir(parents=True)
        (agy_dir / "mcp_config.json").write_text(
            json.dumps({"mcpServers": {"existing": {"command": "echo"}}}),
            encoding="utf-8",
        )

        opencode_dir = self.fake_home / ".config" / "opencode"
        opencode_dir.mkdir(parents=True)
        (opencode_dir / "AGENTS.md").write_text("# My Personal Rules\nKeep tests fast.\n", encoding="utf-8")

        targets = ["codex", "claude", "antigravity", "gemini", "cursor", "opencode", "windsurf", "cline"]
        res = install_agents(targets=targets, dry_run=False, repo_root=self.repo_root)
        self.assertTrue(all(r["status"] == "ok" for r in res), res)

        # Verify Codex
        self.assertTrue((codex_dir / "skills" / "siyaq" / "SKILL.md").exists())
        toml = (codex_dir / "config.toml").read_text(encoding="utf-8")
        self.assertIn('model = "gpt-5"', toml)
        self.assertIn("[mcp_servers.siyaq]", toml)
        hooks_doc = json.loads((codex_dir / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(len(hooks_doc["hooks"]["SessionStart"]), 2)

        # Verify Claude
        cl_settings = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(cl_settings["theme"], "dark")
        self.assertIn("SessionStart", cl_settings["hooks"])
        self.assertIn("PostToolUse", cl_settings["hooks"])

        # Verify Antigravity IDE
        self.assertTrue((agy_dir / "skills" / "siyaq" / "SKILL.md").exists())
        agy_mcp = json.loads((agy_dir / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertIn("existing", agy_mcp["mcpServers"])
        self.assertIn("siyaq", agy_mcp["mcpServers"])

        # Verify OpenCode AGENTS.md preserved user text
        oc_md = (opencode_dir / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("My Personal Rules", oc_md)
        self.assertIn("<!-- siyaq-begin -->", oc_md)

        # Re-installing must be idempotent (no duplicate hooks/blocks)
        install_agents(targets=targets, dry_run=False, repo_root=self.repo_root)
        hooks_doc2 = json.loads((codex_dir / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(len(hooks_doc2["hooks"]["SessionStart"]), 2)

        # Uninstall must remove only Siyaq entries and keep user configs intact
        unres = uninstall_agents(targets=targets, dry_run=False)
        self.assertTrue(all(r["status"] == "ok" for r in unres), unres)
        self.assertFalse((codex_dir / "skills" / "siyaq").exists())
        toml_after = (codex_dir / "config.toml").read_text(encoding="utf-8")
        self.assertIn('model = "gpt-5"', toml_after)
        self.assertNotIn("[mcp_servers.siyaq]", toml_after)
        hooks_after = json.loads((codex_dir / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(len(hooks_after["hooks"]["SessionStart"]), 1)
        self.assertEqual(hooks_after["hooks"]["SessionStart"][0]["hooks"][0]["command"], "echo user-hook")

        agy_mcp_after = json.loads((agy_dir / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertIn("existing", agy_mcp_after["mcpServers"])
        self.assertNotIn("siyaq", agy_mcp_after["mcpServers"])

        oc_md_after = (opencode_dir / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("My Personal Rules", oc_md_after)
        self.assertNotIn("siyaq-begin", oc_md_after)

    def test_cli_remember_recall_run_retrieve_and_hooks(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(self.repo_root)

        # Remember via CLI
        p1 = subprocess.run(
            [sys.executable, "-m", "siyaq", "remember", "--category", "ops", "--scope", "global", "Always verify exit codes"],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(p1.returncode, 0, p1.stderr)

        # Recall via CLI
        p2 = subprocess.run(
            [sys.executable, "-m", "siyaq", "recall", "exit codes", "--scope", "global", "--json"],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(p2.returncode, 0, p2.stderr)
        data = json.loads(p2.stdout)
        self.assertEqual(data["count"], 1)

        # `siyaq run` preserves exit code and compresses verbose stdout
        py_script = "for i in range(40): print(f'tests/test_a.py::test_{i} PASSED');\nimport sys; sys.exit(0)"
        p3 = subprocess.run(
            [sys.executable, "-m", "siyaq", "run", "--json", "--", sys.executable, "-c", py_script],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(p3.returncode, 0, p3.stderr)
        run_out = json.loads(p3.stdout)
        self.assertIsNotNone(run_out["recovery_handle"])
        self.assertGreater(run_out["ratio"], 60.0)

        # Retrieve via CLI
        p4 = subprocess.run(
            [sys.executable, "-m", "siyaq", "retrieve", run_out["recovery_handle"], "--query", "test_19"],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(p4.returncode, 0, p4.stderr)
        self.assertIn("test_19 PASSED", p4.stdout)

        # SessionStart hook smoke test (valid JSON + silent fail on bad stdin)
        hook_p = subprocess.run(
            [sys.executable, str(self.repo_root / "hooks" / "session_start.py"), "--agent", "codex"],
            input=json.dumps({"cwd": str(self.repo_root)}),
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(hook_p.returncode, 0, hook_p.stderr)
        hook_out = json.loads(hook_p.stdout)
        self.assertIn("Always verify exit codes", hook_out["hookSpecificOutput"]["additionalContext"])

        # Doctor check
        doc_p = subprocess.run(
            [sys.executable, "-m", "siyaq", "doctor", "--json"],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(doc_p.returncode, 0, doc_p.stderr)


if __name__ == "__main__":
    unittest.main()
