---
name: siyaq-review
description: Compact, high-signal code review format — one line per finding with exact file/line, severity, cause, and concrete fix. Zero fluff.
---

# Siyaq Review

Review diffs and files using one line per actionable finding:

```text
<file>:<line> [CRIT|HIGH|MED|LOW] <exact issue>. <concrete fix>.
```

## Rules
- Keep file paths, line numbers, symbol names, and error strings exact.
- Skip style nits unless they break lint, types, or project invariants.
- Group findings by severity (`CRIT` first). If no issues exist, reply: `LGTM. No blocking issues.`
- If the diff reveals a recurring repo pitfall, offer to record it via `siyaq_remember`.
