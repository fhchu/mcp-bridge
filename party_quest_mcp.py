#!/usr/bin/env python3
"""Guardrailed local stdio MCP server for party-quest."""

import base64
import contextlib
import fcntl
import functools
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Literal

from mcp.server.mcpserver import MCPServer
from mcp_types import ImageContent, TextContent

REPO_ROOT = Path(os.environ.get("REPO_ROOT", Path.home() / "Documents/party-quest")).resolve()
MCP_DIR = Path(__file__).resolve().parent
WORKTREES_DIR = (REPO_ROOT / ".claude/worktrees").resolve()
EXTRA_ROOTS = [
    MCP_DIR,
    *(Path(p).expanduser().resolve() for p in os.environ.get("EXTRA_ROOTS", "").split(":") if p.strip()),
]

BLOCKED_PREFIXES = (".git",)
BLOCKED_WRITE_PREFIXES: tuple[str, ...] = ()
BLOCKED_NAMES = {".env", "build.env"}
BLOCKED_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".secret")
IMAGE_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
BINARY_IMAGE_SUFFIXES = set(IMAGE_MIME_TYPES)
SECRET_ENV_KEYS = ("GH_TOKEN", "GITHUB_TOKEN")
MAX_READ_BYTES = 2_000_000
MAX_IMAGE_BYTES = 10_000_000

STATE_DIR_PREFIX = "party_quest_mcp_"
PPID_STALE_TTL_SECONDS = 24 * 60 * 60
NAMED_STALE_TTL_SECONDS = 7 * 24 * 60 * 60

# Per-server-process cache of (active_root, rules_digest) so each MCP session
# receives repo rules once per active root without cross-session TTL leaks.
_SENT_CONTEXT_KEY: tuple[str, str] | None = None


def _atomic_write_text(path: Path, text: str) -> None:
    """Write text atomically via a same-directory temp file + os.replace()."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = Path(f.name)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def _pid_is_dead(pid: int) -> bool:
    if pid <= 0:
        return True
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False


class SessionState:
    """Thread- and process-safe session state for active worktree and turn IDs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._mem_active_root: Path | None = None
        self._mem_turn_ids: dict[str, str] = {}

    def use_in_memory(self) -> bool:
        return os.environ.get("MCP_IN_MEMORY_STATE", "").strip() == "1"

    def state_dir(self) -> Path:
        raw = os.environ.get("MCP_SESSION_ID", "").strip()
        if raw:
            scope = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw) or "default"
        else:
            scope = f"ppid-{os.getppid()}"
        return Path(tempfile.gettempdir()) / f"{STATE_DIR_PREFIX}{scope}"

    def active_worktree_file(self) -> Path:
        return self.state_dir() / "active_worktree"

    def _root_key(self, root: Path | None) -> str:
        target = root.resolve() if root is not None else self.active_repo_root()
        return str(target)

    def turn_id_file(self, root: Path | None = None) -> Path:
        key = self._root_key(root)
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
        return self.state_dir() / f"turn_id_{digest}"

    @contextlib.contextmanager
    def locked(self):
        with self._lock:
            if self.use_in_memory():
                yield
                return
            sdir = self.state_dir()
            sdir.mkdir(mode=0o700, parents=True, exist_ok=True)
            lock_path = sdir / ".lock"
            with lock_path.open("a+", encoding="utf-8") as lock_file:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def active_repo_root(self) -> Path:
        if self.use_in_memory():
            with self._lock:
                if self._mem_active_root and self._mem_active_root.is_dir():
                    return self._mem_active_root
                return REPO_ROOT
        try:
            wt_file = self.active_worktree_file()
            if wt_file.is_file():
                raw = wt_file.read_text(encoding="utf-8").strip()
                if raw:
                    saved = Path(raw).resolve()
                    if saved.is_dir() and (saved == REPO_ROOT or saved.is_relative_to(WORKTREES_DIR)):
                        return saved
        except OSError:
            pass
        return REPO_ROOT

    def set_active_repo_root(self, path: Path) -> None:
        resolved = path.resolve()
        if resolved != REPO_ROOT and not resolved.is_relative_to(WORKTREES_DIR):
            raise ValueError("Active root must be REPO_ROOT or inside .claude/worktrees")
        with self.locked():
            if self.use_in_memory():
                self._mem_active_root = resolved
                return
            _atomic_write_text(self.active_worktree_file(), str(resolved))

    def _get_turn_id_unlocked(self, root: Path | None = None) -> tuple[str, bool]:
        key = str(root.resolve()) if root is not None else str(self._active_repo_root_unlocked())
        if self.use_in_memory():
            existing = self._mem_turn_ids.get(key)
            if existing:
                return existing, False
            new_id = f"mcp-{uuid.uuid4().hex[:12]}"
            self._mem_turn_ids[key] = new_id
            return new_id, True
        try:
            digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
            tid_file = self.state_dir() / f"turn_id_{digest}"
            if tid_file.is_file():
                saved = tid_file.read_text(encoding="utf-8").strip()
                if saved:
                    return saved, False
            new_id = f"mcp-{uuid.uuid4().hex[:12]}"
            _atomic_write_text(tid_file, new_id)
            return new_id, True
        except OSError:
            return "mcp-fallback", True

    def _active_repo_root_unlocked(self) -> Path:
        if self.use_in_memory():
            if self._mem_active_root and self._mem_active_root.is_dir():
                return self._mem_active_root
            return REPO_ROOT
        try:
            wt_file = self.active_worktree_file()
            if wt_file.is_file():
                raw = wt_file.read_text(encoding="utf-8").strip()
                if raw:
                    saved = Path(raw).resolve()
                    if saved.is_dir() and (saved == REPO_ROOT or saved.is_relative_to(WORKTREES_DIR)):
                        return saved
        except OSError:
            pass
        return REPO_ROOT

    def get_turn_id(self, root: Path | None = None) -> tuple[str, bool]:
        with self.locked():
            return self._get_turn_id_unlocked(root=root)

    def peek_turn_id(self, root: Path | None = None) -> str | None:
        with self.locked():
            key = str(root.resolve()) if root is not None else str(self._active_repo_root_unlocked())
            if self.use_in_memory():
                return self._mem_turn_ids.get(key)
            try:
                digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
                tid_file = self.state_dir() / f"turn_id_{digest}"
                if tid_file.is_file():
                    saved = tid_file.read_text(encoding="utf-8").strip()
                    return saved or None
            except OSError:
                pass
            return None

    def reset_turn_id(self, root: Path | None = None) -> None:
        with self.locked():
            key = str(root.resolve()) if root is not None else str(self._active_repo_root_unlocked())
            if self.use_in_memory():
                self._mem_turn_ids.pop(key, None)
                return
            try:
                digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
                (self.state_dir() / f"turn_id_{digest}").unlink(missing_ok=True)
            except OSError:
                pass


