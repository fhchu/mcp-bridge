"""Environment loading, secret scrubbing, and shared text/git helpers."""

import functools
import os
import re
import subprocess
from pathlib import Path

SECRET_ENV_KEYS = ("GUI_RUNNER_TOKEN",)
CONFIG_ENV_KEYS = ("REPO_ROOT", "MCP_REPOS_DIRS", "GUI_RUNNER_PORT")

_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_ESC_RE = re.compile(r"\x1b[@-Z\\-_]")


def _strip_ansi(text: str) -> str:
    cleaned = _ANSI_OSC_RE.sub("", text)
    cleaned = _ANSI_CSI_RE.sub("", cleaned)
    cleaned = _ANSI_ESC_RE.sub("", cleaned)
    if "\r" not in cleaned:
        return cleaned
    cleaned = cleaned.replace("\r\n", "\n")
    lines: list[str] = []
    for line in cleaned.split("\n"):
        if "\r" in line:
            parts = [p for p in line.split("\r") if p]
            lines.append(parts[-1] if parts else "")
        else:
            lines.append(line)
    return "\n".join(lines)


def _truncate_text(text: str, max_chars: int, *, tail_ratio: float = 0.8) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    marker = "\n...[truncated]...\n"
    if max_chars <= len(marker):
        return text[:max_chars]
    budget = max_chars - len(marker)
    clamped_ratio = max(0.0, min(1.0, tail_ratio))
    head = int(budget * (1.0 - clamped_ratio))
    tail = budget - head
    if tail <= 0:
        return text[:head] + marker
    if head <= 0:
        return marker + text[-tail:]
    return text[:head] + marker + text[-tail:]


@functools.lru_cache(maxsize=16)
def _read_dotenv_cached(env_file_str: str, mtime_ns: int, size: int) -> dict[str, str]:
    loaded: dict[str, str] = {}
    for raw_line in Path(env_file_str).read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip("\"'")
        if key and val:
            loaded[key] = val
    return loaded


def _parse_dotenv(mcp_dir: Path, allowed_keys: tuple[str, ...]) -> dict[str, str]:
    env_file = mcp_dir / ".env"
    try:
        st = env_file.stat()
    except OSError:
        return {}
    if not env_file.is_file():
        return {}
    all_vals = _read_dotenv_cached(str(env_file.resolve()), st.st_mtime_ns, st.st_size)
    return {k: v for k, v in all_vals.items() if k in allowed_keys}


def _git_toplevel(path: Path) -> Path | None:
    """Return the git worktree toplevel for `path`, or None if it is not inside a git repo."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            shell=False,
        )
    except OSError:
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return Path(proc.stdout.strip()).resolve()


def _load_mcp_env(mcp_dir: Path) -> dict[str, str]:
    return _parse_dotenv(mcp_dir, SECRET_ENV_KEYS)


def _load_mcp_config(mcp_dir: Path) -> dict[str, str]:
    return _parse_dotenv(mcp_dir, CONFIG_ENV_KEYS)


def _mcp_env(mcp_dir: Path) -> tuple[dict[str, str], dict[str, str]]:
    env = os.environ.copy()
    path_parts = [p for p in env.get("PATH", "").split(":") if p]
    home = Path.home()
    for extra in (
        "/usr/sbin",
        "/sbin",
        "/usr/bin",
        "/bin",
        str(home / ".local/bin"),
        str(home / "bin"),
        "/usr/local/bin",
        "/opt/homebrew/bin",
    ):
        if extra not in path_parts:
            path_parts.append(extra)
    priority = ["/opt/homebrew/bin", "/usr/local/bin", str(home / ".local/bin"), str(home / "bin")]
    env["PATH"] = ":".join([p for p in priority if p in path_parts] + [p for p in path_parts if p not in priority])
    secrets = _load_mcp_env(mcp_dir)
    env.update(secrets)
    scrub_secrets = dict(secrets)
    for key in SECRET_ENV_KEYS:
        val = env.get(key, "").strip()
        if val:
            scrub_secrets[key] = val
    return env, scrub_secrets


def _shell_env(mcp_dir: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Build subprocess environment for local shell commands, stripping bridge tokens."""
    env, secrets = _mcp_env(mcp_dir)
    for key in SECRET_ENV_KEYS:
        env.pop(key, None)
    return env, secrets


def _scrub(text: str, secrets: dict[str, str]) -> str:
    for secret in secrets.values():
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return text
