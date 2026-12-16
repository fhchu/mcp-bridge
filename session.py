"""In-memory session state and environment/secret scrubbing."""

import os
import threading
from pathlib import Path
from typing import Callable

SECRET_ENV_KEYS = ("GH_TOKEN", "GITHUB_TOKEN")


def _load_mcp_env(mcp_dir: Path) -> dict[str, str]:
    env_file = mcp_dir / ".env"
    if not env_file.is_file():
        return {}
    loaded: dict[str, str] = {}
    for raw_line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip("\"'")
        if key in SECRET_ENV_KEYS and val:
            loaded[key] = val
    return loaded


def _mcp_env(mcp_dir: Path) -> tuple[dict[str, str], dict[str, str]]:
    env = os.environ.copy()
    path_parts = [p for p in env.get("PATH", "").split(":") if p]
    for b in ("/usr/local/bin", "/opt/homebrew/bin"):
        if b not in path_parts:
            path_parts.insert(0, b)
    env["PATH"] = ":".join(path_parts)
    if "SSL_CERT_FILE" not in env and os.path.isfile("/etc/ssl/cert.pem"):
        env["SSL_CERT_FILE"] = "/etc/ssl/cert.pem"
    secrets = _load_mcp_env(mcp_dir)
    env.update(secrets)
    scrub_secrets = dict(secrets)
    for key in SECRET_ENV_KEYS:
        val = env.get(key, "").strip()
        if val:
            scrub_secrets[key] = val
    return env, scrub_secrets


def _shell_env(mcp_dir: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Build subprocess environment for local/sandboxed commands, stripping GitHub tokens."""
    env, secrets = _mcp_env(mcp_dir)
    for key in SECRET_ENV_KEYS:
        env.pop(key, None)
    return env, secrets


def _scrub(text: str, secrets: dict[str, str]) -> str:
    for secret in secrets.values():
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return text


class SessionState:
    """Thread-safe in-memory session state for active worktree and once-per-session rules injection."""

    def __init__(
        self,
        repo_root_fn: Callable[[], Path],
        worktrees_dir_fn: Callable[[], Path],
    ) -> None:
        self._repo_root_fn = repo_root_fn
        self._worktrees_dir_fn = worktrees_dir_fn
        self._lock = threading.RLock()
        self._active_root: Path | None = None
        self._context_digest: str | None = None

    def active_repo_root(self) -> Path:
        with self._lock:
            if self._active_root and self._active_root.is_dir():
                return self._active_root
            return self._repo_root_fn()

    def set_active_repo_root(self, path: Path) -> None:
        repo_root = self._repo_root_fn()
        worktrees_dir = self._worktrees_dir_fn()
        resolved = path.resolve()
        if resolved != repo_root and not resolved.is_relative_to(worktrees_dir):
            raise ValueError("Active root must be REPO_ROOT or inside .claude/worktrees")
        with self._lock:
            self._active_root = resolved

    def reset_sent_rules(self) -> None:
        with self._lock:
            self._context_digest = None

    def claim_context_digest(self, digest: str) -> bool:
        """Return True if digest has not been sent yet in this session (and record it)."""
        with self._lock:
            if self._context_digest == digest:
                return False
            self._context_digest = digest
            return True