_STATE = SessionState()


def _use_in_memory_state() -> bool:
    return _STATE.use_in_memory()


def _state_dir() -> Path:
    return _STATE.state_dir()


def _active_worktree_file() -> Path:
    return _STATE.active_worktree_file()


def _turn_id_file(root: Path | None = None) -> Path:
    return _STATE.turn_id_file(root=root)


def _active_repo_root() -> Path:
    return _STATE.active_repo_root()


def _set_active_repo_root(path: Path) -> None:
    _STATE.set_active_repo_root(path)


def _get_turn_id(root: Path | None = None) -> tuple[str, bool]:
    return _STATE.get_turn_id(root=root)


def _reset_turn_id(root: Path | None = None) -> None:
    _STATE.reset_turn_id(root=root)


def _cleanup_stale_state_dirs(
    base_dir: Path | None = None,
    *,
    ppid_ttl_seconds: float = PPID_STALE_TTL_SECONDS,
    named_ttl_seconds: float = NAMED_STALE_TTL_SECONDS,
) -> int:
    """Remove orphaned party_quest_mcp_* state directories in tempdir.

    Returns the number of directories removed.
    """
    tmp_root = base_dir if base_dir is not None else Path(tempfile.gettempdir())
    own_dir = _STATE.state_dir().resolve()
    now = time.time()
    removed = 0
    try:
        entries = list(tmp_root.glob(f"{STATE_DIR_PREFIX}*"))
    except OSError:
        return 0
    for entry in entries:
        try:
            if not entry.is_dir() or entry.is_symlink() or entry.resolve() == own_dir:
                continue
            latest_mtime = entry.stat().st_mtime
            for child in entry.iterdir():
                try:
                    latest_mtime = max(latest_mtime, child.stat().st_mtime)
                except OSError:
                    pass
            age = now - latest_mtime
            suffix = entry.name[len(STATE_DIR_PREFIX):]
            m = re.fullmatch(r"(?:ppid|pid)-(\d+)", suffix)
            if m:
                if _pid_is_dead(int(m.group(1))) and age >= ppid_ttl_seconds:
                    shutil.rmtree(entry, ignore_errors=True)
                    removed += 1
            elif age >= named_ttl_seconds:
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


def _parse_frontmatter(text: str) -> dict[str, str]:
    m = re.match(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", text, flags=re.DOTALL)
    if not m:
        return {}
    meta: dict[str, str] = {}
    for line in m.group(1).splitlines():
        km = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.+?)\s*$", line)
        if km:
            val = km.group(2).strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            meta[km.group(1)] = val
    return meta


def _load_always_on_context(root: Path | None = None) -> str:
    target_root = root if root is not None else _active_repo_root()
    sections: list[str] = []
    agents_md = target_root / ".agents/AGENTS.md"
    if agents_md.is_file():
        sections.append(
            f"## .agents/AGENTS.md\n{agents_md.read_text(encoding='utf-8', errors='replace').strip()}"
        )

    rules_dir = target_root / ".agents/rules"
    other_rules: list[str] = []
    if rules_dir.is_dir():
        for rule_file in sorted(rules_dir.glob("*.md")):
            text = rule_file.read_text(encoding="utf-8", errors="replace").strip()
            rel = rule_file.relative_to(target_root).as_posix()
            meta = _parse_frontmatter(text)
            if meta.get("trigger") == "always_on":
                sections.append(f"## {rel}\n{text}")
            else:
                desc = meta.get("description", "")
                other_rules.append(f"- {rel}: {desc}" if desc else f"- {rel}")

    skills_dir = target_root / ".agents/skills"
    skill_entries: list[str] = []
    if skills_dir.is_dir():
        for skill_file in sorted(skills_dir.glob("*/SKILL.md")):
            text = skill_file.read_text(encoding="utf-8", errors="replace").strip()
            rel = skill_file.relative_to(target_root).as_posix()
            meta = _parse_frontmatter(text)
            desc = meta.get("description", "")
            skill_entries.append(f"- {rel}: {desc}" if desc else f"- {rel}")

    if not sections:
        return ""

    if other_rules:
        sections.append(
            "## Other conditional rules (read via read_file when relevant)\n"
            + "\n".join(other_rules)
        )

    if skill_entries:
        sections.append(
            "## Repo skills (read via read_file when relevant)\n"
            + "\n".join(skill_entries)
        )

    sections.append(
        "## MCP notes\n"
        "- Format clickable file links as bare Markdown `[path](file:///abs/path)` "
        "(never wrapped in backticks).\n"
        "- Before `create_pr` (or pushing to a branch with an open PR), call `review(action='context', ...)`, "
        "delegate the review to an independent `invoke_subagent` (role `Code Reviewer`) using the "
        "returned instructions and context, and record its exact report via `review(action='record', ...)` "
        "(never self-review, and never invoke `review.py` or `agy`).\n"
        "- After editing `game/client/ui/`, run `run_tests(suite='ui_gallery')` and call "
        "`read_file('game/build/ui_gallery/contact_sheet.png')` to satisfy `ui-shots-on-stop.py`. "
        "The Gemini desktop client strips `ImageContent` blocks, so link the contact sheet for the owner to inspect."
    )

    return "<party_quest_repo_rules>\n" + "\n\n".join(sections) + "\n</party_quest_repo_rules>\n\n"


def _maybe_prepend_context(result: str, root: Path | None = None) -> str:
    global _SENT_CONTEXT_KEY
    target_root = root if root is not None else _active_repo_root()
    ctx = _load_always_on_context(target_root)
    if not ctx:
        return result
    key = (str(target_root), hashlib.sha256(ctx.encode("utf-8")).hexdigest())
    with _STATE._lock:
        if _SENT_CONTEXT_KEY == key:
            return result
        _SENT_CONTEXT_KEY = key
    return ctx + result


def _prepend_context_for(result: str, root: Path, worktree: str) -> str:
    if worktree.strip():
        return _maybe_prepend_context(result, root=root)
    return _maybe_prepend_context(result)


