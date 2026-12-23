#!/usr/bin/env python3
"""macOS Aqua LaunchAgent daemon + loopback job client for unsandboxed `shell` execution.

Gemini desktop runs mcp-bridge inside a Seatbelt sandbox that blocks WindowServer/HIServices XPC,
macOS Keychain, and other host APIs. This module provides:
  1. A loopback-only HTTP daemon (`127.0.0.1`) run as a per-user `Aqua` LaunchAgent,
     authenticated by `GUI_RUNNER_TOKEN` from `.env`.
  2. `_GuiJob` + async job tracking (`poll` with live stdout deltas, `kill`, spill logs) used by `mcp_bridge.shell`.
"""

import atexit
import hmac
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import session as _session

MCP_DIR = Path(__file__).resolve().parent

DEFAULT_GUI_RUNNER_HOST = "127.0.0.1"
DEFAULT_GUI_RUNNER_PORT = 18765
DEFAULT_GUI_RUNNER_TIMEOUT = 300
MAX_GUI_RUNNER_TIMEOUT = 1800
MAX_BODY_BYTES = 16_384
TOKEN_HEADER = "X-MCP-Bridge-Token"

SHELL_MAX_OUTPUT_CHARS_OK = 8_000
SHELL_MAX_OUTPUT_CHARS_ERR = 16_000
SHELL_POLL_MAX_CHARS = 4_000
SHELL_MAX_BUFFER_CHARS = 256_000
SHELL_MAX_WAIT_SECONDS = 15
SHELL_SPILL_DIR = Path(tempfile.gettempdir()) / "mcp-bridge-logs"
SHELL_SPILL_TTL_SECONDS = 86_400

_ACTIVE_PROCS: dict[str, subprocess.Popen[str]] = {}
_ACTIVE_OUTPUTS: dict[str, list[str]] = {}
_CANCELLED_JOBS: set[str] = set()
_ACTIVE_PROCS_LOCK = threading.Lock()


def _gui_runner_token(mcp_dir: Path = MCP_DIR) -> str:
    return (
        os.environ.get("GUI_RUNNER_TOKEN", "").strip()
        or _session._load_mcp_env(mcp_dir).get("GUI_RUNNER_TOKEN", "").strip()
    )


def _gui_runner_port(mcp_dir: Path = MCP_DIR) -> int:
    raw = (
        os.environ.get("GUI_RUNNER_PORT", "").strip()
        or _session._load_mcp_config(mcp_dir).get("GUI_RUNNER_PORT", "").strip()
    )
    if not raw:
        return DEFAULT_GUI_RUNNER_PORT
    try:
        port = int(raw)
    except ValueError:
        return DEFAULT_GUI_RUNNER_PORT
    return port if 1 <= port <= 65535 else DEFAULT_GUI_RUNNER_PORT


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


def _validate_gui_command(command_raw: Any, cwd_raw: Any) -> tuple[str, Path]:
    """Validate `/run` request fields (`command` and optional `cwd`)."""
    if not isinstance(command_raw, str) or not command_raw.strip() or "\x00" in command_raw:
        raise ValueError("command must be a non-empty string")
    command = command_raw.strip()

    if cwd_raw is None or (isinstance(cwd_raw, str) and not cwd_raw.strip()):
        run_cwd = Path.home().resolve()
    elif isinstance(cwd_raw, str) and "\x00" not in cwd_raw:
        run_cwd = Path(cwd_raw).expanduser().resolve()
        if not run_cwd.is_dir():
            raise ValueError(f"cwd does not exist: {run_cwd}")
    else:
        raise ValueError("cwd must be a path string")

    return command, run_cwd


def _read_active_output(job_id: str, mcp_dir: Path) -> str:
    if not job_id:
        return ""
    with _ACTIVE_PROCS_LOCK:
        chunks = _ACTIVE_OUTPUTS.get(job_id)
        raw = "".join(chunks) if chunks else ""
    if not raw:
        return ""
    _, secrets = _session._shell_env(mcp_dir)
    return _session._scrub(_session._strip_ansi(raw).strip(), secrets)


