"""
🐉 Siyaq Remember — Bullet Memory
===============================================
Memory layer with de-duplication, helpful/harmful feedback, and grow-and-refine.
Ported from Rushd Pipeline v4 → Hayula Pipeline v1
"""

import json, os, sqlite3, hashlib, math, uuid
from datetime import datetime
from pathlib import Path


def _ngram_set(text: str, n: int = 3) -> set:
    text = text.lower().strip()
    return {text[i:i+n] for i in range(len(text) - n + 1)}

def _text_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    set_a = _ngram_set(a)
    set_b = _ngram_set(b)
    if not set_a or not set_b:
        return 0.0
    intersection = set_a & set_b
    union = set_a | set_b
    return len(intersection) / len(union)

def _make_embedding(text: str) -> str:
    text = text.lower().strip()
    freqs = {}
    for i in range(len(text) - 1):
        gram = text[i:i+2]
        freqs[gram] = freqs.get(gram, 0) + 1
    magnitude = math.sqrt(sum(v*v for v in freqs.values()))
    if magnitude > 0:
        freqs = {k: v/magnitude for k, v in freqs.items()}
    top = sorted(freqs.items(), key=lambda x: -x[1])[:50]
    return json.dumps(dict(top))

def _embedding_cosine(e1: str, e2: str) -> float:
    try:
        d1 = json.loads(e1)
        d2 = json.loads(e2)
    except (json.JSONDecodeError, TypeError):
        return 0.0
    dot = 0.0
    norm1 = 0.0
    norm2 = 0.0
    all_keys = set(d1.keys()) | set(d2.keys())
    for k in all_keys:
        v1 = d1.get(k, 0.0)
        v2 = d2.get(k, 0.0)
        dot += v1 * v2
        norm1 += v1 * v1
        norm2 += v2 * v2
    if norm1 == 0 or norm2 == 0:
        return 0.0
    return dot / (math.sqrt(norm1) * math.sqrt(norm2))