def _with_repo_context(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return _maybe_prepend_context(fn(*args, **kwargs))
    return wrapper


def _check_blocked_path(rel: Path, suffix: str, *, for_write: bool = False) -> str | None:
    parts = rel.parts
    rel_str = rel.as_posix()
    for prefix in BLOCKED_PREFIXES:
        if rel_str == prefix or rel_str.startswith(prefix + "/"):
            return f"Access blocked for {prefix}"
    if for_write:
        for prefix in BLOCKED_WRITE_PREFIXES:
            if rel_str == prefix or rel_str.startswith(prefix + "/"):
                return f"Write access blocked for {prefix}"
    if any(part.startswith(".env") or part in BLOCKED_NAMES for part in parts):
        return "Access blocked for env/secret file"
    if suffix.lower() in BLOCKED_SUFFIXES:
        return "Access blocked for key/cert file"
    return None


def _safe_path(rel_path: str, for_write: bool = False, root: Path | None = None) -> Path:
    active_root = root if root is not None else _active_repo_root()
    allowed_roots = list(dict.fromkeys([active_root, REPO_ROOT, *EXTRA_ROOTS]))
    raw = Path(rel_path).expanduser()
    p = (raw if raw.is_absolute() else active_root / raw).resolve()
    matched_root = next((r for r in allowed_roots if p.is_relative_to(r)), None)
    if matched_root is None:
        raise ValueError("Path escapes ALLOWED_ROOTS")
    rel = p.relative_to(matched_root)
    reason = _check_blocked_path(rel, p.suffix, for_write=for_write)
    if reason:
        raise ValueError(reason)
    if for_write and p in allowed_roots:
        raise ValueError("Cannot overwrite a root directory")
    return p


def _load_mcp_env() -> dict[str, str]:
    env_file = MCP_DIR / ".env"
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


def _mcp_env() -> tuple[dict[str, str], dict[str, str]]:
    env = os.environ.copy()
    path_parts = [p for p in env.get("PATH", "").split(":") if p]
    for b in ("/usr/local/bin", "/opt/homebrew/bin"):
        if b not in path_parts:
            path_parts.insert(0, b)
    env["PATH"] = ":".join(path_parts)
    if "SSL_CERT_FILE" not in env and os.path.isfile("/etc/ssl/cert.pem"):
        env["SSL_CERT_FILE"] = "/etc/ssl/cert.pem"
    secrets = _load_mcp_env()
    env.update(secrets)
    scrub_secrets = dict(secrets)
    for key in SECRET_ENV_KEYS:
        val = env.get(key, "").strip()
        if val:
            scrub_secrets[key] = val
    return env, scrub_secrets


def _scrub(text: str, secrets: dict[str, str]) -> str:
    for secret in secrets.values():
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return text


def _github_repo_slug(cwd: Path) -> str | None:
    """Return 'owner/repo' parsed from origin remote URL, or None."""
    proc = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=cwd,
        capture_output=True,
        text=True,
        shell=False,
    )
    if proc.returncode != 0:
        return None
    url = proc.stdout.strip()
    m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?$", url)
    return m.group(1) if m else None


def _ssl_context() -> ssl.SSLContext:
    cafile = "/etc/ssl/cert.pem" if os.path.isfile("/etc/ssl/cert.pem") else None
    return ssl.create_default_context(cafile=cafile)


def _has_open_pr_api(cwd: Path, branch: str) -> bool | None:
    """Check whether branch has an open GitHub PR via REST API (bypasses gh CLI
    Keychain TLS failures in sandboxed MCP subprocesses). Returns None if
    unavailable."""
    env, _ = _mcp_env()
    token = env.get("GH_TOKEN", "").strip()
    slug = _github_repo_slug(cwd)
    if not token or not slug or "/" not in slug:
        return None
    owner = slug.split("/", 1)[0]
    query = urllib.parse.urlencode({"head": f"{owner}:{branch}", "state": "open"})
    req = urllib.request.Request(
        f"https://api.github.com/repos/{slug}/pulls?{query}",
        method="GET",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "party-quest-mcp",
        },
    )
    try:
        with urllib.request.urlopen(req, context=_ssl_context(), timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return bool(data)
    except (urllib.error.URLError, OSError, json.JSONDecodeError):
        return None


def _create_github_pr_api(
    cwd: Path, head: str, base: str, title: str, body: str, draft: bool
) -> str | None:
    """Create a GitHub PR via REST API using Python OpenSSL (bypasses Go/gh
    macOS Keychain TLS OSStatus -26276 in sandboxed MCP subprocesses).
    Returns formatted output string, or None to fall back to gh CLI."""
    env, secrets = _mcp_env()
    token = env.get("GH_TOKEN", "").strip()
    slug = _github_repo_slug(cwd)
    if not token or not slug:
        return None
    payload = json.dumps(
        {"title": title, "body": body, "head": head, "base": base, "draft": draft}
    ).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.github.com/repos/{slug}/pulls",
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "party-quest-mcp",
        },
    )
    try:
        with urllib.request.urlopen(req, context=_ssl_context(), timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            url = data.get("html_url", "")
            return f"exit_code=0\n{url}"
    except urllib.error.HTTPError as err:
        detail = _scrub(err.read().decode("utf-8", errors="replace").strip(), secrets)
        return f"exit_code=1\nGitHub API HTTP {err.code}: {detail}"
    except (urllib.error.URLError, OSError) as err:
        return f"exit_code=1\nGitHub API request failed: {_scrub(str(err), secrets)}"


def _run(
    cmd: list[str],
    cwd: Path | None = None,
    timeout: int = 180,
    max_chars: int = 20_000,
    extra_env: dict[str, str] | None = None,
) -> str:
    run_cwd = cwd if cwd is not None else _active_repo_root()
    env, secrets = _mcp_env()
    if extra_env:
        env.update(extra_env)
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=run_cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            shell=False,
            start_new_session=True,
        )
    except OSError as err:
        return _scrub(f"exit_code=127\nFailed to execute {cmd[0]}: {err}", secrets)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        stdout, stderr = proc.communicate()
        partial = _scrub(((stdout or "") + ("\n" + stderr if stderr else "")).strip(), secrets)
        msg = f"exit_code=124\nCommand timed out after {timeout}s: {' '.join(cmd)}"
        if partial:
            msg += f"\n{partial[-4000:]}"
        return _scrub(msg, secrets)
    out = _scrub(((stdout or "") + ("\n" + stderr if stderr else "")).strip(), secrets)
    if len(out) > max_chars:
        head = max_chars // 2 - 1_000
        tail = max_chars - head
        out = out[:head] + "\n...[truncated]...\n" + out[-tail:]
    return f"exit_code={proc.returncode}\n{out}"


