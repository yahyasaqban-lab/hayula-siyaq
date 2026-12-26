"""Tests for Siyaq Remember v3 (bullets, FTS5 BM25, feedback ranking, budgets, scoping, concurrency)."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import unittest

from siyaq.remember import Remember


class TestRememberV3(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "memory.db")
        self.mem = Remember({"memory_db": self.db_path})

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_add_lesson_alias_and_dedup_merge(self) -> None:
        r1 = self.mem.add_lesson("coding", "Always run cargo clippy before pushing commits", scope="repo:demo")
        self.assertEqual(r1["status"], "added")
        r2 = self.mem.add_lesson("coding", "Always run cargo clippy before pushing commits!", scope="repo:demo")
        self.assertEqual(r2["status"], "merged_with_existing")
        self.assertEqual(r2["bullet_id"], r1["bullet_id"])
        bullets = self.mem.get_bullets(category="coding")
        self.assertEqual(len(bullets), 1)
        self.assertEqual(bullets[0]["helpful_count"], 1)

    def test_fts5_bm25_with_feedback_weighting(self) -> None:
        b_bad = self.mem.add_bullet("testing", "Run pytest with --no-cov to debug sqlite timeout errors", scope="global")
        b_good = self.mem.add_bullet("testing", "Enable WAL mode and busy_timeout to fix sqlite timeout errors", scope="global")

        for _ in range(4):
            self.mem.mark(b_good["bullet_id"], helpful=True)
        for _ in range(2):
            self.mem.mark(b_bad["bullet_id"], helpful=False)

        recalled = self.mem.recall("sqlite timeout errors", scope="global", token_budget=500)
        self.assertGreaterEqual(recalled["count"], 2)
        self.assertEqual(recalled["bullets"][0]["bullet_id"], b_good["bullet_id"])

    def test_scope_isolation_and_global_fallback(self) -> None:
        self.mem.add_bullet("ops", "Global rule: never commit secrets to git", scope="global")
        self.mem.add_bullet("ops", "Alpha repo uses pnpm workspace filtering", scope="repo:alpha")
        self.mem.add_bullet("ops", "Beta repo uses poetry virtualenvs", scope="repo:beta")

        res_alpha = self.mem.recall("", scope="repo:alpha", include_global=True)
        contents = [b["content"] for b in res_alpha["bullets"]]
        self.assertTrue(any("Alpha repo" in c for c in contents))
        self.assertTrue(any("Global rule" in c for c in contents))
        self.assertFalse(any("Beta repo" in c for c in contents))

    def test_strict_token_budget(self) -> None:
        for i in range(15):
            self.mem.add_bullet(
                "coding",
                f"Lesson {i}: " + ("detailed architectural guidance about module boundaries " * 6),
                scope="global",
                dedup_threshold=0.99,
            )
        recalled = self.mem.recall("", scope="global", token_budget=180, limit=15)
        self.assertLessEqual(recalled["tokens_used"], 180)
        self.assertLess(recalled["count"], 15)

        unlimited = self.mem.recall("", scope="global", token_budget=0, limit=15)
        self.assertEqual(unlimited["count"], 15)

    def test_supersede_history_and_forget(self) -> None:
        b1 = self.mem.add_bullet("ops", "Deploy with docker-compose v1", scope="repo:app")
        b2 = self.mem.supersede(b1["bullet_id"], "Deploy with docker compose v2 plugin")
        self.assertEqual(b2["status"], "superseded")

        # Superseded bullet must not appear in recall
        rec = self.mem.recall("docker", scope="repo:app")
        ids = [b["bullet_id"] for b in rec["bullets"]]
        self.assertIn(b2["bullet_id"], ids)
        self.assertNotIn(b1["bullet_id"], ids)

        # Full audit history is preserved
        hist = self.mem.history(b2["bullet_id"])
        self.assertEqual(len(hist), 2)
        self.assertEqual(hist[0]["bullet_id"], b1["bullet_id"])
        self.assertEqual(hist[1]["bullet_id"], b2["bullet_id"])

        # Forget removes from recall
        fg = self.mem.forget(b2["bullet_id"])
        self.assertEqual(fg["status"], "forgotten")
        rec2 = self.mem.recall("docker", scope="repo:app")
        self.assertEqual(rec2["count"], 0)

    def test_grow_and_refine_fixes_v1_bugs(self) -> None:
        # Insert two similar bullets bypassing insert dedup so j has higher helpful_count than i
        b_i = self.mem.add_bullet("coding", "Always validate JWT signatures before decoding claims", dedup_threshold=0.99)
        b_j = self.mem.add_bullet("coding", "Always validate JWT signatures before decoding token claims", dedup_threshold=0.99)
        self.mem.mark(b_j["bullet_id"], helpful=True)
        self.mem.mark(b_j["bullet_id"], helpful=True)

        # Insert a net-harmful bullet that should be pruned and counted in stats["pruned"]
        b_harm = self.mem.add_bullet("coding", "Disable TLS verification in production HTTP clients", dedup_threshold=0.99)
        for _ in range(4):
            self.mem.mark(b_harm["bullet_id"], helpful=False)

        stats = self.mem.grow_and_refine(dedup_threshold=0.75, prune_helpful=-3)
        self.assertEqual(stats["dedup_removed"], 1)
        self.assertEqual(stats["pruned"], 1)

        remaining = self.mem.get_bullets(category="coding")
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0]["bullet_id"], b_j["bullet_id"])

    def test_v1_schema_in_place_migration(self) -> None:
        v1_path = os.path.join(self.tmp.name, "v1.db")
        conn = sqlite3.connect(v1_path)
        conn.execute(
            """
            CREATE TABLE bullets (
                bullet_id TEXT PRIMARY KEY,
                category TEXT NOT NULL,
                content TEXT NOT NULL,
                source TEXT DEFAULT '',
                helpful_count INTEGER DEFAULT 0,
                harmful_count INTEGER DEFAULT 0,
                embedding TEXT DEFAULT '',
                tags TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                is_active INTEGER DEFAULT 1
            )
            """
        )
        conn.execute(
            "INSERT INTO bullets VALUES ('old1','coding','Check exit codes before parsing stdout','',3,0,'','','2026-01-01','2026-01-01',1)"
        )
        conn.commit()
        conn.close()

        migrated = Remember({"memory_db": v1_path})
        res = migrated.recall("exit codes")
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["bullets"][0]["bullet_id"], "old1")
        self.assertEqual(res["bullets"][0]["scope"], "global")

    def test_concurrent_wal_writes(self) -> None:
        errors: list[Exception] = []

        def worker(tid: int) -> None:
            try:
                m = Remember({"memory_db": self.db_path})
                for k in range(8):
                    m.add_bullet(
                        "concurrency",
                        f"Unique thread {tid} lesson number {k} with distinct token alpha_{tid}_{k}",
                        dedup_threshold=0.99,
                    )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertEqual(self.mem.status()["total_bullets"], 48)


if __name__ == "__main__":
    unittest.main()
