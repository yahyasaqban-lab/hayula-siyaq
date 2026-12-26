# Siyaq

Token compression + memory layer for Hayula pipelines.

## Components

- **compress.py** — 95+ CLI/text compression patterns (paths, stacktraces, JSON, logs, tables, git diffs, docker). Reduces token usage 40-90%. Ported from Rushd Pipeline v4.
- **remember.py** — ACE-inspired bullet memory with n-gram dedup, helpful/harmful feedback, and grow-and-refine. SQLite-backed.

## Usage

```python
from siyaq import Compress, Remember

c = Compress()
print(c.status())  # {'active': True, 'patterns': N, ...}

r = Remember()
r.add_lesson("coding", "Always check exit codes before parsing output")
```

## Provenance

Internal Hayula project — ported from Rushd Pipeline v4 → Hayula Pipeline v1. Built by Yahya Saqban (Hayula Labs), with AI assistance.