def _load_hooks_config(root: Path):
    cfg_path = root / ".agents/hooks/config.py"
    spec = importlib.util.spec_from_file_location("party_quest_hooks_config", cfg_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load {cfg_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_review_store(root: Path):
    store_path = root / ".agents/bin/review_store.py"
    spec = importlib.util.spec_from_file_location("party_quest_review_store", store_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load {store_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_before_bash_hook(command_line: str, cwd: Path, root: Path | None = None) -> tuple[bool, str]:
    """Run .agents/hooks/before-bash.py 1:1 with Antigravity's JSON contract."""
    target_root = root if root is not None else _active_repo_root()
    hook = target_root / ".agents/hooks/before-bash.py"
    if not hook.is_file():
        return True, ""
    env, secrets = _mcp_env()
    payload = {
        "workspacePaths": [str(target_root)],
        "toolCall": {"args": {"CommandLine": command_line, "Cwd": str(cwd)}},
    }
    try:
        proc = subprocess.run(
            [sys.executable, str(hook)],
            input=json.dumps(payload),
            cwd=target_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return False, "Blocked: .agents/hooks/before-bash.py timed out after 60s"
    except OSError as err:
        return False, _scrub(f"Blocked: failed to run before-bash.py: {err}", secrets)
    raw = _scrub(proc.stdout.strip(), secrets)
    try:
        data = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        err = _scrub((proc.stderr or proc.stdout).strip(), secrets)
        return False, f"Blocked: before-bash.py returned invalid JSON (exit {proc.returncode}): {err}"
    decision = data.get("decision")
    reason = _scrub(str(data.get("reason") or ""), secrets)
    if decision == "deny":
        if ".agents/bin/review.py" in reason:
            reason += (
                "\n\nMCP workflow: Do NOT run review.py or agy. Instead call "
                "review(action='context', base=...), delegate the review to an independent "
                "invoke_subagent (role 'Code Reviewer'), and save its report via "
                "review(action='record', report=..., base=...)."
            )
        return False, reason or "Blocked by .agents/hooks/before-bash.py"
    if proc.returncode != 0:
        err = _scrub((proc.stderr or proc.stdout).strip(), secrets)
        return False, f"Blocked: before-bash.py exited {proc.returncode}: {err}"
    return True, reason


def _is_ui_turn_event(kind: str, value: str) -> bool:
    norm = value.replace("\\", "/")
    if kind == "edit":
        return "/game/client/ui/" in norm
    if kind == "read":
        return norm.endswith("/game/build/ui_gallery/contact_sheet.png")
    if kind == "shell":
        return "ui-gallery.sh" in norm
    return False


def _log_turn_event(kind: str, value: str, root: Path | None = None) -> None:
    """Record UI-relevant tool events directly into config.TURNS_DIR for
    ui-shots-on-stop.py without spawning log-turn.py (which would invoke
    Antigravity's agy wiki-reminder hook)."""
    if not _is_ui_turn_event(kind, value):
        return
    target_root = root if root is not None else _active_repo_root()
    try:
        cfg = _load_hooks_config(target_root)
        key = "command" if kind == "shell" else "path"
        entry = {"tool": kind, key: value}
        with _STATE.locked():
            sid, is_new = _STATE._get_turn_id_unlocked(root=target_root)
            os.makedirs(cfg.TURNS_DIR, exist_ok=True)
            log_path = Path(cfg.TURNS_DIR) / f"{sid}.jsonl"
            needs_header = is_new or not log_path.is_file() or log_path.stat().st_size == 0
            with log_path.open("a", encoding="utf-8") as f:
                if needs_header:
                    header = {"start": time.time(), "prompt": f"mcp-turn-{sid}", "model": "gemini-mcp"}
                    f.write(json.dumps(header) + "\n")
                f.write(json.dumps(entry) + "\n")
    except (OSError, RuntimeError):
        pass


def _run_ui_shots_hook(root: Path | None = None) -> tuple[bool, str]:
    """Run .agents/hooks/ui-shots-on-stop.py 1:1 with Antigravity's JSON contract."""
    target_root = root if root is not None else _active_repo_root()
    hook = target_root / ".agents/hooks/ui-shots-on-stop.py"
    if not hook.is_file():
        return True, ""
    sid = _STATE.peek_turn_id(root=target_root)
    if not sid:
        return True, ""
    env, secrets = _mcp_env()
    payload = {"conversationId": sid, "workspacePaths": [str(target_root)]}
    try:
        proc = subprocess.run(
            [sys.executable, str(hook)],
            input=json.dumps(payload),
            cwd=target_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return False, "Blocked: .agents/hooks/ui-shots-on-stop.py timed out after 30s"
    except OSError as err:
        return False, _scrub(f"Blocked: failed to run ui-shots-on-stop.py: {err}", secrets)
    raw = _scrub(proc.stdout.strip(), secrets)
    try:
        data = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return True, ""
    if data.get("decision") == "continue":
        return False, _scrub(str(data.get("reason") or "Blocked by ui-shots-on-stop.py"), secrets)
    return True, ""


def _validate_ref(value: str, label: str = "ref", *, disallow_main: bool = False) -> str:
    cleaned = value.strip()
    if (
        not cleaned
        or cleaned.startswith("-")
        or not re.fullmatch(r"[A-Za-z0-9_./-]+", cleaned)
        or ".." in cleaned
    ):
        raise ValueError(f"Invalid {label}: {value}")
    if disallow_main and cleaned in {"main", "master", "HEAD"}:
        raise ValueError(f"Invalid {label}: {value}")
    return cleaned


def _current_branch(cwd: Path) -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd, text=True, stderr=subprocess.PIPE
        ).strip()
    except (subprocess.CalledProcessError, OSError) as err:
        raise ValueError(f"Failed to determine current git branch in {cwd}: {err}") from err


def _resolve_party_quest_root(worktree: str = "") -> Path:
    """Resolve an explicit worktree override (branch name, 'main', or absolute path)
    or fall back to the session's active party-quest root."""
    cleaned = worktree.strip()
    if not cleaned:
        return _active_repo_root()
    raw_path = Path(cleaned).expanduser()
    if raw_path.is_absolute():
        resolved = raw_path.resolve()
        if resolved.is_dir() and (resolved == REPO_ROOT or resolved.is_relative_to(WORKTREES_DIR)):
            return resolved
        raise ValueError(
            f"Worktree path must be REPO_ROOT or an existing directory inside .claude/worktrees: {worktree}"
        )
    if cleaned == "main":
        return REPO_ROOT
    target = _validate_ref(cleaned, "worktree name")
    wt_path = (WORKTREES_DIR / target).resolve()
    if not wt_path.is_dir() or not wt_path.is_relative_to(WORKTREES_DIR):
        raise ValueError(f"Worktree not found: {wt_path}")
    return wt_path


def _resolve_git_root(repo: Literal["party-quest", "mcp-bridge"], worktree: str = "") -> Path:
    if repo == "party-quest":
        return _resolve_party_quest_root(worktree)
    if repo == "mcp-bridge":
        if worktree.strip():
            raise ValueError("worktree parameter is only valid when repo='party-quest'")
        return MCP_DIR
    raise ValueError(f"Invalid repo: {repo} (expected 'party-quest' or 'mcp-bridge')")


mcp = MCPServer("party-quest-local")


@mcp.tool()
@_with_repo_context
def worktree(
    action: Literal["list", "new", "use", "done"] = "list",
    branch: str = "",
    base: str = "origin/main",
) -> str:
    """Manage party-quest git worktrees and roots: list, new, use, or done."""
    if action == "list":
        global _SENT_CONTEXT_KEY
        with _STATE._lock:
            _SENT_CONTEXT_KEY = None
        state_desc = "in-memory" if _use_in_memory_state() else str(_state_dir())
        lines = [
            f"ACTIVE_ROOT={_active_repo_root()}",
            f"REPO_ROOT={REPO_ROOT}",
            f"MCP_FILE={Path(__file__).resolve()}",
            f"STATE_DIR={state_desc}",
            f"PID={os.getpid()}",
            *(f"EXTRA_ROOT={r}" for r in EXTRA_ROOTS),
            _run(["git", "worktree", "list"], cwd=REPO_ROOT),
        ]
        return "\n".join(lines)

    if action == "new":
        target = _validate_ref(branch, "branch name", disallow_main=True)
        base_ref = _validate_ref(base, "base ref")
        out = _run(["./.agents/bin/worktree.sh", "new", target, base_ref], cwd=REPO_ROOT, timeout=120)
        if out.startswith("exit_code=0\n"):
            wt_path = (WORKTREES_DIR / target).resolve()
            if wt_path.is_dir():
                _set_active_repo_root(wt_path)
                _reset_turn_id(root=wt_path)
                return f"{out}\nACTIVE_ROOT={wt_path}"
        return out

    if action == "use":
        if not branch.strip():
            _set_active_repo_root(REPO_ROOT)
            _reset_turn_id(root=REPO_ROOT)
            return f"ACTIVE_ROOT={REPO_ROOT}"
        target = _validate_ref(branch, "branch name")
        wt_path = (WORKTREES_DIR / target).resolve()
        if not wt_path.is_dir() or not wt_path.is_relative_to(WORKTREES_DIR):
            raise ValueError(f"Worktree not found: {wt_path}")
        _set_active_repo_root(wt_path)
        _reset_turn_id(root=wt_path)
        return f"ACTIVE_ROOT={wt_path}"

    if action == "done":
        target = _validate_ref(branch, "branch name")
        out = _run(["./.agents/bin/worktree.sh", "done", target], cwd=REPO_ROOT, timeout=120)
        if out.startswith("exit_code=0\n"):
            wt_path = (WORKTREES_DIR / target).resolve()
            _reset_turn_id(root=wt_path)
            if _active_repo_root() == wt_path:
                _set_active_repo_root(REPO_ROOT)
                _reset_turn_id(root=REPO_ROOT)
                return f"{out}\nACTIVE_ROOT={REPO_ROOT}"
        return out

    raise ValueError(f"Invalid worktree action: {action}")


@mcp.tool()
def list_files(subdir: str = ".", max_results: int = 200, worktree: str = "") -> str:
    """List files under subdir (git-tracked/untracked inside active/specified repo root, or directory walk in extra roots)."""
    active_root = _resolve_party_quest_root(worktree)
    target = _safe_path(subdir, root=active_root)
    if target.is_relative_to(active_root):
        rel = target.relative_to(active_root).as_posix()
        cmd = ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", rel]
        proc = subprocess.run(cmd, cwd=active_root, capture_output=True, text=True, shell=False)
        lines = [l for l in proc.stdout.splitlines() if not l.startswith("game/addons/")]
        return _prepend_context_for("\n".join(lines[:max_results]), active_root, worktree)
    skip = {".git", ".venv", "__pycache__", "node_modules"}
    matched_extra = next((r for r in EXTRA_ROOTS if target.is_relative_to(r)), target)
    lines = []
    for root, dirs, files in os.walk(target):
        root_path = Path(root)
        dirs[:] = sorted(
            d
            for d in dirs
            if d not in skip
            and _check_blocked_path((root_path / d).relative_to(matched_extra), "") is None
        )
        for f in sorted(files):
            if f == ".DS_Store":
                continue
            fpath = root_path / f
            if _check_blocked_path(fpath.relative_to(matched_extra), fpath.suffix) is not None:
                continue
            lines.append(str(fpath))
            if len(lines) >= max_results:
                return "\n".join(lines)
    return "\n".join(lines)


@mcp.tool()
def read_file(
    path: str, start_line: int = 1, end_line: int = 300, worktree: str = ""
) -> str | list[TextContent | ImageContent]:
    """Read lines [start_line, end_line] (1-indexed) from a repo file, or return image content for images."""
    active_root = _resolve_party_quest_root(worktree)
    p = _safe_path(path, root=active_root)
    if not p.is_file():
        raise ValueError(f"File not found: {path}")
    in_party_quest = p.is_relative_to(active_root) or p.is_relative_to(REPO_ROOT)
    suffix = p.suffix.lower()
    if suffix in BINARY_IMAGE_SUFFIXES:
        size = p.stat().st_size
        if size > MAX_IMAGE_BYTES:
            raise ValueError(f"Image exceeds {MAX_IMAGE_BYTES} byte limit ({size} bytes): {path}")
        mime = IMAGE_MIME_TYPES[suffix]
        encoded = base64.b64encode(p.read_bytes()).decode("ascii")
        # Log the read event so ui-shots-on-stop.py is unblocked after ui_gallery runs.
        # Clients that support ImageContent receive the image; in the Gemini desktop client
        # (which strips ImageContent), the owner inspects the generated contact sheet directly.
        if in_party_quest:
            if worktree.strip():
                _log_turn_event("read", str(p), root=active_root)
            else:
                _log_turn_event("read", str(p))
        header = f"# {path} (image, {size} bytes, {mime})"
        if in_party_quest:
            header = _prepend_context_for(header, active_root, worktree)
        return [
            TextContent(type="text", text=header),
            ImageContent(type="image", data=encoded, mime_type=mime),
        ]
    size = p.stat().st_size
    if size > MAX_READ_BYTES:
        raise ValueError(f"File exceeds {MAX_READ_BYTES} byte limit ({size} bytes): {path}")
    if in_party_quest:
        if worktree.strip():
            _log_turn_event("read", str(p), root=active_root)
        else:
            _log_turn_event("read", str(p))
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    total = len(lines)
    start = max(1, start_line)
    if total == 0:
        out = f"# {path} (empty file, 0 lines)"
    elif start > total:
        out = f"# {path} (start_line {start} exceeds {total} lines)"
    else:
        end = min(total, max(start, end_line))
        numbered = [f"{i}: {lines[i - 1]}" for i in range(start, end + 1)]
        out = f"# {path} (lines {start}-{end} of {total})\n" + "\n".join(numbered)
    return _prepend_context_for(out, active_root, worktree) if in_party_quest else out


@mcp.tool()
def search_code(pattern: str, pathspec: str = ".", worktree: str = "") -> str:
    """Regex search across the active (or specified) party-quest root (excluding game/addons)."""
    active_root = _resolve_party_quest_root(worktree)
    target = _safe_path(pathspec, root=active_root).relative_to(active_root).as_posix()
    out = _run(
        ["git", "grep", "--untracked", "-nIE", "-e", pattern, "--", target, ":!game/addons"],
        cwd=active_root,
    )
    return _prepend_context_for(out, active_root, worktree)


@mcp.tool()
def write_file(path: str, content: str, worktree: str = "") -> str:
    """Write full contents to a file inside the active (or specified) root or allowed extra root."""
    active_root = _resolve_party_quest_root(worktree)
    p = _safe_path(path, for_write=True, root=active_root)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    in_party_quest = p.is_relative_to(active_root) or p.is_relative_to(REPO_ROOT)
    if in_party_quest:
        if worktree.strip():
            _log_turn_event("edit", str(p), root=active_root)
        else:
            _log_turn_event("edit", str(p))
    byte_count = len(content.encode("utf-8"))
    out = f"Wrote {byte_count} bytes to {path}"
    return _prepend_context_for(out, active_root, worktree) if in_party_quest else out


@mcp.tool()
def edit_file(
    path: str, old_string: str, new_string: str, replace_all: bool = False, worktree: str = ""
) -> str:
    """Replace an exact substring in an existing file inside the active (or specified) root or allowed extra root."""
    if not old_string:
        raise ValueError("old_string must be non-empty")
    active_root = _resolve_party_quest_root(worktree)
    p = _safe_path(path, for_write=True, root=active_root)
    if not p.is_file():
        raise ValueError(f"File not found: {path}")
    text = p.read_text(encoding="utf-8")
    count = text.count(old_string)
    if count == 0:
        raise ValueError(f"old_string not found in {path}")
    if count > 1 and not replace_all:
        raise ValueError(
            f"old_string matched {count} times in {path}; include more surrounding context or set replace_all=True"
        )
    updated = text.replace(old_string, new_string) if replace_all else text.replace(old_string, new_string, 1)
    p.write_text(updated, encoding="utf-8")
    in_party_quest = p.is_relative_to(active_root) or p.is_relative_to(REPO_ROOT)
    if in_party_quest:
        if worktree.strip():
            _log_turn_event("edit", str(p), root=active_root)
        else:
            _log_turn_event("edit", str(p))
    replaced = count if replace_all else 1
    out = f"Updated {path} ({replaced} replacement(s))"
    return _prepend_context_for(out, active_root, worktree) if in_party_quest else out


@mcp.tool()
def git_status(repo: Literal["party-quest", "mcp-bridge"] = "party-quest", worktree: str = "") -> str:
    """Show current branch and working tree status for party-quest (active/specified root) or mcp-bridge."""
    root = _resolve_git_root(repo, worktree=worktree)
    out = _run(["git", "status", "-sb"], cwd=root)
    return _prepend_context_for(out, root, worktree) if repo == "party-quest" else out


@mcp.tool()
def git_diff(
    path: str = "",
    staged: bool = False,
    repo: Literal["party-quest", "mcp-bridge"] = "party-quest",
    worktree: str = "",
) -> str:
    """Show git diff for party-quest (active/specified root) or mcp-bridge (optionally scoped to one file)."""
    root = _resolve_git_root(repo, worktree=worktree)
    cmd = ["git", "diff"]
    if staged:
        cmd.append("--cached")
    if path:
        if repo == "mcp-bridge":
            target = (MCP_DIR / path).resolve()
            if not target.is_relative_to(MCP_DIR):
                raise ValueError("Path escapes MCP_DIR")
            rel = target.relative_to(MCP_DIR).as_posix()
        else:
            rel = _safe_path(path, root=root).relative_to(root).as_posix()
        cmd.extend(["--", rel])
    out = _run(cmd, cwd=root)
    return _prepend_context_for(out, root, worktree) if repo == "party-quest" else out


def _stage_paths(
    root: Path,
    repo: Literal["party-quest", "mcp-bridge"],
    paths: list[str] | None,
) -> str:
    if not paths:
        return _run(["git", "add", "-A"], cwd=root)
    rels: list[str] = []
    for raw_path in paths:
        if repo == "mcp-bridge":
            target = (MCP_DIR / raw_path).resolve()
            if not target.is_relative_to(MCP_DIR):
                raise ValueError(f"Path escapes MCP_DIR: {raw_path}")
            rel_path = target.relative_to(MCP_DIR)
            reason = _check_blocked_path(rel_path, target.suffix, for_write=True)
            if reason:
                raise ValueError(f"{reason}: {raw_path}")
            rels.append(rel_path.as_posix())
        else:
            target = _safe_path(raw_path, for_write=True, root=root)
            if not target.is_relative_to(root):
                raise ValueError(f"Path is outside active repo root: {raw_path}")
            rels.append(target.relative_to(root).as_posix())
    return _run(["git", "add", "--", *rels], cwd=root)


def _run_mcp_bridge_tests() -> tuple[bool, str]:
    tests_dir = MCP_DIR / "tests"
    if not tests_dir.is_dir():
        return True, ""
    has_pytest = importlib.util.find_spec("pytest") is not None
    cmd = (
        [sys.executable, "-m", "pytest", "-q"]
        if has_pytest
        else [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]
    )
    try:
        proc = subprocess.run(
            cmd,
            cwd=MCP_DIR,
            capture_output=True,
            text=True,
            timeout=120,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return False, "Refused: mcp-bridge tests timed out after 120s"
    except OSError as err:
        return False, f"Refused: failed to run mcp-bridge tests: {err}"
    if proc.returncode != 0:
        out = (proc.stdout + ("\n" + proc.stderr if proc.stderr else "")).strip()
        return False, f"Refused: mcp-bridge tests failed:\n{out}"
    return True, ""


@mcp.tool()
def git_commit(
    message: str,
    repo: Literal["party-quest", "mcp-bridge"] = "party-quest",
    paths: list[str] | None = None,
    worktree: str = "",
) -> str:
    """Run repo checks/hooks, then stage (all or specified paths) and commit in party-quest or mcp-bridge."""
    root = _resolve_git_root(repo, worktree=worktree)
    if repo == "mcp-bridge":
        check = subprocess.run(
            [sys.executable, "-m", "py_compile", str(Path(__file__).resolve())],
            cwd=MCP_DIR,
            capture_output=True,
            text=True,
            shell=False,
        )
        if check.returncode != 0:
            return f"Refused: py_compile failed:\n{check.stdout}{check.stderr}".strip()
        ok_tests, test_err = _run_mcp_bridge_tests()
        if not ok_tests:
            return test_err
        add_out = _stage_paths(MCP_DIR, "mcp-bridge", paths)
        if not add_out.startswith("exit_code=0\n"):
            return f"Refused: git add failed:\n{add_out}"
        return _run(["git", "commit", "-m", message], cwd=MCP_DIR)

    ok_ui, ui_reason = _run_ui_shots_hook(root=root) if worktree.strip() else _run_ui_shots_hook()
    if not ok_ui:
        return _prepend_context_for(ui_reason, root, worktree)
    ok_hook, hook_note = (
        _run_before_bash_hook(f"git commit -m {shlex.quote(message)}", root, root=root)
        if worktree.strip()
        else _run_before_bash_hook(f"git commit -m {shlex.quote(message)}", root)
    )
    if not ok_hook:
        return _prepend_context_for(hook_note, root, worktree)
    add_out = _stage_paths(root, "party-quest", paths)
    if not add_out.startswith("exit_code=0\n"):
        return _prepend_context_for(f"Refused: git add failed:\n{add_out}", root, worktree)
    out = _run(["git", "commit", "-m", message], cwd=root)
    if out.startswith("exit_code=0\n"):
        _reset_turn_id(root=root)
    res = f"{hook_note}\n{out}".strip() if hook_note else out
    return _prepend_context_for(res, root, worktree)


@mcp.tool()
def git_push(
    remote: str = "origin",
    branch: str = "",
    repo: Literal["party-quest", "mcp-bridge"] = "party-quest",
    worktree: str = "",
) -> str:
    """Run hooks (for party-quest), then push the current (or specified) branch."""
    root = _resolve_git_root(repo, worktree=worktree)
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", remote):
        raise ValueError("Invalid remote name")
    target_branch = branch.strip() or _current_branch(root)
    if repo == "mcp-bridge":
        if target_branch == "HEAD":
            raise ValueError(f"Invalid or detached branch: {target_branch}")
        target_branch = _validate_ref(target_branch, "branch name")
        return _run(["git", "push", "--", remote, target_branch], cwd=MCP_DIR, timeout=60)

    if target_branch in {"main", "master", "HEAD"}:
        return _prepend_context_for(
            f"Refused: cannot push '{target_branch}'. Use a feature branch.", root, worktree
        )
    target_branch = _validate_ref(target_branch, "branch name")
    # Check open-PR status via REST API first so we avoid running before-bash.py
    # twice and avoid stalling on `gh pr view` under macOS Keychain TLS in
    # sandboxed MCP subprocesses. When has_open_pr is False, before-bash.py is
    # intentionally skipped because its only git-push rule (aside from --all /
    # --mirror, which this tool cannot emit) is the open-PR reviewer gate.
    # Note: before-bash.py's drop_stale_records still calls `gh api graphql`,
    # which degrades silently if Keychain TLS fails.
    has_open_pr = _has_open_pr_api(root, target_branch)
    hook_note = ""
    if has_open_pr is True:
        cmd_str = f"gh pr create --head {shlex.quote(target_branch)}"
        ok_pr_gate, hook_note = (
            _run_before_bash_hook(cmd_str, root, root=root)
            if worktree.strip()
            else _run_before_bash_hook(cmd_str, root)
        )
        if not ok_pr_gate:
            return _prepend_context_for(hook_note, root, worktree)
    elif has_open_pr is None:
        cmd_str = f"git push -u {shlex.quote(remote)} {shlex.quote(target_branch)}"
        ok_hook, hook_note = (
            _run_before_bash_hook(cmd_str, root, root=root)
            if worktree.strip()
            else _run_before_bash_hook(cmd_str, root)
        )
        if not ok_hook:
            return _prepend_context_for(hook_note, root, worktree)
    out = _run(["git", "push", "-u", "--", remote, target_branch], cwd=root, timeout=60)
    res = f"{hook_note}\n{out}".strip() if hook_note else out
    return _prepend_context_for(res, root, worktree)


@mcp.tool()
def create_pr(
    title: str, body: str, base: str = "main", draft: bool = False, worktree: str = ""
) -> str:
    """Run UI-shot and before-bash.py hooks, then open a GitHub PR for the active (or specified) party-quest branch."""
    active_root = _resolve_party_quest_root(worktree)
    branch = _current_branch(active_root)
    if branch in {"main", "master", "HEAD"}:
        return _prepend_context_for(
            f"Refused: currently on '{branch}'. Switch to a feature branch first.", active_root, worktree
        )
    base_ref = _validate_ref(base, "base branch")
    ok_ui, ui_reason = _run_ui_shots_hook(root=active_root) if worktree.strip() else _run_ui_shots_hook()
    if not ok_ui:
        return _prepend_context_for(ui_reason, active_root, worktree)
    cmd = ["gh", "pr", "create", "--base", base_ref, "--title", title, "--body", body]
    if draft:
        cmd.append("--draft")
    ok_hook, hook_note = (
        _run_before_bash_hook(shlex.join(cmd), active_root, root=active_root)
        if worktree.strip()
        else _run_before_bash_hook(shlex.join(cmd), active_root)
    )
    if not ok_hook:
        return _prepend_context_for(hook_note, active_root, worktree)
    api_out = _create_github_pr_api(active_root, branch, base_ref, title, body, draft)
    out = api_out if api_out is not None else _run(cmd, cwd=active_root, timeout=60)
    res = f"{hook_note}\n{out}".strip() if hook_note else out
    return _prepend_context_for(res, active_root, worktree)


@mcp.tool()
def stack_link(top_branch: str = "", worktree: str = "") -> str:
    """Link a stack of open GitHub PRs bottom-to-top via .agents/bin/stack-link.sh."""
    # Note: stack-link.sh invokes `gh` CLI directly and may hit macOS Keychain
    # TLS failures in sandboxed MCP subprocesses when GH_TOKEN isn't enough.
    active_root = _resolve_party_quest_root(worktree)
    branch = _validate_ref(top_branch or _current_branch(active_root), "top branch", disallow_main=True)
    out = _run(["./.agents/bin/stack-link.sh", branch], cwd=active_root, timeout=60)
    return _prepend_context_for(out, active_root, worktree)


@mcp.tool()
def review(
    action: Literal["context", "record"],
    base: str = "origin/main",
    previous_sha: str = "",
    report: str = "",
    worktree: str = "",
) -> str:
    """Gather context for ('context') or validate and record ('record') an independent subagent code review."""
    active_root = _resolve_party_quest_root(worktree)
    branch = _current_branch(active_root)
    if branch in {"main", "master", "HEAD"}:
        return _prepend_context_for(
            f"Refused: currently on '{branch}'. Switch to a feature branch first.", active_root, worktree
        )
    base_ref = _validate_ref(base, "base ref")
    cfg = _load_hooks_config(active_root)
    store = _load_review_store(active_root)
    try:
        tip = subprocess.check_output(
            ["git", "-C", str(active_root), "rev-parse", branch], text=True, stderr=subprocess.PIPE
        ).strip()
    except (subprocess.CalledProcessError, OSError) as err:
        raise ValueError(f"Failed to resolve tip SHA for branch {branch}: {err}") from err

    if action == "context":
        if previous_sha and not re.fullmatch(r"[0-9a-f]{40}", previous_sha):
            raise ValueError(f"Invalid previous_sha: {previous_sha}")
        prev = previous_sha or store.latest_ancestor_review(str(active_root), branch, base_ref, tip)
        cmd = ["./.agents/bin/review-context.sh", str(active_root), branch, base_ref]
        if prev:
            cmd.extend([prev, os.path.join(cfg.REVIEWED_DIR, prev + cfg.REPORT_SUFFIX)])
        ctx_out = _run(cmd, cwd=active_root, timeout=120, max_chars=120_000)
        reviewer_md_path = active_root / ".agents/agents/reviewer.md"
        reviewer_md = (
            reviewer_md_path.read_text(encoding="utf-8", errors="replace").strip()
            if reviewer_md_path.is_file()
            else ""
        )
        expected_last = store.expected_last_line(branch, tip, base_ref)
        header = (
            f"WORKTREE={active_root}\n"
            f"BRANCH={branch}\n"
            f"TIP_SHA={tip}\n"
            f"BASE={base_ref}\n"
            f"PREVIOUS_SHA={prev or 'none'}\n"
            f"REQUIRED_LAST_LINE={expected_last}\n"
            "INSTRUCTIONS: Delegate this review to an independent invoke_subagent (role 'Code Reviewer'). "
            "Do NOT run review.py or agy. "
            "The review-context.sh output is already attached below; the subagent should NOT re-run it. "
            "The subagent must follow reviewer.md and the rules below and end its report with "
            "REQUIRED_LAST_LINE verbatim. "
            "Then pass the subagent's full report to review(action='record', report=..., base=...)."
        )
        parts = [header]
        if "\n...[truncated]...\n" in ctx_out:
            parts.append(
                "WARNING: review-context.sh output exceeded 120,000 chars and was truncated in the middle. "
                "Have the reviewer inspect omitted files via read_file or git_diff."
            )
        if reviewer_md:
            parts.append(f"== .agents/agents/reviewer.md ==\n{reviewer_md}")
        # review-context.sh omits always_on files that Claude Code/Antigravity inject
        # into the reviewer's system prompt; include them dynamically for Gemini subagents.
        extra_rules: list[Path] = []
        agents_md = active_root / ".agents/AGENTS.md"
        if agents_md.is_file():
            extra_rules.append(agents_md)
        rules_dir = active_root / ".agents/rules"
        if rules_dir.is_dir():
            for rule_file in sorted(rules_dir.glob("*.md")):
                text = rule_file.read_text(encoding="utf-8", errors="replace").strip()
                if _parse_frontmatter(text).get("trigger") == "always_on":
                    extra_rules.append(rule_file)
        for rule_path in extra_rules:
            rel_rule = rule_path.relative_to(active_root).as_posix()
            parts.append(f"== {rel_rule} ==\n{rule_path.read_text(encoding='utf-8', errors='replace').strip()}")
        parts.append(f"== review-context.sh ==\n{ctx_out}")
        return _prepend_context_for("\n\n".join(parts), active_root, worktree)

    if action == "record":
        cleaned = report.strip()
        if not cleaned:
            raise ValueError("report must be non-empty when action='record'")
        ok, msg = store.record_review_report(str(active_root), branch, base_ref, cleaned, expected_sha=tip)
        if not ok:
            return _prepend_context_for(f"Refused: {msg}", active_root, worktree)
        has_blocking_fn = getattr(cfg, "has_blocking_findings", lambda t: cfg.BLOCKING_TAG in t)
        blocking = has_blocking_fn(cleaned)
        status = "has blocking findings" if blocking else "clean (no blocking findings)"
        return _prepend_context_for(
            f"Recorded review for {branch}@{tip} against {base_ref} ({status}).", active_root, worktree
        )

    raise ValueError(f"Invalid review action: {action}")


@mcp.tool()
def run_tests(
    suite: Literal["check", "game", "go", "ui_gallery"] = "check",
    target: str = "",
    base: str = "",
    all_subsystems: bool = False,
    worktree: str = "",
) -> str:
    """Run checks/tests in the active (or specified) party-quest root: check, game, go (target='relay'|'backend'), or ui_gallery."""
    active_root = _resolve_party_quest_root(worktree)
    if suite == "check":
        extra_env = {"BASE": _validate_ref(base, "base ref")} if base.strip() else None
        cmd = ["./scripts/check.sh", "--all"] if all_subsystems else ["./scripts/check.sh"]
        out = _run(cmd, cwd=active_root, timeout=300, extra_env=extra_env)
        return _prepend_context_for(out, active_root, worktree)

    if suite == "game":
        test_target = target.strip() or "res://tests"
        if ".." in test_target or not re.fullmatch(r"res://tests(/[A-Za-z0-9_./-]+)?", test_target):
            raise ValueError("target must match res://tests[/subpath]")
        out = _run(["./run-tests.sh", test_target], cwd=active_root / "game", timeout=240)
        return _prepend_context_for(out, active_root, worktree)

    if suite == "go":
        subsystem = target.strip()
        if subsystem not in {"relay", "backend"}:
            raise ValueError("target must be 'relay' or 'backend' when suite='go'")
        out = _run(["go", "test", "./..."], cwd=active_root / subsystem, timeout=180)
        return _prepend_context_for(out, active_root, worktree)

    if suite == "ui_gallery":
        out = _run(["./ui-gallery.sh"], cwd=active_root / "game", timeout=45)
        if out.startswith("exit_code=0\n"):
            if worktree.strip():
                _log_turn_event("shell", "./game/ui-gallery.sh", root=active_root)
            else:
                _log_turn_event("shell", "./game/ui-gallery.sh")
        return _prepend_context_for(out, active_root, worktree)

    raise ValueError(f"Invalid test suite: {suite}")


if __name__ == "__main__":
    _cleanup_stale_state_dirs()
    mcp.run(transport="stdio")
