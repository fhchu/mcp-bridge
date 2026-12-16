# mcp-bridge

Local stdio MCP server (`mcp_bridge.py`) that gives **Gemini desktop** near-**Antigravity (`agy`)** parity across your local and GitHub repos — without spending `agy` quota.

Gemini desktop's **Connected Folders** (`client:*`) already handle reading, searching, editing, and viewing images. `mcp-bridge` only fills the host-environment, git/GitHub, hook, and code-review gaps. See [docs/gemini-desktop-vs-agy.md](docs/gemini-desktop-vs-agy.md) for live Gemini desktop quirks and the full `agy` parity matrix.

## Tools (5)

| Tool | Actions | Purpose |
| --- | --- | --- |
| `shell` | `run`, `poll`, `kill` | Host Godot/`gdstyle`/Go/Docker; strips `GH_TOKEN`, blocks `agy`/`review.py`, runs repo hooks |
| `git` | `commit`, `fetch`, `push` | `GH_TOKEN` HTTPS auth, secret-free staging, single-run `.githooks/` |
| `worktree` | `list`, `new`, `done` | `.agents/bin/worktree.sh` or `git worktree` (stateless — pass `worktree=...` explicitly) |
| `pr` | `view`, `create`, `update`, `stack_link` | Python OpenSSL REST/GraphQL via `GH_TOKEN` (no `gh` CLI) |
| `review` | `context`, `record` | `context` → Gemini `invoke_subagent` → `record` (shared `~/.local/state/party-quest/reviewed`) |

## Repo Targeting

All tools default to `repo="party-quest"` (`REPO_ROOT`) and accept:
- **Short name**: any folder in `~/Documents/GitHub/` or `~/Documents/` (override with `MCP_REPOS_DIRS`).
- **Local path**: any git repo path (or any directory for `shell`).
- **`owner/repo` slug** (`pr` tool): any GitHub repo your PAT can access, no local clone needed.

All hooks and rules are capability-driven: `.agents/` rules (`<repo_rules>` pointer read once via `client:view_file`), `.agents/hooks/no-pkill.py`, `.agents/bin/worktree.sh`, and `.githooks/` run automatically wherever the target repo defines them. Secret hygiene (`GH_TOKEN` stripping/scrubbing, `.env`/key staging blocks, no force-push to `main`/`master`, no `agy`/`review.py`) stays on everywhere.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
git config core.hooksPath .githooks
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
      "command": "/path/to/mcp-bridge/.venv/bin/python",
      "args": ["/path/to/mcp-bridge/mcp_bridge.py"],
      "env": { "REPO_ROOT": "/path/to/default-repo" }
    }
  }
}
```

**Reloading**: Gemini desktop spawns a fresh `mcp-bridge` process on each new turn, so code edits auto-apply immediately. Reconnect `mcp-bridge` only when tool names or parameter schemas change.

## Dev & Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```

`.githooks/pre-commit` runs `py_compile` and the full unit test suite automatically on `git(action="commit", repo="mcp-bridge", ...)` and terminal commits.
