"""Environment loading, git HTTPS token auth, secret scrubbing, and shared text/ref helpers."""

import base64
import datetime
import functools
import json
import os
import re
import subprocess
from pathlib import Path

SECRET_ENV_KEYS = ("GH_TOKEN", "GITHUB_TOKEN", "GUI_RUNNER_TOKEN")
CONFIG_ENV_KEYS = ("REPO_ROOT", "MCP_REPOS_DIRS", "GUI_RUNNER_PORT", "GUI_RUNNER_SCRIPTS", "MCP_AUDIT_LOG")

_AUDIT_LOG_MAX_BYTES = 2 * 1024 * 1024
_DEFAULT_AUDIT_LOG = Path(os.environ.get("TMPDIR", "/tmp")) / "mcp-bridge-logs" / "audit.jsonl"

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
        b64 = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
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


def _audit_log_path(mcp_dir: Path) -> Path | None:
    raw = os.environ.get("MCP_AUDIT_LOG", "").strip() or _load_mcp_config(mcp_dir).get("MCP_AUDIT_LOG", "").strip()
    if raw.lower() in {"0", "false", "off", "none"}:
        return None
    if raw:
        return Path(raw).expanduser().resolve()
    return _DEFAULT_AUDIT_LOG


def _append_audit_log(
    mcp_dir: Path,
    *,
    tool: str,
    action: str,
    repo: str,
    worktree: str = "",
    summary: str = "",
    rules_injected: bool = False,
    ok: bool = True,
) -> None:
    """Append one scrubbed JSONL audit record (best-effort; never raises on I/O errors)."""
    log_path = _audit_log_path(mcp_dir)
    if log_path is None:
        return
    try:
        _, secrets = _mcp_env(mcp_dir)
        clean_summary = _scrub(summary, secrets).replace("\n", " ")[:200]
        record = {
            "ts": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "tool": tool,
            "action": action,
            "repo": _scrub(repo, secrets),
            "worktree": worktree,
            "summary": clean_summary,
            "rules_injected": rules_injected,
            "ok": ok,
        }
        line = json.dumps(record, ensure_ascii=False) + "\n"
        log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if log_path.is_file() and log_path.stat().st_size >= _AUDIT_LOG_MAX_BYTES:
            tail = log_path.read_bytes()[-(_AUDIT_LOG_MAX_BYTES // 2) :]
            nl = tail.find(b"\n")
            trimmed = tail[nl + 1 :] if nl != -1 else tail
            fd_trim = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd_trim, "wb") as fh_trim:
                fh_trim.write(trimmed)
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass
