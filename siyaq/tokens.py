"""Offline token counting for Siyaq.

Uses `tiktoken` (o200k_base) when available, otherwise falls back to a
deterministic zero-dependency BPE-calibrated estimator. Every count reports its
method (`tiktoken:o200k_base` or `heuristic_bpe`) and basis (`inferred`).
"""

from __future__ import annotations

import math
import re
from functools import lru_cache

_TOKEN_RE = re.compile(
    r"[A-Za-z]+(?:'[A-Za-z]+)?"
    r"|[0-9]{1,3}"
    r"|\s+"
    r"|[^\sA-Za-z0-9]"
)


@lru_cache(maxsize=1)
def _load_tiktoken():
    try:
        import tiktoken  # type: ignore

        return tiktoken.get_encoding("o200k_base")
    except Exception:
        return None


def token_counter_info() -> dict:
    enc = _load_tiktoken()
    if enc is not None:
        return {"method": "tiktoken:o200k_base", "basis": "inferred"}
    return {"method": "heuristic_bpe", "basis": "inferred"}


def count_tokens(text: str) -> int:
    """Return an inferred token count for `text`."""
    if not text:
        return 0
    enc = _load_tiktoken()
    if enc is not None:
        try:
            return len(enc.encode(text, disallowed_special=()))
        except Exception:
            pass

    # Deterministic offline estimator calibrated for code/CLI/JSON/prose:
    # - short English words ~1 token; long identifiers split roughly every 4 chars
    # - 1-3 digit chunks ~1 token
    # - punctuation/symbols ~1 token
    # - multi-space indentation ~1 token per 4 spaces; single spaces fold into words
    tokens = 0
    for match in _TOKEN_RE.finditer(text):
        piece = match.group(0)
        if piece[0].isspace():
            newlines = piece.count("\n")
            spaces = len(piece) - newlines
            tokens += newlines
            if spaces > 1:
                tokens += math.ceil(spaces / 4)
        elif piece[0].isalpha():
            n = len(piece)
            tokens += 1 if n <= 6 else math.ceil(n / 4.2)
        else:
            tokens += 1
    return max(1, tokens)
