"""Unit and loopback integration tests for gui_runner.py (runnable via pytest or python -m unittest)."""

import json
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import gui_runner
import hooks
import mcp_bridge as mb
import session


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q"],
        cwd=repo_dir,
        stdin=subprocess.DEVNULL,
        check=True,
    )


def _write_executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


class GuiRunnerValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_validate_gui_command_accepts_arbitrary_shell_and_cwd(self) -> None:
        cmd, cwd = gui_runner._validate_gui_command("echo hi | tr a-z A-Z && echo ok", str(self.base))
        self.assertEqual(cmd, "echo hi | tr a-z A-Z && echo ok")
        self.assertEqual(cwd, self.base)

        cmd_default, cwd_default = gui_runner._validate_gui_command("  pwd  ", None)
        self.assertEqual(cmd_default, "pwd")
        self.assertEqual(cwd_default, Path.home().resolve())

    def test_validate_gui_command_rejects_invalid_inputs(self) -> None:
        for bad_cmd in ("", "   ", None, 123, "echo hi\x00there"):
            with self.subTest(bad_cmd=bad_cmd):
                with self.assertRaises(ValueError):
                    gui_runner._validate_gui_command(bad_cmd, str(self.base))

        for bad_cwd in (str(self.base / "missing"), "bad\x00path", 42):
            with self.subTest(bad_cwd=bad_cwd):
                with self.assertRaises(ValueError):
                    gui_runner._validate_gui_command("echo ok", bad_cwd)

    def test_spill_log_prunes_files_older_than_ttl(self) -> None:
        spill_dir = self.base / "spill"
        spill_dir.mkdir()
        old_log = spill_dir / "shell-old123.log"
        old_log.write_text("stale", encoding="utf-8")
        old_mtime = time.time() - gui_runner.SHELL_SPILL_TTL_SECONDS - 60
        os.utime(old_log, (old_mtime, old_mtime))
        fresh_log = spill_dir / "shell-fresh.log"
        fresh_log.write_text("recent", encoding="utf-8")
        with mock.patch.object(gui_runner, "SHELL_SPILL_DIR", spill_dir):
            written = gui_runner._write_spill_log("new123", "hello")
        self.assertIsNotNone(written)
        self.assertFalse(old_log.exists())
        self.assertTrue(fresh_log.exists())


class GuiRunnerLoopbackIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.mcp_dir = self.base / "mcp"
        self.mcp_dir.mkdir()
        self.token = "test_gui_runner_secret_token_abc123"
        (self.mcp_dir / ".env").write_text(
            f"GUI_RUNNER_TOKEN={self.token}\n",
            encoding="utf-8",
        )
        self.repo = self.base / "demo-repo"
        _init_git_repo(self.repo)
        self.scripts_dir = self.repo / "scripts"
        self.script = self.scripts_dir / "render.sh"
        _write_executable(
            self.script,
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "echo \"RAN_IN_GUI_RUNNER cwd=$(pwd) arg1=${1:-none} gui=${GUI_RUNNER_TOKEN:-}\"\n",
        )

        self.server = gui_runner.GuiRunnerServer(
            (gui_runner.DEFAULT_GUI_RUNNER_HOST, 0),
            token=self.token,
            mcp_dir=self.mcp_dir,
        )
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

        self._patches = [
            mock.patch.dict(
                os.environ,
                {k: v for k, v in os.environ.items() if k not in {"GUI_RUNNER_TOKEN", "GUI_RUNNER_PORT"}},
                clear=True,
            ),
            mock.patch.object(mb, "MCP_DIR", self.mcp_dir),
            mock.patch.object(mb, "REPO_ROOT", self.repo),
            mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            mock.patch.object(hooks, "_run_pre_tool_use_hooks", return_value=(True, "")),
            mock.patch.object(gui_runner, "_gui_runner_port", return_value=self.port),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        with gui_runner._SHELL_JOBS_LOCK:
            jobs = list(gui_runner._SHELL_JOBS.values())
            gui_runner._SHELL_JOBS.clear()
        for job in jobs:
            if not job.done_event.is_set():
                job.kill()
        for p in reversed(self._patches):
            p.stop()
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def test_health_requires_token_and_succeeds_with_valid_token(self) -> None:
        opener = gui_runner._loopback_opener()
        url = f"http://{gui_runner.DEFAULT_GUI_RUNNER_HOST}:{self.port}/health"

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            opener.open(urllib.request.Request(url), timeout=3)
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

        with self.assertRaises(urllib.error.HTTPError) as ctx2:
            opener.open(
                urllib.request.Request(url, headers={gui_runner.TOKEN_HEADER: "wrong"}),
                timeout=3,
            )
        self.assertEqual(ctx2.exception.code, 401)
        ctx2.exception.close()

        req = urllib.request.Request(url, headers={gui_runner.TOKEN_HEADER: self.token})
        with opener.open(req, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertEqual(data["pid"], os.getpid())

    def test_shell_routes_arbitrary_commands_strips_tokens_and_supports_background_poll(self) -> None:
        out = mb.shell("./render.sh build/shots && echo piped | tr a-z A-Z", cwd="scripts")
        self.assertIn("exit_code=0", out)
        self.assertIn("RAN_IN_GUI_RUNNER", out)
        self.assertIn(f"cwd={self.scripts_dir}", out)
        self.assertIn("arg1=build/shots", out)
        self.assertIn("PIPED", out)
        self.assertIn("gui=", out)
        self.assertNotIn(self.token, out)

        started = mb.shell("sleep 0.2 && echo BG_GUI_DONE", cwd="scripts", background=True)
        self.assertIn("status=running", started)
        m = re.search(r"job_id=([0-9a-f]+)", started)
        self.assertIsNotNone(m)
        finished = mb.shell(action="poll", job_id=m.group(1), wait_seconds=5)
        self.assertIn("exit_code=0", finished)
        self.assertIn("BG_GUI_DONE", finished)

    def test_shell_poll_returns_live_incremental_delta(self) -> None:
        started = mb.shell("echo FIRST_CHUNK; sleep 0.4; echo SECOND_CHUNK", background=True)
        m = re.search(r"job_id=([0-9a-f]+)", started)
        self.assertIsNotNone(m)
        jid = m.group(1)
        time.sleep(0.15)
        mid = mb.shell(action="poll", job_id=jid, wait_seconds=0)
        done = mb.shell(action="poll", job_id=jid, wait_seconds=5)
        self.assertIn("exit_code=0", done)
        self.assertIn("SECOND_CHUNK", done)
        if "FIRST_CHUNK" in mid:
            self.assertNotIn("FIRST_CHUNK", done)

    def test_shell_strips_ansi_and_spills_large_output(self) -> None:
        ansi = mb.shell(r"printf '\033[38;2;34;139;34mPASSED\033[0m\n'")
        self.assertIn("exit_code=0", ansi)
        self.assertIn("PASSED", ansi)
        self.assertNotIn("\x1b[", ansi)

        cmd = "python3 -c \"print('HEAD_LINE'); print('x\\n' * 6000); print('TAIL_ASSERTION_OK')\""
        big = mb.shell(cmd)
        self.assertIn("exit_code=0", big)
        self.assertIn("TAIL_ASSERTION_OK", big)
        self.assertIn("...[truncated]...", big)
        self.assertIn("saved to ", big)
        self.assertLess(len(big), gui_runner.SHELL_MAX_OUTPUT_CHARS_OK + 400)

    def test_shell_kill_cancels_running_gui_runner_job(self) -> None:
        marker = self.repo / "started.flag"
        started = mb.shell(f"touch {marker} && sleep 15", cwd="scripts", background=True)
        m = re.search(r"job_id=([0-9a-f]+)", started)
        self.assertIsNotNone(m)
        deadline = 0
        while not marker.exists() and deadline < 40:
            threading.Event().wait(0.05)
            deadline += 1
        self.assertTrue(marker.exists(), "background command did not start in time")
        killed = mb.shell(action="kill", job_id=m.group(1))
        self.assertIn("status=killed", killed)

    def test_shell_allows_concurrent_gui_runner_jobs(self) -> None:
        started_bg = mb.shell("sleep 10", background=True)
        m = re.search(r"job_id=([0-9a-f]+)", started_bg)
        self.assertIsNotNone(m)
        try:
            fast = mb.shell("echo FAST_CONCURRENT", wait_seconds=5)
            self.assertIn("exit_code=0", fast)
            self.assertIn("FAST_CONCURRENT", fast)
        finally:
            mb.shell(action="kill", job_id=m.group(1))

    def test_shell_reports_setup_hint_when_unreachable_or_missing_token(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind((gui_runner.DEFAULT_GUI_RUNNER_HOST, 0))
            unused_port = s.getsockname()[1]
        with mock.patch.object(gui_runner, "_gui_runner_port", return_value=unused_port):
            out = mb.shell("echo unreachable")
        self.assertIn("exit_code=1", out)
        self.assertIn("setup.sh", out)

        with mock.patch.object(gui_runner, "_gui_runner_token", return_value=""):
            missing = mb.shell("echo no-token")
        self.assertIn("exit_code=1", missing)
        self.assertIn("setup.sh", missing)

    def test_session_strips_and_scrubs_gui_runner_token(self) -> None:
        env, secrets = session._shell_env(self.mcp_dir)
        self.assertNotIn("GUI_RUNNER_TOKEN", env)
        self.assertEqual(secrets.get("GUI_RUNNER_TOKEN"), self.token)
        self.assertEqual(
            session._scrub(f"leaked {self.token}", secrets),
            "leaked [REDACTED]",
        )


if __name__ == "__main__":
    unittest.main()
