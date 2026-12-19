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
        self.repo = self.base / "my-game"
        _init_git_repo(self.repo)
        self.game_dir = self.repo / "game"
        self.script = self.game_dir / "ui-gallery.sh"
        _write_executable(self.script, "#!/usr/bin/env bash\necho ok\n")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_parse_invocation_accepts_standalone_ui_gallery_forms(self) -> None:
        self.assertEqual(
            gui_runner._parse_ui_gallery_invocation("./ui-gallery.sh", self.game_dir, self.repo),
            (self.script, []),
        )
        self.assertEqual(
            gui_runner._parse_ui_gallery_invocation("./game/ui-gallery.sh", self.repo, self.repo),
            (self.script, []),
        )
        self.assertEqual(
            gui_runner._parse_ui_gallery_invocation("bash ./ui-gallery.sh build/out", self.game_dir, self.repo),
            (self.script, [str((self.game_dir / "build/out").resolve())]),
        )
        self.assertEqual(
            gui_runner._parse_ui_gallery_invocation(f"{self.script} /tmp/custom_gallery", self.repo, self.repo),
            (self.script, [str(Path("/tmp/custom_gallery").resolve())]),
        )
        self.assertEqual(
            gui_runner._parse_ui_gallery_invocation(
                "bash ./ui-gallery.sh --shots scratch/check.gd /tmp/one_off",
                self.game_dir,
                self.repo,
            ),
            (
                self.script,
                [
                    "--shots",
                    str((self.game_dir / "scratch/check.gd").resolve()),
                    str(Path("/tmp/one_off").resolve()),
                ],
            ),
        )

    def test_parse_invocation_rejects_chaining_redirects_flags_and_other_scripts(self) -> None:
        other = self.game_dir / "other.sh"
        _write_executable(other, "#!/usr/bin/env bash\necho no\n")
        for cmd in (
            "./ui-gallery.sh && echo hi",
            "./ui-gallery.sh; id",
            "./ui-gallery.sh | cat",
            "./ui-gallery.sh > /tmp/out",
            "./ui-gallery.sh $(whoami)",
            "./ui-gallery.sh `id`",
            "./ui-gallery.sh --flag",
            "./ui-gallery.sh --shots",
            "./ui-gallery.sh --shots check.gd",
            "./ui-gallery.sh --shots --bad /tmp/out",
            "./ui-gallery.sh --shots check.gd --bad",
            "./ui-gallery.sh dir1 dir2",
            "bash -c ./ui-gallery.sh",
            "./other.sh",
            "ui-gallery.sh",
        ):
            with self.subTest(cmd=cmd):
                self.assertIsNone(gui_runner._parse_ui_gallery_invocation(cmd, self.game_dir, self.repo))

    def test_validate_gallery_request_enforces_path_git_root_and_args(self) -> None:
        script, args = gui_runner._validate_gallery_request(
            str(self.script),
            [str(self.repo / "game/build/ui_gallery")],
            [self.base],
        )
        self.assertEqual(script, self.script)
        self.assertEqual(args, [str((self.repo / "game/build/ui_gallery").resolve())])

        # Outside allowed_roots
        with self.assertRaises(PermissionError):
            gui_runner._validate_gallery_request(str(self.script), [], [self.base / "other-root"])

        # Non-git directory with a fake game/ui-gallery.sh
        non_git = self.base / "not-a-repo/game/ui-gallery.sh"
        _write_executable(non_git, "#!/usr/bin/env bash\necho fake\n")
        with self.assertRaises(PermissionError):
            gui_runner._validate_gallery_request(str(non_git), [], [self.base])

        # Wrong script name
        other = self.game_dir / "evil.sh"
        _write_executable(other, "#!/usr/bin/env bash\n")
        with self.assertRaises(PermissionError):
            gui_runner._validate_gallery_request(str(other), [], [self.base])

        # Valid --shots invocation with existing .gd file inside repo
        scratch_gd = self.repo / "game/build/check_shot.gd"
        scratch_gd.parent.mkdir(parents=True, exist_ok=True)
        scratch_gd.write_text("extends RefCounted\n", encoding="utf-8")
        script, args = gui_runner._validate_gallery_request(
            str(self.script),
            ["--shots", str(scratch_gd), "/tmp/one_off_out"],
            [self.base],
        )
        self.assertEqual(script, self.script)
        self.assertEqual(
            args,
            ["--shots", str(scratch_gd.resolve()), str(Path("/tmp/one_off_out").resolve())],
        )

        # Escaping output directory, .git target, invalid --shots script, or unknown flag
        non_gd = self.repo / "game/build/not_gd.txt"
        non_gd.write_text("hi\n", encoding="utf-8")
        outside_gd = self.base / "outside.gd"
        outside_gd.write_text("extends RefCounted\n", encoding="utf-8")
        for bad_args in (
            [str(self.base / "outside")],
            [str(self.repo / ".git/hooks")],
            ["--bad"],
            ["a", "b"],
            ["--shots", str(self.repo / "game/build/missing.gd"), "/tmp/out"],
            ["--shots", str(non_gd), "/tmp/out"],
            ["--shots", str(outside_gd), "/tmp/out"],
            ["--shots", str(scratch_gd), str(self.base / "outside")],
            ["--shots", str(scratch_gd), str(self.repo / ".git/hooks")],
        ):
            with self.subTest(bad_args=bad_args):
                with self.assertRaises(PermissionError):
                    gui_runner._validate_gallery_request(str(self.script), bad_args, [self.base])


class GuiRunnerLoopbackIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.mcp_dir = self.base / "mcp"
        self.mcp_dir.mkdir()
        self.token = "test_gui_runner_secret_token_abc123"
        (self.mcp_dir / ".env").write_text(
            f"GH_TOKEN=ghp_super_secret\nGUI_RUNNER_TOKEN={self.token}\n",
            encoding="utf-8",
        )
        self.repo = self.base / "demo-repo"
        _init_git_repo(self.repo)
        self.game_dir = self.repo / "game"
        self.script = self.game_dir / "ui-gallery.sh"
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
            mcp_dir=self.mcp_dir,
        )
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

        self._patches = [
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

    def test_shell_routes_ui_gallery_strips_tokens_and_supports_background_poll(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GUI_RUNNER_TOKEN", None)
            out = mb.shell("./ui-gallery.sh build/shots", cwd="game")
        self.assertIn("exit_code=0", out)
        self.assertIn("RAN_IN_GUI_RUNNER", out)
        self.assertIn(f"cwd={self.game_dir}", out)
        self.assertIn(f"arg1={(self.game_dir / 'build/shots').resolve()}", out)
        self.assertIn("gh= gui=", out)
        self.assertNotIn("ghp_super_secret", out)
        self.assertNotIn(self.token, out)

        # Background + poll works seamlessly via the same shell(action='poll') interface
        _write_executable(
            self.script,
            "#!/usr/bin/env bash\nsleep 0.2\necho BG_GALLERY_DONE\n",
        )
        started = mb.shell("./ui-gallery.sh", cwd="game", background=True)
        self.assertIn("status=running", started)
        m = re.search(r"job_id=([0-9a-f]+)", started)
        self.assertIsNotNone(m)
        finished = mb.shell(action="poll", job_id=m.group(1), wait_seconds=5)
        self.assertIn("exit_code=0", finished)
        self.assertIn("BG_GALLERY_DONE", finished)

    def test_shell_kill_cancels_running_gui_runner_job(self) -> None:
        marker = self.repo / "started.flag"
        _write_executable(
            self.script,
            f"#!/usr/bin/env bash\ntouch {marker}\nsleep 15\n",
        )
        started = mb.shell("./ui-gallery.sh", cwd="game", background=True)
        m = re.search(r"job_id=([0-9a-f]+)", started)
        self.assertIsNotNone(m)
        # Wait briefly for the child script to actually start so kill cancels an active process.
        deadline = 0
        while not marker.exists() and deadline < 40:
            threading.Event().wait(0.05)
            deadline += 1
        self.assertTrue(marker.exists(), "mock ui-gallery.sh did not start in time")
        killed = mb.shell(action="kill", job_id=m.group(1))
        self.assertIn("status=killed", killed)

    def test_shell_reports_setup_hint_when_gui_runner_is_unreachable(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind((gui_runner.DEFAULT_GUI_RUNNER_HOST, 0))
            unused_port = s.getsockname()[1]
        with mock.patch.object(gui_runner, "_gui_runner_port", return_value=unused_port):
            out = mb.shell("./ui-gallery.sh", cwd="game")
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
