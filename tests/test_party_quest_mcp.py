"""Unit tests for party_quest_mcp.py (core MCP tools and integration regressions) (runnable via pytest or python -m unittest)."""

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

import hooks
import party_quest_mcp as pqm
import session


class GitAndSubprocessTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "repo"
        self.root.mkdir(parents=True)
        self._patches = [
            mock.patch.object(pqm, "REPO_ROOT", self.root),
            mock.patch.object(pqm, "WORKTREES_DIR", self.root / ".claude/worktrees"),
            mock.patch.object(pqm, "_active_repo_root", return_value=self.root),
            mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s: s),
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
            out = pqm._run(["sleep", "10"], cwd=self.root, timeout=1)
        self.assertTrue(out.startswith("exit_code=124\n"))
        self.assertIn("timed out after 1s", out)
        self.assertIn("partial err", out)
        killpg_mock.assert_called_once()

    def test_git_push_rejects_leading_hyphen_remote_and_gates_open_pr(self) -> None:
        with self.assertRaisesRegex(ValueError, "Invalid remote name"):
            pqm.git_push(remote="--delete", branch="feat/x")

        with (
            mock.patch.object(pqm, "_run_pre_push_hook", return_value=(True, "")) as hook_mock,
            mock.patch.object(pqm, "_run", return_value="exit_code=0\nok") as run_mock,
        ):
            out = pqm.git_push(remote="origin", branch="feat/x")
        self.assertIn("exit_code=0", out)
        hook_mock.assert_called_once_with("feat/x", root=self.root)
        self.assertEqual(run_mock.call_args.args[0], ["git", "push", "-u", "--", "origin", "feat/x"])

        with (
            mock.patch.object(pqm, "_run_pre_push_hook", return_value=(False, "Blocked")) as hook_mock,
            mock.patch.object(pqm, "_run") as run_mock,
        ):
            out = pqm.git_push(remote="origin", branch="feat/x")
        self.assertEqual(out, "Blocked")
        hook_mock.assert_called_once_with("feat/x", root=self.root)
        run_mock.assert_not_called()

    def test_git_commit_aborts_when_git_add_fails(self) -> None:
        clean_status = subprocess.CompletedProcess(
            args=["git", "status", "--porcelain", "-uall", "-z"],
            returncode=0,
            stdout=" M README.md\0",
            stderr="",
        )
        with (
            mock.patch.object(pqm, "_run_ui_shots_hook", return_value=(True, "")),
            mock.patch.object(pqm, "_run_pre_commit_hook", return_value=(True, "")),
            mock.patch.object(subprocess, "run", return_value=clean_status),
            mock.patch.object(pqm, "_run", return_value="exit_code=128\nfatal: index.lock") as run_mock,
        ):
            out = pqm.git_commit("msg", repo="party-quest")
        self.assertIn("Refused: git add failed", out)
        self.assertEqual(run_mock.call_count, 1)


