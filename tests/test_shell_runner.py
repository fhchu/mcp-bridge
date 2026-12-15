"""Unit tests for shell_runner.py (sandboxed shell execution, jobs, parser) (runnable via pytest or python -m unittest)."""

import base64
import concurrent.futures
import json
import os
import shlex
import subprocess
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import github_api
import hooks
import party_quest_mcp as pqm
import session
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
            mock.patch.object(pqm, "_active_repo_root", return_value=self.root),
            mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            mock.patch.object(pqm, "_run_no_pkill_hook", return_value=(True, "")),
            mock.patch.object(pqm, "_run_pre_commit_hook", return_value=(True, "")),
            mock.patch.object(pqm, "_run_pre_push_hook", return_value=(True, "")),
            mock.patch.object(pqm, "_log_turn_event"),
            mock.patch.object(pqm, "_sandbox_enabled", return_value=False),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        with pqm._SHELL_JOBS_LOCK:
            jobs = list(pqm._SHELL_JOBS.values())
            pqm._SHELL_JOBS.clear()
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

    def test_shell_enforces_pre_commit_hook_and_logs_ui_gallery(self) -> None:
        with mock.patch.object(pqm, "_run_pre_commit_hook", return_value=(False, "Denied by hook")):
            out = pqm.shell("git commit -m test")
        self.assertEqual(out, "Denied by hook")

        with mock.patch.object(pqm, "_log_turn_event") as log_mock:
            out = pqm.shell("true # ui-gallery.sh")
        self.assertIn("exit_code=0", out)
        log_mock.assert_called_once_with("shell", "true # ui-gallery.sh", root=self.root)

    def test_shell_background_poll_and_kill(self) -> None:
        started = pqm.shell("sleep 0.2 && echo done_bg", background=True)
        self.assertIn("status=running", started)
        m = pqm.re.search(r"job_id=([0-9a-f]+)", started)
        self.assertIsNotNone(m)
        jid = m.group(1)
        finished = pqm.shell_job(jid, action="poll", wait_seconds=5)
        self.assertIn("exit_code=0", finished)
        self.assertIn("done_bg", finished)

        long_started = pqm.shell("sleep 30", background=True)
        m2 = pqm.re.search(r"job_id=([0-9a-f]+)", long_started)
        self.assertIsNotNone(m2)
        killed = pqm.shell_job(m2.group(1), action="kill")
        self.assertIn("status=killed", killed)

    def test_sandbox_profile_blocks_secrets_writes_and_outbound_net(self) -> None:
        profile = pqm._build_sandbox_profile(self.root, "party-quest")
        self.assertIn("(deny network-outbound (remote ip))", profile)
        self.assertIn('(allow network-outbound (remote ip "localhost:*"))', profile)
        self.assertIn("(deny file-write*)", profile)
        self.assertIn(f'(allow file-write* (subpath "{self.root}"))', profile)
        self.assertIn(".ssh", profile)
        self.assertIn(".env", profile)

    def test_sandbox_exec_live_enforcement_on_macos(self) -> None:
        if pqm.sys.platform != "darwin" or not os.path.isfile("/usr/bin/sandbox-exec"):
            self.skipTest("macOS sandbox-exec not available")
        probe = subprocess.run(
            ["/usr/bin/sandbox-exec", "-p", "(version 1) (allow default)", "/usr/bin/true"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if probe.returncode != 0:
            # Inside an already-sandboxed host (e.g. Gemini desktop), macOS rejects nested sandbox_apply
            with mock.patch.object(shell_runner, "_SANDBOX_AVAILABLE", None):
                self.assertFalse(pqm._sandbox_enabled())
            self.skipTest(f"Nested sandbox-exec not permitted in host sandbox: {probe.stderr.strip()}")

        profile = pqm._build_sandbox_profile(self.root, "party-quest")
        # Writing inside active repo root succeeds
        ok_proc = subprocess.run(
            ["/usr/bin/sandbox-exec", "-p", profile, "/bin/bash", "-lc", f"echo hi > {shlex.quote(str(self.root / 'ok.txt'))}"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)
        self.assertEqual((self.root / "ok.txt").read_text(encoding="utf-8").strip(), "hi")

        # Writing outside active repo root / tmp / caches fails
        outside = Path.home() / ".mcp_bridge_sandbox_should_not_exist"
        bad_write = subprocess.run(
            ["/usr/bin/sandbox-exec", "-p", profile, "/bin/bash", "-lc", f"touch {shlex.quote(str(outside))}"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(bad_write.returncode, 0)
        self.assertFalse(outside.exists())

        # Reading mcp-bridge/.env (if present) is denied
        env_file = pqm.MCP_DIR / ".env"
        if env_file.is_file():
            bad_read = subprocess.run(
                ["/usr/bin/sandbox-exec", "-p", profile, "/bin/cat", str(env_file)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertNotEqual(bad_read.returncode, 0)

    def test_shell_strips_ansi_escape_codes(self) -> None:
        out = pqm.shell(r"printf '\033[38;2;34;139;34mPASSED\033[0m\n'")
        self.assertIn("exit_code=0", out)
        self.assertIn("PASSED", out)
        self.assertNotIn("\x1b[", out)

    def test_trimmed_tool_surface(self) -> None:
        for removed in ("list_files", "search_code", "git_status", "git_diff", "run_tests"):
            self.assertFalse(hasattr(pqm, removed), f"{removed} should be trimmed")
        for kept in ("worktree", "read_file", "write_file", "edit_file", "shell", "shell_job",
                     "git_commit", "git_push", "create_pr", "update_pr", "view_prs", "stack_link", "review"):
            self.assertTrue(hasattr(pqm, kept), f"{kept} should exist")

    def test_shell_blocks_review_py_and_agy(self) -> None:
        out_rev = pqm.shell("python3 .agents/bin/review.py /tmp/wt feat origin/main")
        self.assertIn("Blocked: Do not invoke .agents/bin/review.py or agy", out_rev)
        self.assertIn("review(action='context'", out_rev)

        out_agy = pqm.shell("FOO=1 agy chat --prompt hi")
        self.assertIn("Blocked: Do not invoke .agents/bin/review.py or agy", out_agy)

    def test_shell_runs_ui_shots_hook_on_commit_and_pr_create_and_resets_turn_id(self) -> None:
        with mock.patch.object(pqm, "_run_ui_shots_hook", return_value=(False, "Blocked by UI shots")) as ui_mock:
            out = pqm.shell("git commit -m 'msg'")
        self.assertEqual(out, "Blocked by UI shots")
        ui_mock.assert_called_once()

        with mock.patch.object(pqm, "_run_ui_shots_hook", return_value=(False, "Blocked PR by UI shots")) as ui_mock:
            out_pr = pqm.shell("gh pr create --title x --body y")
        self.assertEqual(out_pr, "Blocked PR by UI shots")
        ui_mock.assert_called_once()

        # When UI shots passes with a latch bypass warning, surface it and reset turn_id on exit 0
        with (
            mock.patch.object(pqm, "_run_ui_shots_hook", return_value=(True, "WARNING: UI latch bypassed")),
            mock.patch.object(pqm, "_reset_turn_id") as reset_mock,
        ):
            # Use a fake `git` in PATH that succeeds for `git commit`
            fake_bin = self.root / "fake_bin"
            fake_bin.mkdir()
            fake_git = fake_bin / "git"
            fake_git.write_text("#!/bin/sh\necho committed\nexit 0\n", encoding="utf-8")
            fake_git.chmod(0o755)
            out_ok = pqm.shell(f"PATH={shlex.quote(str(fake_bin))}:$PATH git commit -m ok")
        self.assertIn("WARNING: UI latch bypassed", out_ok)
        self.assertIn("exit_code=0", out_ok)
        reset_mock.assert_called_once_with(root=self.root)

class SandboxErgonomicsTests(unittest.TestCase):
    def test_git_push_force_with_lease_and_protections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Feature branch on party-quest with force_with_lease=True passes --force-with-lease
            # and still runs the open-PR review gate.
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_current_branch", return_value="feat-branch"),
                mock.patch.object(pqm, "_run_pre_push_hook", return_value=(True, "")) as hook_mock,
                mock.patch.object(pqm, "_run", return_value="exit_code=0\nforced") as run_mock,
                mock.patch.object(pqm, "_prepend_context_for", side_effect=lambda s, *_, **__: s),
            ):
                out = pqm.git_push(force_with_lease=True)
            self.assertIn("exit_code=0", out)
            hook_mock.assert_called_once()
            run_mock.assert_called_once_with(
                ["git", "push", "-u", "--force-with-lease", "--", "origin", "feat-branch"],
                cwd=root,
                timeout=60,
            )

            # mcp-bridge refuses force_with_lease on main, allows on feature branch.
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
            )

    def test_git_fetch_command_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_run", return_value="exit_code=0\nfetched") as run_mock,
                mock.patch.object(pqm, "_prepend_context_for", side_effect=lambda s, *_, **__: s),
            ):
                out = pqm.git_fetch(remote="origin", ref="main", prune=True)
            self.assertIn("fetched", out)
            run_mock.assert_called_once_with(
                ["git", "fetch", "--prune", "--", "origin", "main"],
                cwd=root,
                timeout=60,
            )

            with mock.patch.object(pqm, "_resolve_git_root", return_value=root):
                with self.assertRaises(ValueError):
                    pqm.git_fetch(remote="-bad")
                with self.assertRaises(ValueError):
                    pqm.git_fetch(ref="--upload-pack=evil")

    def test_resolve_staged_images_dir_respects_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"MCP_IMAGE_STAGE_DIR": tmp}):
                self.assertEqual(pqm._resolve_staged_images_dir(), Path(tmp).resolve())
            with mock.patch.dict(os.environ, {"MCP_IMAGE_STAGE_DIR": ""}):
                self.assertEqual(
                    pqm._resolve_staged_images_dir(),
                    Path(tempfile.gettempdir()) / "party_quest_mcp_images",
                )

if __name__ == "__main__":
    unittest.main()
