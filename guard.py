"""
🛡️ Siyaq Guard — Deterministic Memory Privacy Gate & Hygiene Auditor
=====================================================================
Blocks secrets, credentials, payment/banking details, and government IDs
before persistence to SQLite or Markdown memory, and audits existing memory
entries into P0 (sensitive), P1 (duplicate/conflicting), and P2 (transient)
findings without ever echoing raw secret values.
"""

from __future__ import annotations

import re
from typing import Any

# Tier-2 always-forbidden patterns (never persisted, never echoed in findings)
_FORBIDDEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    (
        "api_key",
        re.compile(
            r"\b(?:"
            r"sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}"
            r"|AKIA[0-9A-Z]{16}"
            r"|ASIA[0-9A-Z]{16}"
            r"|gh[pousr]_[A-Za-z0-9]{20,}"
            r"|github_pat_[A-Za-z0-9_]{20,}"
            r"|glpat-[A-Za-z0-9_-]{16,}"
            r"|xox[baprs]-[A-Za-z0-9-]{12,}"
            r"|AIza[0-9A-Za-z_-]{35}"
            r"|hf_[A-Za-z0-9]{20,}"
            r")\b"
        ),
    ),
    (
        "jwt_token",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    ),
    (
        "bearer_token",
        re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}", re.IGNORECASE),
    ),
    (
        "credential_assignment",
        re.compile(
            r"(?:"
            r"\b(?:password|passwd|pwd|secret_?key|api_?key|access_?token|refresh_?token|private_?token|pin_?code)"
            r"\s*(?:is|=|:)\s*"
            r"|(?:كلمة\s*المرور|كلمة\s*السر|الرقم\s*السري|مفتاح\s*الربط)\s*(?:هي|هو|=|:)?\s*"
            r")"
            r"(?!\[?REDACTED|placeholder|example|your[_-]|none|null|empty|\*+|<[^>]+>)"
            r"['\"]?[^\s'\",;]{4,}['\"]?",
            re.IGNORECASE,
        ),
    ),
    (
        "iban",
        re.compile(r"\b[A-Z]{2}\d{2}(?:[\s-]?[A-Z0-9]){11,30}\b"),
    ),
    (
        "gov_id",
        re.compile(
            r"(?:\b\d{3}-\d{2}-\d{4}\b"
            r"|(?:ssn|passport(?:\s*(?:no|number|#))?|national\s*id|civil\s*id|الرقم\s*المدني|رقم\s*الجواز|رقم\s*الهوية)"
            r"\s*(?:is|=|:|#)?\s*[A-Z0-9-]{6,18}\b)",
            re.IGNORECASE,
        ),
    ),
]

_CARD_CANDIDATE_RE = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")

_TRANSIENT_HINTS = re.compile(
    r"\b(?:today only|just for today|temporary|throwaway|one-off|right now only|do not save|don't save)\b"
    r"|(?:لليوم فقط|مؤقت فقط|لا تحفظ)",
    re.IGNORECASE,
)


def _luhn_valid(digits: str) -> bool:
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    total = 0
    rev = digits[::-1]
    for idx, ch in enumerate(rev):
        n = int(ch)
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _contains_payment_card(text: str) -> bool:
    for match in _CARD_CANDIDATE_RE.finditer(text):
        digits = re.sub(r"[^0-9]", "", match.group(0))
        if _luhn_valid(digits):
            return True
    return False


def _trigrams(text: str) -> set[str]:
    norm = re.sub(r"\s+", " ", text.lower().strip())
    if len(norm) < 3:
        return {norm} if norm else set()
    return {norm[i : i + 3] for i in range(len(norm) - 2)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


class MemoryGuard:
    """Deterministic Tier-2 privacy gate and P0/P1/P2 memory hygiene auditor."""

    def check(self, text: str) -> dict[str, Any]:
        """Inspect candidate text before persisting to memory.

        Never returns or logs the matched secret value.
        """
        if not text or not isinstance(text, str):
            return {
                "allowed": True,
                "blocked": False,
                "categories": [],
                "severity": "ok",
                "reason": "",
            }

        categories: list[str] = []
        for cat, pat in _FORBIDDEN_PATTERNS:
            if pat.search(text):
                categories.append(cat)

        if _contains_payment_card(text):
            categories.append("payment_card")

        if categories:
            uniq = sorted(set(categories))
            return {
                "allowed": False,
                "blocked": True,
                "categories": uniq,
                "severity": "P0",
                "reason": (
                    "Blocked by MemoryGuard (sensitive data not persisted): "
                    + ", ".join(uniq)
                ),
            }

        return {
            "allowed": True,
            "blocked": False,
            "categories": [],
            "severity": "ok",
            "reason": "",
        }

    def redact(self, text: str) -> str:
        """Return a redacted copy of text safe for logs or previews."""
        if not text or not isinstance(text, str):
            return text
        out = text
        for cat, pat in _FORBIDDEN_PATTERNS:
            out = pat.sub(f"[REDACTED:{cat}]", out)

        def _mask_card(m: re.Match[str]) -> str:
            digits = re.sub(r"[^0-9]", "", m.group(0))
            return "[REDACTED:payment_card]" if _luhn_valid(digits) else m.group(0)

        out = _CARD_CANDIDATE_RE.sub(_mask_card, out)
        return out

    def audit_entries(
        self,
        entries: list[dict[str, Any]],
        *,
        dup_threshold: float = 0.85,
    ) -> dict[str, Any]:
        """Audit memory entries into P0 (sensitive), P1 (duplicates/empty), P2 (transient).

        Each entry is a dict containing at least ``id`` and ``text`` (or ``content``).
        Findings never echo secret values.
        """
        p0: list[dict[str, Any]] = []
        p1: list[dict[str, Any]] = []
        p2: list[dict[str, Any]] = []

        grams_cache: list[tuple[Any, str, set[str]]] = []
        for item in entries:
            eid = item.get("id", item.get("bullet_id", "?"))
            raw = str(item.get("text") if "text" in item else item.get("content", "") or "")
            stripped = raw.strip()

            verdict = self.check(stripped)
            if verdict["blocked"]:
                p0.append({
                    "id": eid,
                    "severity": "P0",
                    "issue": "sensitive_data",
                    "categories": verdict["categories"],
                    "action": "delete_or_redact",
                })
                continue

            if not stripped:
                p1.append({
                    "id": eid,
                    "severity": "P1",
                    "issue": "empty_entry",
                    "action": "delete",
                })
                continue

            # Near-duplicate detection against previously seen safe entries
            tg = _trigrams(stripped)
            matched_dup = None
            for prev_id, _prev_cat, prev_tg in grams_cache:
                if _jaccard(tg, prev_tg) >= dup_threshold:
                    matched_dup = prev_id
                    break
            if matched_dup is not None:
                p1.append({
                    "id": eid,
                    "severity": "P1",
                    "issue": "near_duplicate",
                    "duplicate_of": matched_dup,
                    "action": "merge_or_remove",
                })
            else:
                grams_cache.append((eid, str(item.get("category", "")), tg))

            if len(stripped) < 12 or _TRANSIENT_HINTS.search(stripped):
                p2.append({
                    "id": eid,
                    "severity": "P2",
                    "issue": "low_reuse_or_transient",
                    "preview": stripped[:60],
                    "action": "review_or_prune",
                })

        return {
            "total": len(entries),
            "p0_count": len(p0),
            "p1_count": len(p1),
            "p2_count": len(p2),
            "healthy": len(p0) == 0 and len(p1) == 0,
            "findings": {"P0": p0, "P1": p1, "P2": p2},
        }
