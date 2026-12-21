#!/usr/bin/env python3
"""Optional macOS Aqua LaunchAgent + loopback client for running allowlisted GUI scripts.

Gemini desktop runs mcp-bridge inside a Seatbelt sandbox that blocks macOS WindowServer/HIServices XPC,
preventing native GUI renderers (such as Godot or headed browsers) from drawing frames. This module provides:
  1. A minimal loopback-only HTTP daemon (`127.0.0.1`) intended to run as a per-user `Aqua` LaunchAgent,
     authenticated by a shared `GUI_RUNNER_TOKEN` from `.env` and allowlisted to repo-relative scripts
     configured via `GUI_RUNNER_SCRIPTS` inside configured repo roots.
  2. A `_GuiJob` client matching `shell_runner._ShellJob` so `mcp_bridge.shell` transparently routes
     allowlisted GUI script invocations without adding new MCP tools or changing tool schemas.
"""

import hmac
import json
import os
import shlex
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

_DISALLOWED_SHELL_CHARS = ("\n", "\r", ";", "&", "|", "<", ">", "`", "$", "(", ")")
_SHELL_WRAPPERS = {"bash", "sh", "/bin/bash", "/bin/sh"}

_RUN_LOCK = threading.Lock()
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


def _gui_runner_scripts(mcp_dir: Path = MCP_DIR) -> list[Path]:
    """Return normalized repo-relative script paths configured via `GUI_RUNNER_SCRIPTS` (comma-separated)."""
    raw = (
        os.environ.get("GUI_RUNNER_SCRIPTS", "").strip()
        or _session._load_mcp_config(mcp_dir).get("GUI_RUNNER_SCRIPTS", "").strip()
    )
    if not raw:
        return []
    scripts: list[Path] = []
    for entry in raw.split(","):
        cleaned = entry.strip()
        if not cleaned or "\x00" in cleaned:
            continue
        p = Path(cleaned)
        if p.is_absolute() or ".." in p.parts:
            continue
        norm = Path(*p.parts)
        if norm not in scripts:
            scripts.append(norm)
    return scripts


def _default_allowed_roots(mcp_dir: Path = MCP_DIR) -> list[Path]:
    cfg = _session._load_mcp_config(mcp_dir)
    roots: list[Path] = []
    raw_repo_root = (os.environ.get("REPO_ROOT", "").strip() or cfg.get("REPO_ROOT", "").strip())
    if raw_repo_root:
        roots.append(Path(raw_repo_root).expanduser().resolve())
    else:
        roots.append((Path.home() / "Documents").resolve())

    raw_dirs = (os.environ.get("MCP_REPOS_DIRS", "").strip() or cfg.get("MCP_REPOS_DIRS", "").strip())
    if raw_dirs:
        for p in raw_dirs.split(os.pathsep):
            if p.strip():
                roots.append(Path(p).expanduser().resolve())
    else:
        roots.append((Path.home() / "Documents/GitHub").resolve())
        roots.append((Path.home() / "Documents").resolve())

    deduped: list[Path] = []
    for r in roots:
        if r not in deduped:
            deduped.append(r)
    return deduped


def _parse_gui_invocation(
    command: str,
    run_cwd: Path,
    root: Path,
    allowed_scripts: list[Path],
) -> tuple[Path, list[str]] | None:
    """Return `(script_path, args)` if `command` is a standalone invocation of an allowlisted repo script."""
    if not allowed_scripts:
        return None
    cleaned = command.strip()
    if not cleaned or any(ch in cleaned for ch in _DISALLOWED_SHELL_CHARS):
        return None
    try:
        tokens = shlex.split(cleaned)
    except ValueError:
        return None
    if not tokens:
        return None

    if tokens[0] in _SHELL_WRAPPERS:
        if len(tokens) < 2 or tokens[1].startswith("-"):
            return None
        tokens = tokens[1:]

    script_tok = tokens[0]
    pos_args = tokens[1:]
    if "/" not in script_tok:
        return None

    raw_script = Path(script_tok).expanduser()
    script = (raw_script if raw_script.is_absolute() else run_cwd / raw_script).resolve()
    if not script.is_file():
        return None

    for rel in allowed_scripts:
        expected = (root / rel).resolve()
        if script == expected:
            return script, pos_args
    return None


def _git_toplevel(path: Path) -> Path | None:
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


