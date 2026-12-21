"""Unit tests for mcp_bridge.py (core 4-tool MCP surface and regressions) (runnable via pytest or python -m unittest)."""

import os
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
import mcp_bridge as mb
import session
import shell_parser
import shell_runner


class GitAndSubprocessTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "repo"
        (self.root / ".githooks").mkdir(parents=True)
        pre_push = self.root / ".githooks/pre-push"
        pre_push.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        pre_push.chmod(0o755)
        self._patches = [
            mock.patch.object(mb, "REPO_ROOT", self.root),
            mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_run_handles_timeout_cleanly(self) -> None:
        fake_proc = mock.MagicMock()
        fake_proc.pid = 99999
        fake_proc.communicate.side_effect = [
            subprocess.TimeoutExpired(cmd=["sleep", "10"], timeout=1),
            ("partial out", "partial err"),
        ]
        with (
            mock.patch.object(subprocess, "Popen", return_value=fake_proc),
            mock.patch.object(os, "killpg") as killpg_mock,
        ):
            out = mb._run(["sleep", "10"], cwd=self.root, timeout=1)
        self.assertTrue(out.startswith("exit_code=124\n"))
        self.assertIn("timed out after 1s", out)
        self.assertIn("partial err", out)
        killpg_mock.assert_called_once()

    def test_git_push_rejects_leading_hyphen_remote_and_gates_hooked_repo(self) -> None:
        with self.assertRaisesRegex(ValueError, "Invalid remote name"):
            mb.git(action="push", remote="--delete", branch="feat/x")

        expected_hook = self.root / ".githooks/pre-push"
        with (
            mock.patch.object(hooks, "_run_pre_push_hook", return_value=(True, "")) as hook_mock,
            mock.patch.object(mb, "_run", return_value="exit_code=0\nok") as run_mock,
        ):
            out = mb.git(action="push", remote="origin", branch="feat/x")
        self.assertIn("exit_code=0", out)
        hook_mock.assert_called_once_with("feat/x", self.root, mb.MCP_DIR, remote="origin", hook=expected_hook)
        self.assertEqual(run_mock.call_args.args[0], ["git", "push", "-u", "--no-verify", "--", "origin", "feat/x"])
        self.assertTrue(run_mock.call_args.kwargs.get("use_git_auth"))

        with (
            mock.patch.object(hooks, "_run_pre_push_hook", return_value=(False, "Blocked")) as hook_mock,
            mock.patch.object(mb, "_run") as run_mock,
        ):
            out = mb.git(action="push", remote="origin", branch="feat/x")
        self.assertEqual(out, "Blocked")
        hook_mock.assert_called_once_with("feat/x", self.root, mb.MCP_DIR, remote="origin", hook=expected_hook)
        run_mock.assert_not_called()

    def test_git_commit_aborts_when_git_add_fails(self) -> None:
        clean_status = subprocess.CompletedProcess(
            args=["git", "status", "--porcelain", "-uall", "-z"],
            returncode=0,
            stdout=" M README.md\0",
            stderr="",
        )
        with (
            mock.patch.object(hooks, "_run_pre_commit_hook", return_value=(True, "")),
            mock.patch.object(subprocess, "run", return_value=clean_status),
            mock.patch.object(mb, "_run", return_value="exit_code=128\nfatal: index.lock") as run_mock,
        ):
            out = mb.git(action="commit", message="msg")
        self.assertIn("Refused: git add failed", out)
        self.assertEqual(run_mock.call_count, 1)

    def test_git_commit_with_push_true_commits_and_pushes_in_one_call(self) -> None:
        with (
            mock.patch.object(mb, "_stage_paths", return_value="exit_code=0\n"),
            mock.patch.object(mb, "_current_branch", return_value="feat/combo"),
            mock.patch.object(hooks, "_run_pre_push_hook", return_value=(True, "")) as hook_mock,
            mock.patch.object(mb, "_run", side_effect=["exit_code=0\ncommitted", "exit_code=0\npushed"]) as run_mock,
        ):
            out = mb.git(action="commit", message="feat: combo", push=True)
        self.assertIn("committed", out)
        self.assertIn("== Push ==", out)
        self.assertIn("pushed", out)
        hook_mock.assert_called_once()
        self.assertEqual(run_mock.call_count, 2)

    def test_git_commit_honors_repo_local_auto_push_config_and_explicit_opt_out(self) -> None:
        with (
            mock.patch.object(mb, "_stage_paths", return_value="exit_code=0\n"),
            mock.patch.object(mb, "_current_branch", return_value="main"),
            mock.patch.object(mb, "_auto_push_enabled", return_value=True),
            mock.patch.object(hooks, "_run_pre_push_hook", return_value=(True, "")),
            mock.patch.object(mb, "_run", side_effect=["exit_code=0\ncommitted", "exit_code=0\npushed"]) as run_mock,
        ):
            out = mb.git(action="commit", message="feat: auto-push")
        self.assertIn("== Push ==", out)
        self.assertEqual(run_mock.call_count, 2)

        with (
            mock.patch.object(mb, "_stage_paths", return_value="exit_code=0\n"),
            mock.patch.object(mb, "_auto_push_enabled", return_value=True),
            mock.patch.object(mb, "_run", return_value="exit_code=0\ncommitted") as run_mock2,
        ):
            out_opt_out = mb.git(action="commit", message="wip", push=False)
        self.assertNotIn("== Push ==", out_opt_out)
        self.assertEqual(run_mock2.call_count, 1)

    def test_worktree_new_with_fetch_true_fetches_before_adding(self) -> None:
        wt = self.root / ".claude/worktrees/feat-fetch"

        def fake_run(cmd, cwd=None, timeout=180, use_git_auth=False, **kwargs):
            if cmd[:2] == ["git", "worktree"]:
                wt.mkdir(parents=True, exist_ok=True)
                return "exit_code=0\nAdded"
            return "exit_code=0\nFetched"

        with mock.patch.object(mb, "_run", side_effect=fake_run) as run_mock:
            out = mb.worktree(action="new", branch="feat-fetch", fetch=True)
        self.assertIn(f"WORKTREE_PATH={wt}", out)
        self.assertEqual(run_mock.call_args_list[0].args[0], ["git", "fetch", "--", "origin"])
        self.assertEqual(run_mock.call_args_list[1].args[0][:3], ["git", "worktree", "add"])

    def test_repo_rules_injected_on_worktree_only_not_shell(self) -> None:
        (self.root / ".agents").mkdir(parents=True, exist_ok=True)
        (self.root / ".agents/AGENTS.md").write_text("# Rules\n", encoding="utf-8")
        with mock.patch.object(mb, "_SENT_RULE_DIGESTS", set()):
            shell_out = mb.shell("echo hi")
            self.assertNotIn("<repo_rules", shell_out)
            with mock.patch.object(mb, "_run", return_value="exit_code=0\n"):
                # Undo the setUp mock of _maybe_prepend_context for this assertion
                wt_out = hooks._load_always_on_context(self.root)
                self.assertIn("<repo_rules", wt_out)


class ParityFixesTests(unittest.TestCase):
    def test_multiline_shell_and_env_flags_enforce_guardrails(self) -> None:
        self.assertIsNotNone(shell_parser._shell_invokes_blocked_review("echo hi\nagy chat"))
        self.assertIsNotNone(shell_parser._shell_bypasses_git_hooks("env -u FOO git commit --no-verify -m 'fix'"))
        self.assertIsNotNone(shell_parser._shell_invokes_blocked_review("./.agents/bin/review.py"))
        self.assertIsNone(shell_parser._shell_invokes_blocked_review("git diff .agents/bin/review.py"))
        self.assertIsNone(shell_parser._shell_invokes_blocked_review("git log -p .agents/bin/review.py"))
        self.assertIsNotNone(shell_parser._shell_bypasses_git_hooks("if true; then git commit -n -m 'ok'; fi"))
        self.assertIsNotNone(shell_parser._shell_bypasses_git_hooks("time git commit --no-verify -m 'ok'"))

    def test_worktree_new_done_and_list_are_stateless_and_capability_driven(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve() / "repo"
            wt_dir = root / ".claude/worktrees"
            wt = wt_dir / "feat-new"
            (root / ".agents/bin").mkdir(parents=True)
            (root / ".agents/bin/worktree.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

            def fake_new(cmd, cwd=None, timeout=180, use_git_auth=False, **kwargs):
                wt.mkdir(parents=True, exist_ok=True)
                return "exit_code=0\nCreated worktree"

            with (
                mock.patch.object(mb, "REPO_ROOT", root),
                mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(mb, "_run", side_effect=fake_new) as run_mock,
            ):
                out_new = mb.worktree(action="new", branch="feat-new")
            self.assertEqual(run_mock.call_args.args[0], ["./.agents/bin/worktree.sh", "new", "feat-new", "origin/main"])
            self.assertIn(f"WORKTREE_PATH={wt}", out_new)
            self.assertIn("Pass worktree='feat-new'", out_new)
            self.assertTrue(run_mock.call_args.kwargs.get("use_git_auth"))

            with (
                mock.patch.object(mb, "REPO_ROOT", root),
                mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(mb, "_run", return_value="exit_code=0\nRemoved worktree") as done_mock,
            ):
                out_done = mb.worktree(action="done", branch="feat-new")
            self.assertEqual(done_mock.call_args.args[0], ["./.agents/bin/worktree.sh", "done", "feat-new"])
            self.assertIn("Removed worktree", out_done)
            self.assertTrue(done_mock.call_args.kwargs.get("use_git_auth"))

            with (
                mock.patch.object(mb, "REPO_ROOT", root),
                mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(mb, "_run", return_value="exit_code=0\n"),
            ):
                out_list = mb.worktree(action="list")
            self.assertIn(f"REPO_ROOT={root}", out_list)
            self.assertNotIn("ACTIVE_ROOT=", out_list)
            self.assertNotIn("SANDBOX=", out_list)
            self.assertNotIn("STATE_DIR=", out_list)

    def test_pr_update_rest_and_graphql_draft_toggle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / ".githooks").mkdir()
            pre_push = root / ".githooks/pre-push"
            pre_push.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            pre_push.chmod(0o755)
            pr_meta = {
                "node_id": "PR_node123",
                "draft": True,
                "head": {"ref": "feat/x"},
                "base": {"ref": "dev"},
                "html_url": "https://example.com/pull/42",
            }
            with (
                mock.patch.object(mb, "_resolve_git_root", return_value=root),
                mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(github_api, "_github_api_get", return_value=(True, pr_meta)),
                mock.patch.object(hooks, "_run_pre_push_hook", return_value=(True, "")) as hook_mock,
                mock.patch.object(github_api, "_github_api_request", return_value=(True, pr_meta)) as api_mock,
                mock.patch.object(github_api, "_github_graphql_request", return_value=(True, {"data": {}})) as gql_mock,
            ):
                out = mb.pr(action="update", number=42, title="New title", base="main", draft=False)
            self.assertIn("exit_code=0", out)
            self.assertIn("Updated PR #42", out)
            self.assertIn("https://example.com/pull/42", out)
            self.assertIn("worktree(action='done', branch='feat/x')", out)
            hook_mock.assert_called_once_with("feat/x", root, mb.MCP_DIR, hook=pre_push, use_cache=True)
            api_mock.assert_called_once()
            self.assertEqual(api_mock.call_args.args[1], "PATCH")
            self.assertEqual(api_mock.call_args.kwargs["payload"], {"title": "New title", "base": "main"})
            gql_mock.assert_called_once()
            self.assertIn("markPullRequestReadyForReview", gql_mock.call_args.args[1])

    def test_action_validation_across_tools(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            with mock.patch.object(mb, "_resolve_git_root", return_value=root):
                with self.assertRaisesRegex(ValueError, "title is required"):
                    mb.pr(action="create", title="   ", head="feat/x")
                with self.assertRaisesRegex(ValueError, "number must be > 0"):
                    mb.pr(action="update", number=0, title="x")
                with self.assertRaisesRegex(ValueError, "Invalid pr action"):
                    mb.pr(action="nope")  # type: ignore[arg-type]
                with self.assertRaisesRegex(ValueError, "Invalid git action"):
                    mb.git(action="nope")  # type: ignore[arg-type]
                with self.assertRaisesRegex(ValueError, "command must be non-empty"):
                    mb.shell(command="   ")
                with self.assertRaisesRegex(ValueError, "Invalid shell action"):
                    mb.shell(action="nope")  # type: ignore[arg-type]

    def test_merged_punctuation_tokens_split_shell_commands(self) -> None:
        self.assertIsNotNone(shell_parser._shell_bypasses_git_hooks("(cd game && ./run-tests.sh)\ngit commit -n -m 'fix'"))
        self.assertIsNotNone(shell_parser._shell_bypasses_git_hooks("./scripts/check.sh &&\ngit commit -n -m 'fix'"))
        self.assertIsNotNone(shell_parser._shell_bypasses_git_hooks("echo ok;\ngit commit -n -m 'fix'"))
        self.assertIsNotNone(shell_parser._shell_bypasses_git_hooks("(echo ok); git commit -n -m 'fix'"))
        self.assertIsNotNone(shell_parser._shell_bypasses_git_hooks("((1)); git commit -n -m 'fix'"))
        self.assertIsNotNone(shell_parser._shell_invokes_blocked_review("echo ok;\npython3 .agents/bin/review.py"))
        self.assertIsNotNone(shell_parser._shell_invokes_git_push("echo ok;\ngit push origin main"))

    def test_pr_update_gates_ready_for_review_and_base_retarget(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / ".githooks").mkdir()
            pre_push = root / ".githooks/pre-push"
            pre_push.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            pre_push.chmod(0o755)
            open_pr = {
                "node_id": "PR_1",
                "draft": False,
                "head": {"ref": "feat/ui"},
                "base": {"ref": "main"},
                "html_url": "https://example.com/pull/7",
            }
            with (
                mock.patch.object(mb, "_resolve_git_root", return_value=root),
                mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(github_api, "_github_api_get", return_value=(True, open_pr)),
                mock.patch.object(hooks, "_run_pre_push_hook", return_value=(False, "Review new base")) as hook_mock,
                mock.patch.object(github_api, "_github_api_request") as patch_mock,
            ):
                out_base = mb.pr(action="update", number=7, base="feat/parent")
            self.assertEqual(out_base, "Review new base")
            hook_mock.assert_called_once_with("feat/ui", root, mb.MCP_DIR, hook=pre_push, use_cache=True)
            patch_mock.assert_not_called()

    def test_stage_paths_rejects_cross_worktree_and_blocked_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td).resolve() / "repo"
            wt = repo / ".claude/worktrees/feat-a"
            (wt / ".git").mkdir(parents=True)
            (wt / "src.txt").write_text("hi\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "outside repo root"):
                mb._stage_paths(repo, [".claude/worktrees/feat-a/src.txt"])
            with self.assertRaisesRegex(ValueError, "Access blocked for .git"):
                mb._stage_paths(wt, [".git/HEAD"])

    def test_shell_poll_does_not_drop_job_on_completion_race(self) -> None:
        fake_job = types.SimpleNamespace(
            job_id="race123",
            done_event=threading.Event(),
            killed=False,
            exit_code=None,
            started_at=time.time(),
            output=lambda: "partial",
        )
        with shell_runner._SHELL_JOBS_LOCK:
            shell_runner._SHELL_JOBS["race123"] = fake_job
        try:
            def flip_done_after_format(job):
                res = ("status=running\njob_id=race123", False)
                job.done_event.set()
                return res

            with mock.patch.object(shell_runner, "_format_shell_result", side_effect=flip_done_after_format):
                out = mb.shell(action="poll", job_id="race123", wait_seconds=0)
            self.assertIn("status=running", out)
            with shell_runner._SHELL_JOBS_LOCK:
                self.assertIn("race123", shell_runner._SHELL_JOBS)
        finally:
            with shell_runner._SHELL_JOBS_LOCK:
                shell_runner._SHELL_JOBS.pop("race123", None)


class AuditFixesTests(unittest.TestCase):
    def test_validate_ref_rejects_slashes_leading_dot_and_lock(self) -> None:
        for bad in ("/tmp/evil", "feat/", "a//b", ".hidden", "feat.lock", "../escape", "-flag"):
            with self.assertRaises(ValueError, msg=f"expected ValueError for {bad!r}"):
                session._validate_ref(bad, "branch name", disallow_main=True)
        self.assertEqual(session._validate_ref("feat/sub-1_ok", "branch name", disallow_main=True), "feat/sub-1_ok")

    def test_truncate_text_handles_small_max_chars(self) -> None:
        s = "x" * 3000
        out_1000 = session._truncate_text(s, 1000)
        self.assertLessEqual(len(out_1000), 1000)
        self.assertIn("...[truncated]...", out_1000)
        self.assertEqual(len(session._truncate_text(s, 10)), 10)
        self.assertEqual(session._truncate_text(s, 0), "")
        self.assertEqual(session._truncate_text("short", 100), "short")

    def test_stage_paths_default_blocks_untracked_secret_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            fake_status = subprocess.CompletedProcess(
                args=["git", "status", "--porcelain", "-uall", "-z"],
                returncode=0,
                stdout="?? .env.local\0",
                stderr="",
            )
            with mock.patch.object(subprocess, "run", return_value=fake_status):
                with self.assertRaises(ValueError) as ctx:
                    mb._stage_paths(root, None)
            self.assertIn("refusing git add -A", str(ctx.exception))

    def test_shell_kill_keeps_job_if_not_done_and_cleanup_kills_active(self) -> None:
        class _StubJob:
            def __init__(self) -> None:
                self.done_event = threading.Event()
                self.killed = False
                self.kill_calls = 0

            def kill(self) -> None:
                self.kill_calls += 1
                self.killed = True

        stub = _StubJob()
        with shell_runner._SHELL_JOBS_LOCK:
            shell_runner._SHELL_JOBS["stub_kill"] = stub
        try:
            with mock.patch.object(shell_runner, "_format_shell_result", return_value=("status=running\njob_id=stub_kill", False)):
                out = mb.shell(action="kill", job_id="stub_kill")
            self.assertIn("status=running", out)
            with shell_runner._SHELL_JOBS_LOCK:
                self.assertIn("stub_kill", shell_runner._SHELL_JOBS)
            shell_runner._cleanup_shell_jobs()
            self.assertEqual(stub.kill_calls, 2)
            with shell_runner._SHELL_JOBS_LOCK:
                self.assertNotIn("stub_kill", shell_runner._SHELL_JOBS)
        finally:
            with shell_runner._SHELL_JOBS_LOCK:
                shell_runner._SHELL_JOBS.pop("stub_kill", None)

    def test_pr_update_reports_partial_mutation_when_graphql_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / ".githooks").mkdir()
            pre_push = root / ".githooks/pre-push"
            pre_push.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            pre_push.chmod(0o755)
            pr_meta = {
                "number": 9,
                "draft": True,
                "node_id": "PR_kwDO9",
                "html_url": "https://example.com/pull/9",
                "head": {"ref": "feat/x"},
                "base": {"ref": "main"},
            }
            with (
                mock.patch.object(mb, "_resolve_git_root", return_value=root),
                mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(github_api, "_github_api_get", return_value=(True, pr_meta)),
                mock.patch.object(hooks, "_run_pre_push_hook", return_value=(True, "")),
                mock.patch.object(github_api, "_github_api_request", return_value=(True, pr_meta)),
                mock.patch.object(github_api, "_github_graphql_request", return_value=(False, "exit_code=1\nGraphQL boom")),
            ):
                out = mb.pr(action="update", number=9, title="New Title", draft=False)
            self.assertIn("was updated via REST PATCH, but the draft status toggle failed", out)
            self.assertIn("GraphQL boom", out)

    def test_github_repo_slug_handles_trailing_slash(self) -> None:
        fake_proc = subprocess.CompletedProcess(
            args=["git", "remote", "get-url", "origin"],
            returncode=0,
            stdout="https://github.com/owner/repo/\n",
            stderr="",
        )
        with mock.patch.object(subprocess, "run", return_value=fake_proc):
            self.assertEqual(github_api._github_repo_slug(Path(".")), "owner/repo")

    def test_stage_paths_blocks_secret_files_inside_explicit_directory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
            sub = root / "sub"
            sub.mkdir()
            (sub / ".env").write_text("SECRET=1\n", encoding="utf-8")
            (sub / "ok.txt").write_text("ok\n", encoding="utf-8")

            with self.assertRaises(ValueError) as ctx_dot:
                mb._stage_paths(root, ["."])
            self.assertIn("refusing git add", str(ctx_dot.exception))

            with self.assertRaises(ValueError) as ctx_sub:
                mb._stage_paths(root, ["sub"])
            self.assertIn("refusing git add", str(ctx_sub.exception))

            (sub / ".env").unlink()
            out = mb._stage_paths(root, ["sub"])
            self.assertTrue(out.startswith("exit_code=0\n"))

    def test_git_push_normalizes_refs_heads_prefix(self) -> None:
        with self.assertRaises(ValueError):
            session._validate_ref("refs/heads/main", "branch name", disallow_main=True)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / ".githooks").mkdir()
            pre_push = root / ".githooks/pre-push"
            pre_push.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            pre_push.chmod(0o755)
            (root / ".agents/hooks").mkdir(parents=True)
            (root / ".agents/hooks/config.py").write_text("REVIEWED_DIR = '/tmp'\n", encoding="utf-8")
            with (
                mock.patch.object(mb, "_resolve_git_root", return_value=root),
                mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            ):
                out_main = mb.git(action="push", branch="refs/heads/main")
                self.assertIn("Refused: cannot push 'main'", out_main)

                with mock.patch.object(hooks, "_run_pre_push_hook", return_value=(False, "Need review")) as hook_mock:
                    out_pr = mb.git(action="push", branch="refs/heads/feat-pr")
                self.assertEqual(out_pr, "Need review")
                hook_mock.assert_called_once_with("feat-pr", root, mb.MCP_DIR, remote="origin", hook=pre_push)

    def test_shell_job_kill_is_noop_after_clean_exit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            proc = subprocess.Popen(
                ["/bin/sh", "-c", "echo done"],
                cwd=root,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=True,
            )
            job = shell_runner._ShellJob("done_job", proc, {})
            self.assertTrue(job.done_event.wait(timeout=5))
            with mock.patch.object(os, "killpg") as killpg_mock:
                job.kill()
            killpg_mock.assert_not_called()
            self.assertFalse(job.killed)
            res, done = shell_runner._format_shell_result(job)
            self.assertTrue(done)
            self.assertNotIn("status=killed", res)
            self.assertIn("exit_code=0", res)

    def test_owning_worktree_root_handles_nested_slash_worktrees(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            wt_dir = root / ".claude/worktrees"
            nested_wt = wt_dir / "feat/sub"
            (nested_wt / ".git").mkdir(parents=True)
            (nested_wt / ".git/config").write_text("[core]\n", encoding="utf-8")
            (nested_wt / "src.txt").write_text("hi\n", encoding="utf-8")
            self.assertEqual(mb._owning_worktree_root(root, nested_wt / "src.txt"), nested_wt)
            with self.assertRaises(ValueError):
                mb._stage_paths(nested_wt, [".git/config"])

    def test_stage_paths_fails_closed_on_git_status_error_and_allows_deletions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            failed_status = subprocess.CompletedProcess(
                args=["git", "status", "--porcelain", "-uall", "-z"],
                returncode=128,
                stdout="",
                stderr="fatal: not a git repository",
            )
            with mock.patch.object(subprocess, "run", return_value=failed_status):
                with self.assertRaises(ValueError) as ctx:
                    mb._stage_paths(root, None)
            self.assertIn("git status failed before git add -A", str(ctx.exception))

            deleted_secret = subprocess.CompletedProcess(
                args=["git", "status", "--porcelain", "-uall", "-z"],
                returncode=0,
                stdout=" D .env.local\0",
                stderr="",
            )
            with (
                mock.patch.object(subprocess, "run", return_value=deleted_secret),
                mock.patch.object(mb, "_run", return_value="exit_code=0\n") as run_mock,
            ):
                out = mb._stage_paths(root, None)
            self.assertEqual(out, "exit_code=0\n")
            run_mock.assert_called_once_with(["git", "add", "-A"], cwd=root)

    def test_empty_commit_message_and_stack_link_refs_heads(self) -> None:
        with mock.patch.object(mb, "_stage_paths") as stage_mock:
            with self.assertRaisesRegex(ValueError, "message must be non-empty"):
                mb.git(action="commit", message="   ", repo="mcp-bridge")
        stage_mock.assert_not_called()

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            with (
                mock.patch.object(mb, "_resolve_git_root", return_value=root),
                mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(github_api, "_link_pr_stack_api", return_value="exit_code=0\nLinked") as link_mock,
            ):
                mb.pr(action="stack_link", top_branch="refs/heads/feat-2")
            link_mock.assert_called_once_with(root, "feat-2")


class AuditPass3Tests(unittest.TestCase):
    def test_shell_parser_backticks_and_heredocs(self):
        self.assertIsNotNone(shell_parser._shell_invokes_blocked_review("echo `agy`"))
        self.assertIsNotNone(shell_parser._shell_invokes_blocked_review('echo "it\'s" && echo `agy`'))
        self.assertIsNotNone(shell_parser._shell_bypasses_git_hooks("echo `git commit -n -m x`"))
        self.assertIsNotNone(shell_parser._shell_invokes_git_push("echo `git push origin main`"))

        heredoc_cmd = "cat <<'EOF'\nagy\ngit commit --no-verify -m fake\ngit push origin main\nit's fine\nEOF\necho ok"
        self.assertIsNone(shell_parser._shell_invokes_blocked_review(heredoc_cmd))
        self.assertIsNone(shell_parser._shell_bypasses_git_hooks(heredoc_cmd))
        self.assertIsNone(shell_parser._shell_invokes_git_push(heredoc_cmd))

    def test_drop_stale_review_records_prunes_old_closed_pr_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            root = tmp_path / "repo"
            reviewed = tmp_path / "reviewed"
            (root / ".agents/hooks").mkdir(parents=True)
            (root / ".agents/hooks/config.py").write_text(
                f"REVIEWED_DIR = {str(reviewed)!r}\nREPORT_SUFFIX = '.md'\nHASH_SUFFIX = '.hash'\n",
                encoding="utf-8",
            )
            reviewed.mkdir(parents=True)
            old_sha = "a" * 40
            new_sha = "b" * 40
            for sha in (old_sha, new_sha):
                (reviewed / sha).write_text("feat-x main\n", encoding="utf-8")
                (reviewed / f"{sha}.md").write_text("report\n", encoding="utf-8")
                (reviewed / f"{sha}.hash").write_text("deadbeef\n", encoding="utf-8")

            os.utime(reviewed / old_sha, (1_700_000_000, 1_700_000_000))
            os.utime(reviewed / new_sha, (1_800_000_000, 1_800_000_000))

            gql_resp = {
                "data": {
                    "repository": {
                        "pullRequests": {
                            "nodes": [
                                {"timelineItems": {"nodes": [{"createdAt": "2025-01-01T00:00:00Z"}]}}
                            ]
                        }
                    }
                }
            }
            with (
                mock.patch.object(github_api, "_github_repo_slug", return_value="owner/repo"),
                mock.patch.object(github_api, "_github_graphql_request", return_value=(True, gql_resp)) as gql_mock,
            ):
                hooks._drop_stale_review_records(root, "feat-x")

            gql_mock.assert_called_once()
            self.assertFalse((reviewed / old_sha).exists())
            self.assertFalse((reviewed / f"{old_sha}.md").exists())
            self.assertFalse((reviewed / f"{old_sha}.hash").exists())
            self.assertTrue((reviewed / new_sha).exists())
            self.assertTrue((reviewed / f"{new_sha}.md").exists())

    def test_resolve_worktree_handles_subdirs_and_rejects_container(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            wt_dir = root / ".claude/worktrees"
            wt = (wt_dir / "feat-x").resolve()
            sub = wt / "game"
            sub.mkdir(parents=True)
            (wt / ".git").write_text("gitdir: ../../.git/worktrees/feat-x\n", encoding="utf-8")

            self.assertEqual(mb._resolve_worktree(root, str(sub)), wt)
            with self.assertRaises(ValueError):
                mb._resolve_worktree(root, str(wt_dir))


class MultiRepoTests(unittest.TestCase):
    def test_resolve_git_root_accepts_short_name_and_arbitrary_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            gh_dir = base / "GitHub"
            other_repo = gh_dir / "example.dev"
            other_repo.mkdir(parents=True)
            subprocess.run(["git", "init"], cwd=other_repo, stdin=subprocess.DEVNULL, check=True, capture_output=True)
            sub = other_repo / "src"
            sub.mkdir()
            non_git = base / "scratch"
            non_git.mkdir()

            with (
                mock.patch.object(mb, "REPO_ROOT", other_repo),
                mock.patch.object(mb, "REPOS_SEARCH_DIRS", [gh_dir, base]),
            ):
                self.assertEqual(mb._resolve_git_root(""), other_repo)
                self.assertEqual(mb._resolve_git_root("example.dev"), other_repo)
                self.assertEqual(mb._resolve_git_root(str(other_repo)), other_repo)
                self.assertEqual(mb._resolve_git_root(str(sub)), other_repo)
                self.assertEqual(mb._resolve_git_root(str(non_git), require_git=False), non_git)
                with self.assertRaisesRegex(ValueError, "Not a git repository"):
                    mb._resolve_git_root(str(non_git), require_git=True)
                with self.assertRaisesRegex(ValueError, "Repository 'nonexistent' not found"):
                    mb._resolve_git_root("nonexistent")

    def test_remote_github_slug_works_across_pr_actions(self) -> None:
        self.assertEqual(mb._resolve_github_target("owner/other-repo"), (None, "owner/other-repo"))

        with mock.patch.object(github_api, "_github_api_get", return_value=(True, [])) as get_mock:
            out = mb.pr(action="view", repo="owner/other-repo", head="feat/blog")
        self.assertIn("No open pull requests found", out)
        get_mock.assert_called_once_with(
            None,
            "pulls",
            params={"state": "open", "per_page": 20, "head": "owner:feat/blog"},
            slug="owner/other-repo",
        )

        with mock.patch.object(
            github_api, "_github_api_request", return_value=(True, {"html_url": "https://example.com/pull/1"})
        ) as req_mock:
            out_pr = mb.pr(action="create", title="Update site", body="Body", head="feat/blog", repo="owner/other-repo")
        self.assertEqual(out_pr, "exit_code=0\nhttps://example.com/pull/1")
        req_mock.assert_called_once_with(
            None,
            "POST",
            "pulls",
            payload={"title": "Update site", "body": "Body", "head": "feat/blog", "base": "main", "draft": False},
            timeout=30,
            slug="owner/other-repo",
        )

        with self.assertRaisesRegex(ValueError, "head branch is required"):
            mb.pr(action="create", title="Missing head", body="Body", repo="owner/other-repo")

        with mock.patch.object(
            github_api, "_github_api_request", return_value=(True, {"html_url": "https://example.com/pull/1"})
        ) as upd_mock:
            out_upd = mb.pr(action="update", number=1, title="Renamed", repo="owner/other-repo")
        self.assertIn("Updated PR #1", out_upd)
        upd_mock.assert_called_once_with(
            None,
            "PATCH",
            "pulls/1",
            payload={"title": "Renamed"},
            timeout=30,
            slug="owner/other-repo",
        )

        with mock.patch.object(github_api, "_link_pr_stack_api", return_value="exit_code=0\nLinked") as link_mock:
            out_stack = mb.pr(action="stack_link", top_branch="feat/top", repo="owner/other-repo")
        self.assertIn("Linked", out_stack)
        link_mock.assert_called_once_with(None, "feat/top", slug="owner/other-repo")

    def test_other_repo_git_push_and_shell_bypass_hooked_repo_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            other_repo = base / "chess"
            other_repo.mkdir()
            subprocess.run(["git", "init"], cwd=other_repo, stdin=subprocess.DEVNULL, check=True, capture_output=True)

            with (
                mock.patch.object(mb, "REPOS_SEARCH_DIRS", [base]),
                mock.patch.object(mb, "_current_branch", return_value="main"),
                mock.patch.object(mb, "_run", return_value="exit_code=0\npushed") as run_mock,
            ):
                out = mb.git(action="push", repo="chess")
            self.assertEqual(out, "exit_code=0\npushed")
            run_mock.assert_called_once_with(
                ["git", "push", "-u", "--", "origin", "main"], cwd=other_repo, timeout=60, use_git_auth=True
            )

            with (
                mock.patch.object(mb, "REPOS_SEARCH_DIRS", [base]),
                mock.patch.object(mb, "_current_branch", return_value="main"),
                mock.patch.object(mb, "_run") as run_mock2,
            ):
                refused = mb.git(action="push", repo="chess", force_with_lease=True)
            self.assertIn("Refused: cannot force-push 'main'", refused)
            run_mock2.assert_not_called()

            with mock.patch.object(mb, "REPOS_SEARCH_DIRS", [base]):
                out_ok = mb.shell("echo hello-chess", repo="chess")
                self.assertIn("hello-chess", out_ok)
                self.assertNotIn("<repo_rules", out_ok)

                out_agy = mb.shell("agy chat", repo="chess")
                self.assertIn("Blocked: Do not invoke .agents/bin/review.py or agy", out_agy)

    def test_default_repo_root_uses_env_then_dotenv_then_documents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mcp_dir = Path(td).resolve()
            custom = (mcp_dir / "my-proj").resolve()
            custom.mkdir()
            override = (mcp_dir / "env-proj").resolve()
            override.mkdir()

            with (
                mock.patch.object(mb, "MCP_DIR", mcp_dir),
                mock.patch.dict(os.environ, {}, clear=False),
            ):
                os.environ.pop("REPO_ROOT", None)
                self.assertEqual(mb._default_repo_root(), (Path.home() / "Documents").resolve())

                (mcp_dir / ".env").write_text(f"GH_TOKEN=secret_tok\nREPO_ROOT={custom}\n", encoding="utf-8")
                self.assertEqual(mb._default_repo_root(), custom)
                # REPO_ROOT from .env must not leak into secret scrubbing
                _env, secrets = session._mcp_env(mcp_dir)
                self.assertNotIn("REPO_ROOT", secrets)
                self.assertEqual(secrets.get("GH_TOKEN"), "secret_tok")

                os.environ["REPO_ROOT"] = str(override)
                self.assertEqual(mb._default_repo_root(), override)


if __name__ == "__main__":
    unittest.main()
