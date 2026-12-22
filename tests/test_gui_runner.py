"""Unit and loopback integration tests for gui_runner.py (runnable via pytest or python -m unittest)."""

import json
import os
import re
import socket
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import gui_runner
import hooks
import mcp_bridge as mb
import session
import shell_runner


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


class GuiRunnerParsingAndAllowlistTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.repo = self.base / "my-app"
        _init_git_repo(self.repo)
        self.scripts_dir = self.repo / "scripts"
        self.script = self.scripts_dir / "render.sh"
        _write_executable(self.script, "#!/usr/bin/env bash\necho ok\n")
        self.allowed_scripts = [Path("scripts/render.sh")]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_parse_invocation_accepts_standalone_allowlisted_scripts(self) -> None:
        self.assertEqual(
            gui_runner._parse_gui_invocation("./render.sh", self.scripts_dir, self.repo, self.allowed_scripts),
            (self.script, []),
        )
        self.assertEqual(
            gui_runner._parse_gui_invocation("./scripts/render.sh", self.repo, self.repo, self.allowed_scripts),
            (self.script, []),
        )
        self.assertEqual(
            gui_runner._parse_gui_invocation(
                "bash ./render.sh build/out", self.scripts_dir, self.repo, self.allowed_scripts
            ),
            (self.script, ["build/out"]),
        )
        self.assertEqual(
            gui_runner._parse_gui_invocation(
                f"{self.script} --shots scratch/check.gd /tmp/out",
                self.repo,
                self.repo,
                self.allowed_scripts,
            ),
            (self.script, ["--shots", "scratch/check.gd", "/tmp/out"]),
        )
        self.assertIsNone(
            gui_runner._parse_gui_invocation("./render.sh", self.scripts_dir, self.repo, [])
        )

    def test_parse_invocation_rejects_chaining_redirects_and_unlisted_scripts(self) -> None:
        other = self.scripts_dir / "other.sh"
        _write_executable(other, "#!/usr/bin/env bash\necho no\n")
        for cmd in (
            "./render.sh && echo hi",
            "./render.sh; id",
            "./render.sh | cat",
            "./render.sh > /tmp/out",
            "./render.sh $(whoami)",
            "./render.sh `id`",
            "bash -c ./render.sh",
            "./other.sh",
            "render.sh",
        ):
            with self.subTest(cmd=cmd):
                self.assertIsNone(
                    gui_runner._parse_gui_invocation(cmd, self.scripts_dir, self.repo, self.allowed_scripts)
                )

    def test_validate_gui_request_enforces_roots_allowlist_git_repo_and_cwd(self) -> None:
        script, args, run_cwd = gui_runner._validate_gui_request(
            str(self.script),
            ["--flag", "build/out"],
            str(self.repo),
            [self.base],
            self.allowed_scripts,
        )
        self.assertEqual(script, self.script)
        self.assertEqual(args, ["--flag", "build/out"])
        self.assertEqual(run_cwd, self.repo)

        # Empty allowlist
        with self.assertRaises(PermissionError):
            gui_runner._validate_gui_request(str(self.script), [], None, [self.base], [])

        # Outside allowed_roots
        with self.assertRaises(PermissionError):
            gui_runner._validate_gui_request(
                str(self.script), [], None, [self.base / "other-root"], self.allowed_scripts
            )

        # Non-git directory
        non_git = self.base / "not-a-repo/scripts/render.sh"
        _write_executable(non_git, "#!/usr/bin/env bash\necho fake\n")
        with self.assertRaises(PermissionError):
            gui_runner._validate_gui_request(str(non_git), [], None, [self.base], self.allowed_scripts)

        # Unlisted script inside repo
        other = self.scripts_dir / "evil.sh"
        _write_executable(other, "#!/usr/bin/env bash\n")
        with self.assertRaises(PermissionError):
            gui_runner._validate_gui_request(str(other), [], None, [self.base], self.allowed_scripts)

        # Escaping cwd or .git cwd
        for bad_cwd in (str(self.base), str(self.repo / ".git"), "relative/dir"):
            with self.subTest(bad_cwd=bad_cwd):
                with self.assertRaises(PermissionError):
                    gui_runner._validate_gui_request(
                        str(self.script), [], bad_cwd, [self.base], self.allowed_scripts
                    )

    def test_gui_runner_scripts_parses_config_and_rejects_traversal(self) -> None:
        mcp_dir = self.base / "mcp"
        mcp_dir.mkdir()
        (mcp_dir / ".env").write_text(
            "GUI_RUNNER_SCRIPTS=scripts/render.sh, ../escape.sh, /abs/bad.sh, tools/snap.sh\n",
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GUI_RUNNER_SCRIPTS", None)
            self.assertEqual(
                gui_runner._gui_runner_scripts(mcp_dir),
                [Path("scripts/render.sh"), Path("tools/snap.sh")],
            )


class GuiRunnerLoopbackIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.mcp_dir = self.base / "mcp"
        self.mcp_dir.mkdir()
        self.token = "test_gui_runner_secret_token_abc123"
        (self.mcp_dir / ".env").write_text(
            f"GH_TOKEN=ghp_super_secret\nGUI_RUNNER_TOKEN={self.token}\nGUI_RUNNER_SCRIPTS=scripts/render.sh\n",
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
            "echo \"RAN_IN_GUI_RUNNER cwd=$(pwd) arg1=${1:-none} gh=${GH_TOKEN:-} gui=${GUI_RUNNER_TOKEN:-}\"\n",
        )

        self.server = gui_runner.GuiRunnerServer(
            (gui_runner.DEFAULT_GUI_RUNNER_HOST, 0),
            token=self.token,
            allowed_roots=[self.base],
            allowed_scripts=[Path("scripts/render.sh")],
            mcp_dir=self.mcp_dir,
        )
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

        self._patches = [
            mock.patch.dict(
                os.environ,
                {k: v for k, v in os.environ.items() if k not in {"GUI_RUNNER_TOKEN", "GUI_RUNNER_SCRIPTS", "GUI_RUNNER_PORT"}},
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
        with shell_runner._SHELL_JOBS_LOCK:
            jobs = list(shell_runner._SHELL_JOBS.values())
            shell_runner._SHELL_JOBS.clear()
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

    def test_shell_routes_allowlisted_script_strips_tokens_and_supports_background_poll(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GUI_RUNNER_TOKEN", None)
            os.environ.pop("GUI_RUNNER_SCRIPTS", None)
            out = mb.shell("./render.sh build/shots", cwd="scripts")
        self.assertIn("exit_code=0", out)
        self.assertIn("RAN_IN_GUI_RUNNER", out)
        self.assertIn(f"cwd={self.scripts_dir}", out)
        self.assertIn("arg1=build/shots", out)
        self.assertIn("gh= gui=", out)
        self.assertNotIn("ghp_super_secret", out)
        self.assertNotIn(self.token, out)

        # Background + poll works seamlessly via the same shell(action='poll') interface
        _write_executable(
            self.script,
            "#!/usr/bin/env bash\nsleep 0.2\necho BG_GUI_DONE\n",
        )
        started = mb.shell("./render.sh", cwd="scripts", background=True)
        self.assertIn("status=running", started)
        m = re.search(r"job_id=([0-9a-f]+)", started)
        self.assertIsNotNone(m)
        finished = mb.shell(action="poll", job_id=m.group(1), wait_seconds=5)
        self.assertIn("exit_code=0", finished)
        self.assertIn("BG_GUI_DONE", finished)

    def test_shell_kill_cancels_running_gui_runner_job(self) -> None:
        marker = self.repo / "started.flag"
        _write_executable(
            self.script,
            f"#!/usr/bin/env bash\ntouch {marker}\nsleep 15\n",
        )
        started = mb.shell("./render.sh", cwd="scripts", background=True)
        m = re.search(r"job_id=([0-9a-f]+)", started)
        self.assertIsNotNone(m)
        deadline = 0
        while not marker.exists() and deadline < 40:
            threading.Event().wait(0.05)
            deadline += 1
        self.assertTrue(marker.exists(), "mock render.sh did not start in time")
        killed = mb.shell(action="kill", job_id=m.group(1))
        self.assertIn("status=killed", killed)

    def test_shell_reports_setup_hint_when_gui_runner_is_unreachable(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind((gui_runner.DEFAULT_GUI_RUNNER_HOST, 0))
            unused_port = s.getsockname()[1]
        with mock.patch.object(gui_runner, "_gui_runner_port", return_value=unused_port):
            out = mb.shell("./render.sh", cwd="scripts")
        self.assertIn("exit_code=1", out)
        self.assertIn("setup-gui-runner.sh", out)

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