def _validate_gui_request(
    script_raw: Any,
    args_raw: Any,
    cwd_raw: Any,
    allowed_roots: list[Path],
    allowed_scripts: list[Path],
) -> tuple[Path, list[str], Path]:
    """Validate an incoming `/run` request against configured repo roots and allowlisted script paths."""
    if not allowed_scripts:
        raise PermissionError("No GUI scripts configured in GUI_RUNNER_SCRIPTS")
    if not isinstance(script_raw, str) or not script_raw.strip() or "\x00" in script_raw:
        raise PermissionError("script must be a non-empty path string")
    raw_path = Path(script_raw).expanduser()
    if not raw_path.is_absolute():
        raise PermissionError("script must be an absolute path")

    script = raw_path.resolve()
    if not script.is_file() or not os.access(script, os.X_OK):
        raise PermissionError(f"Allowlisted script does not exist or is not executable: {script}")

    resolved_roots = [r.resolve() for r in allowed_roots]
    if not any(script.is_relative_to(r) for r in resolved_roots):
        raise PermissionError(f"Script path is outside allowed repo roots: {script}")

    toplevel = _git_toplevel(script.parent)
    if toplevel is None or not script.is_relative_to(toplevel):
        raise PermissionError(f"Script must live inside a git repository: {script}")

    rel_script = script.relative_to(toplevel)
    if rel_script not in allowed_scripts:
        raise PermissionError(f"Script '{rel_script.as_posix()}' is not in GUI_RUNNER_SCRIPTS")

    if args_raw is None:
        args_list: list[str] = []
    elif isinstance(args_raw, list) and all(isinstance(a, str) and "\x00" not in a for a in args_raw):
        args_list = list(args_raw)
    else:
        raise ValueError("args must be a list of strings")

    if cwd_raw is None or (isinstance(cwd_raw, str) and not cwd_raw.strip()):
        run_cwd = script.parent
    elif isinstance(cwd_raw, str) and "\x00" not in cwd_raw:
        raw_cwd = Path(cwd_raw).expanduser()
        if not raw_cwd.is_absolute():
            raise PermissionError("cwd must be an absolute path")
        run_cwd = raw_cwd.resolve()
        if not run_cwd.is_dir():
            raise PermissionError(f"cwd does not exist: {run_cwd}")
        if not run_cwd.is_relative_to(toplevel):
            raise PermissionError(f"cwd escapes repo boundary: {run_cwd}")
        if run_cwd == toplevel / ".git" or run_cwd.is_relative_to(toplevel / ".git"):
            raise PermissionError(f"cwd cannot target .git: {run_cwd}")
    else:
        raise ValueError("cwd must be a path string")

    return script, args_list, run_cwd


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


def _execute_gui_script(
    script: Path,
    args: list[str],
    cwd: Path,
    mcp_dir: Path = MCP_DIR,
    *,
    timeout: int = DEFAULT_GUI_RUNNER_TIMEOUT,
    job_id: str = "",
) -> tuple[int, str]:
    """Run a validated GUI script serialized inside the LaunchAgent GUI session."""
    env, secrets = _runner_subprocess_env(mcp_dir)
    with _RUN_LOCK:
        if job_id:
            with _ACTIVE_PROCS_LOCK:
                if job_id in _CANCELLED_JOBS:
                    _CANCELLED_JOBS.discard(job_id)
                    return -9, ""
        try:
            proc = subprocess.Popen(
                [str(script), *args],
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
            return 127, _session._scrub(f"Failed to execute {script}: {err}", secrets)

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
                msg = f"GUI runner timed out after {timeout}s: {script.name}"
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
        allowed_roots: list[Path],
        allowed_scripts: list[Path] | None = None,
        mcp_dir: Path = MCP_DIR,
    ) -> None:
        self.expected_token = token
        self.allowed_roots = allowed_roots
        self.allowed_scripts = (
            list(allowed_scripts) if allowed_scripts is not None else _gui_runner_scripts(mcp_dir)
        )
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
            script, args, run_cwd = _validate_gui_request(
                body.get("script"),
                body.get("args", []),
                body.get("cwd"),
                self.server.allowed_roots,
                self.server.allowed_scripts,
            )
        except PermissionError as err:
            self._send_json(403, {"error": str(err)})
            return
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

        rc, out = _execute_gui_script(
            script,
            args,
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
        script: Path,
        args: list[str],
        *,
        cwd: Path | None = None,
        token: str,
        port: int,
        mcp_dir: Path,
        secrets: dict[str, str],
        timeout: int = DEFAULT_GUI_RUNNER_TIMEOUT,
    ) -> None:
        self.job_id = job_id
        self.script = script
        self.args = args
        self.cwd = cwd if cwd is not None else script.parent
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
                "script": str(self.script),
                "args": self.args,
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
    allowed_roots = _default_allowed_roots(MCP_DIR)
    allowed_scripts = _gui_runner_scripts(MCP_DIR)
    server = GuiRunnerServer(
        (DEFAULT_GUI_RUNNER_HOST, port),
        token=token,
        allowed_roots=allowed_roots,
        allowed_scripts=allowed_scripts,
        mcp_dir=MCP_DIR,
    )
    sys.stderr.write(
        f"[gui-runner] listening on http://{DEFAULT_GUI_RUNNER_HOST}:{port} "
        f"(pid={os.getpid()}, allowed_roots={[str(r) for r in allowed_roots]}, "
        f"allowed_scripts={[p.as_posix() for p in allowed_scripts]})\n"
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
