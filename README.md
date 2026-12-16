# mcp-bridge

Guardrailed local stdio MCP server (`party_quest_mcp.py`) for working on `party-quest` from MCP-capable chat clients (such as the Gemini desktop app) alongside native Connected Folders (`client:*`).

## Active Tool Surface (11 tools)

Connected folders handle browsing, searching, reading/viewing images, and editing files directly. `mcp-bridge` covers the host-environment and workflow gaps connected folders cannot replace:

- **Worktrees**: `worktree` (`list`, `new`, `use`, `done` via `.agents/bin/worktree.sh`)
- **Host sandboxed shell**: `shell`, `shell_job` (access to host Godot, `gdstyle`, Go module cache, Docker, and `.agents/hooks/no-pkill.py` + `.githooks/` enforcement)
- **Git**: `git_commit`, `git_fetch`, `git_push` (host `.gitconfig`/credentials, secret-free staging, `.githooks/pre-commit`, `.githooks/pre-push`, and `mcp-bridge` test gate)
- **GitHub PRs & stacks**: `view_prs`, `create_pr`, `update_pr`, `stack_link` (Python OpenSSL REST/GraphQL via `GH_TOKEN`, avoiding `gh` CLI macOS Keychain TLS failures)
- **Code review gate**: `review` (`context` / `record` sharing `~/.local/state/party-quest/reviewed`)

Always-on repo rules (`.agents/AGENTS.md` and `always_on` `.agents/rules/*.md`) are injected once per session on the first `party-quest` tool call.

## Retired Tools (`retired.py`)

Features superseded by Connected Folders live in `retired.py` and are **not registered by default**:

- `read_file`, `write_file`, `edit_file` (with `EXTRA_ROOTS`, base64 `ImageContent` + `STAGED_IMAGES_DIR`/`MCP_IMAGE_STAGE_DIR` image staging, fast inline edit diagnostics, conditional rule auto-injection, and `ui-shots-on-stop.py` turn logging).

Set `MCP_ENABLE_RETIRED_TOOLS=1` to re-register those 3 tools (14 tools total) if connected folders are unavailable.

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
- `MCP_SESSION_ID`: Optional session identifier to isolate active worktree and sent-rules state under `/tmp/party_quest_mcp_<id>` across concurrent clients. When unset, state is scoped by parent PID (`ppid-<ppid>`).
- `MCP_IN_MEMORY_STATE`: Set to `1` to keep active worktree and sent-rules state purely in memory (useful for clients that keep a single persistent stdio server process per session).
- `MCP_DISABLE_SANDBOX`: Set to `1` to disable macOS `sandbox-exec` wrapping around `shell` commands (enabled by default on macOS; blocks outbound non-localhost network, writes outside the active repo/tmp/caches, and reads of `~/.ssh`, `~/.aws`, Keychains, and `mcp-bridge/.env`).
- `MCP_ENABLE_RETIRED_TOOLS`: Set to `1` to re-enable the retired file/image/UI-turn tools from `retired.py` (along with `EXTRA_ROOTS` and `MCP_IMAGE_STAGE_DIR`).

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

- **Always commit and push**: Whenever editing `mcp-bridge`, always run `.venv/bin/python -m unittest discover -s tests`, commit (`git_commit(repo="mcp-bridge", ...)` or `shell("git add ... && git commit -m ...", repo="mcp-bridge")` if `git_commit` is blocked by client policy), and push (`git_push(repo="mcp-bridge")`).
- **Remote git operations**: Use `git_fetch` to refresh remote-tracking refs (since `shell` runs offline) and `git_push(force_with_lease=True)` when updating rebased feature branches (protected branches `main`/`master`/`HEAD` are still refused).
- **UI gallery screenshots**: After editing `game/client/ui/`, run `shell('./ui-gallery.sh', cwd='game')`, inspect `game/build/ui_gallery/contact_sheet.png` directly via `client:view_file`, and link the contact sheet for the owner.
