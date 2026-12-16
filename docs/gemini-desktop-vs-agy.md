# Gemini Desktop vs. Antigravity (`agy`)

`mcp-bridge` gives **Gemini desktop** near-`agy` workflow parity across local and GitHub repos **without spending `agy` quota**. For measured numbers from a reference repo dry run, see [agy-parity-benchmark.md](agy-parity-benchmark.md).

## Parity at a Glance

| Capability | Parity | How Gemini Desktop + `mcp-bridge` Handles It |
| --- | --- | --- |
| File & image I/O | Exact | Native Connected Folders (`client:*`) |
| Host dev tools (compilers, linters, Docker, tests) | Exact | `shell(action="run" \| "poll" \| "kill")` with 25s async handoff |
| `PreToolUse` hooks (`.agents/hooks.json`) | Exact | Parses matching `PreToolUse` command hooks from `.agents/hooks.json` via `agy`'s JSON contract |
| Git hooks (`pre-commit`, `pre-push`) | Exact | Resolves `core.hooksPath`, `.githooks/`, or `.git/hooks/`; runs hooks once via shebang; `shell` blocks bypasses |
| Worktrees | Exact | `worktree(action="new" \| "done" \| "list")` wraps `.agents/bin/worktree.sh` when present or native `git worktree` |
| GitHub PRs, draft toggles & stack links | Exact | `pr(...)` via Python OpenSSL REST/GraphQL (`GH_TOKEN`, no `gh` CLI) |
| Shared review store & delta re-reviews | Exact | `review(action="context" \| "record")` via repo's `.agents/bin/review_store.py` (0 `agy` quota) |
| `.agents/` rules & skills loading | Partial | `<repo_rules>` pointer on first MCP call + Turn-1 docstring cue |
| Independent code reviewer | Partial | `invoke_subagent(role="Code Reviewer")` (single-pass, no local tools) |
| `Stop` hooks (turn-end checks) | Partial | No MCP turn-end hook; enforced at commit time only where a commit gate exists |

## Known Gaps vs. `agy`

Plumbing and git/hook guardrails are mostly exact (**8/11**), but three platform boundaries remain:

- **Code-review depth (biggest gap):** Gemini subagents have no MCP or filesystem tools and review the inlined bundle in a single ~23–30 s pass rather than `agy`'s multi-turn, tool-using loop. In a 3-commit blind dry run ([agy-parity-benchmark.md](agy-parity-benchmark.md)), Gemini hit **100% gate-format compliance** and **0% false positives**, but only **25% (1/4) recall** on real `[blocking]` bugs — even when every missed bug was fully visible in the prompt.
- **Rules auto-loading:** Gemini desktop cannot auto-inject `.agents/` files on Turn 1 or auto-trigger `paths`-scoped rules on edits. `mcp-bridge` injects a compact `<repo_rules>` pointer on the first tool call per turn and cues Turn-1 setup in `worktree`'s docstring, relying on the assistant to read those files via `client:view_file`.
- **Turn-end `Stop` hooks:** MCP servers have no `Stop` lifecycle event. Any turn-end check (such as verifying freshly regenerated visual artifacts) can only be approximated with a commit-time check, and cannot block uncommitted turns or verify `client:view_file` was called.

## Gemini Desktop Runtime Quirks

Verified live against Gemini desktop (2026-12-16):

- **Fresh stdio process per turn, cached tool schemas:** Code edits take effect on the next turn automatically; reconnect only when tool names or parameter schemas change. `mcp-bridge` is stateless across turns (`worktree=...` must be passed explicitly) and keeps `shell` background job handles turn-scoped.
- **No nested `sandbox-exec`:** Gemini desktop already sandboxes the MCP subprocess, so `shell_parser.py` guards and `GH_TOKEN` stripping are load-bearing.
- **`gh` CLI fails TLS in sandbox:** macOS Keychain lookups fail under the host sandbox (including any `pre-push` hook that shells out to `gh api graphql`). `github_api.py` and `hooks._drop_stale_review_records()` talk to GitHub directly via Python OpenSSL (`/etc/ssl/cert.pem`), and git HTTPS ops inject `GH_TOKEN` ephemerally via `GIT_CONFIG_COUNT`.
- **Closed `stdin` (`fd 0`):** Subprocesses under Python 3.15 crash on startup if `fd 0` is closed, so subprocess calls pass `stdin=subprocess.DEVNULL` (or explicit `input=...`).
- **`client:run_command` is isolated:** Runs with a sandboxed `HOME` lacking host dev tools, `~/.gitconfig` (wrong commit author), and host `~/.local/state/` access.
- **Protected MCP config:** Registrations and "Always allow" flags live inside Gemini desktop's sandboxed app container, so `./setup.sh` handles clone bootstrap while UI registration stays manual.
- **Turn-1 deferred tool truncation:** `<available_deferred_tools>` shows only each tool's first sentence up to the first period `.` — keep first-line docstrings free of premature periods.

## Non-Goals & Guardrails

- **Not mirrored:** session/turn telemetry hooks (e.g. `log-turn.py`), automatic turn-end `Stop` hooks, and MCP file/image tools (covered natively by Connected Folders).
- **Never run `agy` or `review.py`:** Keep `_shell_invokes_blocked_review` active so Gemini never burns `agy` quota or self-approves reviews.
- **Never fall back to `gh` CLI:** Keep all GitHub traffic in `github_api.py` and keep `GH_TOKEN` out of `shell` environments.
- **Keep each repo's `review_store.py` as the single source of truth:** When a repo uses `.agents/bin/review_store.py`, both `agy` and Gemini read and write the exact same review store.
- **Keep 25s `shell` polling (`wait_seconds`):** Prevents slow builds, test suites, or Docker runs from hitting Gemini desktop's MCP `CLIENT_TIMEOUT`.