def _execute_gui_command(
    command: str,
    cwd: Path,
    mcp_dir: Path = MCP_DIR,
    *,
    timeout: int = DEFAULT_GUI_RUNNER_TIMEOUT,
    job_id: str = "",
) -> tuple[int, str]:
    """Run a shell command inside the LaunchAgent GUI session with live output capture."""
    env, secrets = _session._shell_env(mcp_dir)
    if job_id:
        with _ACTIVE_PROCS_LOCK:
            if job_id in _CANCELLED_JOBS:
                _CANCELLED_JOBS.discard(job_id)
                return -9, ""
    try:
        proc = subprocess.Popen(
            ["/bin/bash", "-lc", command],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            shell=False,
            start_new_session=True,
        )
    except OSError as err:
        return 127, _session._scrub(f"Failed to execute command: {err}", secrets)

    chunks: list[str] = []
    early_cancel = False
    if job_id:
        with _ACTIVE_PROCS_LOCK:
            if job_id in _CANCELLED_JOBS:
                _CANCELLED_JOBS.discard(job_id)
                early_cancel = True
            else:
                _ACTIVE_PROCS[job_id] = proc
                _ACTIVE_OUTPUTS[job_id] = chunks
    if early_cancel:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        proc.communicate()
        return -9, ""

    def _drain() -> None:
        buf_len = 0
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                with _ACTIVE_PROCS_LOCK:
                    chunks.append(line)
                    buf_len += len(line)
                    if buf_len > SHELL_MAX_BUFFER_CHARS:
                        kept = _session._truncate_text("".join(chunks), SHELL_MAX_BUFFER_CHARS // 2)
                        chunks[:] = [kept]
                        buf_len = len(kept)
        except (OSError, ValueError):
            pass
        finally:
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except OSError:
                pass

    reader = threading.Thread(target=_drain, daemon=True)
    reader.start()

    try:
        try:
            rc = proc.wait(timeout=timeout)
            reader.join(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.wait()
            reader.join(timeout=2)
            with _ACTIVE_PROCS_LOCK:
                raw_partial = "".join(chunks)
            partial = _session._scrub(_session._strip_ansi(raw_partial.strip()), secrets)
            msg = f"GUI runner timed out after {timeout}s"
            if partial:
                msg += f"\n{partial[-4_000:]}"
            return 124, _session._truncate_text(msg, SHELL_MAX_BUFFER_CHARS)
    finally:
        if job_id:
            with _ACTIVE_PROCS_LOCK:
                _ACTIVE_PROCS.pop(job_id, None)
                _ACTIVE_OUTPUTS.pop(job_id, None)
                _CANCELLED_JOBS.discard(job_id)

    with _ACTIVE_PROCS_LOCK:
        raw_out = "".join(chunks)
    cleaned = _session._scrub(_session._strip_ansi(raw_out.strip()), secrets)
    return rc, _session._truncate_text(cleaned, SHELL_MAX_BUFFER_CHARS)


def _cancel_active_job(job_id: str) -> bool:
    if not job_id:
        return False
    with _ACTIVE_PROCS_LOCK:
        proc = _ACTIVE_PROCS.get(job_id)
        if proc is None:
            if len(_CANCELLED_JOBS) > 256:
                _CANCELLED_JOBS.clear()
            _CANCELLED_JOBS.add(job_id)
            return True
    if proc.poll() is not None:
        return False
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            return False
    return True


class GuiRunnerServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        token: str,
        mcp_dir: Path = MCP_DIR,
    ) -> None:
        self.expected_token = token
        self.mcp_dir = mcp_dir
        super().__init__(server_address, _GuiRunnerHandler)


class _GuiRunnerHandler(BaseHTTPRequestHandler):
    server: GuiRunnerServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        sys.stderr.write(f"[gui-runner {stamp}] {self.address_string()} - {format % args}\n")
        sys.stderr.flush()

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check_auth(self) -> bool:
        expected = self.server.expected_token
        provided = self.headers.get(TOKEN_HEADER, "")
        if not expected or not hmac.compare_digest(provided, expected):
            self._send_json(401, {"error": "Unauthorized"})
            return False
        return True

    def _read_json_body(self) -> dict[str, Any] | None:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError:
            self._send_json(400, {"error": "Invalid Content-Length"})
            return None
        if length <= 0 or length > MAX_BODY_BYTES:
            self._send_json(400, {"error": f"Request body must be 1..{MAX_BODY_BYTES} bytes"})
            return None
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as err:
            self._send_json(400, {"error": f"Invalid JSON body: {err}"})
            return None
        if not isinstance(data, dict):
            self._send_json(400, {"error": "JSON body must be an object"})
            return None
        return data

    def do_GET(self) -> None:
        if not self._check_auth():
            return
        if self.path == "/health":
            self._send_json(200, {"ok": True, "pid": os.getpid()})
            return
        self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        if not self._check_auth():
            return
        body = self._read_json_body()
        if body is None:
            return

        if self.path == "/cancel":
            jid = body.get("job_id", "")
            cancelled = _cancel_active_job(jid) if isinstance(jid, str) else False
            self._send_json(200, {"cancelled": cancelled})
            return

        if self.path == "/output":
            jid = body.get("job_id", "")
            out = _read_active_output(jid, self.server.mcp_dir) if isinstance(jid, str) else ""
            self._send_json(200, {"output": out})
            return

        if self.path != "/run":
            self._send_json(404, {"error": "Not found"})
            return

        try:
            command, run_cwd = _validate_gui_command(body.get("command"), body.get("cwd"))
        except ValueError as err:
            self._send_json(400, {"error": str(err)})
            return

        raw_timeout = body.get("timeout", DEFAULT_GUI_RUNNER_TIMEOUT)
        try:
            timeout = max(5, min(MAX_GUI_RUNNER_TIMEOUT, int(raw_timeout)))
        except (TypeError, ValueError):
            self._send_json(400, {"error": "timeout must be an integer"})
            return

        job_id = body.get("job_id", "")
        if not isinstance(job_id, str):
            job_id = ""

        rc, out = _execute_gui_command(
            command,
            run_cwd,
            self.server.mcp_dir,
            timeout=timeout,
            job_id=job_id,
        )
        self._send_json(200, {"exit_code": rc, "output": out})


def _loopback_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


class _GuiJob:
    """Async shell job delegated to the local Aqua LaunchAgent."""

    def __init__(
        self,
        job_id: str,
        command: str,
        *,
        cwd: Path,
        token: str,
        port: int,
        mcp_dir: Path,
        secrets: dict[str, str],
        timeout: int = DEFAULT_GUI_RUNNER_TIMEOUT,
    ) -> None:
        self.job_id = job_id
        self.command = command
        self.cwd = cwd
        self._token = token
        self._port = port
        self._mcp_dir = mcp_dir
        self._timeout = max(5, min(MAX_GUI_RUNNER_TIMEOUT, int(timeout)))
        self.secrets = dict(secrets)
        if token:
            self.secrets["GUI_RUNNER_TOKEN"] = token
        self.started_at = time.time()
        self.finished_at: float | None = None
        self.exit_code: int | None = None
        self.killed = False
        self._text = ""
        self._read_offset = 0
        self._lock = threading.Lock()
        self.done_event = threading.Event()
        self._worker = threading.Thread(target=self._run, daemon=True)
        self._worker.start()

    def _run(self) -> None:
        url = f"http://{DEFAULT_GUI_RUNNER_HOST}:{self._port}/run"
        payload = json.dumps(
            {
                "command": self.command,
                "cwd": str(self.cwd),
                "timeout": self._timeout,
                "job_id": self.job_id,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                TOKEN_HEADER: self._token,
            },
            method="POST",
        )
        opener = _loopback_opener()
        rc = 1
        text = ""
        try:
            with opener.open(req, timeout=self._timeout + 15) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            rc = int(data.get("exit_code", 1))
            text = str(data.get("output", ""))
        except urllib.error.HTTPError as err:
            detail = ""
            try:
                body = err.read().decode("utf-8", errors="replace")
                parsed = json.loads(body)
                detail = str(parsed.get("error", body)).strip()
            except Exception:
                detail = str(err)
            rc = 1
            text = f"GUI runner HTTP {err.code}: {detail}"
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as err:
            rc = 1
            setup_script = self._mcp_dir / "setup.sh"
            text = (
                f"Failed to reach local mcp-bridge runner at http://{DEFAULT_GUI_RUNNER_HOST}:{self._port} "
                f"({err}).\n"
                f"Start or reinstall the macOS Aqua LaunchAgent in Terminal:\n  {setup_script}"
            )
        finally:
            with self._lock:
                if self.exit_code is None:
                    self.exit_code = rc
                    self._text = text
                    self.finished_at = time.time()
            self.done_event.set()

    def _fetch_live_output(self) -> str:
        url = f"http://{DEFAULT_GUI_RUNNER_HOST}:{self._port}/output"
        req = urllib.request.Request(
            url,
            data=json.dumps({"job_id": self.job_id}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                TOKEN_HEADER: self._token,
            },
            method="POST",
        )
        try:
            with _loopback_opener().open(req, timeout=2) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return _session._scrub(_session._strip_ansi(str(data.get("output", ""))).strip(), self.secrets)
        except Exception:
            return ""

    def raw_output(self) -> str:
        with self._lock:
            raw = self._text
        return _session._scrub(_session._strip_ansi(raw).strip(), self.secrets)

    def read_delta(self) -> tuple[str, int, bool]:
        """Return `(new_output_since_last_poll, full_cleaned_len, had_prior_poll)`."""
        cleaned = self.raw_output() if self.done_event.is_set() else self._fetch_live_output()
        with self._lock:
            prior = self._read_offset
            if len(cleaned) >= prior:
                self._read_offset = len(cleaned)
        if prior > 0:
            return cleaned[prior:].lstrip("\n"), len(cleaned), True
        return cleaned, len(cleaned), False

    def kill(self) -> None:
        with self._lock:
            if self.exit_code is not None or self.done_event.is_set():
                return
            self.killed = True
        url = f"http://{DEFAULT_GUI_RUNNER_HOST}:{self._port}/cancel"
        req = urllib.request.Request(
            url,
            data=json.dumps({"job_id": self.job_id}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                TOKEN_HEADER: self._token,
            },
            method="POST",
        )
        try:
            with _loopback_opener().open(req, timeout=3):
                pass
        except Exception:
            pass
        if not self.done_event.wait(timeout=3):
            with self._lock:
                if self.exit_code is None:
                    self.exit_code = -9
                    self.finished_at = time.time()
            self.done_event.set()


_SHELL_JOBS: dict[str, _GuiJob] = {}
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


def _format_shell_result(job: _GuiJob) -> tuple[str, bool]:
    done = job.done_event.is_set()
    if done:
        status_prefix = "status=killed\n" if job.killed else ""
        code = job.exit_code if job.exit_code is not None else -1
        cap = SHELL_MAX_OUTPUT_CHARS_OK if code == 0 else SHELL_MAX_OUTPUT_CHARS_ERR
        if hasattr(job, "read_delta"):
            text, full_len, had_prior_poll = job.read_delta()
            full_text = job.raw_output() if (had_prior_poll and len(text) > cap) else (text if not had_prior_poll else "")
        else:
            text = job.raw_output()
            full_len = len(text)
            full_text = text
        if len(text) > cap:
            spill_path = _write_spill_log(job.job_id, full_text or text)
            text = _session._truncate_text(text, cap)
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
            parts.append(_session._truncate_text(delta, SHELL_POLL_MAX_CHARS))
        elif had_prior_poll:
            parts.append("(no new output since last poll)")
    parts.append(
        f"Still running. Call shell(action='poll', job_id='{job.job_id}') to wait for more output "
        f"or shell(action='kill', job_id='{job.job_id}') to stop it."
    )
    return "\n".join(parts), False


def main() -> int:
    token = _gui_runner_token(MCP_DIR)
    if not token:
        sys.stderr.write(
            "gui_runner: GUI_RUNNER_TOKEN is not set in environment or .env. "
            "Run ./setup.sh first.\n"
        )
        return 1
    port = _gui_runner_port(MCP_DIR)
    server = GuiRunnerServer(
        (DEFAULT_GUI_RUNNER_HOST, port),
        token=token,
        mcp_dir=MCP_DIR,
    )
    sys.stderr.write(
        f"[gui-runner] listening on http://{DEFAULT_GUI_RUNNER_HOST}:{port} (pid={os.getpid()})\n"
    )
    sys.stderr.flush()

    def _handle_signal(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
