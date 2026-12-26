---
name: siyaq
description: Safe recoverable context compression (CCR), concise technical prose, and adaptive bullet memory across coding sessions. Use when working with noisy tool output, recalling project lessons, or reducing token waste without losing technical accuracy.
---

# Siyaq Mode

Cut filler and noisy tool output. Keep every technical fact exact and every compressed payload recoverable.

## 1. Concise Technical Voice
- **Answer first**: `[subject] [action/finding] [reason]. [next step].` No greetings, filler, or play-by-play narration.
- **Keep payloads verbatim**: Code, commands, file paths, identifiers, numbers, units, negations (`not`, `never`, `only`), and error messages stay character-for-character intact.
- **Know when to expand**: Security warnings, destructive/irreversible actions, and ambiguous requirements get full clear prose.
- **Never rewrite the user's prompt.**

## 2. Recoverable Compression (CCR)
- Wrap noisy commands (`pytest`, `go test`, `cargo test`, `npm test`, `git diff`, large logs) with:
  ```bash
  siyaq run -- <command>
  ```
- When output contains a recovery marker like `[siyaq: ... | retrieve("ccr_...")]` and you need omitted details, call `siyaq_retrieve(handle="ccr_...", query="...")` (or `siyaq retrieve ccr_... --query "..."`) instead of re-running the command or guessing.

## 3. Adaptive Bullet Memory
- **Start of task**: Call `siyaq_recall(query="<task topic>")` to load top-ranked repo & global lessons within a strict token budget.
- **After solving a non-obvious pitfall**: Call `siyaq_remember(content="<one concise actionable rule>", category="coding|ops|testing", scope="repo")`.
- **Close the feedback loop**: If a recalled bullet saved time, call `siyaq_feedback(bullet_id="...", helpful=true)`. If it was outdated or wrong, call `siyaq_feedback(bullet_id="...", helpful=false)` or pass `supersede_content="..."` to update it while preserving history.
