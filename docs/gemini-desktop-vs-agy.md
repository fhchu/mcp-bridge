# Gemini Desktop vs. Antigravity (`agy`): Parity & Live Runtime Notes

`mcp-bridge` exists to let **Gemini desktop** operate on `party-quest` (and any other local or GitHub repo) as close to **Antigravity (`agy`)** parity as possible **without spending `agy` quota**.

Rather than duplicating capabilities Gemini desktop already has natively (Connected Folders for file/image I/O, `invoke_subagent` for independent model runs), `mcp-bridge` bridges only the runtime, hook, credential, and workflow gaps where Gemini desktop behaves differently from `agy`. For a quantified mechanism scorecard and blind code-review dry-run comparison against `agy`, see [agy-parity-benchmark.md](agy-parity-benchmark.md).

## Live Client Findings (Gemini Desktop)

Verified directly inside Gemini desktop against the live `mcp-bridge` server (2026-12-16):

1. **One stdio process per user turn; tool schemas are cached until reconnect.**
   - Two consecutive `worktree(action="list")` calls in the **same turn** hit the exact same process (`PID=83026`), with rules injected on call 1 and suppressed on call 2.
   - Calling `worktree(action="list")` on a **later turn** hit a brand-new process (`PID=95660`) running newly edited code automatically — while the tool schemas (names/parameters/enums) stayed cached from when `mcp-bridge` was connected.
   - **Consequences**:
     - Code edits auto-update on the next turn; only reconnect `mcp-bridge` when the tool list or parameter schemas change.
     - `mcp-bridge` is intentionally **stateless** across turns: there is no `ACTIVE_ROOT` or `worktree(action="use")`. Always pass `worktree="..."` (or an explicit `repo` path) on follow-up calls.
     - Rules injection emits a compact `<repo_rules>` pointer (~500 bytes) instead of inlining ~5 KB of full rule files on every fresh turn; the assistant reads the listed `.agents/` files once per chat via `client:view_file`.
     - Disk-backed `ppid-<ppid>` state leaked state across completely different chats because chats share a parent process (`ppid=50467`), so no disk-backed session state is used.
     - Background `shell(action="poll" | "kill")` job handles live only within the current turn's process, and `wait_seconds=25` keeps long builds/tests from hitting Gemini desktop's per-call MCP client timeout (`CLIENT_TIMEOUT`).

2. **Nested `sandbox-exec` is unavailable, so parser guards are load-bearing.**
   - Gemini desktop already runs the MCP server inside its own macOS sandbox. Probing `/usr/bin/sandbox-exec` inside `mcp-bridge` always fails with `sandbox_apply: Operation not permitted`, so the dead `sandbox-exec` wrapper was removed.
   - **Design rule**: Do not remove `shell_parser.py` guards (`_shell_invokes_blocked_review`, `_shell_invokes_git_push`, `_shell_bypasses_git_hooks`) or `GH_TOKEN` stripping from `_shell_env()`. On repos with `.githooks/pre-push`, `shell` blocks `git push` outright and directs callers to `git(action="push")`, avoiding brittle bash `cd`/refspec emulation.

3. **`gh` CLI fails TLS verification inside the sandboxed MCP subprocess; `git` HTTPS auth uses `GH_TOKEN`.**
   - `gh` depends on macOS Keychain certificate lookup, which fails under the host sandbox. This also causes `.githooks/pre-push`'s own `gh api graphql` stale-review check (`drop_stale_records`) to fail silently.
   - **Workaround**: `github_api.py` calls GitHub REST and GraphQL directly using Python OpenSSL (`urllib.request` + `/etc/ssl/cert.pem`) and `GH_TOKEN` from `mcp-bridge/.env`. `hooks._drop_stale_review_records()` runs the same GraphQL query over Python OpenSSL immediately before invoking `.githooks/pre-push`. Never add a `gh` CLI fallback.
   - For `git(action="fetch" | "push")` and `worktree(action="new" | "done")`, `session._git_auth_env()` injects `GH_TOKEN` ephemerally via `GIT_CONFIG_COUNT` / `http.https://github.com/.extraHeader` (`Authorization: Basic <b64(x-access-token:PAT)>`) and `GIT_TERMINAL_PROMPT=0` so HTTPS remotes never depend on `osxkeychain` or hang on credential prompts; both the raw token and base64 form are scrubbed from outputs.

