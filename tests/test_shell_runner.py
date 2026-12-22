"""Unit tests for shell_runner.py (shell execution, jobs, 4-tool surface, git auth) (runnable via pytest or python -m unittest)."""

import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import hooks
import mcp_bridge as mb
import shell_runner


class ShellToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "repo"
        self.root.mkdir(parents=True)
        (self.root / "sub").mkdir()
        self._patches = [
            mock.patch.object(mb, "REPO_ROOT", self.root),
            mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            mock.patch.object(hooks, "_run_pre_tool_use_hooks", return_value=(True, "")),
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
        self._tmp.cleanup()

    def test_shell_runs_command_strips_secrets_and_validates_cwd(self) -> None:
        with mock.patch.dict(os.environ, {"GH_TOKEN": "ghp_secret_value"}, clear=False):
            out = mb.shell("echo hi && echo token=$GH_TOKEN", cwd="sub")
        self.assertIn("exit_code=0", out)
        self.assertIn("hi", out)
        self.assertIn("token=", out)
        self.assertNotIn("ghp_secret_value", out)

        with self.assertRaisesRegex(ValueError, "cwd escapes repo root"):
            mb.shell("pwd", cwd="..")

    def test_shell_background_poll_and_kill(self) -> None:
        started = mb.shell("sleep 0.2 && echo done_bg", background=True)
        self.assertIn("status=running", started)
        self.assertIn("shell(action='poll'", started)
        m = re.search(r"job_id=([0-9a-f]+)", started)
        self.assertIsNotNone(m)
        jid = m.group(1)
        finished = mb.shell(action="poll", job_id=jid, wait_seconds=5)
        self.assertIn("exit_code=0", finished)
        self.assertIn("done_bg", finished)

        long_started = mb.shell("sleep 30", background=True)
        m2 = re.search(r"job_id=([0-9a-f]+)", long_started)
        self.assertIsNotNone(m2)
        killed = mb.shell(action="kill", job_id=m2.group(1))
        self.assertIn("status=killed", killed)

    def test_shell_strips_ansi_escape_codes(self) -> None:
        out = mb.shell(r"printf '\033[38;2;34;139;34mPASSED\033[0m\n'")
        self.assertIn("exit_code=0", out)
        self.assertIn("PASSED", out)
        self.assertNotIn("\x1b[", out)

    def test_trimmed_tool_surface(self) -> None:
        expected_active = {"worktree", "shell", "git", "pr"}
        for removed in (
            "list_files",
            "search_code",
            "git_status",
            "git_diff",
            "run_tests",
            "read_file",
            "write_file",
            "edit_file",
            "shell_job",
            "git_commit",
            "git_fetch",
            "git_push",
            "view_prs",
            "create_pr",
            "update_pr",
            "stack_link",
            "review",
        ):
            self.assertFalse(hasattr(mb, removed), f"{removed} should not be on mcp_bridge")
        for kept in expected_active:
            self.assertTrue(hasattr(mb, kept), f"{kept} should exist")
        registered = {t.name for t in mb.mcp._tool_manager.list_tools()}
        self.assertEqual(registered, expected_active)
        self.assertEqual(mb.mcp.name, "mcp-bridge")
        self.assertFalse(hasattr(shell_runner, "_sandbox_enabled"))
        self.assertFalse(hasattr(shell_runner, "_build_sandbox_profile"))

    def test_shell_blocks_agy(self) -> None:
        out_agy = mb.shell("FOO=1 agy chat --prompt hi")
        self.assertIn("Blocked: Do not invoke agy", out_agy)
        self.assertIn("main session", out_agy)

    def test_spill_log_prunes_files_older_than_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            spill_dir = Path(td)
            old_log = spill_dir / "shell-old123.log"
            old_log.write_text("stale", encoding="utf-8")
            old_mtime = time.time() - shell_runner.SHELL_SPILL_TTL_SECONDS - 60
            os.utime(old_log, (old_mtime, old_mtime))
            fresh_log = spill_dir / "shell-fresh.log"
            fresh_log.write_text("recent", encoding="utf-8")
            with mock.patch.object(shell_runner, "SHELL_SPILL_DIR", spill_dir):
                written = shell_runner._write_spill_log("new123", "hello")
            self.assertIsNotNone(written)
            self.assertFalse(old_log.exists())
            self.assertTrue(fresh_log.exists())

    def test_shell_spills_large_output_and_keeps_tail(self) -> None:
        cmd = "python3 -c \"print('HEAD_LINE'); print('x\\n' * 6000); print('TAIL_ASSERTION_OK')\""
        out = mb.shell(cmd)
        self.assertIn("exit_code=0", out)
        self.assertIn("TAIL_ASSERTION_OK", out)
        self.assertIn("...[truncated]...", out)
        self.assertIn("saved to ", out)
        self.assertLess(len(out), shell_runner.SHELL_MAX_OUTPUT_CHARS_OK + 400)

    def test_shell_poll_returns_delta_only(self) -> None:
        cmd = "echo FIRST_CHUNK; sleep 0.35; echo SECOND_CHUNK"
        started = mb.shell(cmd, background=True)
        m = re.search(r"job_id=([0-9a-f]+)", started)
        self.assertIsNotNone(m)
        jid = m.group(1)
        # Wait briefly so FIRST_CHUNK is flushed while job is still running
        import time
        time.sleep(0.15)
        mid = mb.shell(action="poll", job_id=jid, wait_seconds=0)
        done = mb.shell(action="poll", job_id=jid, wait_seconds=5)
        self.assertIn("exit_code=0", done)
        self.assertIn("SECOND_CHUNK", done)
        if "FIRST_CHUNK" in mid:
            self.assertNotIn("FIRST_CHUNK", done)


class GitNetworkToolsTests(unittest.TestCase):
    def test_git_push_capability_driven_hooks_force_with_lease_and_git_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Without .githooks/pre-push: pushes main, refuses force-push to main, allows force-push on feature branch
            with (
                mock.patch.object(mb, "_resolve_git_root", return_value=root),
                mock.patch.object(mb, "_current_branch", return_value="main"),
                mock.patch.object(mb, "_run") as run_mock_refuse,
                mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            ):
                res = mb.git(action="push", repo="mcp-bridge", force_with_lease=True)
            self.assertIn("Refused: cannot force-push 'main'", res)
            run_mock_refuse.assert_not_called()

            with (
                mock.patch.object(mb, "_resolve_git_root", return_value=root),
                mock.patch.object(mb, "_current_branch", return_value="feat-mcp"),
                mock.patch.object(mb, "_run", return_value="exit_code=0\nok") as run_mock_ok,
                mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            ):
                res2 = mb.git(action="push", repo="mcp-bridge", force_with_lease=True)
            self.assertIn("exit_code=0", res2)
            run_mock_ok.assert_called_once_with(
                ["git", "push", "-u", "--force-with-lease", "--", "origin", "feat-mcp"],
                cwd=root,
                timeout=60,
                use_git_auth=True,
            )

            # With .githooks/ and no core.hooksPath: passes -c core.hooksPath=.githooks + use_git_auth=True
            (root / ".githooks").mkdir()
            hooks._HOOKS_PATH_OVERRIDE_CACHE.clear()
            with (
                mock.patch.object(mb, "_resolve_git_root", return_value=root),
                mock.patch.object(mb, "_current_branch", return_value="feat-branch"),
                mock.patch.object(mb, "_run", return_value="exit_code=0\nforced") as run_mock_nv,
                mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            ):
                out = mb.git(action="push", force_with_lease=True)
            self.assertIn("exit_code=0", out)
            run_mock_nv.assert_called_once_with(
                ["git", "-c", "core.hooksPath=.githooks", "push", "-u", "--force-with-lease", "--", "origin", "feat-branch"],
                cwd=root,
                timeout=60,
                use_git_auth=True,
            )

    def test_git_fetch_command_validation_and_git_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (
                mock.patch.object(mb, "_resolve_git_root", return_value=root),
                mock.patch.object(mb, "_run", return_value="exit_code=0\nfetched") as run_mock,
                mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            ):
                out = mb.git(action="fetch", remote="origin", ref="main", prune=True)
            self.assertIn("fetched", out)
            run_mock.assert_called_once_with(
                ["git", "fetch", "--prune", "--", "origin", "main"],
                cwd=root,
                timeout=60,
                use_git_auth=True,
            )

            with mock.patch.object(mb, "_resolve_git_root", return_value=root):
                with self.assertRaises(ValueError):
                    mb.git(action="fetch", remote="-bad")
                with self.assertRaises(ValueError):
                    mb.git(action="fetch", ref="--upload-pack=evil")


if __name__ == "__main__":
    unittest.main()
