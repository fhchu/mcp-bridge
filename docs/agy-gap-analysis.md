# Gap Analysis: `mcp-bridge` (Gemini Desktop) vs. Antigravity (`agy`)

Date: 2026-12-21
Constraint: `mcp-bridge` must remain **100% repo-agnostic and capability-driven** (zero repo-specific paths, names, or scripts hardcoded).

## Summary Matrix

| Area | `agy` | `mcp-bridge` (Before Fixes) | Status / Fix |
| --- | --- | --- | --- |
| **`AGENTS.md` & `always_on` rules** | Inlined into system prompt before Turn 1 | `<repo_rules>` pointer wired **only** in `worktree(list\|new)`; never fired on `shell`/`git`/`pr` or Connected-Folder-only turns | **Fix in `mcp-bridge`**: inline `.agents/AGENTS.md` (capped at 4 KB), inject across all 4 tools with a short-TTL disk cache (survives fresh-process-per-turn), cue in `shell` docstring. **Companion**: Gemini user skill / Saved Info for Connected-Folder-only Turn 1 |
| **Conditional rules & skills** | Sees `description:` (`model_decision`) and `paths:` globs | Bare filenames only (no `description` or `paths`) | **Fix in `mcp-bridge`**: parse `description:` and `paths:` frontmatter in `hooks.py` and render compact one-liners in `<repo_rules>` |
| **Observability / call auditing** | SQLite conversation DBs + `PreInvocation`/`PostToolUse` `log-turn.py` | No call log; only truncated stdout of long `shell` runs | **Fix in `mcp-bridge`**: append-only scrubbed JSONL audit log (`audit.jsonl`, size-capped, `0o600`) recording tool, action, repo, summary, `rules_injected`, `ok` |
| **`SessionStart` hooks** | Runs `.agents/hooks.json` `SessionStart` hooks on every session start | Never parsed or executed (`worktree.sh new` only ran at creation) | **Fix in `mcp-bridge`**: parse & run `.agents/hooks.json` `SessionStart` hooks once per resolved repo/worktree (debounced via TTL cache, non-blocking) |
| **`Stop` hooks** | Runs `.agents/hooks.json` `Stop` hooks at end of every turn | No MCP `Stop` lifecycle event | **Platform boundary**: repos should enforce hard invariants in `.githooks/pre-commit` / `pre-push` (already executed by `mcp-bridge`) |
| **File-tool hooks (`PreToolUse`/`PostToolUse`)** | Covers file read/write/edit tools + shell | Only `shell` runs `PreToolUse`; `client:view_file` / `write_to_file` / `replace_file_content` bypass `mcp-bridge` | **Platform boundary**: Connected Folders tools are native to Gemini Desktop |
| **Independent tool-using reviewer subagent** | Isolated tool-using subagent (`review.py` / `/review`) | `invoke_subagent` has no MCP or local filesystem tools | **Platform boundary** (see [gemini-desktop-vs-agy.md](gemini-desktop-vs-agy.md)) |

## Detailed Root Causes & Design Decisions

### 1. `AGENTS.md` Autoload & Wiki Orientation
1. **Missing call sites:** `_maybe_prepend_context()` was only called inside `worktree(action="list"|"new")`. Read-only orientation, debugging, `shell`, `git`, and `pr` turns never received `<repo_rules>`.
2. **Pointer vs. inline:** Emitting only `- Read once via client:view_file: .agents/AGENTS.md` required an extra turn and was frequently skipped before broad file searches. Inlining `.agents/AGENTS.md` verbatim (up to 4,000 chars) puts orientation instructions directly into context on the first MCP call while keeping larger `always_on` rules as pointers.
3. **Fresh stdio process per turn:** Gemini Desktop spawns a new `mcp-bridge` process each turn, resetting in-memory `_SENT_RULE_DIGESTS`. Persisting sent digests with a 15-minute TTL in `TMPDIR/mcp-bridge-logs/rules-cache.json` prevents re-injecting `<repo_rules>` on every turn of an active conversation while still re-injecting immediately if any `.agents/` file changes (content SHA-256 changes).
4. **Connected-Folder-only Turn 1:** When a user doesn't call any `mcp-bridge` tool on Turn 1, only a Gemini Desktop user skill or Saved Instruction can tell the assistant to check `.agents/AGENTS.md` first.

### 2. Conditional Rules & Skills Frontmatter
- `_load_always_on_context()` in `hooks.py` previously listed only filenames for conditional rules and skills.
- Parsing `description:` and YAML `paths:` lists (pure stdlib, no PyYAML dependency) lets `<repo_rules>` give the model the same routing cues `agy` receives via `trigger: model_decision` and Claude Code receives via `paths:`.

### 3. Repo-Agnostic `SessionStart` Hooks
- `.agents/hooks.json` may define `SessionStart` command hooks (either top-level or inside a named group, flat array or grouped `{"hooks": [...]}`).
- Running them once per resolved repo/worktree (debounced via TTL cache, `cwd = <root>/.agents`, non-blocking on error, bounded timeout) gives parity for worktree asset sync and other repo-defined session bootstrap scripts without hardcoding any repo behavior.

### 4. Lightweight JSONL Audit Log
- Writing scrubbed, size-capped JSONL records (`TMPDIR/mcp-bridge-logs/audit.jsonl`, overridable via `MCP_AUDIT_LOG`) makes it possible to verify tool usage, rule injection rates, and command outcomes across Gemini Desktop sessions without needing access to Gemini Desktop's sandboxed app container.
