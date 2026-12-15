# mcp-bridge

Guardrailed local stdio MCP server (`party_quest_mcp.py`) for working on `party-quest` from MCP-capable chat clients (such as the Gemini desktop app). It replicates the repo's agent workflow: injecting `.agents/AGENTS.md` and `always_on` rules, auto-injecting path-matched conditional `.agents/rules/*.md` when files are read or edited, running fast inline static diagnostics on `write_file`/`edit_file`, providing a sandboxed async `shell` (`shell` + `shell_job`), enforcing `.agents/hooks/before-bash.py` and `.agents/hooks/ui-shots-on-stop.py`, managing git worktrees, and interacting with GitHub PRs and stacks via Python OpenSSL REST calls (avoiding `gh` CLI macOS Keychain TLS failures in sandboxed subprocesses).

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

- **Always commit and push**: Whenever editing `mcp-bridge`, always commit (`git_commit(repo="mcp-bridge", ...)`) and push (`git_push(repo="mcp-bridge")`) once tests pass.
- **UI gallery screenshots**: `read_file` returns standard MCP `ImageContent` for PNG/JPEG/WebP/GIF files, stages a readable copy under `/tmp/party_quest_mcp_images/` (`STAGED_IMAGE=...`), and logs the read event for `ui-shots-on-stop.py`. Because Gemini desktop strips MCP `ImageContent` blocks, the agent can copy `STAGED_IMAGE` into `$GEMINI_WORKSPACE_DIR` and inspect it natively via `client:view_file` (in addition to linking the contact sheet for the owner).

