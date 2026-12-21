# Gemini Desktop vs. Antigravity (`agy`)

`mcp-bridge` gives **Gemini desktop** near-`agy` workflow parity across local and GitHub repos **without spending `agy` quota**. For measured numbers from a reference repo dry run, see [agy-parity-benchmark.md](agy-parity-benchmark.md).

## Parity at a Glance

| Capability | Parity | How Gemini Desktop + `mcp-bridge` Handles It |
| --- | --- | --- |
| File & image I/O | Exact | Native Connected Folders (`client:*`) |
| Host dev tools (compilers, linters, Docker, tests) | Exact | `shell(action="run" \| "poll" \| "kill")` with 25s async handoff |
| `PreToolUse` & `SessionStart` hooks (`.agents/hooks.json`) | Exact | Runs matching `PreToolUse` command hooks on `shell` and debounced `SessionStart` hooks once per resolved root |
| Git hooks (`pre-commit`, `pre-push`) | Exact | Resolves `core.hooksPath`, `.githooks/`, or `.git/hooks/`; runs hooks once via shebang; `shell` blocks bypasses |
| Worktrees | Exact | `worktree(action="new" \| "done" \| "list")` wraps `.agents/bin/worktree.sh` when present or native `git worktree` |
| GitHub PRs, draft toggles & stack links | Exact | `pr(...)` via Python OpenSSL REST/GraphQL (`GH_TOKEN`, no `gh` CLI) |
| `.agents/` rules & skills loading | Near-exact | Inlines `.agents/AGENTS.md` (capped at 4 KB) + conditional rule/skill descriptions & `paths` once per turn per repo across all 4 tools; pure Connected-Folder turns that never call `mcp-bridge` aren't covered |
| Tool call audit log | Exact | Append-only scrubbed JSONL log (`audit.jsonl`, configurable via `MCP_AUDIT_LOG`) |
| `Stop` hooks (turn-end checks) | Partial | No MCP turn-end hook; enforce hard invariants via `.githooks/pre-commit` or `pre-push` |
| Independent tool-using code reviewer | **Unbridgeable gap** | Dropped `review` tool — Gemini subagents have no MCP/filesystem tools; review in main session or run external gates outside `mcp-bridge` |

## Known Gaps vs. `agy`

- **Independent code reviewer (unbridgeable gap):** Gemini desktop's `invoke_subagent` is not a true tool-using subagent — it has no MCP or local filesystem tools and runs a single ~23–30 s pass over whatever text the parent agent inlines. That creates a double penalty: every diff/file passes through the main conversation **twice** (burning 40k–80k+ tokens on larger diffs) while delivering weaker bug-catching depth (**25% (1/4) recall** vs. `agy`'s 4/4 in our dry run; see [agy-parity-benchmark.md](agy-parity-benchmark.md)). `mcp-bridge` therefore dropped its `review` tool — review changes directly in the main session or run external review gates outside `mcp-bridge`.
- **Rules auto-loading (near-exact):** `mcp-bridge` inlines `.agents/AGENTS.md` verbatim (up to 4 KB) and lists `always_on` rules, conditional rules (with `description:` and `paths:`), and skills (with `description:`) across `shell`, `git`, `worktree`, and `pr`. Deduplication is in-memory per turn per resolved repo root (so every new chat, post-compaction turn, and secondary repo gets its own `<repo_rules>` automatically, while multiple calls to the same repo in one turn stay deduped). Pure Connected-Folder turns that never invoke `mcp-bridge` don't receive `<repo_rules>`.
- **File-tool hooks & `Stop` hooks (platform boundary):** Connected Folders (`client:view_file`, `write_to_file`, `replace_file_content`) bypass `mcp-bridge`, and MCP has no `Stop` lifecycle event. Enforce hard invariants in `.githooks/pre-commit` or `pre-push` (which `mcp-bridge` runs). `SessionStart` hooks in `.agents/hooks.json` *are* executed (debounced on disk with a 15-minute TTL per resolved root, non-blocking) for filesystem setup like worktree asset syncing.

## Gemini Desktop Runtime Quirks

Verified live against Gemini desktop (2026-12-21):

- **Fresh stdio process per turn, cached tool schemas:** Code edits take effect on the next turn automatically; reconnect only when tool names or parameter schemas change. `mcp-bridge` is stateless across turns (`worktree=...` must be passed explicitly) and keeps `shell` background job handles turn-scoped.
- **No nested `sandbox-exec`:** Gemini desktop already sandboxes the MCP subprocess, so `shell_parser.py` guards and `GH_TOKEN` stripping are load-bearing.
- **No WindowServer/HIServices XPC inside MCP sandbox:** Native macOS GUI apps hang with `com.apple.hiservices-xpcservice: Connection invalid`, while `127.0.0.1` loopback TCP stays open. `gui_runner.py` + `./setup-gui-runner.sh` bridges this via a token-authenticated `Aqua` LaunchAgent configured via `GUI_RUNNER_SCRIPTS`, routed transparently inside `shell` without adding a 5th MCP tool.
- **`gh` CLI fails TLS in sandbox:** macOS Keychain lookups fail under the host sandbox (including any `pre-push` hook that shells out to `gh api graphql`). `github_api.py` and `hooks._drop_stale_review_records()` talk to GitHub directly via Python OpenSSL (`/etc/ssl/cert.pem`), and git HTTPS ops inject `GH_TOKEN` ephemerally via `GIT_CONFIG_COUNT`.
- **Closed `stdin` (`fd 0`):** Subprocesses under Python 3.15 crash on startup if `fd 0` is closed, so subprocess calls pass `stdin=subprocess.DEVNULL` (or explicit `input=...`).
- **`client:run_command` is isolated:** Runs with a sandboxed `HOME` lacking host dev tools, `~/.gitconfig` (wrong commit author), and host `~/.local/state/` access.
- **Protected MCP config:** Registrations and "Always allow" flags live inside Gemini desktop's sandboxed app container, so `./setup.sh` handles clone bootstrap while UI registration stays manual.
- **Turn-1 deferred tool truncation:** `<available_deferred_tools>` shows only each tool's first sentence up to the first period `.` — keep first-line docstrings free of premature periods.

## Non-Goals & Guardrails

- **Not mirrored:** isolated tool-using subagent code reviews (unbridgeable platform gap), session/turn telemetry hooks (e.g. `log-turn.py`), automatic turn-end `Stop` hooks, and MCP file/image tools (covered natively by Connected Folders).
- **Never run `agy` or `review.py`:** Keep `_shell_invokes_blocked_review` active so Gemini never burns `agy` quota or self-approves external review gates.
- **Never fall back to `gh` CLI:** Keep all GitHub traffic in `github_api.py` and keep `GH_TOKEN` out of `shell` environments.
- **Keep 25s `shell` polling (`wait_seconds`):** Prevents slow builds, test suites, or Docker runs from hitting Gemini desktop's MCP `CLIENT_TIMEOUT`.
