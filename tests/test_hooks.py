"""Unit tests for hooks.py (git hooks, rules globbing, always-on context, review hooks) (runnable via pytest or python -m unittest)."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import party_quest_mcp as pqm


class RuleGlobAndPersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "repo"
        self.root.mkdir(parents=True)
        self._patches = [
            mock.patch.object(pqm, "REPO_ROOT", self.root),
            mock.patch.object(pqm, "WORKTREES_DIR", self.root / ".claude/worktrees"),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_parse_rule_paths_and_glob_matching(self) -> None:
        text = '---\ntrigger: model_decision\npaths:\n  - "game/tests/**"\n  - "**/*_test.go"\n---\n# Body\n'
        self.assertEqual(pqm._parse_rule_paths(text), ["game/tests/**", "**/*_test.go"])
        inline = '---\npaths: ["**/*.gd", "game/ui-gallery.sh"]\n---\n'
        self.assertEqual(pqm._parse_rule_paths(inline), ["**/*.gd", "game/ui-gallery.sh"])

        self.assertTrue(pqm._match_rule_glob("game/tests/foo_test.gd", "game/tests/**"))
        self.assertTrue(pqm._match_rule_glob("relay/server_test.go", "**/*_test.go"))
        self.assertTrue(pqm._match_rule_glob("server_test.go", "**/*_test.go"))
        self.assertFalse(pqm._match_rule_glob("game/client/main.gd", "game/tests/**"))
        self.assertTrue(pqm._match_rule_glob("game/client/ui/hud.tscn", "**/*.tscn"))

    def test_sent_rules_persist_across_session_state_instances(self) -> None:
        tmp_state = Path(self._tmp.name).resolve() / "state_tmp"
        tmp_state.mkdir(parents=True)
        with (
            mock.patch.dict(
                os.environ,
                {"MCP_SESSION_ID": "persist-rules", "MCP_IN_MEMORY_STATE": ""},
                clear=False,
            ),
            mock.patch.object(tempfile, "gettempdir", return_value=str(tmp_state)),
        ):
            s1 = pqm.SessionState(lambda: pqm.REPO_ROOT, lambda: pqm.WORKTREES_DIR)
            self.assertTrue(s1.claim_context_digest("ctx-hash-1"))
            self.assertFalse(s1.claim_context_digest("ctx-hash-1"))
            self.assertTrue(s1.claim_conditional_rule(".agents/rules/tests.md", "rule-hash-1"))

            # A fresh SessionState (simulating a new per-turn process) sees persisted digests
            s2 = pqm.SessionState(lambda: pqm.REPO_ROOT, lambda: pqm.WORKTREES_DIR)
            self.assertFalse(s2.claim_context_digest("ctx-hash-1"))
            self.assertFalse(s2.claim_conditional_rule(".agents/rules/tests.md", "rule-hash-1"))
            # Updating the rule content hash causes re-injection
            self.assertTrue(s2.claim_conditional_rule(".agents/rules/tests.md", "rule-hash-2"))

    def test_always_on_context_defaults_to_connected_folders_notes(self) -> None:
        (self.root / ".agents/rules").mkdir(parents=True)
        (self.root / ".agents/AGENTS.md").write_text("# Agents\n", encoding="utf-8")
        (self.root / ".agents/rules/ui.md").write_text(
            '---\ntrigger: model_decision\ndescription: "UI rules"\n---\n# UI\n', encoding="utf-8"
        )
        with mock.patch.dict(os.environ, {"MCP_ENABLE_RETIRED_TOOLS": ""}, clear=False):
            ctx = pqm._load_always_on_context(self.root)
        self.assertIn("client:view_file", ctx)
        self.assertIn("client:replace_file_content", ctx)
        self.assertNotIn("STAGED_IMAGE", ctx)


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
                mock.patch.object(pqm, "_sandbox_enabled", return_value=False),
            ):
                blocked = pqm.shell("pkill -f dev.sh")
                self.assertEqual(blocked, "Blocked: no pkill")
                allowed = pqm.shell("echo ok")
                self.assertIn("exit_code=0\nok", allowed)

    def test_pre_commit_hook_blocks_before_ui_latch_and_staging(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            githooks = root / ".githooks"
            githooks.mkdir(parents=True)
            (githooks / "pre-commit").write_text(
                "#!/usr/bin/env bash\necho 'Blocked: run check.sh' >&2\nexit 1\n",
                encoding="utf-8",
            )
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_sandbox_enabled", return_value=False),
                mock.patch.object(pqm, "_run_ui_shots_hook") as ui_mock,
                mock.patch.object(pqm, "_stage_paths") as stage_mock,
            ):
                out_commit = pqm.git_commit("fix", repo="party-quest")
                out_shell = pqm.shell("git commit -m 'fix'")
            self.assertIn("Blocked: run check.sh", out_commit)
            self.assertIn("Blocked: run check.sh", out_shell)
            ui_mock.assert_not_called()
            stage_mock.assert_not_called()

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
                mock.patch.object(pqm, "_resolve_branch_tip", return_value=sha),
                mock.patch.object(pqm, "_drop_stale_review_records") as drop_mock,
                mock.patch.object(pqm, "_run") as run_mock,
                mock.patch.object(pqm, "_run_ui_shots_hook") as ui_mock,
            ):
                out_push = pqm.git_push(remote="origin", branch="feat/demo")
                out_pr = pqm.create_pr("Title", "Body", base="main", draft=False)
                draft_pr = {"draft": True, "head": {"ref": "feat/demo"}, "base": {"ref": "main"}}
                with mock.patch.object(pqm, "_github_api_get", return_value=(True, draft_pr)):
                    out_upd = pqm.update_pr(number=7, draft=False)

            for out in (out_push, out_pr, out_upd):
                self.assertIn(f"refs/heads/feat/demo {sha}", out)
                self.assertIn("MCP workflow: Do NOT run review.py or agy", out)
            self.assertEqual(drop_mock.call_count, 3)
            run_mock.assert_not_called()
            ui_mock.assert_not_called()

            # Draft create_pr skips pre-push gate
            with (
                mock.patch.object(pqm, "_resolve_party_quest_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_current_branch", return_value="feat/demo"),
                mock.patch.object(pqm, "_run_pre_push_hook") as push_hook_mock,
                mock.patch.object(pqm, "_run_ui_shots_hook", return_value=(True, "")),
                mock.patch.object(pqm, "_create_github_pr_api", return_value="exit_code=0\nhttps://example/1"),
            ):
                out_draft = pqm.create_pr("WIP", "Body", draft=True)
            self.assertIn("exit_code=0", out_draft)
            push_hook_mock.assert_not_called()

    def test_shell_bypasses_git_hooks_blocks_no_verify_and_hooks_path(self) -> None:
        self.assertIsNotNone(pqm._shell_bypasses_git_hooks("git commit --no-verify -m 'x'"))
        self.assertIsNotNone(pqm._shell_bypasses_git_hooks("git commit -n -m 'x'"))
        self.assertIsNotNone(pqm._shell_bypasses_git_hooks("git commit -an -m 'x'"))
        self.assertIsNotNone(pqm._shell_bypasses_git_hooks("git push --no-verify origin feat/x"))
        self.assertIsNotNone(pqm._shell_bypasses_git_hooks("git -c core.hooksPath=/dev/null commit -m 'x'"))
        self.assertIsNotNone(pqm._shell_bypasses_git_hooks("git -c core.hookspath=foo push origin feat/x"))
        # Allowed: -n on git push is --dry-run, and -n inside commit message value is not a flag
        self.assertIsNone(pqm._shell_bypasses_git_hooks("git push -n origin feat/x"))
        self.assertIsNone(pqm._shell_bypasses_git_hooks("git commit -m -n"))
        self.assertIsNone(pqm._shell_bypasses_git_hooks("git commit -m 'fix bug'"))

    def test_workflow_rewrite_mentions_githooks_and_before_pushing(self) -> None:
        wf = (
            "- For non-trivial PRs (over 120 non-test lines, over 300 total lines, or\n"
            "  touching `.agents/`, `.claude/`, `.github/`, `.githooks/`, or `scripts/`), run\n"
            "  `python3 .agents/bin/review.py <worktree> <branch> <base>` in the background\n"
            "  and fix blocking findings before pushing.\n"
        )
        rewritten = pqm._rewrite_workflow_for_mcp(wf)
        self.assertIn("`.githooks/`", rewritten)
        self.assertIn("before pushing.", rewritten)
        self.assertIn("review(action='context', base=...)", rewritten)


if __name__ == "__main__":
    unittest.main()
