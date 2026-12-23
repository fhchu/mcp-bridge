#!/usr/bin/env python3
"""Optional macOS Aqua LaunchAgent + loopback client for running `shell` commands unsandboxed.

Gemini desktop runs mcp-bridge inside a Seatbelt sandbox that blocks macOS WindowServer/HIServices XPC
and other host APIs. This module provides:
  1. A minimal loopback-only HTTP daemon (`127.0.0.1`) intended to run as a per-user `Aqua` LaunchAgent,
     authenticated by a shared `GUI_RUNNER_TOKEN` from `.env`.
  2. A `_GuiJob` client matching `shell_runner._ShellJob` so `mcp_bridge.shell` transparently routes
     all `shell` commands through the LaunchAgent whenever `GUI_RUNNER_TOKEN` is configured.
"""

import hmac
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import session as _session
import shell_runner as _runner

MCP_DIR = Path(__file__).resolve().parent

DEFAULT_GUI_RUNNER_HOST = "127.0.0.1"
DEFAULT_GUI_RUNNER_PORT = 18765
DEFAULT_GUI_RUNNER_TIMEOUT = 120
MAX_GUI_RUNNER_TIMEOUT = 180
MAX_BODY_BYTES = 16_384
TOKEN_HEADER = "X-MCP-Bridge-Token"

_ACTIVE_PROCS: dict[str, subprocess.Popen[str]] = {}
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


def _runner_subprocess_env(mcp_dir: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Build LaunchAgent subprocess env: strip secrets and ensure standard macOS tool paths."""
    env, secrets = _session._shell_env(mcp_dir)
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
    # Keep Homebrew/local tool dirs at the front so native tools resolve before system stubs.
    priority = ["/opt/homebrew/bin", "/usr/local/bin", str(home / ".local/bin"), str(home / "bin")]
    ordered = [p for p in priority if p in path_parts] + [p for p in path_parts if p not in priority]
    env["PATH"] = ":".join(ordered)
    return env, secrets


def _execute_gui_command(
    command: str,
    cwd: Path,
    mcp_dir: Path = MCP_DIR,
    *,
    timeout: int = DEFAULT_GUI_RUNNER_TIMEOUT,
    job_id: str = "",
) -> tuple[int, str]:
    """Run a shell command inside the LaunchAgent GUI session."""
    env, secrets = _runner_subprocess_env(mcp_dir)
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

    early_cancel = False
    if job_id:
        with _ACTIVE_PROCS_LOCK:
            if job_id in _CANCELLED_JOBS:
                _CANCELLED_JOBS.discard(job_id)
                early_cancel = True
            else:
                _ACTIVE_PROCS[job_id] = proc
    if early_cancel:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        proc.communicate()
        return -9, ""
    try:
        try:
            stdout, _ = proc.communicate(timeout=timeout)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            stdout, _ = proc.communicate()
            partial = _session._scrub(_session._strip_ansi((stdout or "").strip()), secrets)
            msg = f"GUI runner timed out after {timeout}s"
            if partial:
                msg += f"\n{partial[-4_000:]}"
            return 124, _session._truncate_text(msg, _runner.SHELL_MAX_OUTPUT_CHARS)
    finally:
        if job_id:
            with _ACTIVE_PROCS_LOCK:
                _ACTIVE_PROCS.pop(job_id, None)
                _CANCELLED_JOBS.discard(job_id)

    cleaned = _session._scrub(_session._strip_ansi((stdout or "").strip()), secrets)
    return rc, _session._truncate_text(cleaned, _runner.SHELL_MAX_OUTPUT_CHARS)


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
    """Async job matching `shell_runner._ShellJob` for requests delegated to the local GUI runner."""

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
            setup_script = self._mcp_dir / "setup-gui-runner.sh"
            text = (
                f"Failed to reach local mcp-bridge GUI runner at http://{DEFAULT_GUI_RUNNER_HOST}:{self._port} "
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

    def output(self) -> str:
        with self._lock:
            raw = self._text
        cleaned = _session._scrub(_session._strip_ansi(raw).strip(), self.secrets)
        return _session._truncate_text(cleaned, _runner.SHELL_MAX_OUTPUT_CHARS)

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


def main() -> int:
    token = _gui_runner_token(MCP_DIR)
    if not token:
        sys.stderr.write(
            "gui_runner: GUI_RUNNER_TOKEN is not set in environment or .env. "
            "Run ./setup-gui-runner.sh first.\n"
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
