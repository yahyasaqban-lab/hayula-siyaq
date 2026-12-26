# Siyaq

**Safe, recoverable context compression (CCR) + adaptive feedback memory (bullets) + zero-egress MCP server + cache-safe local HTTP proxy for coding agents.**

Zero runtime dependencies (pure Python 3.10+ stdlib + SQLite FTS5). Works out of the box with **Codex CLI, Antigravity CLI (`agy`), Antigravity IDE, Claude Code, Gemini CLI, Cursor, OpenCode, Windsurf, and Cline**.

---

## Why Siyaq?

1. **Adaptive feedback memory (not just static notes)** — Lessons stored in SQLite are ranked by **FTS5 BM25 × ACE helpful/harmful feedback weight**, scoped per repo (`repo:<name>`) or globally, packed strictly under a token budget, deduplicated, superseded with full history, and pruned automatically via `grow_and_refine`.
2. **Safe, recoverable compression (CCR)** — Routes payloads by detected type (`test-report`, `git-diff`, `json`, `log`, `traceback`, `table`, `docker`, `html`, `code`, `text`). Code, file paths, identifiers, numbers, IPs, and error messages stay verbatim. Every lossy fold stores the byte-exact original in SQLite *first* and emits a `ccr_<hex>` recovery handle for full or query-narrowed whole-unit retrieval.
3. **0-cache-bust local HTTP proxy** — Compresses `tool_result` blocks across **Anthropic Messages, OpenAI Chat/Responses, Gemini, and OpenAI-compatible** APIs while memoizing block decisions in SQLite WAL so repeated conversation prefixes stay byte-identical across turns. Never touches user prompts or `siyaq_retrieve` responses.
4. **Universal agent integration** — One CLI, one zero-egress stdio MCP server (5 tight tools), native skills, hooks, and plugin manifests.

---

## Quick Install

```bash
git clone https://github.com/yahyasaqban-lab/hayula-siyaq.git
cd hayula-siyaq
./install.sh                    # installs `siyaq` + wires auto-detected agents
./install.sh --dry-run          # preview without modifying any files
./install.sh --only codex,agy   # target specific agents
```

Or install as a Python package directly:

```bash
pip install -e .
siyaq doctor
siyaq install                   # auto-detects installed coding agents
```

---

## Supported Agents

| Agent | Install Command | What Siyaq Wires |
|---|---|---|
| **Codex CLI** | `siyaq install --only codex` | `$siyaq` skills + `SessionStart` hook in `$CODEX_HOME/hooks.json` + `[mcp_servers.siyaq]` in `config.toml` |
| **Antigravity CLI (`agy`)** | `siyaq install --only agy` | Native `agy plugin install` bundle (`skills/` + always-on `rules/AGENTS.md`) |
| **Antigravity IDE** | `siyaq install --only antigravity` | `~/.gemini/antigravity/skills/siyaq*` + `mcp_config.json` |
| **Claude Code** | `siyaq install --only claude` *(or plugin marketplace)* | Skills + `SessionStart` / `PostToolUse` hooks in `settings.json` + `~/.claude.json` MCP |
| **Gemini CLI** | `siyaq install --only gemini` *(or `gemini extensions install https://github.com/yahyasaqban-lab/hayula-siyaq`)* | Skills + `GEMINI.md` + `mcpServers.siyaq` in `settings.json` |
| **Cursor** | `siyaq install --only cursor` | `~/.cursor/skills/siyaq*` + `~/.cursor/mcp.json` |
| **OpenCode** | `siyaq install --only opencode` | Skills + fenced `AGENTS.md` block + `opencode.json` MCP |
| **Windsurf / Cline** | `siyaq install --only windsurf,cline` | Native skills copy |
| **Any CLI via Proxy** | `siyaq wrap claude` / `siyaq wrap codex` / `siyaq wrap agy` / `siyaq wrap gemini` | Starts local cache-safe proxy and injects provider base URLs |

Uninstall cleanly at any time (preserves all your own config, hooks, and other MCP servers):

```bash
siyaq uninstall
```

---

## CLI Usage

