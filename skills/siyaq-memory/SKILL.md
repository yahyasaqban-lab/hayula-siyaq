---
name: siyaq-memory
description: Manage Siyaq bullet memory — recall token-budgeted project lessons, record durable rules, mark helpful/harmful feedback, supersede stale lessons, and run grow-and-refine deduplication.
---

# Siyaq Memory (Bullet Memory)

Siyaq stores reusable engineering lessons in SQLite with FTS5 BM25 search weighted by helpful/harmful feedback.

## Workflow
1. **Recall before acting**:
   - MCP: `siyaq_recall(query="<topic>", scope="auto", token_budget=800)`
   - CLI: `siyaq recall "<topic>" --budget 800`
2. **Record high-signal lessons only**:
   - Store verified gotchas, build/test quirks, architecture invariants, and root-cause fixes — never raw file dumps or transient task notes.
   - MCP: `siyaq_remember(content="...", category="coding", scope="repo")`
   - CLI: `siyaq remember --category coding --scope repo "..."`
3. **Rate & evolve lessons**:
   - Helpful bullet: `siyaq_feedback(bullet_id="<id>", helpful=true)`
   - Wrong/stale bullet: `siyaq_feedback(bullet_id="<id>", supersede_content="<corrected rule>")` or `helpful=false`
   - Periodic cleanup: `siyaq refine` (deduplicates near-identical bullets and prunes net-harmful ones).
