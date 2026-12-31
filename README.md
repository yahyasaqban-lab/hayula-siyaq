<p align="center">
  <img src="docs/brand/x-header.png" alt="Hayula AI Lab — Matter takes form." width="100%">
</p>

# Hayula Siyaq

**Matter takes form.** · **المادة تأخذ شكلها** — *Sovereign, local-first AI*

Token compression + memory layer for **Hayula AI Lab** pipelines.

<p align="center">
  <img src="docs/brand/four-part-bar.svg" alt="" width="100%" height="6">
</p>

## Components

- **compress.py** — 104 CLI/text compression patterns across 11 categories (ANSI/control, build/test noise, Docker/K8s, git diffs, secrets/network, paths incl. Termux/Windows/macOS, stacktraces, JSON, logs/telemetry, tables, and repeating noise). Reduces token usage by 40–90% and supports `preserve_newlines=True` for CLI/code-safe compression. Ported from Rushd Pipeline v4.
- **remember.py** — Bullet memory with n-gram dedup, helpful/harmful feedback, grow-and-refine, and built-in privacy guard. SQLite-backed.
- **guard.py** — Deterministic Tier-2 privacy write gate (blocks API keys, tokens, JWTs, passwords, IBANs, Luhn-validated payment cards, government IDs) and P0/P1/P2 hygiene auditor.

## Usage

```python
from siyaq import Compress, MemoryGuard, Remember

c = Compress()
print(c.status())  # {'active': True, 'patterns': 104, ...}

# Full prose/HTML compression
res = c.compress("<html><body>Hello   world</body></html>")

# Line-preserving compression for CLI/log/diff outputs
cli_res = c.compress(noisy_cli_output, preserve_newlines=True)

# Deterministic memory privacy guard & audit
g = MemoryGuard()
assert g.check("api_key=sk-1234567890abcdef1234")["blocked"] is True

r = Remember()
r.add_bullet("coding", "Always check exit codes before parsing output")
```

## Tests

```bash
pytest -q
```

## Provenance

Internal **Hayula AI Lab** project — ported from Rushd Pipeline v4 → Hayula Pipeline v1. Built by Yahya Saqban (Hayula AI Lab), with AI assistance.

<p align="center">
  <img src="docs/brand/tabooq-walk-dark.gif" alt="Tabooq walking" width="208">
</p>
