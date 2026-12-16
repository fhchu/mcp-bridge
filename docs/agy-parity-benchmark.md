# Antigravity (`agy`) vs. Gemini Desktop + `mcp-bridge`: Parity Benchmark

**Date:** 2026-12-16
**Target repo:** `party-quest` (`.agents/`, `.githooks/`, and `~/.local/state/party-quest/reviewed/`)
**Scope:** Structural mechanism audit (11 mechanisms) + 3-case blind code-review dry run comparing Gemini desktop's `invoke_subagent(role="Code Reviewer")` via `mcp-bridge` against saved `agy -p --agent reviewer` baseline reports.

## Executive Summary

"Parity with `agy`" splits into two distinct dimensions that behaved very differently in testing:

1. **Workflow & guardrail plumbing parity: 8/11 exact, 3/11 partial (~86% mitigated).** Local dev tools, git hooks, PR/stack APIs, worktrees, and the shared review store behave identically to `agy` (with zero `agy` quota spent).
2. **Code-review bug-finding recall (dry run, *n* = 3 commits, 4 ground-truth `[blocking]` findings): 1/4 (25%) recall, 0/3 (0%) false positives, 3/3 (100%) gate-format compliance.**

The dry run also **falsified** our initial hypothesis that missing full files on >40 KB diffs was the main driver of missed bugs: all 3 missed `[blocking]` findings were fully visible inside the prompt (1 in a fully inlined ≤40 KB bundle, 2 inside newly added files shown verbatim in a >40 KB diff). The bigger gap appears to be single-pass subagent review depth (~23–30 s per review, zero tool calls) vs. `agy`'s multi-turn agentic reviewer loop.

*Note: *n* = 3 is a directional dry run, not a statistically powered benchmark. Expand to 15–20 historical commits (covering GDScript, Go, shell, and infra diffs) before treating the recall percentage as stable.*

---

## 1. Structural Mechanism Scorecard (`party-quest`)

Audited against every active mechanism in `party-quest/.agents/` and `party-quest/.githooks/` (`log-turn.py` is excluded because it exists solely for `agy` session telemetry and feeding `ui-shots-on-stop.py`):

| # | Mechanism | `agy` Baseline | Gemini Desktop + `mcp-bridge` | Status |
| --- | --- | --- | --- | --- |
| 1 | File read/edit/search & image viewing | Native IDE tools | Native Connected Folders (`client:*`) | **Exact** |
| 2 | Host dev tools (`godot`, `gdstyle`, `go`, `docker`, `check.sh`) | Native shell | `shell(action="run" \| "poll" \| "kill")` with 25s async handoff | **Exact** |
| 3 | `PreToolUse` `no-pkill.py` | `.agents/hooks.json` | `hooks._run_no_pkill_hook()` using exact JSON contract | **Exact** |
| 4 | `.githooks/pre-commit` | Native `git` | `git(action="commit")` runs pre-commit before staging | **Exact** |
| 5 | `.githooks/pre-push` + stale review pruning | Native `git` + `gh api graphql` | `git(action="push")` runs Python OpenSSL GraphQL prune + pre-push | **Exact** |
| 6 | Worktrees + `.worktreeinclude` | `.agents/bin/worktree.sh` + `SessionStart` | `worktree(action="new" \| "done" \| "list")` wraps `worktree.sh` | **Exact** |
| 7 | GitHub PRs, draft toggles & stack links | `gh` CLI + `stack-link.sh` | `pr(action="view" \| "create" \| "update" \| "stack_link")` over Python OpenSSL | **Exact** |
| 8 | Shared review store & delta re-reviews | `review.py` → `~/.local/state/party-quest/reviewed/` | `review(action="context" \| "record")` via `review_store.py` (0 `agy` quota) | **Exact** |
| 9 | `.agents/` rules & skills loading | Automatic Turn-1 injection + `paths` glob auto-trigger | `<repo_rules>` pointer on first MCP call + Turn-1 docstring cue; relies on assistant reading via `client:view_file` | **Partial** |
| 10 | Independent code reviewer | `agy -p --agent reviewer` (interactive, has shell/file tools) | `invoke_subagent(role="Code Reviewer")` (single-pass, no local tools; parent must inline >40 KB / untouched context) | **Partial** |
| 11 | `Stop` hook (`ui-shots-on-stop.py`) | Blocks end of turn until `ui-gallery.sh` run & `contact_sheet.png` viewed | Commit-time mtime gate (`hooks._check_ui_gallery_freshness`) blocks stale/missing `contact_sheet.png`; cannot block uncommitted turns or verify `client:view_file` | **Partial** |

