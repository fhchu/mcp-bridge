"""Subprocess runner and async in-turn background shell job manager."""

import atexit
import os
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from session import _git_auth_env, _mcp_env, _scrub, _strip_ansi, _truncate_text

SHELL_MAX_OUTPUT_CHARS_OK = 8_000
SHELL_MAX_OUTPUT_CHARS_ERR = 16_000
SHELL_MAX_OUTPUT_CHARS = SHELL_MAX_OUTPUT_CHARS_ERR
SHELL_POLL_MAX_CHARS = 4_000
SHELL_MAX_BUFFER_CHARS = 256_000
SHELL_MAX_WAIT_SECONDS = 60
SHELL_JOB_TTL_SECONDS = 600
SHELL_MAX_JOBS = 32
SHELL_SPILL_DIR = Path(tempfile.gettempdir()) / "mcp-bridge-logs"
SHELL_SPILL_TTL_SECONDS = 86_400


def _prune_spill_logs() -> None:
    cutoff = time.time() - SHELL_SPILL_TTL_SECONDS
    try:
        for entry in SHELL_SPILL_DIR.glob("shell-*.log"):
            try:
                if entry.stat().st_mtime < cutoff:
                    entry.unlink()
            except OSError:
                pass
    except OSError:
        pass


def _write_spill_log(job_id: str, text: str) -> Path | None:
    """Persist full scrubbed output to a private temp file when truncated."""
    try:
        SHELL_SPILL_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        _prune_spill_logs()
        path = SHELL_SPILL_DIR / f"shell-{job_id}.log"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as fh:
            fh.write(text)
        return path
    except OSError:
        return None


def _run_subprocess(
    cmd: list[str],
    cwd: Path,
    mcp_dir: Path,
    *,
    timeout: int = 180,
    max_chars: int = 12_000,
    extra_env: dict[str, str] | None = None,
    use_git_auth: bool = False,
) -> str:
    env, secrets = _git_auth_env(mcp_dir) if use_git_auth else _mcp_env(mcp_dir)
    if extra_env:
        env.update(extra_env)
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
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


class _ShellJob:
    """Background-capable shell command with non-blocking output capture (in-turn lifetime)."""

    def __init__(self, job_id: str, proc: subprocess.Popen[str], secrets: dict[str, str]) -> None:
        self.job_id = job_id
        self.proc = proc
        self.secrets = secrets
        self.started_at = time.time()
        self.finished_at: float | None = None
        self.exit_code: int | None = None
        self.killed = False
        self._chunks: list[str] = []
        self._buf_len = 0
        self._read_offset = 0
        self._lock = threading.Lock()
        self.done_event = threading.Event()
        self._reader = threading.Thread(target=self._drain, daemon=True)
        self._reader.start()

    def _drain(self) -> None:
        try:
            assert self.proc.stdout is not None
            for line in self.proc.stdout:
                with self._lock:
                    self._chunks.append(line)
                    self._buf_len += len(line)
                    if self._buf_len > SHELL_MAX_BUFFER_CHARS:
                        joined = "".join(self._chunks)
                        kept = _truncate_text(joined, SHELL_MAX_BUFFER_CHARS // 2)
                        self._chunks = [kept]
                        self._buf_len = len(kept)
                        self._read_offset = min(self._read_offset, len(kept))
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
            self.done_event.set()

    def raw_output(self) -> str:
        with self._lock:
            raw = "".join(self._chunks)
        return _scrub(_strip_ansi(raw).strip(), self.secrets)

    def output(self, max_chars: int | None = None) -> str:
        cleaned = self.raw_output()
        limit = SHELL_MAX_OUTPUT_CHARS if max_chars is None else max_chars
        return _truncate_text(cleaned, limit)

    def read_delta(self) -> tuple[str, int, bool]:
        """Return (new_output_since_last_poll, full_cleaned_len, had_prior_poll)."""
        cleaned = self.raw_output()
        with self._lock:
            prior = self._read_offset
            self._read_offset = len(cleaned)
        if prior > 0:
            return cleaned[prior:].lstrip("\n"), len(cleaned), True
        return cleaned, len(cleaned), False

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
    if done:
        status_prefix = "status=killed\n" if job.killed else ""
        code = job.exit_code if job.exit_code is not None else -1
        cap = SHELL_MAX_OUTPUT_CHARS_OK if code == 0 else SHELL_MAX_OUTPUT_CHARS_ERR
        if hasattr(job, "read_delta"):
            text, full_len, had_prior_poll = job.read_delta()
            full_text = job.raw_output() if (had_prior_poll and len(text) > cap) else (text if not had_prior_poll else "")
        else:
            text = job.output()
            full_len = len(text)
            full_text = text
        if len(text) > cap:
            spill_source = full_text or text
            spill_path = _write_spill_log(job.job_id, spill_source)
            text = _truncate_text(text, cap)
            if spill_path is not None:
                text += f"\n[full output ({full_len} chars) saved to {spill_path}]"
        return f"{status_prefix}exit_code={code}\n{text}".rstrip(), True
    elapsed = int(time.time() - job.started_at)
    parts = [
        "status=running",
        f"job_id={job.job_id}",
        f"elapsed={elapsed}s",
    ]
    if hasattr(job, "read_delta"):
        delta, _, had_prior_poll = job.read_delta()
        if delta:
            parts.append(_truncate_text(delta, SHELL_POLL_MAX_CHARS))
        elif had_prior_poll:
            parts.append("(no new output since last poll)")
    else:
        out = job.output()
        if out:
            parts.append(out[-SHELL_POLL_MAX_CHARS:])
    parts.append(
        f"Still running. Call shell(action='poll', job_id='{job.job_id}') to wait for more output "
        f"or shell(action='kill', job_id='{job.job_id}') to stop it."
    )
    return "\n".join(parts), False
