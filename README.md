# Siyaq

Token compression + memory layer for Hayula pipelines.

## Components

- **compress.py** — 104 CLI/text compression patterns across 11 categories (ANSI/control, build/test noise, Docker/K8s, git diffs, secrets/network, paths incl. Termux/Windows/macOS, stacktraces, JSON, logs/telemetry, tables, and repeating noise). Reduces token usage by 40–90% and supports `preserve_newlines=True` for CLI/code-safe compression. Ported from Rushd Pipeline v4.
- **remember.py** — Bullet memory with n-gram dedup, helpful/harmful feedback, and grow-and-refine. SQLite-backed.

## Usage

```python
from siyaq import Compress, Remember

c = Compress()
print(c.status())  # {'active': True, 'patterns': 104, ...}

# Full prose/HTML compression
res = c.compress("<html><body>Hello   world</body></html>")

# Line-preserving compression for CLI/log/diff outputs
cli_res = c.compress(noisy_cli_output, preserve_newlines=True)

r = Remember()
r.add_bullet("coding", "Always check exit codes before parsing output")
```

## Tests

```bash
pytest -q
```

## Provenance

Internal Hayula project — ported from Rushd Pipeline v4 → Hayula Pipeline v1. Built by Yahya Saqban (Hayula Labs), with AI assistance.