**Score:** 8/11 exact parity (73%), 3/11 partial parity with mitigations.

---

## 2. Empirical Dry Run: Blind Code-Review Comparison

### Corpus & Selection

At benchmark time, `~/.local/state/party-quest/reviewed/` contained **164** valid review records (**35** with `[blocking]` findings, **129** clean). We selected 3 single-commit branches whose diffs reconstruct cleanly against `main`/`origin/main` to span three regimes:

- **Case A (`auto-update-prs`, `955f530`)** — *Small/medium infra & shell diff (≤40 KB, full files inlined)*: 6 files, +229 / -53 lines, 21.0 KB touched files, 48,459-char bundle (`inlined_full_files=True`). Baseline had 2 `[blocking]` findings.
- **Case B (`streamline-hooks`, `71866e9`)** — *Large refactor (>40 KB, diff-only)*: 16 files, +525 / -903 lines, 85.3 KB touched files, 84,468-char bundle (`inlined_full_files=False`). Baseline had 2 `[blocking]` findings. Directly probes the >40 KB omitted-full-files boundary.
- **Case C (`fix/touch-controls-multitouch`, `ff091c6`)** — *Clean GDScript + test control (≤40 KB, full files inlined)*: 2 files, +155 / -14 lines, 12.5 KB touched files, 38,370-char bundle (`inlined_full_files=True`). Baseline had 0 findings. Tests false-positive rate.

### Ground-Truth Verification

All 4 `[blocking]` findings from `agy`'s saved baseline reports were verified against `party-quest`'s current `main` branch — **all 4 were real issues that the owner fixed or explicitly resolved in follow-up commits**:

1. **Case A #1 (`.github/update-versions.sh:41`)**: `done < <(.github/pinned-versions.sh --tsv)` swallowed the process substitution's exit status under `set -euo pipefail`, risking closing open issues/PRs and deleting branches on a transient `gh api` error. *Fixed on `main` by capturing `tsv=$(.github/pinned-versions.sh --tsv)` first.*
2. **Case A #2 (`.github/workflows/versions.yml:25`)**: Opening/force-pushing PRs with `GITHUB_TOKEN` does not trigger `on: pull_request` workflows (`check.yml`). *Resolved on `main` with an explicit owner decision comment documenting manual/merge CI triggering.*
3. **Case B #1 (`.agents/hooks/no-pkill.py:11`)**: `PKILL` regex included `\s` in its leading group (`(?:^|[;&|(\s])`), falsely denying `pkill`/`killall` in argument position (e.g., `git grep pkill`). *Fixed on `main` verbatim with `agy`'s anchored command-boundary regex.*
4. **Case B #2 (`.githooks/pre-push:293`)**: `main()` skipped push lines where `local_ref` didn't start with `refs/heads/`, allowing detached-`HEAD` or SHA pushes (`git push origin HEAD:refs/heads/feat/x`) to bypass the reviewer gate. *Fixed on `main` verbatim by gating on `remote_ref.startswith("refs/heads/")`.*

### Protocol

- Built each case's prompt bundle identically to `mcp-bridge`'s `review(action="context")`: `party-quest/.agents/bin/review-context.sh` output + stripped `.agents/agents/reviewer.md` + `.agents/AGENTS.md` + `.agents/rules/calls.md`.
- Dispatched 3 independent `invoke_subagent` runs in parallel with **zero** leakage of `agy`'s saved reports, **zero** mention of a benchmark, and **zero** writes to `~/.local/state/party-quest/reviewed/`.
- Validated every subagent report against `party-quest`'s actual `review_store.parse_last_line()` and `config.has_blocking_findings()`.

### Results

