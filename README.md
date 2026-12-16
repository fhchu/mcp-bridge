# mcp-bridge

Local stdio MCP server (`party_quest_mcp.py`) that gives **Gemini desktop** near-**Antigravity (`agy`)** parity across your local and GitHub repos — without spending `agy` quota.

Gemini desktop's **Connected Folders** (`client:*`) already handle reading, searching, editing, and viewing images. `mcp-bridge` only fills the host-environment, git/GitHub, hook, and code-review gaps. See [docs/gemini-desktop-vs-agy.md](docs/gemini-desktop-vs-agy.md) for live Gemini desktop quirks and the full `agy` parity matrix.

## Tools (8)

| Area | Tools | Purpose |
| --- | --- | --- |
| **Worktrees** | `worktree` | `list`, `new`, `done` (`.agents/bin/worktree.sh` or `git worktree`; stateless — pass `worktree=...` explicitly) |
| **Host shell** | `shell`, `shell_job` | Host Godot/`gdstyle`/Go/Docker; strips `GH_TOKEN`, blocks `agy`/`review.py`, runs repo hooks |
| **Git** | `git_commit`, `git_fetch`, `git_push` | `GH_TOKEN` HTTPS auth, secret-free staging, single-run `.githooks/`, `mcp-bridge` test gate |
| **GitHub PRs** | `pr` | `view`, `create`, `update`, `stack_link` over Python OpenSSL REST/GraphQL (no `gh` CLI) |
| **Code review** | `review` | `context` → Gemini `invoke_subagent` → `record` (shared `~/.local/state/party-quest/reviewed`) |

## Repo Targeting

All tools default to `repo="party-quest"` and accept:
- **Short name**: any folder in `~/Documents/GitHub/` or `~/Documents/` (override with `MCP_REPOS_DIRS`).
- **Local path**: any git repo path (or any directory for `shell`).
- **`owner/repo` slug** (`pr` tool): any GitHub repo your PAT can access, no local clone needed.

Repo rules (`<repo_rules>` pointer to read once via `client:view_file`) and hooks (`.agents/`, `.githooks/`) run automatically only where configured. Secret hygiene (`GH_TOKEN` stripping/scrubbing, `.env`/key staging blocks, no force-push to `main`/`master`, no `agy`/`review.py`) stays on everywhere.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

Create `.env` (gitignored) with your GitHub PAT:

```dotenv
GH_TOKEN=github_pat_...
```

Register in Gemini desktop as a stdio MCP server:

```json
{
  "mcpServers": {
    "mcp-bridge": {
      "command": "/Users/felicity/Documents/GitHub/mcp-bridge/.venv/bin/python",
      "args": ["/Users/felicity/Documents/GitHub/mcp-bridge/party_quest_mcp.py"],
      "env": { "REPO_ROOT": "/Users/felicity/Documents/party-quest" }
    }
  }
}
```

**Reloading**: Gemini desktop spawns a fresh `mcp-bridge` process on each new turn, so code edits auto-apply immediately. Reconnect `mcp-bridge` only when tool names or parameter schemas change.

## Dev & Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```

When editing `mcp-bridge`, always run tests, commit via `git_commit(repo="mcp-bridge", ...)` (which gates on `py_compile` + tests), and push via `git_push(repo="mcp-bridge")`.
