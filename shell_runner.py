"""Sandboxed subprocess runner, Seatbelt profile builder, and async shell job manager."""

import atexit
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Literal

from hooks import _is_ui_turn_event
from session import _mcp_env, _scrub
from shell_parser import _shell_invokes_git_commit
from text_utils import _sbpl_escape, _strip_ansi, _truncate_text

SHELL_MAX_OUTPUT_CHARS = 30_000
SHELL_MAX_WAIT_SECONDS = 60
SHELL_JOB_TTL_SECONDS = 600
SHELL_MAX_JOBS = 32

_SANDBOX_AVAILABLE: bool | None = None


def _run_subprocess(
    cmd: list[str],
    cwd: Path,
    mcp_dir: Path,
    *,
    timeout: int = 180,
    max_chars: int = 20_000,
    extra_env: dict[str, str] | None = None,
) -> str:
    env, secrets = _mcp_env(mcp_dir)
    if extra_env:
        env.update(extra_env)
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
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


def _build_sandbox_profile(
    root: Path,
    repo: Literal["party-quest", "mcp-bridge"],
    *,
    repo_root: Path,
    mcp_dir: Path,
) -> str:
    """Build a macOS Seatbelt (sandbox-exec) profile for `shell`.

    Blocks outbound non-localhost network access, writes outside the active
    repo/tmp/caches, and reads of credential directories and .env/build.env files.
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
    if repo == "party-quest" and resolved_root != repo_root:
        write_paths.append((repo_root / ".git").resolve())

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
        (mcp_dir / ".env").resolve(),
        (resolved_root / ".env").resolve(),
        (resolved_root / "build.env").resolve(),
        (repo_root / ".env").resolve(),
        (repo_root / "build.env").resolve(),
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
    """Return paths under game/client/ui/ that are dirty in git status, or None if git fails."""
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
        *,
        ui_snapshot_before: dict[str, tuple[int, int]] | None = None,
        log_turn_event_fn: Callable[..., None] | None = None,
        reset_turn_id_fn: Callable[..., None] | None = None,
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
        self._log_turn_event_fn = log_turn_event_fn
        self._reset_turn_id_fn = reset_turn_id_fn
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
                if self._log_turn_event_fn is not None:
                    for ui_path in changed_ui:
                        self._log_turn_event_fn("edit", ui_path, root=self.root)
            if (
                rc == 0
                and self.repo == "party-quest"
                and not self._ui_logged
                and _is_ui_turn_event("shell", self.command)
                and self._log_turn_event_fn is not None
            ):
                self._ui_logged = True
                self._log_turn_event_fn("shell", self.command, root=self.root)
            if (
                rc == 0
                and self.repo == "party-quest"
                and _shell_invokes_git_commit(self.command)
                and not changed_ui
                and self._reset_turn_id_fn is not None
            ):
                self._reset_turn_id_fn(root=self.root)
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
