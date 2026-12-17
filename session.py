"""Environment loading, git HTTPS token auth, secret scrubbing, and shared text/ref helpers."""

import base64
import os
import re
from pathlib import Path

SECRET_ENV_KEYS = ("GH_TOKEN", "GITHUB_TOKEN", "GUI_RUNNER_TOKEN")
CONFIG_ENV_KEYS = ("REPO_ROOT", "MCP_REPOS_DIRS", "GUI_RUNNER_PORT")

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _truncate_text(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    marker = "\n...[truncated]...\n"
    if max_chars <= len(marker):
        return text[:max_chars]
    budget = max_chars - len(marker)
    head = budget // 2 - 1_000 if budget > 2_000 else budget // 2
    tail = budget - head
    if tail <= 0:
        return text[:head] + marker
    return text[:head] + marker + text[-tail:]


def _validate_ref(value: str, label: str = "ref", *, disallow_main: bool = False) -> str:
    cleaned = value.strip()
    if (
        not cleaned
        or cleaned.startswith("-")
        or cleaned.startswith("/")
        or cleaned.endswith("/")
        or cleaned.startswith(".")
        or cleaned.endswith(".lock")
        or "//" in cleaned
        or not re.fullmatch(r"[A-Za-z0-9_./-]+", cleaned)
        or ".." in cleaned
    ):
        raise ValueError(f"Invalid {label}: {value}")
    normalized = cleaned[len("refs/heads/") :] if cleaned.startswith("refs/heads/") else cleaned
    if disallow_main and normalized in {"main", "master", "HEAD"}:
        raise ValueError(f"Invalid {label}: {value}")
    return cleaned


def _parse_dotenv(mcp_dir: Path, allowed_keys: tuple[str, ...]) -> dict[str, str]:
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
        if key in allowed_keys and val:
            loaded[key] = val
    return loaded


def _load_mcp_env(mcp_dir: Path) -> dict[str, str]:
    return _parse_dotenv(mcp_dir, SECRET_ENV_KEYS)


def _load_mcp_config(mcp_dir: Path) -> dict[str, str]:
    return _parse_dotenv(mcp_dir, CONFIG_ENV_KEYS)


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
    """Build subprocess environment for local shell commands, stripping GitHub tokens."""
    env, secrets = _mcp_env(mcp_dir)
    for key in SECRET_ENV_KEYS:
        env.pop(key, None)
    return env, secrets


def _git_auth_env(mcp_dir: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Build subprocess env for git network commands using GH_TOKEN for https://github.com/."""
    env, secrets = _mcp_env(mcp_dir)
    env["GIT_TERMINAL_PROMPT"] = "0"
    token = (env.get("GH_TOKEN") or env.get("GITHUB_TOKEN") or "").strip()
    if token:
        b64 = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
        secrets["_GH_BASIC_AUTH_B64"] = b64
        try:
            idx = int(env.get("GIT_CONFIG_COUNT", "0"))
        except ValueError:
            idx = 0
        env[f"GIT_CONFIG_KEY_{idx}"] = "http.https://github.com/.extraHeader"
        env[f"GIT_CONFIG_VALUE_{idx}"] = f"Authorization: Basic {b64}"
        env["GIT_CONFIG_COUNT"] = str(idx + 1)
    return env, secrets


def _scrub(text: str, secrets: dict[str, str]) -> str:
    for secret in secrets.values():
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return text
