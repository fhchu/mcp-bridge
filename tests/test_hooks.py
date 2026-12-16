"""Unit tests for hooks.py (git hooks, always-on context, review hooks) (runnable via pytest or python -m unittest)."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import github_api
import hooks
import party_quest_mcp as pqm
import shell_parser
import shell_runner
import text_utils


class AlwaysOnContextTests(unittest.TestCase):
    def test_always_on_context_uses_connected_folders_notes_and_skips_broken_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / ".agents/rules").mkdir(parents=True)
            (root / ".agents/skills/s1").mkdir(parents=True)
            (root / ".agents/AGENTS.md").write_text("# Agents\n", encoding="utf-8")
            (root / ".agents/rules/ui.md").write_text(
                '---\ntrigger: model_decision\ndescription: "UI rules"\n---\n# UI\n', encoding="utf-8"
            )
            (root / ".agents/rules/broken.md").symlink_to(root / "nonexistent.md")
            (root / ".agents/skills/s1/SKILL.md").symlink_to(root / "nonexistent2.md")
            ctx = hooks._load_always_on_context(root)
        self.assertIn("# Agents", ctx)
        self.assertIn("client:view_file", ctx)
        self.assertIn("client:replace_file_content", ctx)
        self.assertNotIn("STAGED_IMAGE", ctx)
        self.assertNotIn("blocked by client policy", ctx)


class GitHooksWorkflowTests(unittest.TestCase):
    def test_no_pkill_hook_enforced_in_shell(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            hooks_dir = root / ".agents/hooks"
            hooks_dir.mkdir(parents=True)
            (hooks_dir / "no-pkill.py").write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "cmd = json.load(sys.stdin)['toolCall']['args']['CommandLine']\n"
                "if 'pkill' in cmd:\n"
                "    print(json.dumps({'decision': 'deny', 'reason': 'Blocked: no pkill'}))\n"
                "else:\n"
                "    print(json.dumps({'decision': 'allow'}))\n",
                encoding="utf-8",
            )
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(shell_runner, "_sandbox_enabled", return_value=False),
            ):
                blocked = pqm.shell("pkill -f dev.sh")
                self.assertEqual(blocked, "Blocked: no pkill")
                allowed = pqm.shell("echo ok")
                self.assertIn("exit_code=0\nok", allowed)

    def test_pre_commit_hook_blocks_git_commit_before_staging_and_avoids_double_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            githooks = root / ".githooks"
            githooks.mkdir(parents=True)
            hook_path = githooks / "pre-commit"
            hook_path.write_text(
                "#!/usr/bin/env bash\necho 'Blocked: run check.sh' >&2\nexit 1\n",
                encoding="utf-8",
            )
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_stage_paths") as stage_mock,
            ):
                out_commit = pqm.git_commit("fix", repo="party-quest")
            self.assertIn("Blocked: run check.sh", out_commit)
            stage_mock.assert_not_called()

            # When pre-commit passes, git_commit passes --no-verify so git doesn't run the hook a second time
            hook_path.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_stage_paths", return_value="exit_code=0\n"),
                mock.patch.object(pqm, "_run", return_value="exit_code=0\ncommitted") as run_mock,
            ):
                out_ok = pqm.git_commit("fix", repo="party-quest")
            self.assertIn("committed", out_ok)
            run_mock.assert_called_once_with(["git", "commit", "--no-verify", "-m", "fix"], cwd=root)

    def test_pre_push_hook_gates_push_create_pr_and_update_pr_with_mcp_hint(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            githooks = root / ".githooks"
            githooks.mkdir(parents=True)
            (githooks / "pre-push").write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "line = sys.stdin.read().strip()\n"
                "print(f'Blocked: {line} run python3 .agents/bin/review.py', file=sys.stderr)\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            sha = "a" * 40
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_resolve_party_quest_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_current_branch", return_value="feat/demo"),
                mock.patch.object(hooks, "_resolve_branch_tip", return_value=sha),
                mock.patch.object(hooks, "_drop_stale_review_records") as drop_mock,
                mock.patch.object(pqm, "_run") as run_mock,
            ):
                out_push = pqm.git_push(remote="origin", branch="feat/demo")
                out_pr = pqm.create_pr("Title", "Body", base="main", draft=False)
                draft_pr = {"draft": True, "head": {"ref": "feat/demo"}, "base": {"ref": "main"}}
                with mock.patch.object(github_api, "_github_api_get", return_value=(True, draft_pr)):
                    out_upd = pqm.update_pr(number=7, draft=False)

            for out in (out_push, out_pr, out_upd):
                self.assertIn(f"refs/heads/feat/demo {sha}", out)
                self.assertIn("MCP workflow: Do NOT run review.py or agy", out)
            self.assertEqual(drop_mock.call_count, 3)
            run_mock.assert_not_called()

            # Draft create_pr skips pre-push gate
            with (
                mock.patch.object(pqm, "_resolve_party_quest_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_current_branch", return_value="feat/demo"),
                mock.patch.object(hooks, "_run_pre_push_hook") as push_hook_mock,
                mock.patch.object(github_api, "_create_github_pr_api", return_value="exit_code=0\nhttps://example/1"),
            ):
                out_draft = pqm.create_pr("WIP", "Body", draft=True)
            self.assertIn("exit_code=0", out_draft)
            push_hook_mock.assert_not_called()

    def test_shell_bypasses_git_hooks_blocks_no_verify_and_hooks_path(self) -> None:
        self.assertIsNotNone(shell_parser._shell_bypasses_git_hooks("git commit --no-verify -m 'x'"))
        self.assertIsNotNone(shell_parser._shell_bypasses_git_hooks("git commit -n -m 'x'"))
        self.assertIsNotNone(shell_parser._shell_bypasses_git_hooks("git commit -an -m 'x'"))
        self.assertIsNotNone(shell_parser._shell_bypasses_git_hooks("git push --no-verify origin feat/x"))
        self.assertIsNotNone(shell_parser._shell_bypasses_git_hooks("git -c core.hooksPath=/dev/null commit -m 'x'"))
        self.assertIsNotNone(shell_parser._shell_bypasses_git_hooks("git -c core.hookspath=foo push origin feat/x"))
        # Allowed: -n on git push is --dry-run, and -n inside commit message value is not a flag
        self.assertIsNone(shell_parser._shell_bypasses_git_hooks("git push -n origin feat/x"))
        self.assertIsNone(shell_parser._shell_bypasses_git_hooks("git commit -m -n"))
        self.assertIsNone(shell_parser._shell_bypasses_git_hooks("git commit -m 'fix bug'"))

    def test_workflow_rewrite_mentions_githooks_and_before_pushing(self) -> None:
        wf = (
            "- For non-trivial PRs (over 120 non-test lines, over 300 total lines, or\n"
            "  touching `.agents/`, `.claude/`, `.github/`, `.githooks/`, or `scripts/`), run\n"
            "  `python3 .agents/bin/review.py <worktree> <branch> <base>` in the background\n"
            "  and fix blocking findings before pushing.\n"
        )
        rewritten = text_utils._rewrite_workflow_for_mcp(wf)
        self.assertIn("`.githooks/`", rewritten)
        self.assertIn("before pushing.", rewritten)
        self.assertIn("review(action='context', base=...)", rewritten)


if __name__ == "__main__":
    unittest.main()
