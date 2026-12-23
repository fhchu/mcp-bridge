# Gemini Desktop vs. Antigravity (`agy`)

`mcp-bridge` gives **Gemini desktop** near-`agy` workflow parity across local repos **without spending `agy` quota**.

## Parity at a Glance

| Capability | Parity | How Gemini Desktop + `mcp-bridge` Handles It |
| --- | --- | --- |
| File & image I/O | Exact | Native Connected Folders (`client:*`) |
| Host dev tools (`git`, `gh`, compilers, linters, Docker, GUI apps) | Exact | `shell(action="run" \| "poll" \| "kill")` via unsandboxed macOS `Aqua` LaunchAgent with 10s async handoff (max 15s) |
| `PreToolUse` & `SessionStart` hooks (`.agents/hooks.json`) | Exact | Runs matching `PreToolUse` command hooks on `shell` and debounced `SessionStart` hooks once per resolved root |
| `.agents/` rules & skills loading | Near-exact | Inlines `.agents/AGENTS.md` (capped at 4 KB) + conditional rule/skill descriptions & `paths` once per turn per repo; pure Connected-Folder turns that never call `mcp-bridge` aren't covered |
| `Stop` hooks (turn-end checks) | Partial | No MCP turn-end hook; enforce hard invariants via `.githooks/pre-commit` or `pre-push` |
| Independent tool-using code reviewer | **Unbridgeable gap** | Review in main session or run external gates outside `mcp-bridge` |

## Gemini Desktop Runtime Invariants & Quirks

- **~20s MCP `CLIENT_TIMEOUT` tears down the stdio session:** Any `shell` call whose total wall time (stdio startup + `PreToolUse`/`SessionStart` hooks + `wait_seconds`) hits ~20s returns `CLIENT_TIMEOUT` and drops that turn's stdio MCP connection (`client.mcp_failed` on the next call). Keep `wait_seconds` at `10s` default (leaves ~6–10s headroom for first-call startup and hooks) and `SHELL_MAX_WAIT_SECONDS = 15` (safe for hook-free `poll` calls with ~5s margin).
- **Silent per-turn `@shell` attachment / disconnect visibility:** Gemini desktop spawns a fresh stdio process per turn and does not show a persistent status indicator when a local MCP server drops or isn't attached. On follow-up turns without an `@shell` mention (or after a timeout), `shell` can vanish from the turn's tool registry (`not-found`) until the user mentions `@shell` again; the model cannot re-attach an unattached MCP server on its own.
- **Fresh stdio process per turn, cached tool schemas:** Code edits to `mcp_bridge.py`, `hooks.py`, and `session.py` take effect on the next turn automatically; reconnect only when tool names or parameter schemas change. `mcp-bridge` is stateless across turns (`worktree=...` must be passed explicitly) and keeps `shell` background job handles turn-scoped.
- **Seatbelt sandbox on MCP subprocesses:** Gemini desktop blocks WindowServer/HIServices XPC and macOS Keychain inside MCP subprocesses, while `127.0.0.1` loopback TCP stays open. `gui_runner.py` + `./setup.sh` runs a token-authenticated `Aqua` LaunchAgent so `shell` executes unsandboxed with native Keychain, SSH agent, `gh` CLI, and GUI access.
- **Closed `stdin` (`fd 0`):** Subprocesses under Python 3.15 crash on startup if `fd 0` is closed, so subprocess calls pass `stdin=subprocess.DEVNULL` (or explicit `input=...`).
- **`client:run_command` is isolated:** Runs with a sandboxed `HOME` lacking host dev tools and `~/.gitconfig`.
- **Turn-1 deferred tool truncation:** `<available_deferred_tools>` shows only each tool's first sentence up to the first period `.` — keep first-line docstrings free of premature periods.

## Non-Goals & Guardrails

- **Never run `agy`:** Keep `_shell_invokes_agy` active so Gemini never burns `agy` quota.
- **Keep loopback auth (`127.0.0.1` + `GUI_RUNNER_TOKEN`):** Prevents arbitrary local processes or browser tabs from calling the LaunchAgent.
- **Keep `shell` wait caps safely below 20s (`10s` default, `15s` max):** Prevents slow builds, test suites, or Docker runs from hitting Gemini desktop's ~20s MCP `CLIENT_TIMEOUT` and tearing down the stdio session.
