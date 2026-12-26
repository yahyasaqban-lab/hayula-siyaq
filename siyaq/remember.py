"""Siyaq Remember — Adaptive bullet memory (v3).

Features:
- SQLite WAL + busy_timeout + retry-on-busy for safe concurrent agent/hook access.
- SQLite FTS5 BM25 retrieval combined with ACE helpful/harmful feedback weighting.
- Strict token-budgeted recall (`token_budget=1000` default) so memory never floods context.
- Project/repo scoping (`global` vs `repo:<name>`) auto-detected safely without invoking git.
- Full lifecycle: `add_bullet`/`add_lesson`, `recall`, `mark`, `supersede`, `history`,
  `forget`, and bug-fixed `grow_and_refine` (dedup + negative-feedback pruning).
- In-place migration from v1 `~/.hayula-pipeline/memory.db` databases.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .tokens import count_tokens

DEFAULT_MEMORY_DB = os.path.expanduser("~/.siyaq/memory.db")
MAX_BULLET_BYTES = 256 * 1024  # 256 KiB cap (a memory is a lesson, not a file dump)
DEFAULT_TOKEN_BUDGET = 1000

_WORD_RE = re.compile(r"[a-z0-9][a-z0-9_./-]*")


def detect_repo_scope(cwd: str | None = None) -> str:
    """Safely detect `repo:<dirname>` by walking up for `.git` without executing git."""
    cur = Path(cwd or os.getcwd()).resolve()
    for parent in (cur, *cur.parents):
        if (parent / ".git").exists():
            slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", parent.name).strip("-").lower()
            if slug:
                return f"repo:{slug}"
            break
    return "global"


def _word_tokens(text: str) -> set[str]:
    return set(_WORD_RE.findall(text.lower()))


def _trigram_vector(text: str) -> dict[str, float]:
    norm = re.sub(r"\s+", " ", text.lower().strip())
    if len(norm) < 3:
        return {norm: 1.0} if norm else {}
    freqs: dict[str, float] = {}
    for i in range(len(norm) - 2):
        g = norm[i : i + 3]
        freqs[g] = freqs.get(g, 0.0) + 1.0
    mag = math.sqrt(sum(v * v for v in freqs.values()))
    if mag > 0:
        freqs = {k: v / mag for k, v in freqs.items()}
    # Keep top 128 trigrams for compact storage with high fidelity
    if len(freqs) > 128:
        top = sorted(freqs.items(), key=lambda kv: -kv[1])[:128]
        freqs = dict(top)
    return freqs


def _make_embedding(text: str) -> str:
    return json.dumps(_trigram_vector(text), separators=(",", ":"))


def _embedding_cosine(e1: str, e2: str) -> float:
    try:
        d1 = json.loads(e1) if isinstance(e1, str) else e1
        d2 = json.loads(e2) if isinstance(e2, str) else e2
    except (json.JSONDecodeError, TypeError):
        return 0.0
    if not d1 or not d2:
        return 0.0
    dot = sum(v1 * d2.get(k, 0.0) for k, v1 in d1.items())
    n1 = math.sqrt(sum(v * v for v in d1.values()))
    n2 = math.sqrt(sum(v * v for v in d2.values()))
    if n1 == 0 or n2 == 0:
        return 0.0
    return dot / (n1 * n2)


def _text_similarity(a: str, b: str) -> float:
    """Blended word-Jaccard + trigram-cosine similarity in [0.0, 1.0]."""
    if not a or not b:
        return 0.0
    wa, wb = _word_tokens(a), _word_tokens(b)
    jaccard = (len(wa & wb) / len(wa | wb)) if (wa and wb) else 0.0
    cos = _embedding_cosine(_make_embedding(a), _make_embedding(b))
    return 0.55 * jaccard + 0.45 * cos


def _feedback_multiplier(helpful: int, harmful: int) -> float:
    """Compute feedback boost/penalty multiplier (>= 0.1)."""
    boost = 1.0 + 0.25 * math.log1p(max(0, helpful))
    penalty = 0.35 * math.log1p(max(0, harmful))
    return max(0.1, boost - penalty)


def _fts_query(query: str) -> str:
    """Build a safe FTS5 MATCH expression from arbitrary user/agent text."""
    terms = re.findall(r"[A-Za-z0-9_]{2,}", query)
    if not terms:
        return ""
    # Deduplicate preserving order, quote each token for FTS5 safety, join with OR
    seen: set[str] = set()
    uniq: list[str] = []
    for t in terms:
        low = t.lower()
        if low not in seen:
            seen.add(low)
            uniq.append(f'"{t}"')
    return " OR ".join(uniq[:24])


def _retry_on_busy(fn, retries: int = 8):
    delay = 0.02
    for attempt in range(retries):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if "locked" not in msg and "busy" not in msg:
                raise
            if attempt == retries - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.5)


class Remember:
    """Adaptive bullet memory with FTS5 BM25 + feedback weighting."""

    def __init__(self, config: dict[str, Any] | None = None):
        self.config = config or {}
        env_db = os.environ.get("SIYAQ_MEMORY_DB")
        db_path = self.config.get("memory_db") or env_db or DEFAULT_MEMORY_DB
        self.ephemeral = db_path == ":memory:"
        self.db_path = db_path if self.ephemeral else os.path.expanduser(db_path)
        self._mem_conn: sqlite3.Connection | None = (
            sqlite3.connect(":memory:", check_same_thread=False) if self.ephemeral else None
        )
        if not self.ephemeral:
            parent = os.path.dirname(self.db_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
        self._fts_available = False
        self._init_db()

    def _get_conn(self) -> tuple[sqlite3.Connection, bool]:
        if self._mem_conn is not None:
            return self._mem_conn, False
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn, True

    def _init_db(self) -> None:
        def _setup():
            conn, close = self._get_conn()
            try:
                # Legacy key/value memory table (preserved for v1 compatibility)
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS memory (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        category TEXT NOT NULL,
                        key TEXT NOT NULL,
                        content TEXT NOT NULL,
                        source TEXT DEFAULT '',
                        tags TEXT DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_category ON memory(category)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_key ON memory(key)")

                # bullets table
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS bullets (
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
                        is_active INTEGER DEFAULT 1,
                        scope TEXT NOT NULL DEFAULT 'global',
                        superseded_by TEXT DEFAULT '',
                        supersedes TEXT DEFAULT ''
                    )
                    """
                )

                # In-place schema migration for v1 databases
                cols = {row[1] for row in conn.execute("PRAGMA table_info(bullets)").fetchall()}
                if "scope" not in cols:
                    conn.execute("ALTER TABLE bullets ADD COLUMN scope TEXT NOT NULL DEFAULT 'global'")
                if "superseded_by" not in cols:
                    conn.execute("ALTER TABLE bullets ADD COLUMN superseded_by TEXT DEFAULT ''")
                if "supersedes" not in cols:
                    conn.execute("ALTER TABLE bullets ADD COLUMN supersedes TEXT DEFAULT ''")

                conn.execute("CREATE INDEX IF NOT EXISTS idx_bullets_category ON bullets(category)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_bullets_scope ON bullets(scope)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_bullets_helpful ON bullets(helpful_count DESC)")

                # FTS5 index for deterministic BM25 retrieval
                try:
                    conn.execute(
                        """
                        CREATE VIRTUAL TABLE IF NOT EXISTS bullets_fts USING fts5(
                            bullet_id UNINDEXED,
                            category,
                            content,
                            tags,
                            scope UNINDEXED
                        )
                        """
                    )
                    self._fts_available = True
                    # Backfill FTS5 if bullets exist that are missing from FTS
                    fts_count = conn.execute("SELECT COUNT(*) FROM bullets_fts").fetchone()[0]
                    active_count = conn.execute("SELECT COUNT(*) FROM bullets WHERE is_active=1").fetchone()[0]
                    if active_count > 0 and fts_count == 0:
                        conn.execute(
                            """
                            INSERT INTO bullets_fts (bullet_id, category, content, tags, scope)
                            SELECT bullet_id, category, content, tags, scope
                            FROM bullets WHERE is_active=1
                            """
                        )
                except sqlite3.OperationalError:
                    self._fts_available = False

                conn.commit()
            finally:
                if close:
                    conn.close()

        _retry_on_busy(_setup)

    def _sync_fts_insert(self, conn: sqlite3.Connection, bullet_id: str, category: str, content: str, tags: str, scope: str) -> None:
        if not self._fts_available:
            return
        conn.execute("DELETE FROM bullets_fts WHERE bullet_id = ?", (bullet_id,))
        conn.execute(
            "INSERT INTO bullets_fts (bullet_id, category, content, tags, scope) VALUES (?, ?, ?, ?, ?)",
            (bullet_id, category, content, tags, scope),
        )

    def _sync_fts_delete(self, conn: sqlite3.Connection, bullet_id: str) -> None:
        if not self._fts_available:
            return
        conn.execute("DELETE FROM bullets_fts WHERE bullet_id = ?", (bullet_id,))

    # ─── Core ACE Bullet Verbs ───────────────────────────────────────────────

    def add_bullet(
        self,
        category: str,
        content: str,
        source: str = "",
        tags: str = "",
        scope: str = "global",
        dedup_threshold: float = 0.80,
    ) -> dict[str, Any]:
        """Add a lesson/bullet, auto-merging near-duplicates within the same category & scope."""
        content = (content or "").strip()
        if not content:
            return {"status": "error", "error_code": "siyaq_empty_memory", "error": "Memory content is empty."}
        if len(content.encode("utf-8")) > MAX_BULLET_BYTES:
            return {
                "status": "error",
                "error_code": "siyaq_memory_too_large",
                "error": f"Memory exceeds {MAX_BULLET_BYTES} byte limit.",
            }

        now = datetime.now(timezone.utc).isoformat()
        bullet_id = uuid.uuid4().hex[:16]
        embedding = _make_embedding(content)
        scope = (scope or "global").strip()

        def _write():
            conn, close = self._get_conn()
            try:
                existing = self._find_duplicate(conn, category, content, scope=scope, threshold=dedup_threshold)
                if existing:
                    conn.execute(
                        "UPDATE bullets SET updated_at=?, helpful_count=helpful_count+1 WHERE bullet_id=?",
                        (now, existing[0]),
                    )
                    conn.commit()
                    return {
                        "status": "merged_with_existing",
                        "bullet_id": existing[0],
                        "category": category,
                        "scope": scope,
                    }

                conn.execute(
                    """
                    INSERT INTO bullets
                    (bullet_id, category, content, source, tags, embedding, created_at, updated_at, is_active, scope)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                    """,
                    (bullet_id, category, content, source, tags, embedding, now, now, scope),
                )
                self._sync_fts_insert(conn, bullet_id, category, content, tags, scope)
                conn.commit()
                return {
                    "status": "added",
                    "bullet_id": bullet_id,
                    "category": category,
                    "scope": scope,
                    "tokens": count_tokens(content),
                }
            finally:
                if close:
                    conn.close()

        return _retry_on_busy(_write)

    def add_lesson(
        self,
        category: str,
        content: str,
        source: str = "",
        tags: str = "",
        scope: str = "global",
    ) -> dict[str, Any]:
        """Alias for `add_bullet` (matches README API)."""
        return self.add_bullet(category=category, content=content, source=source, tags=tags, scope=scope)

    def mark(self, bullet_id: str, helpful: bool = True) -> dict[str, Any]:
        """Record positive (`helpful=True`) or negative (`helpful=False`) feedback on a bullet."""
        now = datetime.now(timezone.utc).isoformat()

        def _write():
            conn, close = self._get_conn()
            try:
                if helpful:
                    cur = conn.execute(
                        "UPDATE bullets SET helpful_count=helpful_count+1, updated_at=? WHERE bullet_id=? AND is_active=1",
                        (now, bullet_id),
                    )
                else:
                    cur = conn.execute(
                        "UPDATE bullets SET harmful_count=harmful_count+1, updated_at=? WHERE bullet_id=? AND is_active=1",
                        (now, bullet_id),
                    )
                affected = cur.rowcount
                conn.commit()
                return {
                    "status": "marked" if affected > 0 else "not_found",
                    "bullet_id": bullet_id,
                    "helpful": helpful,
                    "affected": affected > 0,
                }
            finally:
                if close:
                    conn.close()

        return _retry_on_busy(_write)

    def supersede(
        self,
        bullet_id: str,
        new_content: str,
        source: str = "",
        tags: str | None = None,
    ) -> dict[str, Any]:
        """Replace a bullet with updated text while preserving its audit history."""
        new_content = (new_content or "").strip()
        if not new_content:
            return {"status": "error", "error_code": "siyaq_empty_memory", "error": "Replacement content is empty."}
        if len(new_content.encode("utf-8")) > MAX_BULLET_BYTES:
            return {"status": "error", "error_code": "siyaq_memory_too_large", "error": "Replacement exceeds 256 KiB limit."}

        now = datetime.now(timezone.utc).isoformat()
        new_id = uuid.uuid4().hex[:16]
        new_emb = _make_embedding(new_content)

        def _write():
            conn, close = self._get_conn()
            try:
                row = conn.execute(
                    "SELECT category, source, helpful_count, harmful_count, tags, scope FROM bullets WHERE bullet_id=?",
                    (bullet_id,),
                ).fetchone()
                if row is None:
                    return {"status": "not_found", "error_code": "siyaq_unknown_bullet", "bullet_id": bullet_id}
                cat, old_src, h_pos, h_neg, old_tags, scope = row
                conn.execute(
                    "UPDATE bullets SET is_active=0, superseded_by=?, updated_at=? WHERE bullet_id=?",
                    (new_id, now, bullet_id),
                )
                self._sync_fts_delete(conn, bullet_id)

                eff_tags = old_tags if tags is None else tags
                eff_src = source or old_src
                conn.execute(
                    """
                    INSERT INTO bullets
                    (bullet_id, category, content, source, helpful_count, harmful_count,
                     embedding, tags, created_at, updated_at, is_active, scope, supersedes)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (new_id, cat, new_content, eff_src, h_pos, 0, new_emb, eff_tags, now, now, scope, bullet_id),
                )
                self._sync_fts_insert(conn, new_id, cat, new_content, eff_tags, scope)
                conn.commit()
                return {
                    "status": "superseded",
                    "old_bullet_id": bullet_id,
                    "bullet_id": new_id,
                    "category": cat,
                    "scope": scope,
                }
            finally:
                if close:
                    conn.close()

        return _retry_on_busy(_write)

    def history(self, bullet_id: str) -> list[dict[str, Any]]:
        """Return the full supersession lineage containing `bullet_id` (oldest to newest)."""
        def _read():
            conn, close = self._get_conn()
            try:
                # Walk backwards to root
                cur_id = bullet_id
                visited: set[str] = set()
                while cur_id and cur_id not in visited:
                    visited.add(cur_id)
                    row = conn.execute("SELECT supersedes FROM bullets WHERE bullet_id=?", (cur_id,)).fetchone()
                    if not row or not row[0]:
                        break
                    cur_id = row[0]

                # Walk forwards collecting full chain
                chain: list[dict[str, Any]] = []
                visited.clear()
                while cur_id and cur_id not in visited:
                    visited.add(cur_id)
                    row = conn.execute(
                        """
                        SELECT bullet_id, category, content, source, helpful_count, harmful_count,
                               embedding, tags, created_at, updated_at, is_active, scope, superseded_by, supersedes
                        FROM bullets WHERE bullet_id=?
                        """,
                        (cur_id,),
                    ).fetchone()
                    if not row:
                        break
                    chain.append(self._row_to_dict(row))
                    cur_id = row[12]
                return chain
            finally:
                if close:
                    conn.close()

        return _retry_on_busy(_read)

    def forget(self, bullet_id: str) -> dict[str, Any]:
        """Soft-delete a bullet so it never re-enters recall."""
        now = datetime.now(timezone.utc).isoformat()

        def _write():
            conn, close = self._get_conn()
            try:
                cur = conn.execute(
                    "UPDATE bullets SET is_active=0, updated_at=? WHERE bullet_id=? AND is_active=1",
                    (now, bullet_id),
                )
                self._sync_fts_delete(conn, bullet_id)
                conn.commit()
                return {"status": "forgotten" if cur.rowcount > 0 else "not_found", "bullet_id": bullet_id}
            finally:
                if close:
                    conn.close()

        return _retry_on_busy(_write)

    def recall(
        self,
        query: str = "",
        category: str | None = None,
        scope: str | None = None,
        include_global: bool = True,
        token_budget: int = DEFAULT_TOKEN_BUDGET,
        limit: int = 15,
    ) -> dict[str, Any]:
        """Rank active bullets by BM25 x feedback weight and pack strictly under `token_budget`.

        - Pass `token_budget=0` for unlimited packing.
        - If `query` is empty, returns top bullets ranked by feedback score & recency.
        - If `scope` is e.g. `repo:hayula-siyaq` and `include_global=True`, searches both
          repo-scoped and global bullets with a slight preference for repo-scoped hits.
        """
        scopes: list[str] | None = None
        if scope:
            scopes = [scope]
            if include_global and scope != "global":
                scopes.append("global")

        def _read() -> list[tuple[float, dict[str, Any]]]:
            conn, close = self._get_conn()
            try:
                scored: list[tuple[float, dict[str, Any]]] = []
                q = (query or "").strip()

                if q and self._fts_available:
                    fts_q = _fts_query(q)
                    if fts_q:
                        sql = """
                            SELECT b.bullet_id, b.category, b.content, b.source,
                                   b.helpful_count, b.harmful_count, b.embedding, b.tags,
                                   b.created_at, b.updated_at, b.is_active, b.scope,
                                   b.superseded_by, b.supersedes, bm25(bullets_fts) AS rank
                            FROM bullets_fts
                            JOIN bullets b ON b.bullet_id = bullets_fts.bullet_id
                            WHERE bullets_fts MATCH ? AND b.is_active = 1
                        """
                        params: list[Any] = [fts_q]
                        if category:
                            sql += " AND b.category = ?"
                            params.append(category)
                        if scopes:
                            placeholders = ",".join("?" for _ in scopes)
                            sql += f" AND b.scope IN ({placeholders})"
                            params.extend(scopes)
                        sql += " LIMIT ?"
                        params.append(max(limit * 4, 50))
                        rows = conn.execute(sql, params).fetchall()
                        for r in rows:
                            bm25_raw = float(r[14])  # FTS5 bm25 is negative (more negative = better)
                            rel = abs(bm25_raw) + 0.5
                            fb = _feedback_multiplier(r[4], r[5])
                            scope_boost = 1.25 if (scope and r[11] == scope and scope != "global") else 1.0
                            score = rel * fb * scope_boost
                            scored.append((score, self._row_to_dict(r[:14])))
                        scored.sort(key=lambda pair: -pair[0])
                        return scored

                # Fallback when query is empty or FTS5 returned no rows (fail toward nothing if query has no overlap)
                if q:
                    # Deterministic term-overlap fallback (never guesses unrelated bullets)
                    q_terms = _word_tokens(q)
                    if not q_terms:
                        return []
                    sql = """
                        SELECT bullet_id, category, content, source, helpful_count, harmful_count,
                               embedding, tags, created_at, updated_at, is_active, scope, superseded_by, supersedes
                        FROM bullets WHERE is_active = 1
                    """
                    params = []
                    if category:
                        sql += " AND category = ?"
                        params.append(category)
                    if scopes:
                        placeholders = ",".join("?" for _ in scopes)
                        sql += f" AND scope IN ({placeholders})"
                        params.extend(scopes)
                    rows = conn.execute(sql, params).fetchall()
                    for r in rows:
                        doc_terms = _word_tokens(f"{r[1]} {r[2]} {r[7]}")
                        overlap = len(q_terms & doc_terms)
                        if overlap == 0:
                            continue
                        rel = overlap / len(q_terms)
                        fb = _feedback_multiplier(r[4], r[5])
                        scope_boost = 1.25 if (scope and r[11] == scope and scope != "global") else 1.0
                        scored.append((rel * fb * scope_boost, self._row_to_dict(r)))
                    scored.sort(key=lambda pair: -pair[0])
                    return scored

                # Empty query: top bullets by net feedback score & recency
                sql = """
                    SELECT bullet_id, category, content, source, helpful_count, harmful_count,
                           embedding, tags, created_at, updated_at, is_active, scope, superseded_by, supersedes
                    FROM bullets WHERE is_active = 1
                """
                params = []
                if category:
                    sql += " AND category = ?"
                    params.append(category)
                if scopes:
                    placeholders = ",".join("?" for _ in scopes)
                    sql += f" AND scope IN ({placeholders})"
                    params.extend(scopes)
                sql += " ORDER BY (helpful_count - harmful_count) DESC, helpful_count DESC, updated_at DESC LIMIT ?"
                params.append(max(limit * 3, 50))
                rows = conn.execute(sql, params).fetchall()
                for r in rows:
                    fb = _feedback_multiplier(r[4], r[5])
                    scope_boost = 1.25 if (scope and r[11] == scope and scope != "global") else 1.0
                    scored.append((fb * scope_boost, self._row_to_dict(r)))
                scored.sort(key=lambda pair: -pair[0])
                return scored
            finally:
                if close:
                    conn.close()

        candidates = _retry_on_busy(_read)

        # Pack hits under token_budget
        packed: list[dict[str, Any]] = []
        used_tokens = 0
        truncated_count = 0
        unlimited = token_budget == 0

        for score, item in candidates:
            if len(packed) >= limit:
                break
            item_tokens = count_tokens(item["content"]) + 8  # bullet framing overhead
            if not unlimited and used_tokens + item_tokens > token_budget:
                if not packed and token_budget >= 32:
                    # Keep a bounded head of the top hit rather than returning empty
                    max_chars = max(80, token_budget * 3)
                    clipped = item["content"][:max_chars].rstrip() + " ... [truncated for token budget]"
                    item = dict(item)
                    item["content"] = clipped
                    item["truncated"] = True
                    item["score"] = round(score, 4)
                    packed.append(item)
                    used_tokens += count_tokens(clipped) + 8
                else:
                    truncated_count += 1
                break
            item = dict(item)
            item["score"] = round(score, 4)
            item["tokens"] = item_tokens
            packed.append(item)
            used_tokens += item_tokens

        return {
            "query": query,
            "scope": scope or "all",
            "bullets": packed,
            "count": len(packed),
            "tokens_used": used_tokens,
            "token_budget": token_budget,
            "omitted_for_budget": truncated_count,
            "basis": "inferred",
        }

    def get_bullets(
        self,
        category: str | None = None,
        limit: int = 20,
        sort_by: str = "helpful",
        scope: str | None = None,
    ) -> list[dict[str, Any]]:
        order = "(helpful_count - harmful_count) DESC, helpful_count DESC, harmful_count ASC" if sort_by == "helpful" else "updated_at DESC"

        def _read():
            conn, close = self._get_conn()
            try:
                sql = """
                    SELECT bullet_id, category, content, source, helpful_count, harmful_count,
                           embedding, tags, created_at, updated_at, is_active, scope, superseded_by, supersedes
                    FROM bullets WHERE is_active = 1
                """
                params: list[Any] = []
                if category:
                    sql += " AND category = ?"
                    params.append(category)
                if scope:
                    sql += " AND scope = ?"
                    params.append(scope)
                sql += f" ORDER BY {order} LIMIT ?"
                params.append(limit)
                rows = conn.execute(sql, params).fetchall()
                return [self._row_to_dict(r) for r in rows]
            finally:
                if close:
                    conn.close()

        return _retry_on_busy(_read)

    def get_top_bullets(
        self, category: str | None = None, min_helpful: int = 1, limit: int = 10
    ) -> list[dict[str, Any]]:
        def _read():
            conn, close = self._get_conn()
            try:
                sql = """
                    SELECT bullet_id, category, content, source, helpful_count, harmful_count,
                           embedding, tags, created_at, updated_at, is_active, scope, superseded_by, supersedes
                    FROM bullets WHERE is_active = 1 AND helpful_count >= ?
                """
                params: list[Any] = [min_helpful]
                if category:
                    sql += " AND category = ?"
                    params.append(category)
                sql += " ORDER BY (helpful_count - harmful_count) DESC, helpful_count DESC LIMIT ?"
                params.append(limit)
                rows = conn.execute(sql, params).fetchall()
                return [self._row_to_dict(r) for r in rows]
            finally:
                if close:
                    conn.close()

        return _retry_on_busy(_read)

    def grow_and_refine(self, dedup_threshold: float = 0.80, prune_helpful: int = -3) -> dict[str, int]:
        """Deduplicate similar active bullets per (category, scope) and prune net-harmful ones."""
        def _write():
            conn, close = self._get_conn()
            try:
                stats = {"dedup_removed": 0, "pruned": 0}
                groups = conn.execute(
                    "SELECT DISTINCT category, scope FROM bullets WHERE is_active=1"
                ).fetchall()

                for cat, sc in groups:
                    bullets = conn.execute(
                        """
                        SELECT bullet_id, content, embedding, helpful_count, harmful_count
                        FROM bullets
                        WHERE category=? AND scope=? AND is_active=1
                        ORDER BY created_at ASC
                        """,
                        (cat, sc),
                    ).fetchall()

                    removed: set[str] = set()
                    # Mutable counts map so chained merges preserve accumulated feedback
                    counts: dict[str, list[int]] = {
                        b[0]: [b[3], b[4]] for b in bullets
                    }

                    for i in range(len(bullets)):
                        bid_i, content_i, emb_i, _, _ = bullets[i]
                        if bid_i in removed:
                            continue
                        for j in range(i + 1, len(bullets)):
                            bid_j, content_j, emb_j, _, _ = bullets[j]
                            if bid_j in removed:
                                continue
                            sim = _text_similarity(content_i, content_j)
                            if sim >= dedup_threshold:
                                hi, hni = counts[bid_i]
                                hj, hnj = counts[bid_j]
                                if (hi - hni, hi) >= (hj - hnj, hj):
                                    winner, loser = bid_i, bid_j
                                else:
                                    winner, loser = bid_j, bid_i
                                counts[winner][0] += counts[loser][0]
                                counts[winner][1] += counts[loser][1]
                                conn.execute("UPDATE bullets SET is_active=0 WHERE bullet_id=?", (loser,))
                                self._sync_fts_delete(conn, loser)
                                conn.execute(
                                    "UPDATE bullets SET helpful_count=?, harmful_count=? WHERE bullet_id=?",
                                    (counts[winner][0], counts[winner][1], winner),
                                )
                                removed.add(loser)
                                stats["dedup_removed"] += 1
                                if loser == bid_i:
                                    break

                pruned_ids = [
                    row[0]
                    for row in conn.execute(
                        """
                        SELECT bullet_id FROM bullets
                        WHERE (helpful_count - harmful_count) <= ?
                          AND harmful_count > 0
                          AND is_active = 1
                        """,
                        (prune_helpful,),
                    ).fetchall()
                ]
                for pid in pruned_ids:
                    conn.execute("UPDATE bullets SET is_active=0 WHERE bullet_id=?", (pid,))
                    self._sync_fts_delete(conn, pid)
                stats["pruned"] = len(pruned_ids)

                conn.execute("PRAGMA optimize")
                conn.commit()
                return stats
            finally:
                if close:
                    conn.close()

        return _retry_on_busy(_write)

    def _find_duplicate(
        self,
        conn: sqlite3.Connection,
        category: str,
        content: str,
        scope: str = "global",
        threshold: float = 0.80,
    ) -> tuple[str] | None:
        existing = conn.execute(
            "SELECT bullet_id, content FROM bullets WHERE category=? AND scope=? AND is_active=1",
            (category, scope),
        ).fetchall()
        for bid, existing_content in existing:
            if _text_similarity(content, existing_content) >= threshold:
                return (bid,)
        return None

    # ─── Legacy v1 Compatibility Methods ─────────────────────────────────────

    def save(self, category: str, key: str, content: str, source: str = "", tags: str = "", scope: str = "global") -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        fingerprint = hashlib.sha256(f"{category}:{key}:{content[:100]}".encode()).hexdigest()[:12]

        def _write():
            conn, close = self._get_conn()
            try:
                existing = conn.execute(
                    "SELECT id FROM memory WHERE category=? AND key=? ORDER BY updated_at DESC LIMIT 1",
                    (category, key),
                ).fetchone()
                if existing:
                    conn.execute(
                        "UPDATE memory SET content=?, source=?, tags=?, updated_at=? WHERE id=?",
                        (content, source, tags, now, existing[0]),
                    )
                else:
                    conn.execute(
                        "INSERT INTO memory (category, key, content, source, tags, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                        (category, key, content, source, tags, now, now),
                    )
                conn.commit()
            finally:
                if close:
                    conn.close()

        _retry_on_busy(_write)
        self.add_bullet(category, content, source, tags, scope=scope)
        return {"status": "saved", "fingerprint": fingerprint, "category": category, "key": key}

    def get(self, category: str | None = None, key: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        def _read():
            conn, close = self._get_conn()
            try:
                if category and key:
                    rows = conn.execute(
                        "SELECT * FROM memory WHERE category=? AND key=? ORDER BY updated_at DESC LIMIT ?",
                        (category, key, limit),
                    ).fetchall()
                elif category:
                    rows = conn.execute(
                        "SELECT * FROM memory WHERE category=? ORDER BY updated_at DESC LIMIT ?",
                        (category, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM memory ORDER BY updated_at DESC LIMIT ?", (limit,)
                    ).fetchall()
                return [self._row_to_dict_legacy(r) for r in rows]
            finally:
                if close:
                    conn.close()

        return _retry_on_busy(_read)

    def search(self, query: str, category: str | None = None, limit: int = 10, scope: str | None = None) -> list[dict[str, Any]]:
        """Search active bullets via FTS5 BM25 + feedback weight (falls back to legacy table if empty)."""
        res = self.recall(query=query, category=category, scope=scope, token_budget=0, limit=limit)
        if res["bullets"]:
            return res["bullets"]

        def _read_legacy():
            conn, close = self._get_conn()
            try:
                if category:
                    rows = conn.execute(
                        "SELECT * FROM memory WHERE category=? AND (content LIKE ? OR key LIKE ? OR tags LIKE ?) ORDER BY updated_at DESC LIMIT ?",
                        (category, f"%{query}%", f"%{query}%", f"%{query}%", limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM memory WHERE content LIKE ? OR key LIKE ? OR tags LIKE ? ORDER BY updated_at DESC LIMIT ?",
                        (f"%{query}%", f"%{query}%", f"%{query}%", limit),
                    ).fetchall()
                return [self._row_to_dict_legacy(r) for r in rows]
            finally:
                if close:
                    conn.close()

        return _retry_on_busy(_read_legacy)

    def exists(self, category: str, key: str) -> bool:
        def _read():
            conn, close = self._get_conn()
            try:
                row = conn.execute(
                    "SELECT id FROM memory WHERE category=? AND key=? LIMIT 1", (category, key)
                ).fetchone()
                return row is not None
            finally:
                if close:
                    conn.close()

        return _retry_on_busy(_read)

    def status(self) -> dict[str, Any]:
        def _read():
            conn, close = self._get_conn()
            try:
                total_bullets = conn.execute("SELECT COUNT(*) FROM bullets WHERE is_active=1").fetchone()[0]
                inactive = conn.execute("SELECT COUNT(*) FROM bullets WHERE is_active=0").fetchone()[0]
                by_cat = conn.execute(
                    "SELECT category, COUNT(*) FROM bullets WHERE is_active=1 GROUP BY category"
                ).fetchall()
                by_scope = conn.execute(
                    "SELECT scope, COUNT(*) FROM bullets WHERE is_active=1 GROUP BY scope"
                ).fetchall()
                return {
                    "active": True,
                    "total_bullets": total_bullets,
                    "inactive_bullets": inactive,
                    "categories": {c: n for c, n in by_cat},
                    "scopes": {s: n for s, n in by_scope},
                    "fts5_enabled": self._fts_available,
                    "db_path": self.db_path,
                    "engine": "bullets_v3",
                }
            finally:
                if close:
                    conn.close()

        return _retry_on_busy(_read)

    def summary(self, top_k: int = 10, scope: str | None = None, token_budget: int = 600) -> str:
        res = self.recall(query="", scope=scope, token_budget=token_budget, limit=top_k)
        bullets = res["bullets"]
        if not bullets:
            return "No active Siyaq memory bullets."
        lines = ["Siyaq Memory — Top Bullets:"]
        for b in bullets:
            preview = b["content"].replace("\n", " ")
            if len(preview) > 140:
                preview = preview[:137] + "..."
            lines.append(
                f"  - [{b['category']}|{b['scope']}] ({b['bullet_id'][:8]}) {preview} (+{b['helpful_count']}/-{b['harmful_count']})"
            )
        return "\n".join(lines)

    def _row_to_dict(self, row: tuple[Any, ...]) -> dict[str, Any]:
        return {
            "bullet_id": row[0],
            "category": row[1],
            "content": row[2],
            "source": row[3],
            "helpful_count": row[4],
            "harmful_count": row[5],
            "tags": row[7],
            "created_at": row[8],
            "updated_at": row[9],
            "is_active": bool(row[10]),
            "scope": row[11] if len(row) > 11 else "global",
            "superseded_by": row[12] if len(row) > 12 else "",
            "supersedes": row[13] if len(row) > 13 else "",
        }

    def _row_to_dict_legacy(self, row: tuple[Any, ...]) -> dict[str, Any]:
        return {
            "id": row[0],
            "category": row[1],
            "key": row[2],
            "content": row[3],
            "source": row[4],
            "tags": row[5],
            "created_at": row[6],
            "updated_at": row[7],
        }