4. **Headless subprocesses can inherit a closed `stdin` (`fd 0`).**
   - Under Python 3.15, spawning Python child processes when `fd 0` is closed fails at interpreter startup (`init_sys_streams: OSError: [Errno 9] Bad file descriptor`).
   - **Workaround**: Pass `stdin=subprocess.DEVNULL` (or explicit `input=...`) on `subprocess.run` / `subprocess.Popen` calls in `hooks.py` and `shell_runner.py`.

5. **Connected Folders cover file & image I/O, while `client:run_command` is sandboxed away from host dev tools and `~/.gitconfig`.**
   - Connected Folders (`client:view_file`, `client:grep_search`, `client:find_by_name`, `client:replace_file_content`, `client:write_to_file`) handle all file/image operations directly on disk, which is why all file/image tools were removed from `mcp-bridge`.
   - Probing `client:run_command` directly confirmed it runs with a sandboxed `HOME` (`~/.gemini/users/user1`), lacks `go`, `godot`, `gdstyle`, `docker`, `gh`, and your `~/.gitconfig` (so commits made via `client:run_command` get a synthetic macOS username/hostname author instead of your git account), and gets `Operation not permitted` on `~/.local/state/party-quest`. `mcp-bridge` remains necessary for host dev tools, properly authored git commits/remotes, worktrees, GitHub APIs, and the shared review store.

6. **Gemini subagents (`invoke_subagent`) do not inherit MCP tools or local filesystem access.**
   - Unlike `agy -p --agent reviewer`, a Gemini subagent cannot run `review-context.sh` or read local worktree files on its own.
   - **Workaround**: `review(action="context")` runs `.agents/bin/review-context.sh`, strips the `tools:` YAML frontmatter from `.agents/agents/reviewer.md`, appends `.agents/AGENTS.md` and `always_on` `.agents/rules/*.md`, and returns one self-contained prompt bundle for the caller to inline into `invoke_subagent(role="Code Reviewer")`.

7. **MCP registration and "Always allow" approvals live in Gemini desktop's protected app container.**
   - `~/.gemini/config/mcp_config.json` is unused (0 bytes); Gemini desktop stores MCP server registrations and per-tool approval checkboxes inside `~/Library/Application Support/com.google.GeminiMacOS` (sandbox-protected). `./setup.sh` automates one-time fresh-clone bootstrap (venv, dependencies, git hooks, `.env` stub, clipboard copy), while registration in Gemini desktop's UI stays manual.

8. **Deferred tool list exposes each tool's first sentence (up to the first `.`) on Turn 1.**
   - Before any MCP tool is expanded or called, Gemini desktop shows each tool's first sentence in `<available_deferred_tools>` and truncates at the first period `.` (even inside `...` or dotted paths). Keep tool first-line docstrings free of premature periods so Turn-1 cues (such as reading repo agents rules and opening a worktree before editing) come through cleanly without a separate user skill.

## Parity Matrix: `agy` vs. Gemini Desktop + `mcp-bridge`

