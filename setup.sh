#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_PY="$SCRIPT_DIR/.venv/bin/python"
ENV_FILE="$SCRIPT_DIR/.env"

if [ ! -x "$VENV_PY" ]; then
  echo "Creating virtual environment in $SCRIPT_DIR/.venv..."
  python3 -m venv "$SCRIPT_DIR/.venv"
fi

echo "Installing mcp-bridge dependencies..."
"$SCRIPT_DIR/.venv/bin/pip" install -q -e "$SCRIPT_DIR"

echo "Configuring repo git hooks (.githooks)..."
git -C "$SCRIPT_DIR" config core.hooksPath .githooks

if [ ! -f "$ENV_FILE" ]; then
  cat > "$ENV_FILE" <<'EOF'
# GitHub Personal Access Token (never commit this file)
GH_TOKEN=

# Optional: default repo path when repo="" (defaults to ~/Documents)
# REPO_ROOT=~/Documents/my-repo
EOF
  chmod 600 "$ENV_FILE"
  echo "Created $ENV_FILE — add your GitHub PAT to GH_TOKEN= before using PR/git tools."
elif ! grep -Eq '^(GH_TOKEN|GITHUB_TOKEN)=[^[:space:]]+' "$ENV_FILE"; then
  echo "Note: $ENV_FILE exists, but GH_TOKEN appears empty. Add your GitHub PAT before using PR/git tools."
else
  echo "Found existing $ENV_FILE (left untouched)."
fi

LAUNCH_CMD="$VENV_PY $SCRIPT_DIR/mcp_bridge.py"
COPIED_NOTE=""
if command -v pbcopy >/dev/null 2>&1; then
  printf '%s' "$LAUNCH_CMD" | pbcopy
  COPIED_NOTE=" (copied to clipboard)"
fi

cat <<EOF

Setup complete! Next, connect mcp-bridge in Gemini desktop:

  Command$COPIED_NOTE:
    $LAUNCH_CMD
  Permissions: Check "Always allow" for all 5 tools (shell, git, worktree, pr, review)
EOF