class Remember:
    """Bullet Memory — learns from feedback with deterministic privacy guard."""

    def __init__(self, config: dict = None):
        self.config = config or {}
        db_path = self.config.get("memory_db", os.path.expanduser("~/.hayula-pipeline/memory.db"))
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self.db_path = db_path
        try:
            from .guard import MemoryGuard
        except ImportError:
            from guard import MemoryGuard
        self.guard = MemoryGuard()
        self._init_db()

    def _init_db(self):
        conn = sqlite3.connect(self.db_path)
        # Legacy table
        conn.execute("""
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
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_category ON memory(category)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_key ON memory(key)")
        
        # ACE bullets
        conn.execute("""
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
                is_active INTEGER DEFAULT 1
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_bullets_category ON bullets(category)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_bullets_helpful ON bullets(helpful_count DESC)")
        conn.commit()
        conn.close()

    def add_bullet(
        self,
        category: str,
        content: str,
        source: str = "",
        tags: str = "",
        *,
        enforce_guard: bool = True,
    ) -> dict:
        if enforce_guard:
            verdict = self.guard.check(content)
            if verdict["blocked"]:
                return {
                    "status": "blocked",
                    "reason": verdict["reason"],
                    "categories": verdict["categories"],
                    "category": category,
                }

        now = datetime.now().isoformat()
        bullet_id = uuid.uuid4().hex[:16]
        embedding = _make_embedding(content)
        
        conn = sqlite3.connect(self.db_path)
        existing = self._find_duplicate(conn, category, content, threshold=0.85)
        if existing:
            conn.execute(
                "UPDATE bullets SET updated_at=?, helpful_count=helpful_count+1 WHERE bullet_id=?",
                (now, existing[0])
            )
            conn.commit()
            conn.close()
            return {"status": "merged_with_existing", "bullet_id": existing[0], "category": category}
        
        conn.execute(
            """INSERT INTO bullets 
               (bullet_id, category, content, source, tags, embedding, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (bullet_id, category, content, source, tags, embedding, now, now)
        )
        conn.commit()
        conn.close()
        return {"status": "added", "bullet_id": bullet_id, "category": category}

    def audit_bullets(self, category: str = None, limit: int = 500) -> dict:
        """Audit stored active bullets into P0 (sensitive), P1 (duplicate), P2 (transient)."""
        rows = self.get_bullets(category=category, limit=limit, sort_by="updated")
        entries = [
            {
                "id": r.get("bullet_id"),
                "category": r.get("category", ""),
                "text": r.get("content", ""),
                "updated_at": r.get("updated_at", ""),
            }
            for r in rows
        ]
        return self.guard.audit_entries(entries)

    def mark(self, bullet_id: str, helpful: bool = True) -> dict:
        conn = sqlite3.connect(self.db_path)
        if helpful:
            conn.execute("UPDATE bullets SET helpful_count=helpful_count+1, updated_at=? WHERE bullet_id=?", 
                        (datetime.now().isoformat(), bullet_id))
        else:
            conn.execute("UPDATE bullets SET harmful_count=harmful_count+1, updated_at=? WHERE bullet_id=?",
                        (datetime.now().isoformat(), bullet_id))
        affected = conn.total_changes
        conn.commit()
        conn.close()
        return {"status": "marked", "bullet_id": bullet_id, "helpful": helpful, "affected": affected > 0}

    def get_bullets(self, category: str = None, limit: int = 20, sort_by: str = "helpful") -> list:
        conn = sqlite3.connect(self.db_path)
        if sort_by == "helpful":
            order = "helpful_count DESC, harmful_count ASC"
        else:
            order = "updated_at DESC"
        if category:
            rows = conn.execute(
                f"SELECT * FROM bullets WHERE category=? AND is_active=1 ORDER BY {order} LIMIT ?",
                (category, limit)
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT * FROM bullets WHERE is_active=1 ORDER BY {order} LIMIT ?",
                (limit,)
            ).fetchall()
        conn.close()
        return [self._row_to_dict(r) for r in rows]

    def get_top_bullets(self, category: str = None, min_helpful: int = 1, limit: int = 10) -> list:
        conn = sqlite3.connect(self.db_path)
        if category:
            rows = conn.execute(
                """SELECT * FROM bullets 
                   WHERE category=? AND is_active=1 AND helpful_count >= ? 
                   ORDER BY helpful_count DESC LIMIT ?""",
                (category, min_helpful, limit)
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT * FROM bullets 
                   WHERE is_active=1 AND helpful_count >= ? 
                   ORDER BY helpful_count DESC LIMIT ?""",
                (min_helpful, limit)
            ).fetchall()
        conn.close()
        return [self._row_to_dict(r) for r in rows]

    def grow_and_refine(self, dedup_threshold: float = 0.85, prune_helpful: int = -3) -> dict:
        conn = sqlite3.connect(self.db_path)
        stats = {"dedup_removed": 0, "pruned": 0}
        
        categories = conn.execute(
            "SELECT DISTINCT category FROM bullets WHERE is_active=1"
        ).fetchall()
        
        for (cat,) in categories:
            bullets = conn.execute(
                "SELECT bullet_id, content, embedding, helpful_count, harmful_count FROM bullets WHERE category=? AND is_active=1 ORDER BY created_at",
                (cat,)
            ).fetchall()
            
            for i in range(len(bullets)):
                if bullets[i] is None:
                    continue
                bid_i, content_i, emb_i, helpful_i, harmful_i = bullets[i]
                for j in range(i + 1, len(bullets)):
                    if bullets[j] is None:
                        continue
                    bid_j, content_j, emb_j, helpful_j, harmful_j = bullets[j]
                    
                    similarity = _embedding_cosine(emb_i, emb_j)
                    if similarity >= dedup_threshold:
                        if helpful_i >= helpful_j:
                            conn.execute("UPDATE bullets SET is_active=0 WHERE bullet_id=?", (bid_j,))
                            conn.execute("UPDATE bullets SET helpful_count=helpful_count+?, harmful_count=harmful_count+? WHERE bullet_id=?", (helpful_j, harmful_j, bid_i))
                        else:
                            conn.execute("UPDATE bullets SET is_active=0 WHERE bullet_id=?", (bid_i,))
                            conn.execute("UPDATE bullets SET helpful_count=helpful_count+?, harmful_count=harmful_count+? WHERE bullet_id=?", (helpful_i, harmful_i, bid_j))
                        stats["dedup_removed"] += 1
                        bullets[j] = None
        
        pruned = conn.execute(
            "UPDATE bullets SET is_active=0 WHERE helpful_count - harmful_count <= ? AND harmful_count > 0 AND is_active=1",
            (prune_helpful,)
        )
        conn.execute("PRAGMA optimize")
        conn.commit()
        conn.close()
        return stats

    def _find_duplicate(self, conn, category: str, content: str, threshold: float = 0.85) -> tuple:
        new_emb = _make_embedding(content)
        existing = conn.execute(
            "SELECT bullet_id, embedding FROM bullets WHERE category=? AND is_active=1",
            (category,)
        ).fetchall()
        for bid, emb in existing:
            if emb and _embedding_cosine(new_emb, emb) >= threshold:
                return (bid,)
        return None

    def save(self, category: str, key: str, content: str, source: str = "", tags: str = "") -> dict:
        now = datetime.now().isoformat()
        fingerprint = hashlib.sha256(f"{category}:{key}:{content[:100]}".encode()).hexdigest()[:12]

        conn = sqlite3.connect(self.db_path)
        existing = conn.execute(
            "SELECT id FROM memory WHERE category=? AND key=? ORDER BY updated_at DESC LIMIT 1",
            (category, key)
        ).fetchone()

        if existing:
            conn.execute("UPDATE memory SET content=?, source=?, tags=?, updated_at=? WHERE id=?",
                        (content, source, tags, now, existing[0]))
        else:
            conn.execute("INSERT INTO memory (category, key, content, source, tags, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                        (category, key, content, source, tags, now, now))
        conn.commit()
        conn.close()
        
        self.add_bullet(category, content, source, tags)
        return {"status": "saved", "fingerprint": fingerprint, "category": category, "key": key}

    def get(self, category: str = None, key: str = None, limit: int = 20) -> list:
        conn = sqlite3.connect(self.db_path)
        if category and key:
            rows = conn.execute("SELECT * FROM memory WHERE category=? AND key=? ORDER BY updated_at DESC LIMIT ?",
                              (category, key, limit)).fetchall()
        elif category:
            rows = conn.execute("SELECT * FROM memory WHERE category=? ORDER BY updated_at DESC LIMIT ?",
                              (category, limit)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM memory ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        conn.close()
        return [self._row_to_dict_legacy(r) for r in rows]

    def search(self, query: str, category: str = None, limit: int = 10) -> list:
        conn = sqlite3.connect(self.db_path)
        if category:
            rows = conn.execute("SELECT * FROM memory WHERE category=? AND (content LIKE ? OR key LIKE ? OR tags LIKE ?) ORDER BY updated_at DESC LIMIT ?",
                              (category, f"%{query}%", f"%{query}%", f"%{query}%", limit)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM memory WHERE content LIKE ? OR key LIKE ? OR tags LIKE ? ORDER BY updated_at DESC LIMIT ?",
                              (f"%{query}%", f"%{query}%", f"%{query}%", limit)).fetchall()
        conn.close()
        return [self._row_to_dict_legacy(r) for r in rows]

    def exists(self, category: str, key: str) -> bool:
        """Check if a key already exists in memory."""
        conn = sqlite3.connect(self.db_path)
        row = conn.execute("SELECT id FROM memory WHERE category=? AND key=? LIMIT 1",
                          (category, key)).fetchone()
        conn.close()
        return row is not None

    def status(self) -> dict:
        conn = sqlite3.connect(self.db_path)
        total_bullets = conn.execute("SELECT COUNT(*) FROM bullets WHERE is_active=1").fetchone()[0]
        inactive = conn.execute("SELECT COUNT(*) FROM bullets WHERE is_active=0").fetchone()[0]
        by_cat = conn.execute(
            "SELECT category, COUNT(*) FROM bullets WHERE is_active=1 GROUP BY category"
        ).fetchall()
        conn.close()
        return {
            "active": True,
            "total_bullets": total_bullets,
            "inactive_bullets": inactive,
            "categories": {c: n for c, n in by_cat},
            "db_path": self.db_path,
            "engine": "ace_bullets_v2",
        }

    def summary(self, top_k: int = 10) -> str:
        bullets = self.get_bullets(limit=top_k, sort_by="helpful")
        if not bullets:
            return "No memory entries."
        lines = ["🧠 **Siyaq Memory — Top Bullets:**"]
        for b in bullets:
            preview = b["content"][:80].replace("\n", " ")
            lines.append(f"  • [{b['category']}] {preview}... (👍{b['helpful_count']} 👎{b['harmful_count']})")
        return "\n".join(lines)

    def _row_to_dict(self, row) -> dict:
        return {
            "bullet_id": row[0], "category": row[1],
            "content": row[2][:500], "source": row[3],
            "helpful_count": row[4], "harmful_count": row[5],
            "tags": row[7], "created_at": row[8],
            "updated_at": row[9], "is_active": bool(row[10])
        }

    def _row_to_dict_legacy(self, row) -> dict:
        return {
            "id": row[0], "category": row[1], "key": row[2],
            "content": row[3][:500], "source": row[4],
            "tags": row[5], "created_at": row[6], "updated_at": row[7]
        }