| Case | Diff Size / Full Files | Ground-Truth `[blocking]` (`agy`) | Gemini Subagent Caught | False Positives | Gate Format Valid | Wall Time |
| --- | --- | --- | --- | --- | --- | --- |
| **A** (`955f530`, `auto-update-prs`) | 6 files (+229/-53), 21.0 KB (`inlined=True`) | **2** (`update-versions.sh:41`, `versions.yml:25`) | **1 / 2** (caught `versions.yml:25`; missed `update-versions.sh:41`) | 0 | Pass (`has_blocking=True`) | ~30 s |
| **B** (`71866e9`, `streamline-hooks`) | 16 files (+525/-903), 85.3 KB (`inlined=False`) | **2** (`no-pkill.py:11`, `pre-push:293`) | **0 / 2** (`No findings.`) | 0 | Pass (`has_blocking=False`) | ~24 s |
| **C** (`ff091c6`, `fix/touch-controls-multitouch`) | 2 files (+155/-14), 12.5 KB (`inlined=True`) | **0** (`No findings.`) | **0 / 0** (`No findings.`) | 0 | Pass (`has_blocking=False`) | ~23 s |
| **Total** | — | **4 blocking, 0 nit** | **1 / 4 (25%) recall** | **0 / 3 (0%)** | **3 / 3 (100%)** | **23–30 s** |

### Case-by-Case Breakdown

- **Case A (`auto-update-prs`)**: Gemini's subagent diagnosed `.github/workflows/versions.yml:25` with the exact same file, line number, rule (`.agents/rules/calls.md`), and failure mode (`GITHUB_TOKEN` not triggering `on: pull_request` / `check.yml`). However, it missed the subtle Bash process-substitution exit-code bug at `.github/update-versions.sh:41`, even though the entire 174-line script was inlined in full.
- **Case B (`streamline-hooks`)**: Both bugs lived in newly added files (`.agents/hooks/no-pkill.py` and `.githooks/pre-push`) whose full source was present inside the `git diff`. Even though the subagent's thought trace inspected both regex matching and pre-push branch validation, it did not catch either edge case (`\s` matching arguments; detached `HEAD` pushes passing non-`refs/heads/` `local_ref`) and returned `No findings.` in 24 seconds.
- **Case C (`fix/touch-controls-multitouch`)**: Clean match (`No findings.`). The subagent traced Godot 4.7/4.8 touch/mouse emulation, `_filter_input`, and the 5 new regression tests without inventing false-positive nits or blocking issues.

---

## 3. Takeaways & Next Improvements

1. **Do not conflate plumbing parity with reviewer recall.** `mcp-bridge` delivers high operational parity (8/11 exact, 3/11 mitigated) and 100% gate-format compatibility, while zero-quota Gemini subagent reviews were noticeably shallower than `agy` on subtle boundary/regex/shell bugs in this dry run (25% recall vs. 100% baseline on 4 real bugs, with 0% false positives).
2. **Missing full files (>40 KB) was not the root cause here.** All 3 missed bugs were completely visible in the prompt. The primary gap is single-pass inspection depth (23–30 s) vs. an interactive multi-turn reviewer loop.
3. **Practical levers to improve review catch rate (without spending `agy` quota):**
   - **Targeted review checklist in `hooks.py`**: Tighten the `review(action="context")` prompt instructions to explicitly audit shell error propagation (`set -e` + process substitutions/pipelines), regex false-positive boundaries, and hook/input bypass paths (e.g., detached `HEAD`, non-standard refs) before declaring `No findings.`.
   - **Diff-chunking for large PRs**: On multi-file diffs like Case B (>40 KB / >500 diff lines), split the review into focused sub-bundles (e.g., hooks vs. scripts vs. tests) so each subagent audits less code more thoroughly.
   - **Risk-tiered review routing**: Use Gemini `invoke_subagent` for routine feature/UI PRs (fast, 0 `agy` quota, 0% false positives in dry run), and optionally double-check high-risk infra/hook/security PRs manually or with a second adversarial pass.
4. **How to expand this benchmark:** Replay 15–20 more historical records from `~/.local/state/party-quest/reviewed/` (stratified across GDScript, Go, shell/CI, and >40 KB diffs), and re-run the same 3+ cases after any prompt/chunking tweaks to measure recall lift directly.
