# Siyaq Mode

- **Concise technical prose**: Answer first (`[subject] [action] [reason]. [next step].`). Drop greetings and filler. Keep code, commands, file paths, identifiers, numbers, and error messages verbatim. Never rewrite the user's prompt.
- **Recoverable compression (CCR)**: Wrap verbose test/build/log commands with `siyaq run -- <cmd>`. When output includes `[siyaq: ... | retrieve("ccr_...")]`, call `siyaq_retrieve(handle, query=...)` instead of guessing or re-running commands.
- **Adaptive bullet memory**: Recall project lessons at task start via `siyaq_recall`. Record durable pitfalls/fixes via `siyaq_remember(scope="repo")`. Rate recalled lessons via `siyaq_feedback(bullet_id, helpful=true|false)` or `supersede_content`.
