# mcp-bridge

Guardrailed local stdio MCP server (`party_quest_mcp.py`) for working on `party-quest` from MCP-capable chat clients (such as the Gemini desktop app). It replicates the repo's agent workflow: injecting `.agents/AGENTS.md` and `always_on` rules, auto-injecting path-matched conditional `.agents/rules/*.md` when files are read or edited, running fast inline static diagnostics on `write_file`/`edit_file`, providing a sandboxed async `shell` (`shell` + `shell_job`), enforcing `.agents/hooks/no-pkill.py`, `.githooks/` (`pre-commit`/`pre-push`, with `.agents/hooks/before-bash.py` fallback for older worktrees), and `.agents/hooks/ui-shots-on-stop.py`, managing git worktrees, and interacting with GitHub PRs and stacks via Python OpenSSL REST calls (avoiding `gh` CLI macOS Keychain TLS failures in sandboxed subprocesses).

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
- `EXTRA_ROOTS`: Optional colon-separated extra directories accessible to file tools (`mcp-bridge` itself is always included).
- `MCP_SESSION_ID`: Optional session identifier to isolate active worktree and turn-log state under `/tmp/party_quest_mcp_<id>` across concurrent clients. When unset, state is scoped by parent PID (`ppid-<ppid>`).
- `MCP_IN_MEMORY_STATE`: Set to `1` to keep active worktree and turn-log state purely in memory (useful for clients that keep a single persistent stdio server process per session).
- `MCP_DISABLE_SANDBOX`: Set to `1` to disable macOS `sandbox-exec` wrapping around `shell` commands (enabled by default on macOS; blocks outbound non-localhost network, writes outside the active repo/tmp/caches, and reads of `~/.ssh`, `~/.aws`, Keychains, and `mcp-bridge/.env`).
- `MCP_IMAGE_STAGE_DIR`: Optional directory where `read_file` stages image copies (`STAGED_IMAGE=...`), defaulting to `/tmp/party_quest_mcp_images`. Point this inside a Gemini connected folder so `client:view_file` can inspect staged screenshots directly without a `client:run_command` copy step.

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
- **UI gallery screenshots**: `read_file` returns standard MCP `ImageContent` for PNG/JPEG/WebP/GIF files, stages a readable copy under `MCP_IMAGE_STAGE_DIR` (default `/tmp/party_quest_mcp_images/`, reported as `STAGED_IMAGE=...`), and logs the read event for `ui-shots-on-stop.py`. Because Gemini desktop strips MCP `ImageContent` blocks, set `MCP_IMAGE_STAGE_DIR` inside a connected folder to open `STAGED_IMAGE` directly via `client:view_file` (or copy it into `$GEMINI_WORKSPACE_DIR` via `client:run_command`), and still link the contact sheet for the owner.