class ParityFixesTests(unittest.TestCase):
    def test_sent_rules_only_persists_with_explicit_mcp_session_id(self) -> None:
        with mock.patch.dict(os.environ, {"MCP_IN_MEMORY_STATE": "0"}, clear=False):
            os.environ.pop("MCP_SESSION_ID", None)
            s1 = pqm.SessionState(lambda: pqm.REPO_ROOT, lambda: pqm.WORKTREES_DIR)
            s2 = pqm.SessionState(lambda: pqm.REPO_ROOT, lambda: pqm.WORKTREES_DIR)
            self.assertFalse(s1._persist_sent_rules())
            self.assertTrue(s1.claim_context_digest("d1"))
            self.assertFalse(s1.claim_context_digest("d1"))
            self.assertTrue(s2.claim_context_digest("d1"))
            self.assertTrue(s1.claim_conditional_rule(".agents/rules/ui.md", "h1"))
            self.assertTrue(s2.claim_conditional_rule(".agents/rules/ui.md", "h1"))

        sid = f"test-persist-{pqm.uuid.uuid4().hex[:8]}"
        with mock.patch.dict(os.environ, {"MCP_IN_MEMORY_STATE": "0", "MCP_SESSION_ID": sid}, clear=False):
            s1 = pqm.SessionState(lambda: pqm.REPO_ROOT, lambda: pqm.WORKTREES_DIR)
            s2 = pqm.SessionState(lambda: pqm.REPO_ROOT, lambda: pqm.WORKTREES_DIR)
            try:
                self.assertTrue(s1._persist_sent_rules())
                self.assertTrue(s1.claim_context_digest("d2"))
                self.assertFalse(s2.claim_context_digest("d2"))
                s1.reset_sent_rules()
                self.assertTrue(s2.claim_context_digest("d2"))
            finally:
                pqm.shutil.rmtree(s1.state_dir(), ignore_errors=True)

    def test_workflow_md_rewrite_and_reviewer_tools_stripping(self) -> None:
        wf = (
            "---\ntrigger: always_on\n---\n"
            "- Keep commits clean.\n"
            "- For non-trivial PRs (over 120 non-test lines),\n"
            "  run `python3 .agents/bin/review.py <wt> <branch> <base>`\n"
            "  in the background.\n"
            "- Merge when green.\n"
        )
        rewritten = pqm._rewrite_workflow_for_mcp(wf)
        self.assertIn("review(action='context'", rewritten)
        self.assertIn("Do NOT run `.agents/bin/review.py` or `agy`", rewritten)
        self.assertNotIn("python3 .agents/bin/review.py", rewritten)
        self.assertIn("- Keep commits clean.", rewritten)
        self.assertIn("- Merge when green.", rewritten)

        rev_md = "---\nname: reviewer\ntools: [Read, Grep, Glob, Bash]\nmodel: sonnet\n---\n# Reviewer\nCheck bugs."
        stripped = pqm._strip_frontmatter_tools(rev_md)
        self.assertNotIn("tools:", stripped)
        self.assertIn("name: reviewer", stripped)
        self.assertIn("model: sonnet", stripped)
        self.assertIn("# Reviewer\nCheck bugs.", stripped)

    def test_multiline_shell_and_env_flags_enforce_guardrails(self) -> None:
        self.assertTrue(pqm._shell_invokes_git_commit("git add -A\ngit commit -m 'fix'"))
        self.assertTrue(pqm._shell_invokes_git_commit("env -u FOO git commit -m 'fix'"))
        self.assertTrue(pqm._shell_invokes_gh_pr_create("echo hi\ngh pr create --title x"))
        self.assertIsNotNone(pqm._shell_invokes_blocked_review("echo hi\nagy chat"))

    def test_shell_git_push_enforces_main_refusal_and_open_pr_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_sandbox_enabled", return_value=False),
            ):
                out_main = pqm.shell("git push origin main")
                self.assertIn("Refused: cannot push 'main'", out_main)

                with mock.patch.object(pqm, "_run_pre_push_hook", return_value=(False, "Need review")) as hook_mock:
                    out_pr = pqm.shell("git push origin feat/child")
                self.assertEqual(out_pr, "Need review")
                hook_mock.assert_called_once_with("feat/child", root=root)

    def test_worktree_use_preserves_turn_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve() / "repo"
            wt_dir = root / ".claude/worktrees/feat-ui"
            wt_dir.mkdir(parents=True)
            with (
                mock.patch.object(pqm, "REPO_ROOT", root),
                mock.patch.object(pqm, "WORKTREES_DIR", root / ".claude/worktrees"),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_set_active_repo_root"),
                mock.patch.object(pqm, "_reset_turn_id") as reset_mock,
            ):
                pqm.worktree(action="use", branch="feat-ui")
                pqm.worktree(action="use", branch="")
            reset_mock.assert_not_called()

    def test_shell_parsing_compound_subshell_repo_head_and_review_inspect(self) -> None:
        self.assertTrue(pqm._shell_invokes_git_commit("if true; then git commit -m 'ok'; fi"))
        self.assertTrue(pqm._shell_invokes_git_commit("time git commit -m 'ok'"))
        self.assertIsNotNone(pqm._shell_invokes_blocked_review("./.agents/bin/review.py"))
        self.assertIsNone(pqm._shell_invokes_blocked_review("git diff .agents/bin/review.py"))
        self.assertIsNone(pqm._shell_invokes_blocked_review("git log -p .agents/bin/review.py"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            with mock.patch.object(pqm, "_current_branch", return_value="feat/demo"):
                self.assertEqual(pqm._shell_git_push_targets("git push -u origin HEAD", root), ["feat/demo"])
                self.assertEqual(pqm._shell_git_push_targets("git push --repo origin main", root), ["main"])
                self.assertEqual(pqm._shell_git_push_targets("git push --repo=origin main", root), ["main"])
                self.assertEqual(pqm._shell_git_push_targets("(cd . && git push origin main)", root), ["main"])
                self.assertEqual(pqm._shell_git_push_targets("{ git push origin main; }", root), ["main"])
            self.assertEqual(pqm._shell_git_push_has_bulk_flag("git push --all"), "--all")
            self.assertEqual(pqm._shell_git_push_has_bulk_flag("git push --mirror origin"), "--mirror")

    def test_shell_git_push_runs_pre_push_hook_and_blocks_bulk_flags(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            fake_bin = root / "fake_bin"
            fake_bin.mkdir()
            fake_git = fake_bin / "git"
            fake_git.write_text("#!/bin/sh\necho pushed\nexit 0\n", encoding="utf-8")
            fake_git.chmod(0o755)
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_sandbox_enabled", return_value=False),
            ):
                out_all = pqm.shell("git push --all")
                self.assertIn("Refused: git push --all is blocked", out_all)

                with mock.patch.object(pqm, "_run_pre_push_hook", return_value=(True, "")) as hook_mock:
                    out_pr = pqm.shell(f"PATH={shlex.quote(str(fake_bin))}:$PATH git push origin feat/x")
                self.assertIn("exit_code=0", out_pr)
                hook_mock.assert_called_once_with("feat/x", root=root)

    def test_worktree_done_resets_active_root_after_directory_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve() / "repo"
            wt_dir = root / ".claude/worktrees/feat-del"
            wt_dir.mkdir(parents=True)

            def fake_run(cmd, cwd=None, timeout=180, **kwargs):
                pqm.shutil.rmtree(wt_dir)
                return "exit_code=0\nRemoved worktree"

            with (
                mock.patch.object(pqm, "REPO_ROOT", root),
                mock.patch.object(pqm, "WORKTREES_DIR", root / ".claude/worktrees"),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_run", side_effect=fake_run),
                mock.patch.object(pqm, "_active_repo_root", side_effect=lambda: wt_dir if wt_dir.is_dir() else root),
                mock.patch.object(pqm, "_set_active_repo_root") as set_root_mock,
                mock.patch.object(pqm, "_reset_turn_id") as reset_mock,
            ):
                out = pqm.worktree(action="done", branch="feat-del")
            self.assertIn(f"ACTIVE_ROOT={root}", out)
            set_root_mock.assert_called_once_with(root)
            self.assertEqual(reset_mock.call_count, 2)

    def test_update_pr_rest_and_graphql_draft_toggle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            pr_meta = {
                "node_id": "PR_node123",
                "draft": True,
                "head": {"ref": "feat/x"},
                "base": {"ref": "dev"},
                "html_url": "https://github.com/o/r/pull/42",
            }
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_github_api_get", return_value=(True, pr_meta)),
                mock.patch.object(pqm, "_run_ui_shots_hook", return_value=(True, "")) as ui_mock,
                mock.patch.object(pqm, "_run_pre_push_hook", return_value=(True, "")) as hook_mock,
                mock.patch.object(pqm, "_github_api_request", return_value=(True, pr_meta)) as api_mock,
                mock.patch.object(pqm, "_github_graphql_request", return_value=(True, {"data": {}})) as gql_mock,
            ):
                out = pqm.update_pr(number=42, title="New title", base="main", draft=False)
            self.assertIn("exit_code=0", out)
            self.assertIn("Updated PR #42", out)
            self.assertIn("https://github.com/o/r/pull/42", out)
            ui_mock.assert_called_once()
            hook_mock.assert_called_once_with("feat/x", root=root)
            api_mock.assert_called_once()
            self.assertEqual(api_mock.call_args.args[1], "PATCH")
            self.assertEqual(api_mock.call_args.kwargs["payload"], {"title": "New title", "base": "main"})
            gql_mock.assert_called_once()
            self.assertIn("markPullRequestReadyForReview", gql_mock.call_args.args[1])

    def test_shell_mcp_bridge_commit_runs_tests_gate(self) -> None:
        with mock.patch.object(
            pqm, "_run_mcp_bridge_tests", return_value=(False, "Refused: mcp-bridge tests failed:\nboom")
        ) as tests_mock:
            out = pqm.shell("git commit -m 'bad'", repo="mcp-bridge")
        self.assertIn("Refused: mcp-bridge tests failed", out)
        tests_mock.assert_called_once()

    def test_match_rule_glob_preserves_dotdirs(self) -> None:
        self.assertTrue(pqm._match_rule_glob(".github/workflows/ci.yml", "**/.github/**"))
        self.assertTrue(pqm._match_rule_glob("./.github/workflows/ci.yml", ".github/**"))
        self.assertFalse(pqm._match_rule_glob(".agents/rules/ui.md", "agents/**"))

    def test_review_context_refuses_when_script_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            fake_cfg = types.SimpleNamespace(REVIEWED_DIR=str(root / "rev"), REPORT_SUFFIX=".md")
            fake_store = types.SimpleNamespace(
                latest_ancestor_review=lambda *a, **kw: "",
                expected_last_line=lambda *a, **kw: "REVIEWED",
            )
            with (
                mock.patch.object(pqm, "_resolve_party_quest_root", return_value=root),
                mock.patch.object(pqm, "_current_branch", return_value="feat/x"),
                mock.patch.object(pqm, "_load_hooks_config", return_value=fake_cfg),
                mock.patch.object(pqm, "_load_review_store", return_value=fake_store),
                mock.patch.object(pqm.subprocess, "check_output", return_value="a" * 40),
                mock.patch.object(pqm, "_run", return_value="exit_code=1\nfatal: bad revision"),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            ):
                out = pqm.review(action="context", base="origin/nonexistent")
            self.assertTrue(out.startswith("Refused: review-context.sh failed:"))
            self.assertNotIn("INSTRUCTIONS:", out)

    def test_merged_punctuation_tokens_split_shell_commands(self) -> None:
        self.assertTrue(pqm._shell_invokes_git_commit("(cd game && ./run-tests.sh)\ngit commit -m 'fix'"))
        self.assertTrue(pqm._shell_invokes_git_commit("./scripts/check.sh &&\ngit commit -m 'fix'"))
        self.assertTrue(pqm._shell_invokes_git_commit("echo ok;\ngit commit -m 'fix'"))
        self.assertTrue(pqm._shell_invokes_git_commit("(echo ok); git commit -m 'fix'"))
        self.assertTrue(pqm._shell_invokes_git_commit("((1)); git commit -m 'fix'"))
        self.assertIsNotNone(pqm._shell_invokes_blocked_review("echo ok;\npython3 .agents/bin/review.py"))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            self.assertEqual(pqm._shell_git_push_targets("echo ok;\ngit push origin main", root), ["main"])

    def test_update_pr_gates_ready_for_review_and_base_retarget(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            draft_pr = {
                "node_id": "PR_1",
                "draft": True,
                "head": {"ref": "feat/ui"},
                "base": {"ref": "main"},
                "html_url": "https://github.com/o/r/pull/7",
            }
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_github_api_get", return_value=(True, draft_pr)),
                mock.patch.object(pqm, "_run_ui_shots_hook", return_value=(False, "UI shots needed")),
                mock.patch.object(pqm, "_github_graphql_request") as gql_mock,
            ):
                out_ui = pqm.update_pr(number=7, draft=False)
            self.assertEqual(out_ui, "UI shots needed")
            gql_mock.assert_not_called()

            open_pr = {**draft_pr, "draft": False}
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_github_api_get", return_value=(True, open_pr)),
                mock.patch.object(pqm, "_run_pre_push_hook", return_value=(False, "Review new base")) as hook_mock,
                mock.patch.object(pqm, "_github_api_request") as patch_mock,
            ):
                out_base = pqm.update_pr(number=7, base="feat/parent")
            self.assertEqual(out_base, "Review new base")
            hook_mock.assert_called_once_with("feat/ui", root=root)
            patch_mock.assert_not_called()

    def test_stage_paths_rejects_cross_worktree_and_blocked_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td).resolve() / "repo"
            wt = repo / ".claude/worktrees/feat-a"
            (wt / ".git").mkdir(parents=True)
            (wt / "src.txt").write_text("hi\n", encoding="utf-8")
            with (
                mock.patch.object(pqm, "REPO_ROOT", repo),
                mock.patch.object(pqm, "WORKTREES_DIR", repo / ".claude/worktrees"),
            ):
                with self.assertRaisesRegex(ValueError, "outside active repo root"):
                    pqm._stage_paths(repo, "party-quest", [".claude/worktrees/feat-a/src.txt"])
                with self.assertRaisesRegex(ValueError, "Access blocked for .git"):
                    pqm._stage_paths(wt, "party-quest", [".git/HEAD"])

    def test_shell_job_poll_does_not_drop_job_on_completion_race(self) -> None:
        fake_job = types.SimpleNamespace(
            job_id="race123",
            done_event=threading.Event(),
            killed=False,
            exit_code=None,
            started_at=time.time(),
            output=lambda: "partial",
        )
        with pqm._SHELL_JOBS_LOCK:
            pqm._SHELL_JOBS["race123"] = fake_job
        try:
            def flip_done_after_format(job):
                res = ("status=running\njob_id=race123", False)
                job.done_event.set()
                return res

            with mock.patch.object(pqm, "_format_shell_result", side_effect=flip_done_after_format):
                out = pqm.shell_job("race123", action="poll", wait_seconds=0)
            self.assertIn("status=running", out)
            with pqm._SHELL_JOBS_LOCK:
                self.assertIn("race123", pqm._SHELL_JOBS)
        finally:
            with pqm._SHELL_JOBS_LOCK:
                pqm._SHELL_JOBS.pop("race123", None)

    def test_worktree_use_accepts_main(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve() / "repo"
            root.mkdir()
            with (
                mock.patch.object(pqm, "REPO_ROOT", root),
                mock.patch.object(pqm, "WORKTREES_DIR", root / ".claude/worktrees"),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_set_active_repo_root") as set_root_mock,
            ):
                out = pqm.worktree(action="use", branch="main")
            self.assertEqual(out, f"ACTIVE_ROOT={root}")
            set_root_mock.assert_called_once_with(root)


class AuditFixesTests(unittest.TestCase):
    def test_validate_ref_rejects_slashes_leading_dot_and_lock(self) -> None:
        for bad in ("/tmp/evil", "feat/", "a//b", ".hidden", "feat.lock", "../escape", "-flag"):
            with self.assertRaises(ValueError, msg=f"expected ValueError for {bad!r}"):
                pqm._validate_ref(bad, "branch name", disallow_main=True)
        self.assertEqual(pqm._validate_ref("feat/sub-1_ok", "branch name", disallow_main=True), "feat/sub-1_ok")

    def test_truncate_text_handles_small_max_chars(self) -> None:
        s = "x" * 3000
        out_1000 = pqm._truncate_text(s, 1000)
        self.assertLessEqual(len(out_1000), 1000)
        self.assertIn("...[truncated]...", out_1000)
        self.assertEqual(len(pqm._truncate_text(s, 10)), 10)
        self.assertEqual(pqm._truncate_text(s, 0), "")
        self.assertEqual(pqm._truncate_text("short", 100), "short")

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
                    pqm._stage_paths(root, "party-quest", None)
            self.assertIn("refusing git add -A", str(ctx.exception))

    def test_run_mcp_bridge_tests_strips_and_scrubs_secrets(self) -> None:
        captured_env: dict[str, str] = {}

        def fake_run(_cmd, **kwargs):
            captured_env.update(kwargs.get("env") or {})
            return subprocess.CompletedProcess(
                args=_cmd,
                returncode=1,
                stdout="leaked token ghp_supersecret123",
                stderr="",
            )

        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": "ghp_supersecret123"}, clear=False),
            mock.patch.object(session, "_load_mcp_env", return_value={}),
            mock.patch.object(subprocess, "run", side_effect=fake_run),
        ):
            ok, err = pqm._run_mcp_bridge_tests()
        self.assertFalse(ok)
        self.assertNotIn("GH_TOKEN", captured_env)
        self.assertNotIn("ghp_supersecret123", err)
        self.assertIn("[REDACTED]", err)

    def test_sandbox_profile_denies_repo_env_and_worktree_list_reports_sandbox(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            with mock.patch.object(pqm, "REPO_ROOT", root):
                profile = pqm._build_sandbox_profile(root, "party-quest")
            self.assertIn(f'(deny file-read* (literal "{root / ".env"}"))', profile)
            self.assertIn(f'(deny file-read* (literal "{root / "build.env"}"))', profile)

            with (
                mock.patch.object(pqm, "REPO_ROOT", root),
                mock.patch.object(pqm, "_active_repo_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_sandbox_enabled", return_value=False),
                mock.patch.object(pqm, "_run", return_value="exit_code=0\n"),
            ):
                out = pqm.worktree(action="list")
            self.assertIn("SANDBOX=disabled", out)

    def test_shell_job_kill_keeps_job_if_not_done_and_cleanup_kills_active(self) -> None:
        class _StubJob:
            def __init__(self) -> None:
                self.done_event = threading.Event()
                self.killed = False
                self.kill_calls = 0

            def kill(self) -> None:
                self.kill_calls += 1
                self.killed = True

        stub = _StubJob()
        with pqm._SHELL_JOBS_LOCK:
            pqm._SHELL_JOBS["stub_kill"] = stub
        try:
            with mock.patch.object(pqm, "_format_shell_result", return_value=("status=running\njob_id=stub_kill", False)):
                out = pqm.shell_job("stub_kill", action="kill")
            self.assertIn("status=running", out)
            with pqm._SHELL_JOBS_LOCK:
                self.assertIn("stub_kill", pqm._SHELL_JOBS)
            pqm._cleanup_shell_jobs()
            self.assertEqual(stub.kill_calls, 2)
            with pqm._SHELL_JOBS_LOCK:
                self.assertNotIn("stub_kill", pqm._SHELL_JOBS)
        finally:
            with pqm._SHELL_JOBS_LOCK:
                pqm._SHELL_JOBS.pop("stub_kill", None)

    def test_update_pr_reports_partial_mutation_when_graphql_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            pr_meta = {
                "number": 9,
                "draft": True,
                "node_id": "PR_kwDO9",
                "html_url": "https://example.com/pull/9",
                "head": {"ref": "feat/x"},
                "base": {"ref": "main"},
            }
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_github_api_get", return_value=(True, pr_meta)),
                mock.patch.object(pqm, "_run_ui_shots_hook", return_value=(True, "")),
                mock.patch.object(pqm, "_run_pre_push_hook", return_value=(True, "")),
                mock.patch.object(pqm, "_github_api_request", return_value=(True, pr_meta)),
                mock.patch.object(pqm, "_github_graphql_request", return_value=(False, "exit_code=1\nGraphQL boom")),
            ):
                out = pqm.update_pr(number=9, title="New Title", draft=False)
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
            self.assertEqual(pqm._github_repo_slug(Path(".")), "owner/repo")

    def test_stage_paths_blocks_secret_files_inside_explicit_directory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
            sub = root / "sub"
            sub.mkdir()
            (sub / ".env").write_text("SECRET=1\n", encoding="utf-8")
            (sub / "ok.txt").write_text("ok\n", encoding="utf-8")

            with mock.patch.object(pqm, "MCP_DIR", root):
                with self.assertRaises(ValueError) as ctx_dot:
                    pqm._stage_paths(root, "mcp-bridge", ["."])
            self.assertIn("refusing git add", str(ctx_dot.exception))

            with (
                mock.patch.object(pqm, "REPO_ROOT", root),
                mock.patch.object(pqm, "WORKTREES_DIR", root / ".claude/worktrees"),
                mock.patch.object(pqm, "_active_repo_root", return_value=root),
            ):
                with self.assertRaises(ValueError) as ctx_sub:
                    pqm._stage_paths(root, "party-quest", ["sub"])
            self.assertIn("refusing git add", str(ctx_sub.exception))

            (sub / ".env").unlink()
            with mock.patch.object(pqm, "MCP_DIR", root):
                out = pqm._stage_paths(root, "mcp-bridge", ["sub"])
            self.assertTrue(out.startswith("exit_code=0\n"))

    def test_git_push_normalizes_refs_heads_prefix(self) -> None:
        with self.assertRaises(ValueError):
            pqm._validate_ref("refs/heads/main", "branch name", disallow_main=True)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            ):
                out_main = pqm.git_push(branch="refs/heads/main")
                self.assertIn("Refused: cannot push 'main'", out_main)

                with mock.patch.object(pqm, "_run_pre_push_hook", return_value=(False, "Need review")) as hook_mock:
                    out_pr = pqm.git_push(branch="refs/heads/feat-pr")
                self.assertEqual(out_pr, "Need review")
                hook_mock.assert_called_once_with("feat-pr", root=root)

    def test_shell_refused_command_does_not_burn_ui_shots_latch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_sandbox_enabled", return_value=False),
                mock.patch.object(pqm, "_run_pre_commit_hook", return_value=(False, "Denied by pre-commit")),
                mock.patch.object(pqm, "_run_ui_shots_hook") as ui_mock,
            ):
                out = pqm.shell("git commit -m 'fix'")
            self.assertEqual(out, "Denied by pre-commit")
            ui_mock.assert_not_called()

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
            job = pqm._ShellJob("done_job", "echo done", root, "mcp-bridge", root, "", proc, {})
            self.assertTrue(job.done_event.wait(timeout=5))
            with mock.patch.object(os, "killpg") as killpg_mock:
                job.kill()
            killpg_mock.assert_not_called()
            self.assertFalse(job.killed)
            res, done = pqm._format_shell_result(job)
            self.assertTrue(done)
            self.assertNotIn("status=killed", res)
            self.assertIn("exit_code=0", res)

    def test_owning_party_quest_root_handles_nested_slash_worktrees(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            wt_dir = root / ".claude/worktrees"
            nested_wt = wt_dir / "feat/sub"
            (nested_wt / ".git").mkdir(parents=True)
            (nested_wt / ".git/config").write_text("[core]\n", encoding="utf-8")
            (nested_wt / "src.txt").write_text("hi\n", encoding="utf-8")
            with (
                mock.patch.object(pqm, "REPO_ROOT", root),
                mock.patch.object(pqm, "WORKTREES_DIR", wt_dir),
                mock.patch.object(pqm, "_active_repo_root", return_value=root),
            ):
                self.assertEqual(pqm._owning_party_quest_root(nested_wt / "src.txt"), nested_wt)
                with self.assertRaises(ValueError):
                    pqm._stage_paths(nested_wt, "party-quest", [".git/config"])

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
                    pqm._stage_paths(root, "party-quest", None)
            self.assertIn("git status failed before git add -A", str(ctx.exception))

            deleted_secret = subprocess.CompletedProcess(
                args=["git", "status", "--porcelain", "-uall", "-z"],
                returncode=0,
                stdout=" D .env.local\0",
                stderr="",
            )
            with (
                mock.patch.object(subprocess, "run", return_value=deleted_secret),
                mock.patch.object(pqm, "_run", return_value="exit_code=0\n") as run_mock,
            ):
                out = pqm._stage_paths(root, "party-quest", None)
            self.assertEqual(out, "exit_code=0\n")
            run_mock.assert_called_once_with(["git", "add", "-A"], cwd=root)

    def test_pass2_hook_order_empty_commit_broken_rule_and_stack_ref(self) -> None:
        # 1. Empty git_commit message fails before running tests or staging
        with (
            mock.patch.object(pqm, "_run_mcp_bridge_tests") as tests_mock,
            mock.patch.object(pqm, "_stage_paths") as stage_mock,
        ):
            with self.assertRaisesRegex(ValueError, "message must be non-empty"):
                pqm.git_commit("   ", repo="mcp-bridge")
        tests_mock.assert_not_called()
        stage_mock.assert_not_called()

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()

            # 2. .githooks/ run before ui-shots-on-stop.py in git_commit, create_pr, update_pr
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_resolve_party_quest_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_current_branch", return_value="feat/x"),
                mock.patch.object(pqm, "_run_pre_commit_hook", return_value=(False, "Denied")),
                mock.patch.object(pqm, "_run_pre_push_hook", return_value=(False, "Denied")),
                mock.patch.object(pqm, "_run_ui_shots_hook") as ui_mock,
            ):
                self.assertEqual(pqm.git_commit("fix"), "Denied")
                self.assertEqual(pqm.create_pr("T", "B"), "Denied")
                draft_pr = {"draft": True, "head": {"ref": "feat/x"}, "base": {"ref": "main"}}
                with mock.patch.object(pqm, "_github_api_get", return_value=(True, draft_pr)):
                    self.assertEqual(pqm.update_pr(number=1, draft=False), "Denied")
            ui_mock.assert_not_called()

            # 3. _load_always_on_context skips broken symlinks in .agents/rules and .agents/skills
            (root / ".agents/rules").mkdir(parents=True)
            (root / ".agents/skills/s1").mkdir(parents=True)
            (root / ".agents/AGENTS.md").write_text("# Agents\n", encoding="utf-8")
            (root / ".agents/rules/broken.md").symlink_to(root / "nonexistent.md")
            (root / ".agents/skills/s1/SKILL.md").symlink_to(root / "nonexistent2.md")
            ctx = pqm._load_always_on_context(root)
            self.assertIn("# Agents", ctx)

            # 4. stack_link strips refs/heads/ prefix
            with (
                mock.patch.object(pqm, "_resolve_party_quest_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_link_pr_stack_api", return_value="exit_code=0\nLinked") as link_mock,
            ):
                pqm.stack_link(top_branch="refs/heads/feat-2")
            link_mock.assert_called_once_with(root, "feat-2")


