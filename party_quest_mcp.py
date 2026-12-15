#!/usr/bin/env python3
"""Guardrailed local stdio MCP server for party-quest."""

import atexit
import base64
import concurrent.futures
import contextlib
import datetime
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

from shell_parser import (
    _git_subcommand_index,
    _parse_shell_commands,
    _shell_bypasses_git_hooks,
    _shell_git_push_has_bulk_flag,
    _shell_git_push_targets as _shell_parser_git_push_targets,
    _shell_invokes_blocked_review,
    _shell_invokes_gh_pr_create,
    _shell_invokes_git_commit,
)
from text_utils import (
    _ANSI_RE,
    MAX_PR_SECTION_CHARS,
    _format_pr_detail,
    _format_pr_list,
    _match_rule_glob,
    _parse_frontmatter,
    _parse_rule_paths,
    _rewrite_workflow_for_mcp,
    _sbpl_escape,
    _strip_ansi,
    _strip_frontmatter_tools,
    _truncate_text,
    _validate_ref,
)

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
MAX_READ_OUTPUT_CHARS = 100_000
MAX_IMAGE_BYTES = 10_000_000

STATE_DIR_PREFIX = "party_quest_mcp_"


def _resolve_staged_images_dir() -> Path:
    override = os.environ.get("MCP_IMAGE_STAGE_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path(tempfile.gettempdir()) / "party_quest_mcp_images"


STAGED_IMAGES_DIR = _resolve_staged_images_dir()
STAGED_IMAGE_TTL_SECONDS = 24 * 60 * 60
PPID_STALE_TTL_SECONDS = 24 * 60 * 60
NAMED_STALE_TTL_SECONDS = 7 * 24 * 60 * 60

SHELL_MAX_OUTPUT_CHARS = 30_000
SHELL_MAX_WAIT_SECONDS = 60
SHELL_JOB_TTL_SECONDS = 600
SHELL_MAX_JOBS = 32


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

    def active_repo_root(self) -> Path:
        with self._lock:
            return self._active_repo_root_unlocked()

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


def _cleanup_stale_staged_images(
    images_dir: Path | None = None,
    *,
    ttl_seconds: float = STAGED_IMAGE_TTL_SECONDS,
) -> int:
    """Remove stale staged image files from STAGED_IMAGES_DIR."""
    target_dir = images_dir if images_dir is not None else STAGED_IMAGES_DIR
    if not target_dir.is_dir():
        return 0
    now = time.time()
    removed = 0
    try:
        entries = list(target_dir.iterdir())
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


def _load_matching_conditional_rules(touched_path: Path, root: Path) -> str:
    """Return newly matched conditional rules for touched_path (injected once per session)."""
    if not touched_path.is_relative_to(root):
        return ""
    rel_posix = touched_path.relative_to(root).as_posix()
    rules_dir = root / ".agents/rules"
    if not rules_dir.is_dir():
        return ""
    matched_sections: list[str] = []
    for rule_file in sorted(rules_dir.glob("*.md")):
        try:
            text = rule_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        meta = _parse_frontmatter(text)
        if meta.get("trigger") == "always_on":
            continue
        patterns = _parse_rule_paths(text)
        if not patterns or not any(_match_rule_glob(rel_posix, pat) for pat in patterns):
            continue
        rel_rule = rule_file.relative_to(root).as_posix()
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if not _STATE.claim_conditional_rule(rel_rule, digest):
            continue
        matched_sections.append(f"## {rel_rule}\n{text}")
    if not matched_sections:
        return ""
    return (
        "<party_quest_conditional_rules>\n"
        + "\n\n".join(matched_sections)
        + "\n</party_quest_conditional_rules>\n\n"
    )


def _load_always_on_context(root: Path | None = None) -> str:
    target_root = root if root is not None else _active_repo_root()
    sections: list[str] = []
    agents_md = target_root / ".agents/AGENTS.md"
    if agents_md.is_file():
        try:
            sections.append(
                f"## .agents/AGENTS.md\n{agents_md.read_text(encoding='utf-8', errors='replace').strip()}"
            )
        except OSError:
            pass

    rules_dir = target_root / ".agents/rules"
    other_rules: list[str] = []
    if rules_dir.is_dir():
        for rule_file in sorted(rules_dir.glob("*.md")):
            try:
                text = rule_file.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            rel = rule_file.relative_to(target_root).as_posix()
            meta = _parse_frontmatter(text)
            if meta.get("trigger") == "always_on":
                if rule_file.name == "workflow.md":
                    text = _rewrite_workflow_for_mcp(text)
                sections.append(f"## {rel}\n{text}")
            else:
                desc = meta.get("description", "")
                other_rules.append(f"- {rel}: {desc}" if desc else f"- {rel}")

    skills_dir = target_root / ".agents/skills"
    skill_entries: list[str] = []
    if skills_dir.is_dir():
        for skill_file in sorted(skills_dir.glob("*/SKILL.md")):
            try:
                text = skill_file.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            rel = skill_file.relative_to(target_root).as_posix()
            meta = _parse_frontmatter(text)
            desc = meta.get("description", "")
            skill_entries.append(f"- {rel}: {desc}" if desc else f"- {rel}")

    if not sections:
        return ""

    if other_rules:
        sections.append(
            "## Conditional rules (auto-injected when reading/editing matching files; also readable via read_file)\n"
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
        "- Use `shell` (and `shell_job` if a command backgrounds) for running single tests "
        "(`./run-tests.sh res://tests/...` in `cwd='game'`, `go test ./...`), `./scripts/check.sh`, "
        "`git status`, `git diff`, `git log`, `git grep`, `git commit`, and file listing. `shell` runs in a "
        "sandbox without outbound internet or `GH_TOKEN` and enforces repo hooks (`no-pkill.py`, "
        "`.githooks/pre-commit`, `.githooks/pre-push`) plus the UI-shots gate on commits; use `git_fetch`, "
        "`git_push` (supports `force_with_lease=True` on feature branches), "
        "`create_pr`, `update_pr`, `view_prs`, and `stack_link` for remote git and GitHub operations.\n"
        "- Before pushing a non-trivial branch (over 120 non-test lines, over 300 total lines, or touching "
        "`.agents/`, `.claude/`, `.github/`, `.githooks/`, or `scripts/`) or calling `create_pr`, call "
        "`review(action='context', ...)`, "
        "delegate the review to an independent `invoke_subagent` (role `Code Reviewer`) using the "
        "returned instructions and context, and record its exact report via `review(action='record', ...)` "
        "(never self-review, and never invoke `review.py` or `agy`).\n"
        "- When editing `mcp-bridge` itself, always run `.venv/bin/python -m unittest discover -s tests`, "
        "commit (`git_commit(repo='mcp-bridge', ...)` or `shell('git add ... && git commit -m ...', repo='mcp-bridge')` "
        "if `git_commit` is blocked by client policy), and push (`git_push(repo='mcp-bridge')`).\n"
        "- After editing `game/client/ui/`, run `shell('./ui-gallery.sh', cwd='game')` and call "
        "`read_file('game/build/ui_gallery/contact_sheet.png')` to satisfy `ui-shots-on-stop.py`. "
        "The Gemini desktop client strips MCP `ImageContent` blocks, so `read_file` stages a copy at "
        f"`STAGED_IMAGE` under `{STAGED_IMAGES_DIR}` (configurable via `MCP_IMAGE_STAGE_DIR` to point "
        "directly inside a connected folder so `client:view_file` can open it without a copy step; "
        "otherwise copy `STAGED_IMAGE` into `$GEMINI_WORKSPACE_DIR` via `client:run_command` and open it "
        "with `client:view_file`, and still link the contact sheet for the owner)."
    )

    return "<party_quest_repo_rules>\n" + "\n\n".join(sections) + "\n</party_quest_repo_rules>\n\n"


def _maybe_prepend_context(result: str, root: Path | None = None) -> str:
    target_root = root if root is not None else _active_repo_root()
    ctx = _load_always_on_context(target_root)
    if not ctx:
        return result
    digest = hashlib.sha256(ctx.encode("utf-8")).hexdigest()
    if not _STATE.claim_context_digest(digest):
        return result
    return ctx + result


def _prepend_context_for(
    result: str, root: Path, worktree: str, *, touched_path: Path | None = None
) -> str:
    out = result
    if touched_path is not None:
        cond = _load_matching_conditional_rules(touched_path, root)
        if cond:
            out = cond + out
    if worktree.strip() or root != _active_repo_root():
        return _maybe_prepend_context(out, root=root)
    return _maybe_prepend_context(out)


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


def _owning_party_quest_root(p: Path) -> Path | None:
    """Return the party-quest worktree root (or REPO_ROOT) that owns path p, or None if outside party-quest."""
    if p.is_relative_to(WORKTREES_DIR):
        rel = p.relative_to(WORKTREES_DIR)
        if not rel.parts:
            return REPO_ROOT
        cur = p if p.is_dir() else p.parent
        while cur != WORKTREES_DIR and cur.is_relative_to(WORKTREES_DIR):
            if (cur / ".git").exists():
                return cur.resolve()
            cur = cur.parent
        return (WORKTREES_DIR / rel.parts[0]).resolve()
    if p.is_relative_to(REPO_ROOT):
        return REPO_ROOT
    return None


def _safe_path(rel_path: str, for_write: bool = False, root: Path | None = None) -> Path:
    active_root = root if root is not None else _active_repo_root()
    allowed_roots = list(dict.fromkeys([active_root, REPO_ROOT, *EXTRA_ROOTS]))
    raw = Path(rel_path).expanduser()
    p = (raw if raw.is_absolute() else active_root / raw).resolve()
    matched_root = next((r for r in allowed_roots if p.is_relative_to(r)), None)
    if matched_root is None:
        raise ValueError("Path escapes ALLOWED_ROOTS")
    owning_pq = _owning_party_quest_root(p)
    rel = p.relative_to(owning_pq) if owning_pq is not None else p.relative_to(matched_root)
    reason = _check_blocked_path(rel, p.suffix, for_write=for_write)
    if reason:
        raise ValueError(reason)
    if for_write and (p in allowed_roots or (owning_pq is not None and p == owning_pq)):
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
    m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$", url)
    return m.group(1) if m else None


def _ssl_context() -> ssl.SSLContext:
    cafile = "/etc/ssl/cert.pem" if os.path.isfile("/etc/ssl/cert.pem") else None
    return ssl.create_default_context(cafile=cafile)


GITHUB_API_VERSION = "2022-11-28"
GITHUB_STACKS_API_VERSION = "2026-03-10"


def _github_token(env: dict[str, str]) -> str:
    return (env.get("GH_TOKEN") or env.get("GITHUB_TOKEN") or "").strip()


def _github_api_request(
    cwd: Path,
    method: str,
    endpoint: str,
    *,
    params: dict[str, str | int] | None = None,
    payload: dict | list | None = None,
    accept: str = "application/vnd.github+json",
    api_version: str = GITHUB_API_VERSION,
    timeout: int = 20,
) -> tuple[bool, object]:
    """Perform an HTTP request to the GitHub REST API for cwd's origin repo
    using Python OpenSSL (bypasses Go/gh macOS Keychain TLS OSStatus -26276
    in sandboxed MCP subprocesses). Returns (True, parsed_json_or_text) on
    success or (False, error_message) on failure."""
    env, secrets = _mcp_env()
    token = _github_token(env)
    if not token:
        return False, "exit_code=1\nGH_TOKEN is not configured in mcp-bridge/.env or environment."
    slug = _github_repo_slug(cwd)
    if not slug or "/" not in slug:
        return False, "exit_code=1\nCould not determine GitHub owner/repo from git origin remote."
    url = f"https://api.github.com/repos/{slug}/{endpoint.lstrip('/')}"
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": accept,
        "X-GitHub-Api-Version": api_version,
        "User-Agent": "party-quest-mcp",
    }
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, context=_ssl_context(), timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            if accept == "application/vnd.github+json":
                return True, json.loads(raw) if raw.strip() else {}
            return True, raw
    except urllib.error.HTTPError as err:
        detail = _scrub(err.read().decode("utf-8", errors="replace").strip(), secrets)
        return False, f"exit_code=1\nGitHub API HTTP {err.code}: {detail}"
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as err:
        return False, f"exit_code=1\nGitHub API request failed: {_scrub(str(err), secrets)}"


