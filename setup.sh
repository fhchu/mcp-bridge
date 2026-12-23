#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_PY="$SCRIPT_DIR/.venv/bin/python"
ENV_FILE="$SCRIPT_DIR/.env"
LABEL="com.mcp-bridge.gui-runner"
PLIST_DIR="$HOME/Library/LaunchAgents"
PLIST_PATH="$PLIST_DIR/${LABEL}.plist"
LOG_DIR="$HOME/Library/Logs"
LOG_PATH="$LOG_DIR/mcp-bridge-gui-runner.log"
UID_NUM="$(id -u)"

if [ "${1:-}" = "--uninstall" ]; then
  if [ "$(uname -s)" = "Darwin" ]; then
    launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
    rm -f "$PLIST_PATH"
    echo "Unloaded and removed $PLIST_PATH."
  fi
  exit 0
fi

if [ "$(uname -s)" != "Darwin" ]; then
  echo "setup.sh requires macOS (LaunchAgent Aqua session)." >&2
  exit 1
fi

if [ ! -x "$VENV_PY" ]; then
  echo "Creating virtual environment in $SCRIPT_DIR/.venv..."
  python3 -m venv "$SCRIPT_DIR/.venv"
fi

echo "Installing mcp-bridge dependencies..."
"$SCRIPT_DIR/.venv/bin/pip" install -q -e "${SCRIPT_DIR}[dev]"

echo "Configuring repo git hooks (.githooks)..."
git -C "$SCRIPT_DIR" config core.hooksPath .githooks

if [ ! -f "$ENV_FILE" ]; then
  if [ -f "$SCRIPT_DIR/.env.example" ]; then
    cp "$SCRIPT_DIR/.env.example" "$ENV_FILE"
  else
    touch "$ENV_FILE"
  fi
fi

if ! grep -Eq '^GUI_RUNNER_TOKEN=[^[:space:]]+' "$ENV_FILE"; then
  TOKEN="$("$VENV_PY" -c 'import secrets; print(secrets.token_hex(32))')"
  printf '\n# Local loopback auth token for com.mcp-bridge.gui-runner (never commit)\nGUI_RUNNER_TOKEN=%s\n' "$TOKEN" >> "$ENV_FILE"
  echo "Generated GUI_RUNNER_TOKEN in $ENV_FILE."
else
  echo "Keeping existing GUI_RUNNER_TOKEN in $ENV_FILE."
fi
chmod 600 "$ENV_FILE"

PORT="$("$VENV_PY" -c 'import sys; sys.path.insert(0, sys.argv[1]); import gui_runner; print(gui_runner._gui_runner_port())' "$SCRIPT_DIR")"

mkdir -p "$PLIST_DIR" "$LOG_DIR"

"$VENV_PY" - "$PLIST_PATH" "$LABEL" "$VENV_PY" "$SCRIPT_DIR" "$LOG_PATH" <<'PY'
import plistlib
import sys
from pathlib import Path

plist_path, label, venv_py, script_dir, log_path = sys.argv[1:6]
data = {
    "Label": label,
    "ProgramArguments": [venv_py, str(Path(script_dir) / "gui_runner.py")],
    "WorkingDirectory": script_dir,
    "RunAtLoad": True,
    "KeepAlive": True,
    "LimitLoadToSessionType": "Aqua",
    "StandardOutPath": log_path,
    "StandardErrorPath": log_path,
}
with open(plist_path, "wb") as fh:
    plistlib.dump(data, fh, sort_keys=False)
PY

launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
for _ in $(seq 1 25); do
  if ! launchctl print "gui/${UID_NUM}/${LABEL}" >/dev/null 2>&1; then
    break
  fi
  sleep 0.2
done
launchctl enable "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
if ! launchctl bootstrap "gui/${UID_NUM}" "$PLIST_PATH"; then
  sleep 1
  launchctl bootstrap "gui/${UID_NUM}" "$PLIST_PATH"
fi

HEALTH_OK=0
for _ in 1 2 3 4 5 6 7 8 9 10; do
  if "$VENV_PY" - "$SCRIPT_DIR" "$PORT" <<'PY'
import json
import sys
import urllib.error
import urllib.request

sys.path.insert(0, sys.argv[1])
import gui_runner

port = int(sys.argv[2])
token = gui_runner._gui_runner_token()
url = f"http://{gui_runner.DEFAULT_GUI_RUNNER_HOST}:{port}/health"
req = urllib.request.Request(url, headers={gui_runner.TOKEN_HEADER: token})
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    with opener.open(req, timeout=1) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        if not data.get("ok"):
            raise SystemExit(1)
except (urllib.error.URLError, OSError, ValueError):
    raise SystemExit(1)
PY
  then
    HEALTH_OK=1
    break
  fi
  sleep 0.5
done

if [ "$HEALTH_OK" -ne 1 ]; then
  echo "LaunchAgent loaded, but health check failed on loopback port ${PORT}." >&2
  echo "Check logs at: $LOG_PATH" >&2
  exit 1
fi

LAUNCH_CMD="$VENV_PY $SCRIPT_DIR/mcp_bridge.py"
COPIED_NOTE=""
if command -v pbcopy >/dev/null 2>&1; then
  printf '%s' "$LAUNCH_CMD" | pbcopy
  COPIED_NOTE=" (copied to clipboard)"
fi

cat <<EOF

Setup complete!
  LaunchAgent: ${LABEL} on 127.0.0.1:${PORT} (logs: ${LOG_PATH})

Next, connect (or reconnect) mcp-bridge in Gemini desktop:
  Command$COPIED_NOTE:
    $LAUNCH_CMD
  Permissions: Check "Always allow" for shell

To unload the LaunchAgent later:
  ${SCRIPT_DIR}/setup.sh --uninstall
EOF