```bash
# Run noisy commands with safe CCR compression (preserves exit code)
siyaq run -- pytest -v
siyaq run -- git diff HEAD~3

# Recover exact original or query-narrowed whole units (JSON records, CSV rows, log lines)
siyaq retrieve ccr_a1b2c3d4e5f67890
siyaq retrieve ccr_a1b2c3d4e5f67890 --query "timeout"

# Adaptive bullet memory (FTS5 BM25 x feedback weight, strict token budget)
siyaq remember --category coding --scope repo "Enable SQLite WAL + busy_timeout for parallel hooks"
siyaq recall "sqlite timeout" --budget 600
siyaq mark <bullet_id>                # upvote helpful
siyaq mark <bullet_id> --harmful      # downvote harmful
siyaq mark <bullet_id> --supersede "Updated lesson text"
siyaq refine                          # deduplicate + prune net-harmful bullets

# Zero-egress stdio MCP server (5 tools)
siyaq mcp

# Prompt-cache-safe local HTTP proxy (Anthropic / OpenAI / Gemini / compat)
siyaq proxy --host 127.0.0.1 --port 8787
siyaq wrap codex -- "fix failing tests"
siyaq wrap claude
siyaq wrap agy

# Diagnostics & stats
siyaq status
siyaq doctor
```

---

## MCP Tools (`siyaq mcp`)

The stdio MCP server imports zero networking or subprocess modules and exposes 5 compact tools:

| Tool | Purpose |
|---|---|
| `siyaq_compress(text, content_type?, max_tokens?)` | Content-aware compression with CCR persistence; fails closed to verbatim if not smaller |
| `siyaq_retrieve(handle, query?, verify_only?)` | Recover byte-exact original or query-narrowed whole units (size-cap exempt) |
| `siyaq_recall(query?, category?, scope?, token_budget?, limit?)` | BM25 × feedback-ranked recall strictly within `token_budget` |
| `siyaq_remember(content, category?, scope?, source?, tags?)` | Add/merge a durable lesson bullet (auto-detects `repo:<name>` scope) |
| `siyaq_feedback(bullet_id, helpful?, supersede_content?, forget?)` | Upvote/downvote, supersede with audit history, or soft-delete a bullet |

---

## Python API

```python
from siyaq import Compress, Remember

# Safe, recoverable compression
c = Compress()
res = c.compress(raw_test_output)
print(res["savings"], res["recovery_handle"])
exact = c.retrieve(res["recovery_handle"])["text"]
assert exact == raw_test_output

# Adaptive bullet memory
r = Remember()
b = r.add_lesson("coding", "Always check exit codes before parsing output", scope="repo:my-app")
r.mark(b["bullet_id"], helpful=True)
recalled = r.recall("exit codes", scope="repo:my-app", token_budget=600)
r.grow_and_refine()
```

---

## Measured Benchmarks

Committed benchmark run via `python3 benchmarks/run_bench.py` (`heuristic_bpe`, `basis=inferred`; install optional `tiktoken` extra for `o200k_base` counts):

| Workload | Detected Type | Orig Tokens | Comp Tokens | Saved | CCR Exact |
|---|---|---:|---:|---:|---|
| Pytest (60 pass + 1 fail) | `test-report` | 1,300 | 336 | **74.2%** | 100% OK |
| Git diff (36 ctx + 2 diff) | `git-diff` | 645 | 176 | **72.7%** | 100% OK |
| REST JSON (60 items + 1 err) | `json` | 3,592 | 360 | **90.0%** | 100% OK |
| Service logs (50 INFO + 2 err) | `log` | 1,552 | 154 | **90.1%** | 100% OK |
| Traceback (10 lib + 2 user) | `traceback` | 565 | 140 | **75.2%** | 100% OK |
| Table (45 rows + 1 err) | `table` | 713 | 192 | **73.1%** | 100% OK |
| Docker BuildKit output | `docker` | 375 | 139 | **62.9%** | 100% OK |
| Control: dense source code | `code` | 167 | 167 | **0.0%** | verbatim |
| **TOTAL** | **all** | **8,909** | **1,664** | **81.3%** | **ALL OK** |

---

## Testing

```bash
python3 -m unittest discover -s tests -v
python3 benchmarks/run_bench.py
```

Covers: compressor safety invariants (generics, numbers, IPs, newlines, git filenames), CCR byte-exact & query-narrowed recovery, FTS5 BM25 × feedback ranking, strict token budgets, `grow_and_refine`, SQLite WAL concurrency, v1 schema migration, MCP zero-egress AST verification & framing resilience, multi-provider proxy (Anthropic, OpenAI Chat/Responses, Gemini, SSE streaming, 0-cache-bust prefix stability, `siyaq_retrieve` exemption, 4xx raw retry + session pinning), hooks, and isolated multi-agent install/uninstall idempotency.

## License

MIT — Built by Yahya Saqban (Hayula Labs).
