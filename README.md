# mcp-bridge

Local stdio MCP server (`mcp_bridge.py`) that gives **Gemini desktop** near-**Antigravity (`agy`)** parity across your local and GitHub repos — without spending `agy` quota.

Gemini desktop's **Connected Folders** (`client:*`) already handle reading, searching, editing, and viewing images. `mcp-bridge` fills the remaining host-environment, git/GitHub, and hook gaps. See [docs/gemini-desktop-vs-agy.md](docs/gemini-desktop-vs-agy.md) for Gemini desktop quirks and parity gaps (including why isolated subagent code reviews are unbridgeable), and [docs/agy-parity-benchmark.md](docs/agy-parity-benchmark.md) for the quantified scorecard and blind code-review dry run.

## Tools (4)

| Tool | Actions | Purpose |
| --- | --- | --- |
| `shell` | `run`, `poll`, `kill` | Host dev tools (compilers, linters, Docker, test suites); strips `GH_TOKEN`, blocks `agy`/`review.py`, runs `.agents/hooks.json` `PreToolUse` hooks, handles slow builds via 25s poll handoff |
| `git` | `commit`, `fetch`, `push` | `GH_TOKEN` HTTPS auth, secret-free staging, single-run `pre-commit`/`pre-push` hooks (`core.hooksPath`, `.githooks/`, or `.git/hooks/`) |
| `worktree` | `list`, `new`, `done` | `.agents/bin/worktree.sh` (when present) or native `git worktree` (stateless — pass `worktree=...` explicitly) |
| `pr` | `view`, `create`, `update`, `stack_link` | Python OpenSSL REST/GraphQL via `GH_TOKEN` (no `gh` CLI) |

## Repo Targeting

Set `REPO_ROOT` in `.env` or your environment to choose the default repo when `repo=""` (defaults to `~/Documents`), or target any repo explicitly:
- **Short name**: any folder in `~/Documents/GitHub/` or `~/Documents/` (override with `MCP_REPOS_DIRS`).
- **Local path**: any git repo path (or any directory for `shell`).
- **`owner/repo` slug** (`pr` tool): any GitHub repo your PAT can access, no local clone needed.

All repo hooks and rules are capability-driven: `.agents/AGENTS.md` (inlined up to 4 KB) plus rule/skill metadata (`<repo_rules>`, once per turn per repo), matching `PreToolUse` and debounced `SessionStart` entries from `.agents/hooks.json`, executable git hooks (`core.hooksPath`, `.githooks/`, or `.git/hooks/`), and `.agents/bin/worktree.sh` run automatically wherever the target repo defines them. Tool calls are logged to a scrubbed JSONL audit log (`TMPDIR/mcp-bridge-logs/audit.jsonl`, override or disable via `MCP_AUDIT_LOG`). Secret hygiene (`GH_TOKEN` stripping/scrubbing, `.env`/key staging blocks, no force-push to `main`/`master`, no `agy`/`review.py`) stays on everywhere.

## Setup

Run the setup script once from your clone:

```bash
./setup.sh
```

This creates `.venv`, installs `mcp`, configures `.githooks`, scaffolds `.env` (if missing), and copies the launch command to your clipboard. Add your GitHub PAT to `.env` (gitignored):

```dotenv
GH_TOKEN=github_pat_...
# Optional: default repo when repo="" (defaults to ~/Documents)
# REPO_ROOT=~/Documents/my-repo
```

Then add the MCP server in **Gemini desktop**:
- **Command**: paste the copied command (`<path-to-mcp-bridge>/.venv/bin/python <path-to-mcp-bridge>/mcp_bridge.py`)
- **Permissions**: check **Always allow** for all 4 tools (`shell`, `git`, `worktree`, `pr`)

*(Gemini desktop stores MCP registrations and tool approvals inside its sandboxed app container rather than a public JSON file, so the final UI step is manual.)*

**Reloading**: Gemini desktop spawns a fresh `mcp-bridge` process on each new turn, so code edits auto-apply immediately. Reconnect `mcp-bridge` only when tool names or parameter schemas change.

### Optional: macOS GUI Runner

Gemini desktop runs `mcp-bridge` inside a Seatbelt sandbox that blocks macOS WindowServer/HIServices XPC, so native GUI tools hang if launched directly inside `shell`. To run allowlisted scripts transparently through `shell`, set `GUI_RUNNER_SCRIPTS` in `.env` (colon-separated repo-relative paths) and install the per-user `Aqua` LaunchAgent once from Terminal:

```bash
./setup-gui-runner.sh
```

This generates a `GUI_RUNNER_TOKEN` in `.env` and installs `~/Library/LaunchAgents/com.mcp-bridge.gui-runner.plist` listening only on `127.0.0.1` (`GUI_RUNNER_PORT`, default `18765`), restricted to `GUI_RUNNER_SCRIPTS` inside your configured repo roots. Remove it anytime with `./setup-gui-runner.sh --uninstall`.

## Dev & Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```

`.githooks/pre-commit` runs `py_compile` and the full unit test suite automatically on `git(action="commit", repo="mcp-bridge", ...)` and terminal commits.
