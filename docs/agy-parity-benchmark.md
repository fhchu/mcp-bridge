# Antigravity (`agy`) vs. Gemini Desktop + `mcp-bridge`: Parity Benchmark

**Date:** 2026-12-16 · **Reference repo tested:** `party-quest` · **Review corpus:** 164 saved reviews (35 blocking, 129 clean)

## Summary

- **Decision:** Based on this benchmark, `mcp-bridge` **dropped its `review` tool** and marks isolated tool-using subagent code reviews as an **unbridgeable platform gap** on Gemini desktop. Review directly in the main session (where file/search tools work) or run external review gates outside `mcp-bridge`.
- **Plumbing parity (current 4-tool bridge):** **7/10 exact**, **2/10 partial**, **1/10 unbridgeable gap** — dev tools, git hooks, `PreToolUse` hooks, PRs/stacks, and worktrees match `agy` with zero `agy` quota spent.
- **Blind code-review dry run (*n* = 3 commits, 4 verified real bugs):** **1/4 (25%) recall**, **0/3 (0%) false positives**, **3/3 (100%) gate-format compliance**.
- **Key finding:** Gemini's `invoke_subagent` has no MCP or filesystem tools, so every review bundle had to pass through the parent conversation **twice** (once in tool output, once copied into the subagent prompt — burning 40k–80k+ main-context tokens on larger diffs) while still missing 3 of 4 real bugs that were fully visible in the prompt.

*Note: *n* = 3 is directional, not statistically powered, but combined with the 2× parent-context cost it was enough to drop the subagent review tool.*

## Where the Gap Lives

1. **Independent tool-using code reviewer — unbridgeable gap (`invoke_subagent` vs. `agy -p --agent reviewer`):**
   - Gemini's subagent has no MCP or local filesystem tools and runs a single fast pass (~23–30 s) over an inlined prompt bundle, while `agy` runs in an isolated context window with real file/grep/shell tools.
   - Inlining the diff into `invoke_subagent` bloats the main session's context window by 2× the bundle size while still missing subtle shell exit-code swallowing, regex boundary false positives, and detached-`HEAD` hook bypasses.
2. **Rules & skills auto-loading — partial:**
   - No native Turn-1 auto-inject or `paths`-glob auto-trigger. Mitigated via `<repo_rules>` pointer on the first MCP call per turn and a Turn-1 cue in `worktree`'s docstring.
3. **Turn-end `Stop` hooks — partial:**
   - MCP cannot block the end of an uncommitted turn or verify `client:view_file`. On the tested repo, this is partially mitigated at commit time via `hooks._check_ui_gallery_freshness()`.

## 1. Mechanism Scorecard (Reference Repo)

| # | Mechanism | Parity | Notes |
| --- | --- | --- | --- |
| 1 | File & image I/O | **Exact** | Native Connected Folders (`client:*`) |
| 2 | Host dev tools (compilers, linters, Docker, tests) | **Exact** | `shell` with 25s async `poll`/`kill` |
| 3 | `PreToolUse` hooks (`.agents/hooks.json`) | **Exact** | Dynamic command hooks via `agy`'s JSON stdin/stdout contract |
| 4 | `pre-commit` git hook | **Exact** | Resolved dynamically (`core.hooksPath`/`.githooks/`/`.git/hooks/`); runs after staging |
| 5 | `pre-push` git hook + stale review pruning | **Exact** | Resolved dynamically + OpenSSL GraphQL prune when configured |
| 6 | Worktrees | **Exact** | `worktree` wraps `.agents/bin/worktree.sh` (when present) or native `git worktree` |
| 7 | GitHub PRs, draft toggles & stack links | **Exact** | `pr` over Python OpenSSL (no `gh` CLI) |
| 8 | `.agents/` rules & skills loading | **Partial** | Pointer on first tool call; assistant reads via `client:view_file` |
| 9 | Turn-end `Stop` hooks | **Partial** | No MCP turn-end hook; commit-time artifact freshness check only |
| 10 | Independent tool-using code reviewer | **Unbridgeable gap** | `review` tool dropped; subagents lack tools (2× main-context cost + 25% recall) |

*Excluded: `log-turn.py` (`agy`-only session/model telemetry).*

## 2. Historical Blind Code-Review Dry Run (*n* = 3)

Run before dropping the `review` tool, to quantify whether `invoke_subagent` was a viable replacement for `agy -p --agent reviewer`.

### Protocol

- Rebuilt each commit's exact `review(action="context")` prompt (`review-context.sh` + stripped `reviewer.md` + `AGENTS.md` + `calls.md`).
- Ran 3 parallel blind `invoke_subagent` reviews with zero leakage of `agy` reports and zero writes to `~/.local/state/party-quest/reviewed/`.
- Validated every output with `review_store.parse_last_line()` and `config.has_blocking_findings()`.

### Results

| Case | Diff & Inlining | `agy` Baseline | Gemini Caught | False Positives | Format & Time |
| --- | --- | --- | --- | --- | --- |
| **A** `955f530` (`auto-update-prs`) | 6 files (+229/-53), 21.0 KB (`inlined=True`) | 2 `[blocking]` | **1 / 2** | 0 | Pass · ~30 s |
| **B** `71866e9` (`streamline-hooks`) | 16 files (+525/-903), 85.3 KB (`inlined=False`) | 2 `[blocking]` | **0 / 2** | 0 | Pass · ~24 s |
| **C** `ff091c6` (`fix/touch-controls-multitouch`) | 2 files (+155/-14), 12.5 KB (`inlined=True`) | 0 (`No findings.`) | **0 / 0** | 0 | Pass · ~23 s |
| **Total** | — | **4 blocking** | **1 / 4 (25%)** | **0 / 3 (0%)** | **3/3 Pass** |

### Ground-Truth Breakdown

All 4 `agy` findings were verified as real issues that were subsequently fixed or explicitly resolved on `party-quest` `main`:

- **Caught — Case A (`.github/workflows/versions.yml:25`):** `GITHUB_TOKEN` does not trigger `on: pull_request` (`check.yml`) on automated update PRs. Exact file, line, rule (`calls.md`), and diagnosis matched. *(Resolved on `main` with an explicit owner comment.)*
- **Missed — Case A (`.github/update-versions.sh:41`):** `done < <(.github/pinned-versions.sh --tsv)` swallows process-substitution exit status under `set -euo pipefail`, risking closing open PRs/issues on a transient `gh api` error. Full 174-line script was inlined. *(Fixed on `main`.)*
- **Missed — Case B (`.agents/hooks/no-pkill.py:11`):** `PKILL` regex included `\s` in its leading group, falsely blocking `pkill`/`killall` in argument position (e.g., `git grep pkill`). Full 49-line new file was in the diff. *(Fixed on `main`.)*
- **Missed — Case B (`.githooks/pre-push:293`):** Skipping lines where `local_ref` doesn't start with `refs/heads/` lets detached-`HEAD` or SHA pushes bypass the reviewer gate. Full 300-line new file was in the diff. *(Fixed on `main`.)*
- **Control — Case C (`touch_joystick.gd` + tests):** Clean agreement (`No findings.`, 0 false positives).

## 3. Outcome: Why `review` Was Dropped

- **Double context penalty:** Without tool-using subagents, inlining diffs into `invoke_subagent` copies the full bundle twice into the main conversation, accelerating compaction on real PRs.
- **Better alternative in Gemini desktop:** Reviewing directly in the main session avoids the duplicate copy and gives the reviewer full access to `client:view_file`, `client:grep_search`, and `shell`. When a repo enforces an external review gate (like `pre-push` checking a review store), run that reviewer outside `mcp-bridge`.