class AuditPass3Tests(unittest.TestCase):
    def test_shell_parser_backticks_and_heredocs(self):
        self.assertIsNotNone(pqm._shell_invokes_blocked_review("echo `agy`"))
        self.assertIsNotNone(pqm._shell_invokes_blocked_review('echo "it\'s" && echo `agy`'))
        self.assertTrue(pqm._shell_invokes_git_commit("echo `git commit -m x`"))
        targets = pqm._shell_parser_git_push_targets("echo `git push origin main`", Path("."), lambda _: "feat")
        self.assertEqual(targets, ["main"])

        heredoc_cmd = "cat <<'EOF'\nagy\ngit commit -m fake\nit's fine\nEOF\necho ok"
        self.assertIsNone(pqm._shell_invokes_blocked_review(heredoc_cmd))
        self.assertFalse(pqm._shell_invokes_git_commit(heredoc_cmd))

    def test_shell_git_push_tracks_cd_subshell_and_git_c(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            wt = (root / ".claude/worktrees/feat-x").resolve()
            wt.mkdir(parents=True)
            (wt / ".git").write_text("gitdir: ../../.git/worktrees/feat-x\n", encoding="utf-8")

            def fake_branch(p: Path) -> str:
                r = p.resolve()
                if r == wt:
                    return "feat-x"
                if r == root:
                    return "main"
                raise ValueError(f"unexpected dir {r}")

            self.assertEqual(pqm._shell_parser_git_push_targets("cd ../../.. && git push", wt, fake_branch), ["main"])
            self.assertEqual(
                pqm._shell_parser_git_push_targets("(cd ../../.. && echo ok) && git push", wt, fake_branch),
                ["feat-x"],
            )
            self.assertEqual(
                pqm._shell_parser_git_push_targets("git -C .claude/worktrees/feat-x push", root, fake_branch),
                ["feat-x"],
            )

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
                mock.patch.object(hooks, "_github_repo_slug", return_value="owner/repo"),
                mock.patch.object(pqm, "_github_graphql_request", return_value=(True, gql_resp)) as gql_mock,
            ):
                pqm._drop_stale_review_records(root, "feat-x")

            gql_mock.assert_called_once()
            self.assertFalse((reviewed / old_sha).exists())
            self.assertFalse((reviewed / f"{old_sha}.md").exists())
            self.assertFalse((reviewed / f"{old_sha}.hash").exists())
            self.assertTrue((reviewed / new_sha).exists())
            self.assertTrue((reviewed / f"{new_sha}.md").exists())

    def test_worktree_use_runs_worktree_include_and_resolves_subdirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            wt_dir = root / ".claude/worktrees"
            wt = (wt_dir / "feat-x").resolve()
            sub = wt / "game"
            (wt / ".agents/bin").mkdir(parents=True)
            sub.mkdir(parents=True)
            (wt / ".git").write_text("gitdir: ../../.git/worktrees/feat-x\n", encoding="utf-8")
            (wt / ".agents/bin/worktree.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

            with (
                mock.patch.object(pqm, "REPO_ROOT", root),
                mock.patch.object(pqm, "WORKTREES_DIR", wt_dir),
                mock.patch.object(pqm, "_set_active_repo_root"),
                mock.patch.object(pqm, "_run", return_value="exit_code=0\n") as run_mock,
            ):
                out = pqm.worktree(action="use", branch="feat-x")
                self.assertEqual(out, f"ACTIVE_ROOT={wt}")
                run_mock.assert_called_once_with(["./.agents/bin/worktree.sh", "include"], cwd=wt, timeout=30)

                self.assertEqual(pqm._resolve_party_quest_root(str(sub)), wt)
                with self.assertRaises(ValueError):
                    pqm._resolve_party_quest_root(str(wt_dir))

    def test_update_pr_ready_checks_ui_shots_on_head_branch_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            wt_dir = root / ".claude/worktrees"
            wt = (wt_dir / "feat-ui").resolve()
            wt.mkdir(parents=True)
            (wt / ".git").write_text("gitdir: ../../.git/worktrees/feat-ui\n", encoding="utf-8")
            pr_obj = {
                "number": 7,
                "draft": True,
                "node_id": "PR_123",
                "html_url": "https://github.com/o/r/pull/7",
                "head": {"ref": "feat-ui"},
                "base": {"ref": "main"},
            }
            with (
                mock.patch.object(pqm, "REPO_ROOT", root),
                mock.patch.object(pqm, "WORKTREES_DIR", wt_dir),
                mock.patch.object(pqm, "_active_repo_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **kw: s),
                mock.patch.object(pqm, "_github_api_get", return_value=(True, pr_obj)),
                mock.patch.object(pqm, "_github_graphql_request", return_value=(True, {})),
                mock.patch.object(pqm, "_run_pre_push_hook", return_value=(True, "")),
                mock.patch.object(pqm, "_run_ui_shots_hook", return_value=(True, "")) as ui_mock,
            ):
                out = pqm.update_pr(number=7, draft=False)
            self.assertIn("Updated PR #7", out)
            ui_mock.assert_called_once_with(root=wt)

    def test_prepend_context_for_uses_effective_root_on_cross_worktree_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            wt = (root / ".claude/worktrees/feat-x").resolve()
            wt.mkdir(parents=True)
            with (
                mock.patch.object(pqm, "_active_repo_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", return_value="ok") as ctx_mock,
            ):
                pqm._prepend_context_for("body", wt, "")
            ctx_mock.assert_called_once_with("body", root=wt)


if __name__ == "__main__":
    unittest.main()