| Capability | How Antigravity (`agy`) does it | How Gemini desktop + `mcp-bridge` achieves parity |
| --- | --- | --- |
| **Always-on rules & skills** | Native `.agents/AGENTS.md`, `.agents/rules/*.md` (`always_on` & conditional), and `.agents/skills/*/SKILL.md` loading | First tool call in a turn for any repo with `.agents/` injects a compact `<repo_rules root="...">` pointer listing `.agents/AGENTS.md`, `always_on` rules, conditional rules, and skills to read once per chat via `client:view_file`, plus capability-triggered MCP hints (`review()` when `.agents/bin/review.py` exists, UI gallery when `game/ui-gallery.sh` exists). Deduplicated within the same turn. |
| **Worktrees & `SessionStart`** | `.agents/hooks.json` `SessionStart` runs `./bin/worktree.sh include` | `worktree(action="new" \| "done" \| "list")` wraps `.agents/bin/worktree.sh` when present (copying `.worktreeinclude` files on `new`) or falls back to `git worktree`. Callers pass `worktree="..."` (or `repo="<wt_path>"`) explicitly across turns. |
| **`PreToolUse`: `no-pkill.py`** | `.agents/hooks.json` `PreToolUse` runs `python3 hooks/no-pkill.py` before `run_command` | `shell` runs `.agents/hooks/no-pkill.py` using Antigravity's exact JSON stdin/stdout contract (`workspacePaths`, `toolCall.args.CommandLine`, `decision == "deny"`). |
| **Git pre-commit & pre-push hooks** | Native `git` runs `.githooks/pre-commit` and `.githooks/pre-push` (`core.hooksPath = .githooks`) | `git(action="commit")` runs `.githooks/pre-commit` *before* staging (so failures leave the index clean) and passes `--no-verify` to avoid running it twice. `git(action="push")` runs `.githooks/pre-push` (after GraphQL stale-record pruning) and passes `--no-verify` to avoid running it twice. `shell` blocks `--no-verify` / `core.hooksPath` bypasses and blocks `git push` on repos with `.githooks/pre-push`. |
| **Independent code review (without `agy` quota)** | `.agents/bin/review.py` spawns headless `agy -p --agent reviewer --model ...`, spending `agy` quota, and writes to `~/.local/state/party-quest/reviewed` | `shell` blocks `review.py` and `agy` outright. Instead: `review(action="context")` prepares the full bundle → Gemini delegates to an independent `invoke_subagent(role="Code Reviewer")` (uses Gemini quota, zero `agy` quota) → `review(action="record")` validates and saves the report via the repo's `.agents/bin/review_store.py` into `~/.local/state/party-quest/reviewed`. Reviews recorded from Gemini desktop and `agy` share the exact same store and satisfy `.githooks/pre-push` identically. |
| **Multi-repo targeting** | Open any workspace or run `gh` against any GitHub repo | All 5 tools are capability-driven and default `repo=""` to `REPO_ROOT` (`~/Documents/party-quest`), or accept any short repo name in `~/Documents/GitHub` or `~/Documents` (`MCP_REPOS_DIRS`), any local path, or (for `pr`) any remote `"owner/repo"` slug. |
| **GitHub PRs, draft toggles & stacks** | `gh` CLI (`gh pr create`, `gh pr view`, `.agents/bin/stack-link.sh`) | Single `pr(action="view" \| "create" \| "update" \| "stack_link")` tool calls GitHub REST/GraphQL over Python OpenSSL (`github_api.py`) for any local repo or remote `owner/repo` slug. `create` (non-draft) and `update` (ready-for-review / base retarget) enforce `.githooks/pre-push` when present. |
| **File browsing, editing & images** | Native IDE tools | Native Gemini Connected Folders (`client:view_file`, `client:grep_search`, `client:find_by_name`, `client:replace_file_content`, `client:write_to_file`). |
| **`Stop` hook: UI gallery screenshots** | `.agents/hooks.json` `Stop` runs `python3 hooks/ui-shots-on-stop.py` after UI edits | MCP has no client turn-end lifecycle hook. Instead, `<repo_rules>` reminds the assistant to run `shell('./ui-gallery.sh', cwd='game')` and inspect `game/build/ui_gallery/contact_sheet.png` via `client:view_file`, and `git(action="commit")` (when `game/ui-gallery.sh` exists) blocks commits touching `game/client/ui/` if `contact_sheet.png` is missing or older than the edited UI files. |

## Intentional Non-Goals (Not Mirrored)

- **`log-turn.py` (`PreInvocation` / `PostToolUse`)**: Antigravity-specific session/model telemetry used by `review.py`'s `agy_session_model()`. Not needed because Gemini desktop never runs `agy` or `review.py`.
- **Automatic turn-end `Stop` hooks**: MCP servers only execute on tool calls and have no notification when the assistant finishes a turn; UI screenshot verification is handled explicitly via repo rules + `client:view_file`.
- **File read/edit/search tools in MCP**: Retired once Connected Folders returned. Keep file operations on `client:*` so tool count and prompt overhead stay minimal.

## Guardrails for Future Changes

- **Never re-introduce `agy` or `review.py` execution**: Keep `_shell_invokes_blocked_review` active so a Gemini session can never accidentally burn `agy` quota or self-approve a review.
- **Never fall back to `gh` CLI**: All GitHub API traffic belongs in `github_api.py` over Python OpenSSL, and `GH_TOKEN` must never enter `shell` subprocess environments.
- **Preserve the shared review-store contract**: Always delegate recording/validation to the repo's `.agents/bin/review_store.py` so `.githooks/pre-push` stays the single source of truth across both `agy` and Gemini desktop.
- **Keep `shell` polling (`wait_seconds` + `action="poll" | "kill"`)**: Gemini desktop enforces a per-call MCP client timeout (`CLIENT_TIMEOUT`); returning a `job_id` after 25s keeps slow Godot/Go/Docker builds from losing output mid-run.
- **Re-test inside Gemini desktop if client behavior changes**: If Gemini desktop ever changes stdio process lifetime (e.g., persisting across turns or spawning fresh processes per call), re-verify `PID=` via `worktree(action="list")`.
