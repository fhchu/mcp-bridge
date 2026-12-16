"""Unit tests for shell_runner.py (shell execution, jobs, tool surface, git auth) (runnable via pytest or python -m unittest)."""

import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import hooks
import party_quest_mcp as pqm
import shell_runner


class ShellToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "repo"
        self.root.mkdir(parents=True)
        (self.root / "sub").mkdir()
        self._patches = [
            mock.patch.object(pqm, "REPO_ROOT", self.root),
            mock.patch.object(pqm, "WORKTREES_DIR", self.root / ".claude/worktrees"),
            mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            mock.patch.object(hooks, "_run_no_pkill_hook", return_value=(True, "")),
            mock.patch.object(hooks, "_run_pre_push_hook", return_value=(True, "")),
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
            out = pqm.shell("echo hi && echo token=$GH_TOKEN", cwd="sub")
        self.assertIn("exit_code=0", out)
        self.assertIn("hi", out)
        self.assertIn("token=", out)
        self.assertNotIn("ghp_secret_value", out)

        with self.assertRaisesRegex(ValueError, "cwd escapes repo root"):
            pqm.shell("pwd", cwd="..")

    def test_shell_background_poll_and_kill(self) -> None:
        started = pqm.shell("sleep 0.2 && echo done_bg", background=True)
        self.assertIn("status=running", started)
        m = re.search(r"job_id=([0-9a-f]+)", started)
        self.assertIsNotNone(m)
        jid = m.group(1)
        finished = pqm.shell_job(jid, action="poll", wait_seconds=5)
        self.assertIn("exit_code=0", finished)
        self.assertIn("done_bg", finished)

        long_started = pqm.shell("sleep 30", background=True)
        m2 = re.search(r"job_id=([0-9a-f]+)", long_started)
        self.assertIsNotNone(m2)
        killed = pqm.shell_job(m2.group(1), action="kill")
        self.assertIn("status=killed", killed)

    def test_shell_strips_ansi_escape_codes(self) -> None:
        out = pqm.shell(r"printf '\033[38;2;34;139;34mPASSED\033[0m\n'")
        self.assertIn("exit_code=0", out)
        self.assertIn("PASSED", out)
        self.assertNotIn("\x1b[", out)

    def test_trimmed_tool_surface(self) -> None:
        expected_active = {
            "worktree",
            "shell",
            "shell_job",
            "git_commit",
            "git_fetch",
            "git_push",
            "pr",
            "review",
        }
        for removed in (
            "list_files",
            "search_code",
            "git_status",
            "git_diff",
            "run_tests",
            "read_file",
            "write_file",
            "edit_file",
            "view_prs",
            "create_pr",
            "update_pr",
            "stack_link",
        ):
            self.assertFalse(hasattr(pqm, removed), f"{removed} should not be on party_quest_mcp")
        for kept in expected_active:
            self.assertTrue(hasattr(pqm, kept), f"{kept} should exist")
        registered = {t.name for t in pqm.mcp._tool_manager.list_tools()}
        self.assertEqual(registered, expected_active)
        self.assertEqual(pqm.mcp.name, "mcp-bridge")
        self.assertFalse(hasattr(shell_runner, "_sandbox_enabled"))
        self.assertFalse(hasattr(shell_runner, "_build_sandbox_profile"))

    def test_shell_blocks_review_py_and_agy(self) -> None:
        out_rev = pqm.shell("python3 .agents/bin/review.py /tmp/wt feat origin/main")
        self.assertIn("Blocked: Do not invoke .agents/bin/review.py or agy", out_rev)
        self.assertIn("review(action='context'", out_rev)

        out_agy = pqm.shell("FOO=1 agy chat --prompt hi")
        self.assertIn("Blocked: Do not invoke .agents/bin/review.py or agy", out_agy)


class GitNetworkToolsTests(unittest.TestCase):
    def test_git_push_force_with_lease_protections_and_git_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_current_branch", return_value="feat-branch"),
                mock.patch.object(hooks, "_run_pre_push_hook", return_value=(True, "")) as hook_mock,
                mock.patch.object(pqm, "_run", return_value="exit_code=0\nforced") as run_mock,
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            ):
                out = pqm.git_push(force_with_lease=True)
            self.assertIn("exit_code=0", out)
            hook_mock.assert_called_once_with("feat-branch", root, pqm.MCP_DIR)
            run_mock.assert_called_once_with(
                ["git", "push", "-u", "--force-with-lease", "--", "origin", "feat-branch"],
                cwd=root,
                timeout=60,
                use_git_auth=True,
            )

            # When .githooks/pre-push exists and passes, git_push passes --no-verify to avoid running it twice
            (root / ".githooks").mkdir()
            (root / ".githooks/pre-push").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_current_branch", return_value="feat-branch"),
                mock.patch.object(hooks, "_run_pre_push_hook", return_value=(True, "")),
                mock.patch.object(pqm, "_run", return_value="exit_code=0\nforced") as run_mock_nv,
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            ):
                pqm.git_push(force_with_lease=True)
            run_mock_nv.assert_called_once_with(
                ["git", "push", "-u", "--no-verify", "--force-with-lease", "--", "origin", "feat-branch"],
                cwd=root,
                timeout=60,
                use_git_auth=True,
            )

            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_current_branch", return_value="main"),
                mock.patch.object(pqm, "_run") as run_mock2,
            ):
                res = pqm.git_push(repo="mcp-bridge", force_with_lease=True)
            self.assertIn("Refused: cannot force-push 'main'", res)
            run_mock2.assert_not_called()

            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_current_branch", return_value="feat-mcp"),
                mock.patch.object(pqm, "_run", return_value="exit_code=0\nok") as run_mock3,
            ):
                res2 = pqm.git_push(repo="mcp-bridge", force_with_lease=True)
            self.assertIn("exit_code=0", res2)
            run_mock3.assert_called_once_with(
                ["git", "push", "--force-with-lease", "--", "origin", "feat-mcp"],
                cwd=pqm.MCP_DIR,
                timeout=60,
                use_git_auth=True,
            )

    def test_git_fetch_command_validation_and_git_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_run", return_value="exit_code=0\nfetched") as run_mock,
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            ):
                out = pqm.git_fetch(remote="origin", ref="main", prune=True)
            self.assertIn("fetched", out)
            run_mock.assert_called_once_with(
                ["git", "fetch", "--prune", "--", "origin", "main"],
                cwd=root,
                timeout=60,
                use_git_auth=True,
            )

            with mock.patch.object(pqm, "_resolve_git_root", return_value=root):
                with self.assertRaises(ValueError):
                    pqm.git_fetch(remote="-bad")
                with self.assertRaises(ValueError):
                    pqm.git_fetch(ref="--upload-pack=evil")


if __name__ == "__main__":
    unittest.main()