def _github_api_get(
    cwd: Path,
    endpoint: str,
    *,
    params: dict[str, str | int] | None = None,
    accept: str = "application/vnd.github+json",
    api_version: str = GITHUB_API_VERSION,
    timeout: int = 20,
) -> tuple[bool, object]:
    """Perform a GET request to the GitHub REST API for cwd's origin repo.
    Returns (True, parsed_json_or_text) on success or (False, error_message) on failure."""
    return _github_api_request(
        cwd,
        "GET",
        endpoint,
        params=params,
        accept=accept,
        api_version=api_version,
        timeout=timeout,
    )


def _github_graphql_request(
    cwd: Path,
    query: str,
    variables: dict | None = None,
    *,
    timeout: int = 30,
) -> tuple[bool, object]:
    """Perform a GitHub GraphQL API request using Python OpenSSL."""
    env, secrets = _mcp_env()
    token = _github_token(env)
    if not token:
        return False, "exit_code=1\nGH_TOKEN is not configured in mcp-bridge/.env or environment."
    body: dict[str, object] = {"query": query}
    if variables is not None:
        body["variables"] = variables
    data = json.dumps(body).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "User-Agent": "party-quest-mcp",
    }
    req = urllib.request.Request("https://api.github.com/graphql", data=data, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, context=_ssl_context(), timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            if isinstance(parsed, dict) and parsed.get("errors"):
                err_txt = _scrub(json.dumps(parsed["errors"]), secrets)
                return False, f"exit_code=1\nGitHub GraphQL error: {err_txt}"
            return True, parsed
    except urllib.error.HTTPError as err:
        detail = _scrub(err.read().decode("utf-8", errors="replace").strip(), secrets)
        return False, f"exit_code=1\nGitHub GraphQL HTTP {err.code}: {detail}"
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as err:
        return False, f"exit_code=1\nGitHub GraphQL request failed: {_scrub(str(err), secrets)}"


def _open_pr_base_api(cwd: Path, branch: str) -> str | None:
    """Return the base branch ref of branch's open GitHub PR via REST API
    (bypasses gh CLI Keychain TLS failures in sandboxed MCP subprocesses).
    Returns '' if no open PR exists, or None if the API is unavailable."""
    slug = _github_repo_slug(cwd)
    if not slug or "/" not in slug:
        return None
    owner = slug.split("/", 1)[0]
    ok, data = _github_api_get(
        cwd,
        "pulls",
        params={"head": f"{owner}:{branch}", "state": "open"},
        timeout=15,
    )
    if not ok:
        return None
    if not isinstance(data, list) or not data:
        return ""
    first = data[0]
    if isinstance(first, dict):
        base_ref = ((first.get("base") or {}).get("ref") or "").strip()
        if base_ref:
            return base_ref
    return "main"


_LAST_PR_CLOSES_QUERY = """query($owner: String!, $name: String!, $branch: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(headRefName: $branch, first: 100) {
      nodes { timelineItems(itemTypes: [CLOSED_EVENT], last: 1) {
        nodes { ... on ClosedEvent { createdAt } } } }
    }
  }
}"""


def _drop_stale_review_records(root: Path, branch: str) -> None:
    """Prune review records for `branch` written before its last closed PR via GraphQL.

    before-bash.py's own drop_stale_records() calls `gh api graphql`, which fails
    silently in sandboxed MCP subprocesses due to macOS Keychain TLS errors.
    """
    if not branch or not (root / ".agents/hooks/config.py").is_file():
        return
    try:
        cfg = _load_hooks_config(root)
    except (RuntimeError, OSError):
        return
    reviewed_dir = Path(cfg.REVIEWED_DIR)
    if not reviewed_dir.is_dir():
        return
    matching_shas: list[str] = []
    for entry in reviewed_dir.iterdir():
        if not re.fullmatch(r"[0-9a-f]{40}", entry.name) or not entry.is_file():
            continue
        try:
            parts = entry.read_text(encoding="utf-8", errors="replace").split()
        except OSError:
            continue
        if parts and parts[0] == branch:
            matching_shas.append(entry.name)
    if not matching_shas:
        return
    slug = _github_repo_slug(root)
    if not slug or "/" not in slug:
        return
    owner, name = slug.split("/", 1)
    ok, data = _github_graphql_request(
        root,
        _LAST_PR_CLOSES_QUERY,
        variables={"owner": owner, "name": name, "branch": branch},
        timeout=15,
    )
    if not ok or not isinstance(data, dict):
        return
    try:
        prs = data["data"]["repository"]["pullRequests"]["nodes"]
        closed_ts = [
            datetime.datetime.fromisoformat(event["createdAt"].replace("Z", "+00:00")).timestamp()
            for pr in prs
            for event in pr["timelineItems"]["nodes"]
            if isinstance(event, dict) and isinstance(event.get("createdAt"), str)
        ]
    except (KeyError, TypeError, ValueError):
        return
    if not closed_ts:
        return
    latest_close = max(closed_ts)
    for sha in matching_shas:
        base_path = reviewed_dir / sha
        try:
            if base_path.stat().st_mtime < latest_close:
                for suffix in ("", cfg.REPORT_SUFFIX, cfg.HASH_SUFFIX):
                    (reviewed_dir / (sha + suffix)).unlink(missing_ok=True)
        except OSError:
            continue


def _create_github_pr_api(
    cwd: Path, head: str, base: str, title: str, body: str, draft: bool
) -> str:
    """Create a GitHub PR via REST API using Python OpenSSL (bypasses Go/gh
    macOS Keychain TLS OSStatus -26276 in sandboxed MCP subprocesses)."""
    ok, data = _github_api_request(
        cwd,
        "POST",
        "pulls",
        payload={"title": title, "body": body, "head": head, "base": base, "draft": draft},
        timeout=30,
    )
    if not ok:
        return str(data)
    url = data.get("html_url", "") if isinstance(data, dict) else ""
    return f"exit_code=0\n{url}"


def _link_pr_stack_api(cwd: Path, top_branch: str) -> str:
    """Walk open PRs from top_branch down to main and link them into a GitHub
    stack via the REST API (bypasses gh CLI / stack-link.sh)."""
    slug = _github_repo_slug(cwd)
    if not slug or "/" not in slug:
        return "exit_code=1\nCould not determine GitHub owner/repo from git origin remote."
    owner = slug.split("/", 1)[0]

    pr_numbers: list[int] = []
    seen_branches: set[str] = set()
    branch = top_branch
    while branch != "main":
        if branch in seen_branches:
            return f"exit_code=1\nCycle detected in PR base branches at '{branch}'."
        seen_branches.add(branch)
        ok, data = _github_api_get(
            cwd,
            "pulls",
            params={"head": f"{owner}:{branch}", "state": "open", "per_page": 10},
        )
        if not ok:
            return str(data)
        prs = data if isinstance(data, list) else []
        if not prs:
            return f"exit_code=1\n{branch} has no open PR; open it before linking the stack."
        pr = prs[0]
        num = pr.get("number") if isinstance(pr, dict) else None
        base_ref = (pr.get("base") or {}).get("ref", "") if isinstance(pr, dict) else ""
        if not isinstance(num, int) or not base_ref:
            return f"exit_code=1\nUnexpected PR response for branch '{branch}'."
        pr_numbers.insert(0, num)
        branch = base_ref

    if len(pr_numbers) < 2:
        return f"exit_code=1\n{top_branch}'s PR is based on main: there's no stack to link."

    nums_str = " ".join(f"#{n}" for n in pr_numbers)
    ok_list, stacks_data = _github_api_get(
        cwd,
        "stacks",
        params={"pull_request": pr_numbers[0]},
        api_version=GITHUB_STACKS_API_VERSION,
    )
    existing_stack: dict | None = None
    if ok_list and isinstance(stacks_data, list) and stacks_data:
        first = stacks_data[0]
        if isinstance(first, dict) and first.get("number") is not None:
            existing_stack = first

    if existing_stack is not None:
        stack_num = existing_stack["number"]
        existing_nums = [
            p.get("number")
            for p in (existing_stack.get("pull_requests") or [])
            if isinstance(p, dict) and isinstance(p.get("number"), int)
        ]
        to_add = [n for n in pr_numbers if n not in existing_nums]
        if not to_add:
            return f"exit_code=0\nStack #{stack_num} already links PRs {nums_str} (bottom to top)."
        ok_add, add_data = _github_api_request(
            cwd,
            "POST",
            f"stacks/{stack_num}/add",
            payload={"pull_requests": to_add},
            api_version=GITHUB_STACKS_API_VERSION,
            timeout=30,
        )
        if not ok_add:
            return str(add_data)
        added_str = " ".join(f"#{n}" for n in to_add)
        return (
            f"exit_code=0\n"
            f"Appended PRs {added_str} to stack #{stack_num} (full stack: {nums_str}, bottom to top)."
        )

    ok_create, create_data = _github_api_request(
        cwd,
        "POST",
        "stacks",
        payload={"pull_requests": pr_numbers},
        api_version=GITHUB_STACKS_API_VERSION,
        timeout=30,
    )
    if not ok_create:
        return str(create_data)
    stack_num = create_data.get("number") if isinstance(create_data, dict) else None
    label = f"stack #{stack_num}" if stack_num is not None else "stack"
    return f"exit_code=0\nLinked {label} with PRs {nums_str} (bottom to top)."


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
        partial = _scrub(_strip_ansi(((stdout or "") + ("\n" + stderr if stderr else "")).strip()), secrets)
        msg = f"exit_code=124\nCommand timed out after {timeout}s: {' '.join(cmd)}"
        if partial:
            msg += f"\n{partial[-4000:]}"
        return _scrub(msg, secrets)
    out = _scrub(_strip_ansi(((stdout or "") + ("\n" + stderr if stderr else "")).strip()), secrets)
    out = _truncate_text(out, max_chars)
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


_MCP_REVIEW_HINT = (
    "\n\nMCP workflow: Do NOT run review.py or agy. Instead call "
    "review(action='context', base=...), delegate the review to an independent "
    "invoke_subagent (role 'Code Reviewer'), and save its report via "
    "review(action='record', report=..., base=...)."
)


def _append_mcp_review_hint(text: str) -> str:
    if ".agents/bin/review.py" in text and "MCP workflow: Do NOT run review.py" not in text:
        return text + _MCP_REVIEW_HINT
    return text


def _run_no_pkill_hook(command_line: str, cwd: Path, root: Path | None = None) -> tuple[bool, str]:
    """Run .agents/hooks/no-pkill.py 1:1 with Antigravity's JSON contract."""
    target_root = root if root is not None else _active_repo_root()
    hook = target_root / ".agents/hooks/no-pkill.py"
    if not hook.is_file():
        return True, ""
    env, secrets = _shell_env()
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
            timeout=15,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return False, "Blocked: .agents/hooks/no-pkill.py timed out after 15s"
    except OSError as err:
        return False, _scrub(f"Blocked: failed to run no-pkill.py: {err}", secrets)
    raw = _scrub(proc.stdout.strip(), secrets)
    try:
        data = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        err = _scrub((proc.stderr or proc.stdout).strip(), secrets)
        return False, f"Blocked: no-pkill.py returned invalid JSON (exit {proc.returncode}): {err}"
    decision = data.get("decision")
    reason = _scrub(str(data.get("reason") or ""), secrets)
    if decision == "deny":
        return False, reason or "Blocked by .agents/hooks/no-pkill.py"
    if proc.returncode != 0:
        err = _scrub((proc.stderr or proc.stdout).strip(), secrets)
        return False, f"Blocked: no-pkill.py exited {proc.returncode}: {err}"
    return True, reason


def _run_pre_commit_hook(root: Path | None = None) -> tuple[bool, str]:
    """Run .githooks/pre-commit directly so commits fail before staging or burning the UI latch."""
    target_root = root if root is not None else _active_repo_root()
    hook = target_root / ".githooks/pre-commit"
    if not hook.is_file():
        return True, ""
    env, secrets = _shell_env()
    try:
        proc = subprocess.run(
            ["/bin/bash", str(hook)],
            cwd=target_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return False, "Blocked: .githooks/pre-commit timed out after 60s"
    except OSError as err:
        return False, _scrub(f"Blocked: failed to run .githooks/pre-commit: {err}", secrets)
    combined = _scrub(
        _strip_ansi(((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()),
        secrets,
    )
    if proc.returncode != 0:
        return False, combined or f"Blocked by .githooks/pre-commit (exit {proc.returncode})"
    return True, combined


def _resolve_branch_tip(root: Path, branch: str) -> str | None:
    """Resolve branch to a full 40-char commit SHA (trying local branch then origin/<branch>)."""
    for ref in (f"refs/heads/{branch}^{{commit}}", f"refs/remotes/origin/{branch}^{{commit}}"):
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--verify", "-q", ref],
            capture_output=True,
            text=True,
            shell=False,
        )
        if proc.returncode == 0:
            sha = proc.stdout.strip()
            if re.fullmatch(r"[0-9a-f]{40}", sha):
                return sha
    return None


def _run_pre_push_hook(branch: str, root: Path | None = None, tip: str = "") -> tuple[bool, str]:
    """Run .githooks/pre-push for a branch, pruning stale review records via GraphQL first."""
    target_root = root if root is not None else _active_repo_root()
    hook = target_root / ".githooks/pre-push"
    if not hook.is_file():
        return True, ""
    resolved_tip = tip.strip() or _resolve_branch_tip(target_root, branch)
    if not resolved_tip:
        return (
            False,
            f"Blocked: could not resolve commit SHA for branch '{branch}' before running .githooks/pre-push. "
            "Run git_fetch first if the branch only exists on origin.",
        )
    _drop_stale_review_records(target_root, branch)
    env, secrets = _shell_env()
    stdin_line = f"refs/heads/{branch} {resolved_tip} refs/heads/{branch} {'0' * 40}\n"
    try:
        proc = subprocess.run(
            [sys.executable, str(hook)],
            input=stdin_line,
            cwd=target_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return False, "Blocked: .githooks/pre-push timed out after 60s"
    except OSError as err:
        return False, _scrub(f"Blocked: failed to run .githooks/pre-push: {err}", secrets)
    combined = _scrub(
        _strip_ansi(((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()),
        secrets,
    )
    if proc.returncode != 0:
        reason = _append_mcp_review_hint(combined or f"Blocked by .githooks/pre-push (exit {proc.returncode})")
        return False, reason
    return True, combined


def _run_before_bash_hook(command_line: str, cwd: Path, root: Path | None = None) -> tuple[bool, str]:
    """Run legacy .agents/hooks/before-bash.py 1:1 with Antigravity's JSON contract."""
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
        return False, _append_mcp_review_hint(reason) or "Blocked by .agents/hooks/before-bash.py"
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
    ui-shots-on-stop.py without spawning log-turn.py."""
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


def _ui_shots_latch_bypassed(target_root: Path, sid: str) -> bool:
    """Return True if ui-shots-on-stop.py allowed stop via its retry latch without fresh screenshots."""
    try:
        cfg = _load_hooks_config(target_root)
        log_path = Path(cfg.TURNS_DIR) / f"{sid}.jsonl"
        if not log_path.is_file():
            return False
        entries: list[dict] = []
        for raw_line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                obj = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                entries.append(obj)
        last_ui_edit = -1
        for idx, entry in enumerate(entries):
            if entry.get("tool") == "edit" and "/game/client/ui/" in str(entry.get("path", "")).replace("\\", "/"):
                last_ui_edit = idx
        if last_ui_edit < 0:
            return False
        if not any(entry.get("kept_going") for entry in entries):
            return False
        gallery_idx = -1
        sheet_read_after_gallery = False
        for idx in range(last_ui_edit + 1, len(entries)):
            entry = entries[idx]
            tool = entry.get("tool")
            if tool == "shell" and "ui-gallery.sh" in str(entry.get("command", "")):
                gallery_idx = idx
            elif (
                tool == "read"
                and gallery_idx >= 0
                and str(entry.get("path", "")).replace("\\", "/").endswith("/game/build/ui_gallery/contact_sheet.png")
            ):
                sheet_read_after_gallery = True
        return not sheet_read_after_gallery
    except (OSError, RuntimeError):
        return False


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
        err = _scrub((proc.stderr or proc.stdout).strip(), secrets)
        return False, f"Blocked: ui-shots-on-stop.py returned invalid JSON (exit {proc.returncode}): {err}"
    if data.get("decision") == "continue":
        return False, _scrub(str(data.get("reason") or "Blocked by ui-shots-on-stop.py"), secrets)
    if proc.returncode != 0:
        err = _scrub((proc.stderr or proc.stdout).strip(), secrets)
        return False, f"Blocked: ui-shots-on-stop.py exited {proc.returncode}: {err}"
    if _ui_shots_latch_bypassed(target_root, sid):
        return (
            True,
            "WARNING: UI screenshot gate (ui-shots-on-stop.py) was bypassed via its retry latch "
            "without fresh ui-gallery.sh / contact_sheet.png review after editing game/client/ui/. "
            "Tell the owner explicitly that the UI screenshot gate was bypassed.",
        )
    return True, ""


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
        if resolved == REPO_ROOT and resolved.is_dir():
            return resolved
        if resolved.is_relative_to(WORKTREES_DIR) and resolved.is_dir():
            owning = _owning_party_quest_root(resolved)
            if owning is not None and owning != REPO_ROOT:
                return owning
        raise ValueError(
            f"Worktree path must be REPO_ROOT or inside an existing worktree under .claude/worktrees: {worktree}"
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


def _run_edit_diagnostics(path: Path, root: Path) -> str:
    """Run fast, non-blocking single-file static checks after write_file/edit_file.

    Returns an empty string when clean or when no matching linter is available,
    or formatted `[diagnostics: ...]` blocks when issues are detected.
    """
    suffix = path.suffix.lower()
    if not suffix:
        try:
            with path.open("r", encoding="utf-8", errors="replace") as f:
                first_line = f.readline(200)
        except OSError:
            first_line = ""
        if first_line.startswith("#!"):
            if "python" in first_line:
                suffix = ".py"
            elif re.search(r"\b(?:ba|da|k|z)?sh\b", first_line):
                suffix = ".sh"
    env, secrets = _mcp_env()
    for key in SECRET_ENV_KEYS:
        env.pop(key, None)

    checks: list[tuple[str, list[str], Path, int, bool]] = []
    # Tuple fields: (tool_name, cmd, cwd, timeout, check_godot_errors)
    tmp_pycache: tempfile.TemporaryDirectory[str] | None = None

    if suffix == ".py":
        tmp_pycache = tempfile.TemporaryDirectory(prefix="mcp_pyc_")
        env["PYTHONPYCACHEPREFIX"] = tmp_pycache.name
        checks.append(("py_compile", [sys.executable, "-m", "py_compile", str(path)], root, 10, False))
    elif suffix == ".gd":
        game_dir = root / "game"
        if path.is_relative_to(game_dir):
            rel = path.relative_to(game_dir).as_posix()
            if shutil.which("gdstyle", path=env.get("PATH")):
                checks.append(
                    ("gdstyle", ["gdstyle", "check", "--no-color", "--max-warnings", "0", rel], game_dir, 10, False)
                )
            if shutil.which("godot", path=env.get("PATH")):
                checks.append(
                    (
                        "godot --check-only",
                        ["godot", "--headless", "--path", ".", "--check-only", "--script", f"res://{rel}"],
                        game_dir,
                        12,
                        True,
                    )
                )
    elif suffix == ".go":
        if shutil.which("go", path=env.get("PATH")):
            for sub in ("relay", "backend"):
                sub_dir = root / sub
                if path.is_relative_to(sub_dir):
                    rel_parent = path.parent.relative_to(sub_dir).as_posix()
                    pkg = "." if rel_parent in ("", ".") else f"./{rel_parent}"
                    checks.append((f"go vet ({sub})", ["go", "vet", pkg], sub_dir, 15, False))
                    break
    elif suffix == ".sh":
        if shutil.which("shellcheck", path=env.get("PATH")):
            checks.append(("shellcheck", ["shellcheck", "-x", str(path)], root, 10, False))

    if not checks:
        if tmp_pycache is not None:
            tmp_pycache.cleanup()
        return ""

    blocks: list[str] = []
    try:
        for tool_name, cmd, cwd, timeout, check_godot_errors in checks:
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=cwd,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    shell=False,
                )
            except subprocess.TimeoutExpired:
                blocks.append(f"[diagnostics: {tool_name} timed out after {timeout}s]")
                continue
            except OSError:
                continue

            combined = _scrub(
                _strip_ansi(((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()),
                secrets,
            )
            has_godot_err = check_godot_errors and (
                "SCRIPT ERROR:" in combined or "ERROR: Failed to load script" in combined
            )
            if proc.returncode == 0 and not has_godot_err:
                continue
            out = _truncate_text(combined, 4_000)
            blocks.append(f"[diagnostics: {tool_name} failed (exit {proc.returncode})]\n{out}")
    finally:
        if tmp_pycache is not None:
            tmp_pycache.cleanup()

    return ("\n\n" + "\n\n".join(blocks)) if blocks else ""


def _shell_env() -> tuple[dict[str, str], dict[str, str]]:
    """Build subprocess environment for `shell`, stripping GitHub tokens."""
    env, secrets = _mcp_env()
    for key in SECRET_ENV_KEYS:
        env.pop(key, None)
    return env, secrets


def _build_sandbox_profile(root: Path, repo: Literal["party-quest", "mcp-bridge"]) -> str:
    """Build a macOS Seatbelt (sandbox-exec) profile for `shell`.

    Allows normal tool execution while blocking:
    - Outbound non-localhost network access (prevents data exfiltration)
    - File writes outside the active repo/worktree, git metadata, /tmp, /dev, and tool caches
    - File reads of sensitive credential directories, mcp-bridge/.env, and repo .env/build.env files
    """
    home = Path.home().resolve()
    resolved_root = root.resolve()
    write_paths: list[Path] = [
        resolved_root,
        Path("/dev"),
        Path("/tmp"),
        Path("/private/tmp"),
        Path(tempfile.gettempdir()).resolve(),
        home / "Library/Caches",
        home / "Library/Application Support/Godot",
        home / "go/pkg",
        home / ".cache",
        home / ".local/state/party-quest",
    ]
    if repo == "party-quest" and resolved_root != REPO_ROOT:
        write_paths.append((REPO_ROOT / ".git").resolve())

    # Deduplicate while preserving order
    seen: set[str] = set()
    unique_writes: list[str] = []
    for p in write_paths:
        s = str(p)
        if s not in seen:
            seen.add(s)
            unique_writes.append(s)

    deny_read_subpaths = [
        home / ".ssh",
        home / ".aws",
        home / ".gnupg",
        home / ".kube",
        home / ".config/gh",
        home / "Library/Keychains",
    ]
    deny_read_literals_raw = [
        home / ".netrc",
        (MCP_DIR / ".env").resolve(),
        (resolved_root / ".env").resolve(),
        (resolved_root / "build.env").resolve(),
        (REPO_ROOT / ".env").resolve(),
        (REPO_ROOT / "build.env").resolve(),
    ]
    deny_seen: set[str] = set()
    deny_read_literals: list[str] = []
    for dl in deny_read_literals_raw:
        s = str(dl)
        if s not in deny_seen:
            deny_seen.add(s)
            deny_read_literals.append(s)

    lines = [
        "(version 1)",
        "(allow default)",
        "(deny network-outbound (remote ip))",
        '(allow network-outbound (remote ip "localhost:*"))',
        "(deny file-write*)",
    ]
    for wp in unique_writes:
        lines.append(f'(allow file-write* (subpath "{_sbpl_escape(wp)}"))')
    for dp in deny_read_subpaths:
        lines.append(f'(deny file-read* (subpath "{_sbpl_escape(str(dp))}"))')
    for dl in deny_read_literals:
        lines.append(f'(deny file-read* (literal "{_sbpl_escape(dl)}"))')
        lines.append(f'(deny file-write* (literal "{_sbpl_escape(dl)}"))')
    return "\n".join(lines) + "\n"


_SANDBOX_AVAILABLE: bool | None = None


def _sandbox_enabled() -> bool:
    global _SANDBOX_AVAILABLE
    if os.environ.get("MCP_DISABLE_SANDBOX", "").strip() == "1":
        return False
    if sys.platform != "darwin" or not os.path.isfile("/usr/bin/sandbox-exec"):
        return False
    if _SANDBOX_AVAILABLE is None:
        try:
            probe = subprocess.run(
                ["/usr/bin/sandbox-exec", "-p", "(version 1) (allow default)", "/usr/bin/true"],
                capture_output=True,
                timeout=5,
                shell=False,
            )
            _SANDBOX_AVAILABLE = probe.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            _SANDBOX_AVAILABLE = False
    return _SANDBOX_AVAILABLE


def _shell_git_push_targets(command: str, root: Path) -> list[str] | None:
    """If any command segment runs `git ... push`, return target branch names (or None)."""
    return _shell_parser_git_push_targets(command, root, _current_branch)


def _snapshot_ui_files(root: Path) -> dict[str, tuple[int, int]]:
    """Snapshot (mtime_ns, size) for files under game/client/ui/ to detect shell-based UI edits."""
    ui_dir = root / "game/client/ui"
    if not ui_dir.is_dir():
        return {}
    snap: dict[str, tuple[int, int]] = {}
    try:
        for dirpath, _, filenames in os.walk(ui_dir):
            for fn in filenames:
                fpath = Path(dirpath) / fn
                try:
                    st = fpath.stat()
                    snap[str(fpath)] = (st.st_mtime_ns, st.st_size)
                except OSError:
                    continue
    except OSError:
        return {}
    return snap


def _dirty_ui_files(root: Path) -> set[str] | None:
    """Return paths under game/client/ui/ that are dirty in git status, or None if git fails.

    Used to avoid logging clean git history operations (rebase, merge, checkout, pull, reset)
    that update game/client/ui/ files on disk to match HEAD as shell-based UI edits.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "-z", "-uall", "--", "game/client/ui"],
            capture_output=True,
            text=True,
            timeout=10,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    dirty: set[str] = set()
    entries = proc.stdout.split("\0")
    i = 0
    while i < len(entries):
        rec = entries[i]
        i += 1
        if len(rec) < 4:
            continue
        status = rec[:2]
        rel = rec[3:]
        dirty.add(str(root / rel))
        if status[0] in ("R", "C") or status[1] in ("R", "C"):
            if i < len(entries):
                old_rel = entries[i]
                i += 1
                if old_rel:
                    dirty.add(str(root / old_rel))
    return dirty


class _ShellJob:
    """Background-capable shell command with non-blocking output capture."""

    def __init__(
        self,
        job_id: str,
        command: str,
        cwd: Path,
        repo: Literal["party-quest", "mcp-bridge"],
        root: Path,
        worktree: str,
        proc: subprocess.Popen[str],
        secrets: dict[str, str],
        ui_snapshot_before: dict[str, tuple[int, int]] | None = None,
    ) -> None:
        self.job_id = job_id
        self.command = command
        self.cwd = cwd
        self.repo = repo
        self.root = root
        self.worktree = worktree
        self.proc = proc
        self.secrets = secrets
        self._ui_snapshot_before = ui_snapshot_before
        self.started_at = time.time()
        self.finished_at: float | None = None
        self.exit_code: int | None = None
        self.killed = False
        self._chunks: list[str] = []
        self._buf_len = 0
        self._lock = threading.Lock()
        self.done_event = threading.Event()
        self._ui_logged = False
        self._reader = threading.Thread(target=self._drain, daemon=True)
        self._reader.start()

    def _drain(self) -> None:
        try:
            assert self.proc.stdout is not None
            for line in self.proc.stdout:
                with self._lock:
                    self._chunks.append(line)
                    self._buf_len += len(line)
                    # Cap in-memory buffer to avoid unbounded growth on noisy runs
                    if self._buf_len > SHELL_MAX_OUTPUT_CHARS * 4:
                        joined = "".join(self._chunks)
                        kept = _truncate_text(joined, SHELL_MAX_OUTPUT_CHARS * 2)
                        self._chunks = [kept]
                        self._buf_len = len(kept)
        except (OSError, ValueError):
            pass
        finally:
            try:
                if self.proc.stdout is not None:
                    self.proc.stdout.close()
            except OSError:
                pass
            rc = self.proc.wait()
            with self._lock:
                self.exit_code = rc
                self.finished_at = time.time()
            changed_ui: list[str] = []
            if self.repo == "party-quest" and self._ui_snapshot_before is not None:
                after = _snapshot_ui_files(self.root)
                changed_ui = sorted(
                    {p for p, meta in after.items() if self._ui_snapshot_before.get(p) != meta}
                    | {p for p in self._ui_snapshot_before if p not in after}
                )
                if changed_ui:
                    dirty_ui = _dirty_ui_files(self.root)
                    if dirty_ui is not None:
                        changed_ui = [p for p in changed_ui if p in dirty_ui]
                for ui_path in changed_ui:
                    _log_turn_event("edit", ui_path, root=self.root)
            if (
                rc == 0
                and self.repo == "party-quest"
                and not self._ui_logged
                and _is_ui_turn_event("shell", self.command)
            ):
                self._ui_logged = True
                _log_turn_event("shell", self.command, root=self.root)
            if rc == 0 and self.repo == "party-quest" and _shell_invokes_git_commit(self.command):
                if not changed_ui:
                    _reset_turn_id(root=self.root)
            self.done_event.set()

    def output(self) -> str:
        with self._lock:
            raw = "".join(self._chunks)
        cleaned = _scrub(_strip_ansi(raw).strip(), self.secrets)
        return _truncate_text(cleaned, SHELL_MAX_OUTPUT_CHARS)

    def kill(self) -> None:
        with self._lock:
            if self.exit_code is not None or self.done_event.is_set():
                return
            self.killed = True
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except OSError:
            try:
                self.proc.kill()
            except OSError:
                pass
        self.done_event.wait(timeout=5)


_SHELL_JOBS: dict[str, _ShellJob] = {}
_SHELL_JOBS_LOCK = threading.Lock()


def _cleanup_shell_jobs() -> None:
    """Kill any still-running background shell jobs when the MCP server shuts down."""
    with _SHELL_JOBS_LOCK:
        jobs = list(_SHELL_JOBS.values())
        _SHELL_JOBS.clear()
    for job in jobs:
        if not job.done_event.is_set():
            try:
                job.kill()
            except Exception:
                pass


atexit.register(_cleanup_shell_jobs)


def _prune_shell_jobs() -> None:
    now = time.time()
    with _SHELL_JOBS_LOCK:
        expired = [
            jid
            for jid, job in _SHELL_JOBS.items()
            if job.finished_at is not None and (now - job.finished_at) >= SHELL_JOB_TTL_SECONDS
        ]
        for jid in expired:
            _SHELL_JOBS.pop(jid, None)
        if len(_SHELL_JOBS) > SHELL_MAX_JOBS:
            finished_oldest = sorted(
                ((job.finished_at, jid) for jid, job in _SHELL_JOBS.items() if job.finished_at is not None)
            )
            for _, jid in finished_oldest[: len(_SHELL_JOBS) - SHELL_MAX_JOBS]:
                _SHELL_JOBS.pop(jid, None)


def _resolve_shell_cwd(root: Path, cwd: str) -> Path:
    cleaned = cwd.strip()
    if not cleaned or cleaned == ".":
        return root
    raw = Path(cleaned).expanduser()
    target = (raw if raw.is_absolute() else root / raw).resolve()
    if not target.is_relative_to(root):
        raise ValueError(f"cwd escapes repo root: {cwd}")
    if not target.is_dir():
        raise ValueError(f"cwd directory not found: {cwd}")
    return target


def _format_shell_result(job: _ShellJob) -> tuple[str, bool]:
    done = job.done_event.is_set()
    out = job.output()
    if done:
        status_prefix = "status=killed\n" if job.killed else ""
        code = job.exit_code if job.exit_code is not None else -1
        return f"{status_prefix}exit_code={code}\n{out}".rstrip(), True
    elapsed = int(time.time() - job.started_at)
    parts = [
        "status=running",
        f"job_id={job.job_id}",
        f"elapsed={elapsed}s",
    ]
    if out:
        parts.append(out[-4_000:])
    parts.append(
        f"Still running. Call shell_job(job_id='{job.job_id}', action='poll') to wait for more output "
        f"or shell_job(job_id='{job.job_id}', action='kill') to stop it."
    )
    return "\n".join(parts), False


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
        state_desc = "in-memory" if _use_in_memory_state() else str(_state_dir())
        sandbox_desc = "enabled" if _sandbox_enabled() else "disabled"
        lines = [
            f"ACTIVE_ROOT={_active_repo_root()}",
            f"REPO_ROOT={REPO_ROOT}",
            f"MCP_FILE={Path(__file__).resolve()}",
            f"STATE_DIR={state_desc}",
            f"SANDBOX={sandbox_desc}",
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
                _STATE.reset_sent_rules()
                return f"{out}\nACTIVE_ROOT={wt_path}"
        return out

    if action == "use":
        if not branch.strip() or branch.strip() == "main":
            _set_active_repo_root(REPO_ROOT)
            return f"ACTIVE_ROOT={REPO_ROOT}"
        target = _validate_ref(branch, "branch name")
        wt_path = (WORKTREES_DIR / target).resolve()
        if not wt_path.is_dir() or not wt_path.is_relative_to(WORKTREES_DIR):
            raise ValueError(f"Worktree not found: {wt_path}")
        _set_active_repo_root(wt_path)
        wt_script = wt_path / ".agents/bin/worktree.sh"
        if wt_script.is_file():
            inc_out = _run(["./.agents/bin/worktree.sh", "include"], cwd=wt_path, timeout=30)
            if not inc_out.startswith("exit_code=0\n"):
                return f"ACTIVE_ROOT={wt_path}\nWARNING: worktree.sh include failed:\n{inc_out}"
        return f"ACTIVE_ROOT={wt_path}"

    if action == "done":
        target = _validate_ref(branch, "branch name")
        wt_path = (WORKTREES_DIR / target).resolve()
        was_active = _active_repo_root() == wt_path
        out = _run(["./.agents/bin/worktree.sh", "done", target], cwd=REPO_ROOT, timeout=120)
        if out.startswith("exit_code=0\n"):
            _reset_turn_id(root=wt_path)
            if was_active:
                _set_active_repo_root(REPO_ROOT)
                _reset_turn_id(root=REPO_ROOT)
                return f"{out}\nACTIVE_ROOT={REPO_ROOT}"
        return out

    raise ValueError(f"Invalid worktree action: {action}")


@mcp.tool()
def read_file(
    path: str, start_line: int = 1, end_line: int = 300, worktree: str = ""
) -> str | list[TextContent | ImageContent]:
    """Read lines [start_line, end_line] (1-indexed) from a repo file, or return image content for images."""
    active_root = _resolve_party_quest_root(worktree)
    p = _safe_path(path, root=active_root)
    if not p.is_file():
        raise ValueError(f"File not found: {path}")
    owning_root = _owning_party_quest_root(p)
    in_party_quest = owning_root is not None
    effective_root = owning_root if owning_root is not None else active_root
    suffix = p.suffix.lower()
    if suffix in BINARY_IMAGE_SUFFIXES:
        size = p.stat().st_size
        if size > MAX_IMAGE_BYTES:
            raise ValueError(f"Image exceeds {MAX_IMAGE_BYTES} byte limit ({size} bytes): {path}")
        mime = IMAGE_MIME_TYPES[suffix]
        raw_bytes = p.read_bytes()
        encoded = base64.b64encode(raw_bytes).decode("ascii")
        staged_note = ""
        try:
            path_hash = hashlib.sha256(str(p).encode("utf-8")).hexdigest()[:10]
            staged_path = STAGED_IMAGES_DIR / f"{path_hash}_{p.name}"
            _atomic_write_bytes(staged_path, raw_bytes, mode=0o644, dir_mode=0o755)
            staged_note = f"\nSTAGED_IMAGE={staged_path}"
        except OSError:
            pass
        # Log the read event so ui-shots-on-stop.py is unblocked after ui_gallery runs.
        # Clients that support ImageContent receive the image; in the Gemini desktop client
        # (which strips ImageContent), the agent can copy STAGED_IMAGE into $GEMINI_WORKSPACE_DIR
        # and inspect it with client:view_file, and still link the contact sheet for the owner.
        if in_party_quest:
            if worktree.strip() or effective_root != active_root:
                _log_turn_event("read", str(p), root=effective_root)
            else:
                _log_turn_event("read", str(p))
        header = f"# {path} (image, {size} bytes, {mime}){staged_note}"
        if in_party_quest:
            header = _prepend_context_for(header, effective_root, worktree, touched_path=p)
        return [
            TextContent(type="text", text=header),
            ImageContent(type="image", data=encoded, mime_type=mime),
        ]
    size = p.stat().st_size
    if size > MAX_READ_BYTES:
        raise ValueError(f"File exceeds {MAX_READ_BYTES} byte limit ({size} bytes): {path}")
    if in_party_quest:
        if worktree.strip() or effective_root != active_root:
            _log_turn_event("read", str(p), root=effective_root)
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
        out = _truncate_text(out, MAX_READ_OUTPUT_CHARS)
    return _prepend_context_for(out, effective_root, worktree, touched_path=p) if in_party_quest else out


@mcp.tool()
def write_file(path: str, content: str, worktree: str = "") -> str:
    """Write full contents to a file inside the active (or specified) root or allowed extra root, running fast inline diagnostics."""
    active_root = _resolve_party_quest_root(worktree)
    p = _safe_path(path, for_write=True, root=active_root)
    if p.is_dir():
        raise ValueError(f"Path is a directory: {path}")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    owning_root = _owning_party_quest_root(p)
    in_party_quest = owning_root is not None
    effective_root = owning_root if owning_root is not None else active_root
    if in_party_quest:
        if worktree.strip() or effective_root != active_root:
            _log_turn_event("edit", str(p), root=effective_root)
        else:
            _log_turn_event("edit", str(p))
    byte_count = len(content.encode("utf-8"))
    diag_root = effective_root if in_party_quest else (MCP_DIR if p.is_relative_to(MCP_DIR) else p.parent)
    diag = _run_edit_diagnostics(p, diag_root)
    out = f"Wrote {byte_count} bytes to {path}{diag}"
    return _prepend_context_for(out, effective_root, worktree, touched_path=p) if in_party_quest else out


@mcp.tool()
def edit_file(
    path: str, old_string: str, new_string: str, replace_all: bool = False, worktree: str = ""
) -> str:
    """Replace an exact substring in an existing file inside the active (or specified) root or allowed extra root, running fast inline diagnostics."""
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
    owning_root = _owning_party_quest_root(p)
    in_party_quest = owning_root is not None
    effective_root = owning_root if owning_root is not None else active_root
    if in_party_quest:
        if worktree.strip() or effective_root != active_root:
            _log_turn_event("edit", str(p), root=effective_root)
        else:
            _log_turn_event("edit", str(p))
    replaced = count if replace_all else 1
    diag_root = effective_root if in_party_quest else (MCP_DIR if p.is_relative_to(MCP_DIR) else p.parent)
    diag = _run_edit_diagnostics(p, diag_root)
    out = f"Updated {path} ({replaced} replacement(s)){diag}"
    return _prepend_context_for(out, effective_root, worktree, touched_path=p) if in_party_quest else out


@mcp.tool()
def shell(
    command: str,
    cwd: str = "",
    repo: Literal["party-quest", "mcp-bridge"] = "party-quest",
    worktree: str = "",
    wait_seconds: int = 25,
    background: bool = False,
) -> str:
    """Run a sandboxed bash command in party-quest (active/specified worktree) or mcp-bridge.

    Runs inside a macOS sandbox (no outbound internet, writes restricted to the active repo/tmp/caches,
    credentials and GH_TOKEN blocked) and enforces .agents/hooks/no-pkill.py and .githooks/
    (with .agents/hooks/before-bash.py fallback for older worktrees) for party-quest.
    If the command is still running after wait_seconds (or background=True), returns a job_id to poll
    or kill via shell_job so long commands like check.sh or ui-gallery.sh never hit MCP timeouts.
    """
    cleaned = command.strip()
    if not cleaned:
        raise ValueError("command must be non-empty")
    wait = max(0, min(SHELL_MAX_WAIT_SECONDS, int(wait_seconds)))
    root = _resolve_git_root(repo, worktree=worktree)
    run_cwd = _resolve_shell_cwd(root, cwd)

    pre_notes: list[str] = []
    if repo == "party-quest":
        blocked_review = _shell_invokes_blocked_review(cleaned)
        if blocked_review:
            return _prepend_context_for(blocked_review, root, worktree)
        hook_bypass = _shell_bypasses_git_hooks(cleaned)
        if hook_bypass:
            return _prepend_context_for(hook_bypass, root, worktree)
        bulk_push_flag = _shell_git_push_has_bulk_flag(cleaned)
        if bulk_push_flag:
            return _prepend_context_for(
                f"Refused: git push {bulk_push_flag} is blocked. Push a single feature branch.", root, worktree
            )
        push_targets = _shell_git_push_targets(cleaned, run_cwd)
        uses_githooks = (
            (root / ".agents/hooks/no-pkill.py").is_file()
            or (root / ".githooks/pre-commit").is_file()
            or (root / ".githooks/pre-push").is_file()
        )
        if uses_githooks:
            ok_pkill, pkill_note = _run_no_pkill_hook(cleaned, run_cwd, root=root)
            if not ok_pkill:
                return _prepend_context_for(pkill_note, root, worktree)
            if pkill_note:
                pre_notes.append(pkill_note)
            if push_targets is not None:
                for target_branch in push_targets:
                    if target_branch in {"main", "master", "HEAD"}:
                        return _prepend_context_for(
                            f"Refused: cannot push '{target_branch}'. Use a feature branch.", root, worktree
                        )
                    ok_push, push_note = _run_pre_push_hook(target_branch, root=root)
                    if not ok_push:
                        return _prepend_context_for(push_note, root, worktree)
                    if push_note:
                        pre_notes.append(push_note)
            if _shell_invokes_git_commit(cleaned):
                ok_commit, commit_note = _run_pre_commit_hook(root=root)
                if not ok_commit:
                    return _prepend_context_for(commit_note, root, worktree)
                if commit_note:
                    pre_notes.append(commit_note)
            if _shell_invokes_gh_pr_create(cleaned):
                is_draft_pr = any(
                    tok in {"--draft", "-d"}
                    for seg in _parse_shell_commands(cleaned)
                    if Path(seg[0]).name == "gh"
                    for tok in seg[1:]
                )
                if not is_draft_pr:
                    try:
                        pr_branch = _current_branch(run_cwd)
                    except ValueError:
                        pr_branch = ""
                    if pr_branch and pr_branch not in {"main", "master", "HEAD"}:
                        ok_pr, pr_note = _run_pre_push_hook(pr_branch, root=root)
                        if not ok_pr:
                            return _prepend_context_for(pr_note, root, worktree)
                        if pr_note:
                            pre_notes.append(pr_note)
        else:
            all_push_resolved = False
            if push_targets is not None:
                all_push_resolved = True
                for target_branch in push_targets:
                    if target_branch in {"main", "master", "HEAD"}:
                        return _prepend_context_for(
                            f"Refused: cannot push '{target_branch}'. Use a feature branch.", root, worktree
                        )
                    pr_base = _open_pr_base_api(root, target_branch)
                    if pr_base is None:
                        all_push_resolved = False
                    elif pr_base:
                        _drop_stale_review_records(root, target_branch)
                        cmd_str = f"gh pr create --head {shlex.quote(target_branch)} --base {shlex.quote(pr_base)}"
                        ok_pr_gate, pr_note = (
                            _run_before_bash_hook(cmd_str, root, root=root)
                            if worktree.strip()
                            else _run_before_bash_hook(cmd_str, root)
                        )
                        if not ok_pr_gate:
                            return _prepend_context_for(pr_note, root, worktree)
                        if pr_note:
                            pre_notes.append(pr_note)
            # When git push open-PR status was already resolved via REST API, avoid
            # sending raw `git push` to before-bash.py (which stalls on `gh pr view`
            # under macOS Keychain TLS and would double-run the review gate).
            hook_cmd: str | None = cleaned
            if push_targets is not None and all_push_resolved:
                non_push_segs = [
                    seg
                    for seg in _parse_shell_commands(cleaned)
                    if not ((sub := _git_subcommand_index(seg)) is not None and sub[0] == "push")
                ]
                hook_cmd = " ; ".join(shlex.join(seg) for seg in non_push_segs) if non_push_segs else None
            if hook_cmd is not None:
                ok_hook, hook_note = (
                    _run_before_bash_hook(hook_cmd, run_cwd, root=root)
                    if worktree.strip()
                    else _run_before_bash_hook(hook_cmd, run_cwd)
                )
                if not ok_hook:
                    return _prepend_context_for(hook_note, root, worktree)
                if hook_note:
                    pre_notes.append(hook_note)
        # Run ui-shots-on-stop.py last so refused commands do not burn its one-time retry latch.
        if _shell_invokes_git_commit(cleaned) or _shell_invokes_gh_pr_create(cleaned):
            ok_ui, ui_note = (
                _run_ui_shots_hook(root=root) if worktree.strip() else _run_ui_shots_hook()
            )
            if not ok_ui:
                return _prepend_context_for(ui_note, root, worktree)
            if ui_note:
                pre_notes.append(ui_note)
    elif repo == "mcp-bridge" and _shell_invokes_git_commit(cleaned):
        ok_compile, compile_err = _py_compile_mcp_bridge()
        if not ok_compile:
            return compile_err
        ok_tests, test_err = _run_mcp_bridge_tests()
        if not ok_tests:
            return test_err

    ui_snapshot_before = _snapshot_ui_files(root) if repo == "party-quest" else None
    _prune_shell_jobs()
    env, secrets = _shell_env()
    if _sandbox_enabled():
        profile = _build_sandbox_profile(root, repo)
        argv = ["/usr/bin/sandbox-exec", "-p", profile, "/bin/bash", "-lc", cleaned]
    else:
        argv = ["/bin/bash", "-lc", cleaned]

    try:
        proc = subprocess.Popen(
            argv,
            cwd=run_cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            shell=False,
            start_new_session=True,
        )
    except OSError as err:
        out = _scrub(f"exit_code=127\nFailed to execute shell command: {err}", secrets)
        return _prepend_context_for(out, root, worktree) if repo == "party-quest" else out

    job_id = uuid.uuid4().hex[:10]
    job = _ShellJob(
        job_id,
        cleaned,
        run_cwd,
        repo,
        root,
        worktree,
        proc,
        secrets,
        ui_snapshot_before=ui_snapshot_before,
    )
    with _SHELL_JOBS_LOCK:
        _SHELL_JOBS[job_id] = job

    if not background and wait > 0:
        job.done_event.wait(timeout=wait)

    res, done = _format_shell_result(job)
    if pre_notes:
        res = "\n".join(pre_notes + [res]).strip()
    if done:
        with _SHELL_JOBS_LOCK:
            _SHELL_JOBS.pop(job_id, None)
    return _prepend_context_for(res, root, worktree) if repo == "party-quest" else res


@mcp.tool()
def shell_job(
    job_id: str,
    action: Literal["poll", "kill"] = "poll",
    wait_seconds: int = 25,
) -> str:
    """Poll output/completion of a background shell job or kill it."""
    jid = job_id.strip()
    with _SHELL_JOBS_LOCK:
        job = _SHELL_JOBS.get(jid)
    if job is None:
        raise ValueError(f"Unknown or expired shell job_id: {job_id}")
    if action == "kill":
        job.kill()
        res, done = _format_shell_result(job)
        if done:
            with _SHELL_JOBS_LOCK:
                _SHELL_JOBS.pop(jid, None)
        return res
    if action == "poll":
        wait = max(0, min(SHELL_MAX_WAIT_SECONDS, int(wait_seconds)))
        if wait > 0 and not job.done_event.is_set():
            job.done_event.wait(timeout=wait)
        res, done = _format_shell_result(job)
        if done:
            with _SHELL_JOBS_LOCK:
                _SHELL_JOBS.pop(jid, None)
        return res
    raise ValueError(f"Invalid shell_job action: {action}")


def _check_staging_secrets(root: Path, rels: list[str] | None = None) -> None:
    """Fail closed if git status shows any non-deleted blocked/secret file in the staging scope."""
    cmd = ["git", "status", "--porcelain", "-uall", "-z"]
    if rels:
        cmd.extend(["--", *rels])
    action_label = "git add" if rels else "git add -A"
    try:
        st = subprocess.run(cmd, cwd=root, capture_output=True, text=True, shell=False)
    except OSError as err:
        raise ValueError(f"Failed to inspect working tree before {action_label}: {err}") from err
    if st.returncode != 0:
        err_detail = (st.stderr or st.stdout or "").strip()
        raise ValueError(f"git status failed before {action_label} (exit {st.returncode}): {err_detail}")
    if not st.stdout:
        return
    tokens = st.stdout.split("\0")
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if len(entry) < 4:
            continue
        code = entry[:2]
        rel_str = entry[3:]
        if code[0] in {"R", "C"} and i < len(tokens):
            # Next NUL-delimited entry is the original path of a rename/copy
            i += 1
        if code in {" D", "D "}:
            continue
        rel_path = Path(rel_str)
        reason = _check_blocked_path(rel_path, rel_path.suffix, for_write=True)
        if reason:
            raise ValueError(f"{reason} (refusing {action_label}): {rel_str}")


def _stage_paths(
    root: Path,
    repo: Literal["party-quest", "mcp-bridge"],
    paths: list[str] | None,
) -> str:
    if not paths:
        _check_staging_secrets(root)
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
    _check_staging_secrets(root, rels)
    return _run(["git", "add", "--", *rels], cwd=root)


def _py_compile_mcp_bridge() -> tuple[bool, str]:
    """Compile all top-level Python files in MCP_DIR using a temporary pycache directory."""
    py_files = sorted(str(p) for p in MCP_DIR.glob("*.py") if p.is_file())
    if not py_files:
        return True, ""
    env, secrets = _shell_env()
    with tempfile.TemporaryDirectory(prefix="mcp_pyc_") as tmp_pycache:
        env["PYTHONPYCACHEPREFIX"] = tmp_pycache
        try:
            check = subprocess.run(
                [sys.executable, "-m", "py_compile", *py_files],
                cwd=MCP_DIR,
                env=env,
                capture_output=True,
                text=True,
                shell=False,
            )
        except OSError as err:
            return False, _scrub(f"Refused: failed to run py_compile: {err}", secrets)
    if check.returncode != 0:
        out = _scrub(f"{check.stdout}{check.stderr}".strip(), secrets)
        return False, f"Refused: py_compile failed:\n{out}"
    return True, ""


def _run_mcp_bridge_tests() -> tuple[bool, str]:
    tests_dir = MCP_DIR / "tests"
    if not tests_dir.is_dir():
        return True, ""
    env, secrets = _shell_env()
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
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return False, "Refused: mcp-bridge tests timed out after 120s"
    except OSError as err:
        return False, _scrub(f"Refused: failed to run mcp-bridge tests: {err}", secrets)
    if proc.returncode != 0:
        out = _scrub((proc.stdout + ("\n" + proc.stderr if proc.stderr else "")).strip(), secrets)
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
    if not message.strip():
        raise ValueError("message must be non-empty")
    root = _resolve_git_root(repo, worktree=worktree)
    if repo == "mcp-bridge":
        ok_compile, compile_err = _py_compile_mcp_bridge()
        if not ok_compile:
            return compile_err
        ok_tests, test_err = _run_mcp_bridge_tests()
        if not ok_tests:
            return test_err
        add_out = _stage_paths(MCP_DIR, "mcp-bridge", paths)
        if not add_out.startswith("exit_code=0\n"):
            return f"Refused: git add failed:\n{add_out}"
        return _run(["git", "commit", "-m", message], cwd=MCP_DIR)

    if (root / ".githooks/pre-commit").is_file():
        ok_hook, hook_note = _run_pre_commit_hook(root=root)
    else:
        ok_hook, hook_note = (
            _run_before_bash_hook(f"git commit -m {shlex.quote(message)}", root, root=root)
            if worktree.strip()
            else _run_before_bash_hook(f"git commit -m {shlex.quote(message)}", root)
        )
    if not ok_hook:
        return _prepend_context_for(hook_note, root, worktree)
    ok_ui, ui_reason = _run_ui_shots_hook(root=root) if worktree.strip() else _run_ui_shots_hook()
    if not ok_ui:
        return _prepend_context_for(ui_reason, root, worktree)
    add_out = _stage_paths(root, "party-quest", paths)
    if not add_out.startswith("exit_code=0\n"):
        return _prepend_context_for(f"Refused: git add failed:\n{add_out}", root, worktree)
    out = _run(["git", "commit", "-m", message], cwd=root)
    if out.startswith("exit_code=0\n"):
        _reset_turn_id(root=root)
    notes = [n for n in (ui_reason, hook_note) if n and n not in out]
    res = "\n".join(notes + [out]).strip() if notes else out
    return _prepend_context_for(res, root, worktree)


@mcp.tool()
def git_fetch(
    remote: str = "origin",
    ref: str = "",
    prune: bool = False,
    repo: Literal["party-quest", "mcp-bridge"] = "party-quest",
    worktree: str = "",
) -> str:
    """Fetch remote refs from a git remote without modifying the working tree."""
    root = _resolve_git_root(repo, worktree=worktree)
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", remote):
        raise ValueError("Invalid remote name")
    cmd = ["git", "fetch"]
    if prune:
        cmd.append("--prune")
    cmd.extend(["--", remote])
    target_ref = ref.strip()
    if target_ref:
        cmd.append(_validate_ref(target_ref, "ref"))
    out = _run(cmd, cwd=root, timeout=60)
    if repo == "mcp-bridge":
        return out
    return _prepend_context_for(out, root, worktree)


@mcp.tool()
def git_push(
    remote: str = "origin",
    branch: str = "",
    force_with_lease: bool = False,
    repo: Literal["party-quest", "mcp-bridge"] = "party-quest",
    worktree: str = "",
) -> str:
    """Run hooks (for party-quest), then push the current (or specified) branch (optionally with --force-with-lease)."""
    root = _resolve_git_root(repo, worktree=worktree)
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", remote):
        raise ValueError("Invalid remote name")
    target_branch = branch.strip() or _current_branch(root)
    if target_branch.startswith("refs/heads/"):
        target_branch = target_branch[len("refs/heads/") :]
    if repo == "mcp-bridge":
        if target_branch == "HEAD":
            raise ValueError(f"Invalid or detached branch: {target_branch}")
        if force_with_lease and target_branch in {"main", "master"}:
            return f"Refused: cannot force-push '{target_branch}' on mcp-bridge."
        target_branch = _validate_ref(target_branch, "branch name")
        cmd = ["git", "push"]
        if force_with_lease:
            cmd.append("--force-with-lease")
        cmd.extend(["--", remote, target_branch])
        return _run(cmd, cwd=MCP_DIR, timeout=60)

    if target_branch in {"main", "master", "HEAD"}:
        return _prepend_context_for(
            f"Refused: cannot push '{target_branch}'. Use a feature branch.", root, worktree
        )
    target_branch = _validate_ref(target_branch, "branch name")
    hook_note = ""
    if (root / ".githooks/pre-push").is_file():
        ok_hook, hook_note = _run_pre_push_hook(target_branch, root=root)
        if not ok_hook:
            return _prepend_context_for(hook_note, root, worktree)
    else:
        # Legacy before-bash.py path for older worktrees that haven't rebased onto .githooks/.
        pr_base = _open_pr_base_api(root, target_branch)
        if pr_base:
            _drop_stale_review_records(root, target_branch)
            cmd_str = f"gh pr create --head {shlex.quote(target_branch)} --base {shlex.quote(pr_base)}"
            ok_pr_gate, hook_note = (
                _run_before_bash_hook(cmd_str, root, root=root)
                if worktree.strip()
                else _run_before_bash_hook(cmd_str, root)
            )
            if not ok_pr_gate:
                return _prepend_context_for(hook_note, root, worktree)
        elif pr_base is None:
            lease_flag = " --force-with-lease" if force_with_lease else ""
            cmd_str = f"git push -u{lease_flag} {shlex.quote(remote)} {shlex.quote(target_branch)}"
            ok_hook, hook_note = (
                _run_before_bash_hook(cmd_str, root, root=root)
                if worktree.strip()
                else _run_before_bash_hook(cmd_str, root)
            )
            if not ok_hook:
                return _prepend_context_for(hook_note, root, worktree)
    push_cmd = ["git", "push", "-u"]
    if force_with_lease:
        push_cmd.append("--force-with-lease")
    push_cmd.extend(["--", remote, target_branch])
    out = _run(push_cmd, cwd=root, timeout=60)
    if not out.startswith("exit_code=0\n"):
        out = _append_mcp_review_hint(out)
    res = f"{hook_note}\n{out}".strip() if (hook_note and hook_note not in out) else out
    return _prepend_context_for(res, root, worktree)


@mcp.tool()
def create_pr(
    title: str, body: str, base: str = "main", draft: bool = False, worktree: str = ""
) -> str:
    """Run UI-shot and reviewer gate hooks, then open a GitHub PR for the active (or specified) party-quest branch."""
    active_root = _resolve_party_quest_root(worktree)
    branch = _current_branch(active_root)
    if branch in {"main", "master", "HEAD"}:
        return _prepend_context_for(
            f"Refused: currently on '{branch}'. Switch to a feature branch first.", active_root, worktree
        )
    base_ref = _validate_ref(base, "base branch")
    hook_note = ""
    if (active_root / ".githooks/pre-push").is_file():
        if not draft:
            ok_hook, hook_note = _run_pre_push_hook(branch, root=active_root)
            if not ok_hook:
                return _prepend_context_for(hook_note, active_root, worktree)
    else:
        cmd = ["gh", "pr", "create", "--base", base_ref, "--title", title, "--body", body]
        if draft:
            cmd.append("--draft")
        _drop_stale_review_records(active_root, branch)
        ok_hook, hook_note = (
            _run_before_bash_hook(shlex.join(cmd), active_root, root=active_root)
            if worktree.strip()
            else _run_before_bash_hook(shlex.join(cmd), active_root)
        )
        if not ok_hook:
            return _prepend_context_for(hook_note, active_root, worktree)
    ok_ui, ui_reason = _run_ui_shots_hook(root=active_root) if worktree.strip() else _run_ui_shots_hook()
    if not ok_ui:
        return _prepend_context_for(ui_reason, active_root, worktree)
    out = _create_github_pr_api(active_root, branch, base_ref, title, body, draft)
    notes = [n for n in (ui_reason, hook_note) if n]
    res = "\n".join(notes + [out]).strip() if notes else out
    return _prepend_context_for(res, active_root, worktree)


@mcp.tool()
def update_pr(
    number: int,
    title: str = "",
    body: str | None = None,
    base: str = "",
    draft: bool | None = None,
    repo: Literal["party-quest", "mcp-bridge"] = "party-quest",
    worktree: str = "",
) -> str:
    """Update an existing GitHub PR's title, body, base branch, or draft status via the GitHub API."""
    if number <= 0:
        raise ValueError("number must be > 0")
    root = _resolve_git_root(repo, worktree=worktree)
    patch_payload: dict[str, object] = {}
    if title.strip():
        patch_payload["title"] = title
    if body is not None:
        patch_payload["body"] = body
    if base.strip():
        patch_payload["base"] = _validate_ref(base, "base branch")
    if not patch_payload and draft is None:
        raise ValueError("Provide at least one of title, body, base, or draft to update")

    pr_dict: dict = {}
    pre_notes: list[str] = []
    needs_pr_gate_check = repo == "party-quest" and (draft is False or "base" in patch_payload)
    if needs_pr_gate_check:
        ok_get, get_data = _github_api_get(root, f"pulls/{number}")
        if not ok_get:
            out = str(get_data)
            return _prepend_context_for(out, root, worktree)
        if isinstance(get_data, dict):
            pr_dict = get_data
        current_draft = bool(pr_dict.get("draft"))
        head_ref = ((pr_dict.get("head") or {}).get("ref") or "").strip()
        current_base = ((pr_dict.get("base") or {}).get("ref") or "").strip()
        effective_base = str(patch_payload.get("base") or current_base)
        transitioning_ready = draft is False and current_draft
        effective_draft = current_draft if draft is None else draft
        retargeting_non_draft = (
            "base" in patch_payload
            and str(patch_payload["base"]) != current_base
            and not effective_draft
        )
        if transitioning_ready or retargeting_non_draft:
            if not head_ref or not effective_base:
                out = f"Refused: PR #{number} response missing head/base ref for review gate."
                return _prepend_context_for(out, root, worktree)
            if (root / ".githooks/pre-push").is_file():
                ok_hook, hook_note = _run_pre_push_hook(head_ref, root=root)
            else:
                _drop_stale_review_records(root, head_ref)
                cmd_str = f"gh pr create --head {shlex.quote(head_ref)} --base {shlex.quote(effective_base)}"
                ok_hook, hook_note = (
                    _run_before_bash_hook(cmd_str, root, root=root)
                    if worktree.strip()
                    else _run_before_bash_hook(cmd_str, root)
                )
            if not ok_hook:
                return _prepend_context_for(hook_note, root, worktree)
            if hook_note:
                pre_notes.append(hook_note)
        if transitioning_ready:
            ui_root = root
            if not worktree.strip() and head_ref:
                candidate_wt = (WORKTREES_DIR / head_ref).resolve()
                if (
                    candidate_wt.is_dir()
                    and candidate_wt.is_relative_to(WORKTREES_DIR)
                    and (candidate_wt / ".git").exists()
                ):
                    ui_root = candidate_wt
            ok_ui, ui_note = _run_ui_shots_hook(root=ui_root) if (worktree.strip() or ui_root != root) else _run_ui_shots_hook()
            if not ok_ui:
                return _prepend_context_for(ui_note, root, worktree)
            if ui_note:
                pre_notes.append(ui_note)

    rest_patched = False
    if patch_payload:
        ok, data = _github_api_request(root, "PATCH", f"pulls/{number}", payload=patch_payload, timeout=30)
        if not ok:
            out = str(data)
            return _prepend_context_for(out, root, worktree) if repo == "party-quest" else out
        rest_patched = True
        if isinstance(data, dict):
            pr_dict = data

    if draft is not None:
        if not pr_dict:
            ok_get, get_data = _github_api_get(root, f"pulls/{number}")
            if not ok_get:
                out = str(get_data)
                return _prepend_context_for(out, root, worktree) if repo == "party-quest" else out
            if isinstance(get_data, dict):
                pr_dict = get_data
        current_draft = pr_dict.get("draft")
        node_id = (pr_dict.get("node_id") or "").strip()
        if current_draft is not draft:
            if not node_id:
                prefix = (
                    "Note: PR metadata (title/body/base) was updated via REST PATCH, "
                    "but the draft status toggle failed.\n"
                    if rest_patched
                    else ""
                )
                out = f"{prefix}exit_code=1\nPR #{number} response missing node_id for draft status update."
                return _prepend_context_for(out, root, worktree) if repo == "party-quest" else out
            if draft:
                mutation = (
                    "mutation($id: ID!) { convertPullRequestToDraft(input: {pullRequestId: $id}) "
                    "{ pullRequest { isDraft url } } }"
                )
            else:
                mutation = (
                    "mutation($id: ID!) { markPullRequestReadyForReview(input: {pullRequestId: $id}) "
                    "{ pullRequest { isDraft url } } }"
                )
            ok_gql, gql_data = _github_graphql_request(root, mutation, variables={"id": node_id}, timeout=30)
            if not ok_gql:
                prefix = (
                    "Note: PR metadata (title/body/base) was updated via REST PATCH, "
                    "but the draft status toggle failed.\n"
                    if rest_patched
                    else ""
                )
                out = f"{prefix}{gql_data}"
                return _prepend_context_for(out, root, worktree) if repo == "party-quest" else out

    url = (pr_dict.get("html_url") or "").strip()
    out = f"exit_code=0\nUpdated PR #{number}" + (f"\n{url}" if url else "")
    if pre_notes:
        out = "\n".join(pre_notes + [out]).strip()
    return _prepend_context_for(out, root, worktree) if repo == "party-quest" else out


@mcp.tool()
def view_prs(
    number: int = 0,
    state: Literal["open", "closed", "all"] = "open",
    base: str = "",
    head: str = "",
    limit: int = 20,
    include_files: bool = False,
    include_comments: bool = False,
    include_diff: bool = False,
    repo: Literal["party-quest", "mcp-bridge"] = "party-quest",
    worktree: str = "",
) -> str:
    """List GitHub PRs (number=0) or view details for a specific PR (number>0) via the GitHub REST API."""
    if number < 0:
        raise ValueError("number must be >= 0")
    if limit < 1 or limit > 100:
        raise ValueError("limit must be between 1 and 100")
    root = _resolve_git_root(repo, worktree=worktree)

    if number == 0:
        params: dict[str, str | int] = {"state": state, "per_page": limit}
        if base.strip():
            params["base"] = _validate_ref(base, "base branch")
        if head.strip():
            cleaned_head = head.strip()
            if ":" in cleaned_head:
                owner_part, branch_part = cleaned_head.split(":", 1)
                if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner_part):
                    raise ValueError(f"Invalid head owner: {owner_part}")
                params["head"] = f"{owner_part}:{_validate_ref(branch_part, 'head branch')}"
            else:
                branch_part = _validate_ref(cleaned_head, "head branch")
                slug = _github_repo_slug(root)
                owner_part = slug.split("/", 1)[0] if slug and "/" in slug else ""
                params["head"] = f"{owner_part}:{branch_part}" if owner_part else branch_part
        ok, data = _github_api_get(root, "pulls", params=params)
        if not ok:
            out = str(data)
        else:
            out = _format_pr_list(data if isinstance(data, list) else [], state)
        return _prepend_context_for(out, root, worktree) if repo == "party-quest" else out

    ok, pr_data = _github_api_get(root, f"pulls/{number}")
    if not ok:
        out = str(pr_data)
        return _prepend_context_for(out, root, worktree) if repo == "party-quest" else out
    pr_dict = pr_data if isinstance(pr_data, dict) else {}

    full_head_sha = ((pr_dict.get("head") or {}).get("sha") or "").strip()
    fetch_specs: list[tuple[str, tuple, dict]] = []
    if include_files:
        fetch_specs.append(("files", (root, f"pulls/{number}/files"), {"params": {"per_page": 100}}))
    if include_comments:
        fetch_specs.append(("reviews", (root, f"pulls/{number}/reviews"), {"params": {"per_page": 100}}))
        fetch_specs.append(("review_comments", (root, f"pulls/{number}/comments"), {"params": {"per_page": 100}}))
        fetch_specs.append(("issue_comments", (root, f"issues/{number}/comments"), {"params": {"per_page": 100}}))
    if full_head_sha:
        fetch_specs.append(("check_runs", (root, f"commits/{full_head_sha}/check-runs"), {"params": {"per_page": 100}}))
    if include_diff:
        fetch_specs.append(("diff", (root, f"pulls/{number}"), {"accept": "application/vnd.github.v3.diff", "timeout": 30}))

    fetched: dict[str, tuple[bool, object]] = {}
    if len(fetch_specs) == 1:
        key, args, kwargs = fetch_specs[0]
        fetched[key] = _github_api_get(*args, **kwargs)
    elif fetch_specs:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(fetch_specs)) as pool:
            futs = {
                key: pool.submit(_github_api_get, *args, **kwargs)
                for key, args, kwargs in fetch_specs
            }
            for key, fut in futs.items():
                fetched[key] = fut.result()

    files: list[dict] | None = None
    if include_files:
        ok_f, f_data = fetched["files"]
        if not ok_f:
            out = str(f_data)
            return _prepend_context_for(out, root, worktree) if repo == "party-quest" else out
        files = f_data if isinstance(f_data, list) else []

    reviews: list[dict] | None = None
    review_comments: list[dict] | None = None
    issue_comments: list[dict] | None = None
    if include_comments:
        for req_key in ("reviews", "review_comments", "issue_comments"):
            ok_c, c_data = fetched[req_key]
            if not ok_c:
                out = str(c_data)
                return _prepend_context_for(out, root, worktree) if repo == "party-quest" else out
        reviews = fetched["reviews"][1] if isinstance(fetched["reviews"][1], list) else []
        review_comments = fetched["review_comments"][1] if isinstance(fetched["review_comments"][1], list) else []
        issue_comments = fetched["issue_comments"][1] if isinstance(fetched["issue_comments"][1], list) else []

    check_runs: list[dict] | None = None
    if full_head_sha:
        ok_chk, chk_data = fetched["check_runs"]
        if ok_chk and isinstance(chk_data, dict) and isinstance(chk_data.get("check_runs"), list):
            check_runs = chk_data["check_runs"]

    diff: str | None = None
    if include_diff:
        ok_d, d_data = fetched["diff"]
        if not ok_d:
            out = str(d_data)
            return _prepend_context_for(out, root, worktree) if repo == "party-quest" else out
        diff = str(d_data)

    out = _format_pr_detail(
        pr_dict,
        files=files,
        reviews=reviews,
        review_comments=review_comments,
        issue_comments=issue_comments,
        check_runs=check_runs,
        diff=diff,
    )
    return _prepend_context_for(out, root, worktree) if repo == "party-quest" else out


@mcp.tool()
def stack_link(top_branch: str = "", worktree: str = "") -> str:
    """Link a stack of open GitHub PRs bottom-to-top via the GitHub REST API."""
    active_root = _resolve_party_quest_root(worktree)
    raw_branch = top_branch.strip() or _current_branch(active_root)
    if raw_branch.startswith("refs/heads/"):
        raw_branch = raw_branch[len("refs/heads/") :]
    branch = _validate_ref(raw_branch, "top branch", disallow_main=True)
    out = _link_pr_stack_api(active_root, branch)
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
        if not ctx_out.startswith("exit_code=0\n"):
            return _prepend_context_for(
                f"Refused: review-context.sh failed:\n{ctx_out}", active_root, worktree
            )
        reviewer_md_path = active_root / ".agents/agents/reviewer.md"
        reviewer_md = (
            _strip_frontmatter_tools(
                reviewer_md_path.read_text(encoding="utf-8", errors="replace").strip()
            )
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
            "IMPORTANT: The Code Reviewer subagent has NO MCP or local filesystem tools and can ONLY read "
            "what you inline into its prompt. The review-context.sh output is attached below; if it omits "
            "any large files (>40 KB) or truncates (>120,000 chars), YOU (the parent agent) must fetch the "
            "omitted files/diff hunks via read_file or shell('git diff ...') and inline them into the "
            "subagent prompt (or split the review by file group) before invoking it. "
            "Focus on real behavioral bugs, missing edge cases, and test quality (tautological assertions, "
            "untested failure paths, or tests that wouldn't fail without the fix)—not just style. "
            "The subagent must follow reviewer.md and the rules below and end its report with "
            "REQUIRED_LAST_LINE verbatim. "
            "Then pass the subagent's full report to review(action='record', report=..., base=...)."
        )
        parts = [header]
        if "\n...[truncated]...\n" in ctx_out:
            parts.append(
                "WARNING: review-context.sh output exceeded 120,000 chars and was truncated in the middle. "
                "The Code Reviewer subagent has no MCP or filesystem tools—fetch omitted files or diff hunks "
                "yourself via read_file or shell('git diff ...') and inline them into the subagent prompt "
                "(or split the review by file group)."
            )
        if reviewer_md:
            parts.append(f"== .agents/agents/reviewer.md ==\n{reviewer_md}")
        # review-context.sh omits always_on files that Claude Code/Antigravity inject
        # into the reviewer's system prompt, and only hardcodes a subset of conditional
        # rules; include always_on (excluding workflow.md) plus any conditional rules
        # matching changed files that review-context.sh did not already include.
        changed_paths: list[str] = []
        diff_range = f"{prev}..{tip}" if prev else f"{base_ref}...{tip}"
        try:
            diff_names = subprocess.check_output(
                ["git", "-C", str(active_root), "diff", "--name-only", diff_range],
                text=True,
                stderr=subprocess.PIPE,
            )
            changed_paths = [ln.strip() for ln in diff_names.splitlines() if ln.strip()]
        except (subprocess.CalledProcessError, OSError):
            changed_paths = []
        extra_rules: list[Path] = []
        agents_md = active_root / ".agents/AGENTS.md"
        if agents_md.is_file():
            extra_rules.append(agents_md)
        rules_dir = active_root / ".agents/rules"
        if rules_dir.is_dir():
            for rule_file in sorted(rules_dir.glob("*.md")):
                if rule_file.name == "workflow.md":
                    continue
                text = rule_file.read_text(encoding="utf-8", errors="replace").strip()
                rel_rule = rule_file.relative_to(active_root).as_posix()
                if f"== {rel_rule}" in ctx_out:
                    continue
                if _parse_frontmatter(text).get("trigger") == "always_on":
                    extra_rules.append(rule_file)
                elif changed_paths:
                    patterns = _parse_rule_paths(text)
                    if patterns and any(
                        _match_rule_glob(cp, pat) for cp in changed_paths for pat in patterns
                    ):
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


if __name__ == "__main__":
    _cleanup_stale_state_dirs()
    _cleanup_stale_staged_images()
    mcp.run(transport="stdio")
