"""Session state, atomic file writes, environment/secret scrubbing, and stale-dir cleanup."""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Callable

SECRET_ENV_KEYS = ("GH_TOKEN", "GITHUB_TOKEN")
STATE_DIR_PREFIX = "party_quest_mcp_"
STAGED_IMAGE_TTL_SECONDS = 24 * 60 * 60
PPID_STALE_TTL_SECONDS = 24 * 60 * 60
NAMED_STALE_TTL_SECONDS = 7 * 24 * 60 * 60


def _resolve_staged_images_dir() -> Path:
    override = os.environ.get("MCP_IMAGE_STAGE_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path(tempfile.gettempdir()) / "party_quest_mcp_images"


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o644, dir_mode: int = 0o755) -> None:
    """Write binary data atomically via a same-directory temp file + os.replace()."""
    path.parent.mkdir(mode=dir_mode, parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = Path(f.name)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        tmp_path.chmod(mode)
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_text(path: Path, text: str) -> None:
    """Write UTF-8 text atomically via a same-directory temp file + os.replace()."""
    _atomic_write_bytes(path, text.encode("utf-8"), mode=0o600, dir_mode=0o700)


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
    """Thread- and process-safe session state for active worktree, turn IDs, and injected rules."""

    def __init__(
        self,
        repo_root_fn: Callable[[], Path],
        worktrees_dir_fn: Callable[[], Path],
    ) -> None:
        self._repo_root_fn = repo_root_fn
        self._worktrees_dir_fn = worktrees_dir_fn
        self._lock = threading.RLock()
        self._mem_active_root: Path | None = None
        self._mem_turn_ids: dict[str, str] = {}
        self._mem_context_digest: str | None = None
        self._mem_conditional_rules: dict[str, str] = {}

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

    def _turn_id_path_for_key(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
        return self.state_dir() / f"turn_id_{digest}"

    def _root_key(self, root: Path | None) -> str:
        target = root.resolve() if root is not None else self._active_repo_root_unlocked()
        return str(target)

    def turn_id_file(self, root: Path | None = None) -> Path:
        return self._turn_id_path_for_key(self._root_key(root))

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

    def _active_repo_root_unlocked(self) -> Path:
        repo_root = self._repo_root_fn()
        worktrees_dir = self._worktrees_dir_fn()
        if self.use_in_memory():
            if self._mem_active_root and self._mem_active_root.is_dir():
                return self._mem_active_root
            return repo_root
        try:
            wt_file = self.active_worktree_file()
            if wt_file.is_file():
                raw = wt_file.read_text(encoding="utf-8").strip()
                if raw:
                    saved = Path(raw).resolve()
                    if saved.is_dir() and (saved == repo_root or saved.is_relative_to(worktrees_dir)):
                        return saved
        except OSError:
            pass
        return repo_root

    def active_repo_root(self) -> Path:
        with self._lock:
            return self._active_repo_root_unlocked()

    def set_active_repo_root(self, path: Path) -> None:
        repo_root = self._repo_root_fn()
        worktrees_dir = self._worktrees_dir_fn()
        resolved = path.resolve()
        if resolved != repo_root and not resolved.is_relative_to(worktrees_dir):
            raise ValueError("Active root must be REPO_ROOT or inside .claude/worktrees")
        with self.locked():
            if self.use_in_memory():
                self._mem_active_root = resolved
                return
            _atomic_write_text(self.active_worktree_file(), str(resolved))

    def _get_turn_id_unlocked(self, root: Path | None = None) -> tuple[str, bool]:
        key = self._root_key(root)
        if self.use_in_memory():
            existing = self._mem_turn_ids.get(key)
            if existing:
                return existing, False
            new_id = f"mcp-{uuid.uuid4().hex[:12]}"
            self._mem_turn_ids[key] = new_id
            return new_id, True
        try:
            tid_file = self._turn_id_path_for_key(key)
            if tid_file.is_file():
                saved = tid_file.read_text(encoding="utf-8").strip()
                if saved:
                    return saved, False
            new_id = f"mcp-{uuid.uuid4().hex[:12]}"
            _atomic_write_text(tid_file, new_id)
            return new_id, True
        except OSError:
            return "mcp-fallback", True

    def get_turn_id(self, root: Path | None = None) -> tuple[str, bool]:
        with self.locked():
            return self._get_turn_id_unlocked(root=root)

    def peek_turn_id(self, root: Path | None = None) -> str | None:
        with self.locked():
            key = self._root_key(root)
            if self.use_in_memory():
                return self._mem_turn_ids.get(key)
            try:
                tid_file = self._turn_id_path_for_key(key)
                if tid_file.is_file():
                    saved = tid_file.read_text(encoding="utf-8").strip()
                    return saved or None
            except OSError:
                pass
            return None

    def reset_turn_id(self, root: Path | None = None) -> None:
        with self.locked():
            key = self._root_key(root)
            if self.use_in_memory():
                self._mem_turn_ids.pop(key, None)
                return
            try:
                self._turn_id_path_for_key(key).unlink(missing_ok=True)
            except OSError:
                pass

    def _persist_sent_rules(self) -> bool:
        """Only persist sent_rules.json when MCP_SESSION_ID is explicitly set.

        Without MCP_SESSION_ID, state_dir() falls back to ppid-<pid>, which is
        shared across all chats in the same desktop app process; persisting
        sent_rules.json there would silently drop repo rules in every new chat.
        """
        return bool(os.environ.get("MCP_SESSION_ID", "").strip()) and not self.use_in_memory()

    def sent_rules_file(self) -> Path:
        return self.state_dir() / "sent_rules.json"

    def _read_sent_rules_unlocked(self) -> tuple[str | None, dict[str, str]]:
        if not self._persist_sent_rules():
            return self._mem_context_digest, dict(self._mem_conditional_rules)
        try:
            rf = self.sent_rules_file()
            if rf.is_file():
                data = json.loads(rf.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    ctx = data.get("context_digest")
                    cond = data.get("conditional_rules")
                    return (
                        ctx if isinstance(ctx, str) else None,
                        dict(cond) if isinstance(cond, dict) else {},
                    )
        except (OSError, json.JSONDecodeError):
            pass
        return None, {}

    def _write_sent_rules_unlocked(
        self, context_digest: str | None, conditional_rules: dict[str, str]
    ) -> None:
        if not self._persist_sent_rules():
            self._mem_context_digest = context_digest
            self._mem_conditional_rules = dict(conditional_rules)
            return
        try:
            payload = json.dumps(
                {"context_digest": context_digest, "conditional_rules": conditional_rules}
            )
            _atomic_write_text(self.sent_rules_file(), payload)
        except OSError:
            pass

    def reset_sent_rules(self) -> None:
        with self.locked():
            self._mem_context_digest = None
            self._mem_conditional_rules = {}
            if self._persist_sent_rules():
                try:
                    self.sent_rules_file().unlink(missing_ok=True)
                except OSError:
                    pass

    def claim_context_digest(self, digest: str) -> bool:
        """Return True if digest has not been sent yet in this session (and record it)."""
        with self.locked():
            ctx, cond = self._read_sent_rules_unlocked()
            if ctx == digest:
                return False
            self._write_sent_rules_unlocked(digest, cond)
            return True

    def claim_conditional_rule(self, rel_rule: str, digest: str) -> bool:
        """Return True if (rel_rule, digest) has not been sent yet in this session (and record it)."""
        with self.locked():
            ctx, cond = self._read_sent_rules_unlocked()
            if cond.get(rel_rule) == digest:
                return False
            cond[rel_rule] = digest
            self._write_sent_rules_unlocked(ctx, cond)
            return True


def _cleanup_stale_state_dirs(
    own_state_dir: Path,
    base_dir: Path | None = None,
    *,
    ppid_ttl_seconds: float = PPID_STALE_TTL_SECONDS,
    named_ttl_seconds: float = NAMED_STALE_TTL_SECONDS,
) -> int:
    """Remove orphaned party_quest_mcp_* state directories in tempdir."""
    tmp_root = base_dir if base_dir is not None else Path(tempfile.gettempdir())
    own_dir = own_state_dir.resolve()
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


def _cleanup_stale_staged_images(
    images_dir: Path,
    *,
    ttl_seconds: float = STAGED_IMAGE_TTL_SECONDS,
) -> int:
    """Remove stale staged image files from images_dir."""
    if not images_dir.is_dir():
        return 0
    now = time.time()
    removed = 0
    try:
        entries = list(images_dir.iterdir())
    except OSError:
        return 0
    for entry in entries:
        try:
            if not entry.is_file() or entry.is_symlink():
                continue
            if (now - entry.stat().st_mtime) >= ttl_seconds:
                entry.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed
