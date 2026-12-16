# mcp-bridge

Guardrailed local stdio MCP server (`party_quest_mcp.py`) that lets **Gemini desktop** work on `party-quest` at near-**Antigravity (`agy`)** parity — without consuming `agy` quota — by pairing Gemini desktop's native **Connected Folders** (`client:*`) with host tooling, repo hooks, GitHub APIs, and subagent-backed code review.

See [docs/gemini-desktop-vs-agy.md](docs/gemini-desktop-vs-agy.md) for the full `agy` ↔ Gemini desktop parity matrix, live client test findings (persistent stdio PID, `SANDBOX=disabled`, `gh` Keychain TLS failure, subagent tool isolation), and design guardrails.

## Why `mcp-bridge` Exists

Gemini desktop differs from `agy` in a few key ways:

- **Connected Folders handle files & images** (`client:view_file`, `client:grep_search`, `client:find_by_name`, `client:replace_file_content`, `client:write_to_file`), so `mcp-bridge` exposes zero file or image tools.
- **`client:run_command` lacks the host dev environment & repo hooks**, so `mcp-bridge` runs host Godot/`gdstyle`/Go/Docker commands, worktree scripts, git commits/pushes, `.agents/hooks/no-pkill.py`, and `.githooks/` guards.
- **`.agents/bin/review.py` spawns headless `agy` (burning `agy` quota)** and Gemini subagents lack MCP/filesystem tools, so `mcp-bridge` blocks `review.py`/`agy`, bundles the full review context via `review(action="context")`, delegates to an independent Gemini `invoke_subagent(role="Code Reviewer")`, and records the verdict into the shared `~/.local/state/party-quest/reviewed` store via `review(action="record")`.
- **`gh` CLI fails macOS Keychain TLS inside the sandboxed MCP subprocess**, so PR and stack operations talk directly to GitHub REST/GraphQL over Python OpenSSL with `GH_TOKEN`.

## Tool Surface (11 tools)

- **Worktrees**: `worktree` (`list`, `new`, `use`, `done` via `.agents/bin/worktree.sh`; runs `worktree.sh include` on `use`)
- **Host shell**: `shell`, `shell_job` (host Godot, `gdstyle`, Go module cache, Docker; strips `GH_TOKEN`, enforces `.agents/hooks/no-pkill.py`, blocks `review.py`/`agy` and git hook bypasses, gates `git push` through `.githooks/pre-push`, and wraps in `sandbox-exec` when the host allows nested Seatbelt)
- **Git**: `git_commit`, `git_fetch`, `git_push` (host `.gitconfig`/credentials, secret-free staging, single-run `.githooks/pre-commit` and `.githooks/pre-push` enforcement, protected-branch refusal, and `mcp-bridge` test gate)
- **GitHub PRs & stacks**: `view_prs`, `create_pr`, `update_pr`, `stack_link` (Python OpenSSL REST/GraphQL via `GH_TOKEN`, with `.githooks/pre-push` gating on PR creation, ready-for-review, and base retargets)
- **Code review gate**: `review` (`context` / `record` sharing `~/.local/state/party-quest/reviewed` via `party-quest`'s `.agents/bin/review_store.py`)

Always-on repo rules (`.agents/AGENTS.md` and `always_on` `.agents/rules/*.md`, with `workflow.md` rewritten to use `review` + `invoke_subagent` instead of `review.py`/`agy`) are injected once per server session on the first `party-quest` tool call. Session state (`_active_root` and `_context_digest`) is kept in memory per persistent stdio process so separate chats do not bleed `ACTIVE_ROOT` into each other.

## Module Map

- `party_quest_mcp.py` — MCP server entrypoint and 11 tool definitions
- `session.py` — in-memory `SessionState`, `.env` loading, secret scrubbing, and `GH_TOKEN`-stripped shell env
- `hooks.py` — `.agents/hooks/no-pkill.py`, `.githooks/pre-commit`, `.githooks/pre-push` (+ GraphQL stale-review pruning), and `<party_quest_repo_rules>` injection
- `shell_parser.py` — shell command tokenization and guardrails (`git push`, hook-bypass, `review.py`/`agy` blocking)
- `shell_runner.py` — subprocess runner, macOS Seatbelt profile builder, and async background `shell_job` manager
- `github_api.py` — Python OpenSSL GitHub REST and GraphQL client (PRs, draft toggles, stacks)
- `text_utils.py` — ANSI stripping, truncation, ref validation, YAML frontmatter parsing, `workflow.md` rewriting, and PR formatting

## Setup

Create a virtual environment and install dependencies (Python 3.11+; tested on 3.15 with MCP SDK v2 `mcp.server.mcpserver.MCPServer`):

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

Create `.env` in this directory (gitignored) with a GitHub personal access token scoped to `party-quest` and `mcp-bridge`:

```dotenv
GH_TOKEN=github_pat_...
```

## Environment Variables

- `REPO_ROOT`: Path to the `party-quest` checkout (default: `~/Documents/party-quest`).
- `MCP_DISABLE_SANDBOX`: Set to `1` to disable macOS `sandbox-exec` wrapping around `shell` commands (auto-disabled inside Gemini desktop, where the host already sandboxes the MCP server).

## Client Registration

Register as a local stdio MCP server pointing at the venv Python and `party_quest_mcp.py`:

```json
{
  "mcpServers": {
    "mcp-bridge": {
      "command": "/Users/felicity/Documents/GitHub/mcp-bridge/.venv/bin/python",
      "args": ["/Users/felicity/Documents/GitHub/mcp-bridge/party_quest_mcp.py"],
      "env": {
        "REPO_ROOT": "/Users/felicity/Documents/party-quest"
      }
    }
  }
}
```

## Running Tests

Tests use `unittest.TestCase` and run under either `pytest` or stdlib `unittest`:

```bash
.venv/bin/python -m unittest discover -s tests -v
# or, if pytest is installed:
.venv/bin/pytest -q
```

`git_commit(repo="mcp-bridge")` automatically runs `py_compile` and the test suite before staging and committing.

## Notes

- **Always commit and push**: Whenever editing `mcp-bridge`, always run `.venv/bin/python -m unittest discover -s tests`, commit via `git_commit(repo="mcp-bridge", ...)`, and push via `git_push(repo="mcp-bridge")`.
- **Remote git operations**: Use `git_fetch` to refresh remote-tracking refs and `git_push(force_with_lease=True)` when updating rebased feature branches (protected branches `main`/`master`/`HEAD` are still refused).
- **UI gallery screenshots**: After editing `game/client/ui/`, run `shell('./ui-gallery.sh', cwd='game')`, inspect `game/build/ui_gallery/contact_sheet.png` directly via `client:view_file`, and link the contact sheet for the owner.
