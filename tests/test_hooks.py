"""Unit tests for hooks.py (git hooks, capability-driven rules pointer, review hooks) (runnable via pytest or python -m unittest)."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import github_api
import hooks
import mcp_bridge as mb
import session
import shell_parser


class AlwaysOnContextTests(unittest.TestCase):
    def test_compact_repo_rules_pointer_is_capability_driven(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / ".agents/rules").mkdir(parents=True)
            (root / ".agents/skills/s1").mkdir(parents=True)
            (root / ".agents/AGENTS.md").write_text("# Agents\nHuge body text should not be inlined.\n", encoding="utf-8")
            (root / ".agents/rules/workflow.md").write_text(
                "---\ntrigger: always_on\n---\n# Workflow body\n", encoding="utf-8"
            )
            (root / ".agents/rules/ui.md").write_text(
                '---\ntrigger: model_decision\ndescription: "UI rules"\n---\n# UI\n', encoding="utf-8"
            )
            (root / ".agents/skills/s1/SKILL.md").write_text("# Skill\n", encoding="utf-8")
            (root / ".agents/rules/broken.md").symlink_to(root / "nonexistent.md")

            ctx_basic = hooks._load_always_on_context(root)

            (root / ".agents/bin").mkdir(parents=True)
            (root / ".agents/bin/review.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            ctx_with_rev = hooks._load_always_on_context(root)

            (root / "game").mkdir()
            (root / "game/ui-gallery.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            ctx_full = hooks._load_always_on_context(root)

        self.assertTrue(ctx_basic.startswith(f'<repo_rules root="{root}">\n'))
        self.assertTrue(ctx_basic.endswith("</repo_rules>\n\n"))
        self.assertNotIn("<party_quest_repo_rules>", ctx_basic)
        self.assertNotIn("Huge body text should not be inlined.", ctx_basic)
        self.assertIn(".agents/AGENTS.md", ctx_basic)
        self.assertIn(".agents/rules/workflow.md", ctx_basic)
        self.assertIn(".agents/rules/ui.md", ctx_basic)
        self.assertIn(".agents/skills/s1/SKILL.md", ctx_basic)
        self.assertIn("client:view_file", ctx_basic)
        self.assertNotIn("review(action='context')", ctx_basic)
        self.assertNotIn("ui-gallery.sh", ctx_basic)

        self.assertIn("review(action='context')", ctx_with_rev)
        self.assertNotIn("ui-gallery.sh", ctx_with_rev)

        self.assertIn("review(action='context')", ctx_full)
        self.assertIn("ui-gallery.sh", ctx_full)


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
                mock.patch.object(mb, "_resolve_git_root", return_value=root),
                mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            ):
                blocked = mb.shell("pkill -f dev.sh")
                self.assertEqual(blocked, "Blocked: no pkill")
                allowed = mb.shell("echo ok")
                self.assertIn("exit_code=0\nok", allowed)

    def test_pre_commit_hook_blocks_git_commit_before_staging_avoids_double_run_and_scrubs_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            githooks = root / ".githooks"
            githooks.mkdir(parents=True)
            hook_path = githooks / "pre-commit"
            hook_path.write_text(
                "#!/usr/bin/env bash\necho \"Blocked: run check.sh token=$GH_TOKEN\" >&2\nexit 1\n",
                encoding="utf-8",
            )
            with (
                mock.patch.dict(os.environ, {"GH_TOKEN": "ghp_supersecret123"}, clear=False),
                mock.patch.object(session, "_load_mcp_env", return_value={}),
                mock.patch.object(mb, "_resolve_git_root", return_value=root),
                mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(mb, "_stage_paths") as stage_mock,
            ):
                out_commit = mb.git(action="commit", message="fix")
            self.assertIn("Blocked: run check.sh", out_commit)
            self.assertNotIn("ghp_supersecret123", out_commit)
            stage_mock.assert_not_called()

            hook_path.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            with (
                mock.patch.object(mb, "_resolve_git_root", return_value=root),
                mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(mb, "_stage_paths", return_value="exit_code=0\n"),
                mock.patch.object(mb, "_run", return_value="exit_code=0\ncommitted") as run_mock,
            ):
                out_ok = mb.git(action="commit", message="fix")
            self.assertIn("committed", out_ok)
            run_mock.assert_called_once_with(["git", "commit", "--no-verify", "-m", "fix"], cwd=root)

    def test_mcp_bridge_repo_has_executable_pre_commit_hook(self) -> None:
        hook = mb.MCP_DIR / ".githooks/pre-commit"
        self.assertTrue(hook.is_file())
        self.assertTrue(os.access(hook, os.X_OK))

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
                mock.patch.object(mb, "_resolve_git_root", return_value=root),
                mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(mb, "_current_branch", return_value="feat/demo"),
                mock.patch.object(hooks, "_resolve_branch_tip", return_value=sha),
                mock.patch.object(hooks, "_drop_stale_review_records") as drop_mock,
                mock.patch.object(mb, "_run") as run_mock,
            ):
                out_push = mb.git(action="push", remote="origin", branch="feat/demo")
                out_pr = mb.pr(action="create", title="Title", body="Body", base="main", draft=False)
                draft_pr = {"draft": True, "head": {"ref": "feat/demo"}, "base": {"ref": "main"}}
                with mock.patch.object(github_api, "_github_api_get", return_value=(True, draft_pr)):
                    out_upd = mb.pr(action="update", number=7, draft=False)

            for out in (out_push, out_pr, out_upd):
                self.assertIn(f"refs/heads/feat/demo {sha}", out)
                self.assertIn("MCP workflow: Do NOT run review.py or agy", out)
            self.assertEqual(drop_mock.call_count, 3)
            run_mock.assert_not_called()

            # Draft pr(action="create") skips pre-push gate
            with (
                mock.patch.object(mb, "_resolve_git_root", return_value=root),
                mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(mb, "_current_branch", return_value="feat/demo"),
                mock.patch.object(hooks, "_run_pre_push_hook") as push_hook_mock,
                mock.patch.object(github_api, "_create_github_pr_api", return_value="exit_code=0\nhttps://example/1"),
            ):
                out_draft = mb.pr(action="create", title="WIP", body="Body", draft=True)
            self.assertIn("exit_code=0", out_draft)
            push_hook_mock.assert_not_called()

    def test_shell_bypasses_git_hooks_and_blocks_git_push_on_hooked_repos(self) -> None:
        self.assertIsNotNone(shell_parser._shell_bypasses_git_hooks("git commit --no-verify -m 'x'"))
        self.assertIsNotNone(shell_parser._shell_bypasses_git_hooks("git commit -n -m 'x'"))
        self.assertIsNotNone(shell_parser._shell_bypasses_git_hooks("git commit -an -m 'x'"))
        self.assertIsNotNone(shell_parser._shell_bypasses_git_hooks("git push --no-verify origin feat/x"))
        self.assertIsNotNone(shell_parser._shell_bypasses_git_hooks("git -c core.hooksPath=/dev/null commit -m 'x'"))
        self.assertIsNotNone(shell_parser._shell_bypasses_git_hooks("git -c core.hookspath=foo push origin feat/x"))
        self.assertIsNone(shell_parser._shell_bypasses_git_hooks("git push -n origin feat/x"))
        self.assertIsNone(shell_parser._shell_bypasses_git_hooks("git commit -m -n"))
        self.assertIsNone(shell_parser._shell_bypasses_git_hooks("git commit -m 'fix bug'"))

        self.assertIsNotNone(shell_parser._shell_invokes_git_push("git push origin feat/x"))
        self.assertIsNotNone(shell_parser._shell_invokes_git_push("(cd . && git -C sub push --all)"))
        self.assertIsNotNone(shell_parser._shell_invokes_git_push("echo `git push`"))
        self.assertIsNone(shell_parser._shell_invokes_git_push("git status && echo git push"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / ".githooks").mkdir()
            (root / ".githooks/pre-push").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            with (
                mock.patch.object(mb, "_resolve_git_root", return_value=root),
                mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            ):
                blocked = mb.shell("git push origin feat/x")
            self.assertIn("Use git(action='push', ...) instead", blocked)

        # Without .githooks/pre-push, shell does not block git push
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            subprocess.run(["git", "init"], cwd=root, stdin=subprocess.DEVNULL, check=True, capture_output=True)
            fake_bin = root / "fake_bin"
            fake_bin.mkdir()
            (fake_bin / "git").write_text("#!/bin/sh\necho fake_pushed\nexit 0\n", encoding="utf-8")
            (fake_bin / "git").chmod(0o755)
            with (
                mock.patch.object(mb, "_resolve_git_root", return_value=root),
                mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            ):
                out = mb.shell(f"PATH='{fake_bin}':$PATH git push origin main")
            self.assertIn("fake_pushed", out)

    def test_ui_gallery_freshness_gate_on_git_commit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            subprocess.run(["git", "init"], cwd=root, stdin=subprocess.DEVNULL, check=True, capture_output=True)
            (root / "game/client/ui").mkdir(parents=True)
            (root / "game/ui-gallery.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            (root / "README.md").write_text("hi\n", encoding="utf-8")

            # Non-UI changes pass silently
            ok_non_ui, note_non_ui = hooks._check_ui_gallery_freshness(root, ["README.md"])
            self.assertTrue(ok_non_ui)
            self.assertEqual(note_non_ui, "")

            # UI file changed, contact_sheet.png missing -> blocked before staging
            ui_file = root / "game/client/ui/hud.gd"
            ui_file.write_text("extends Control\n", encoding="utf-8")
            with (
                mock.patch.object(mb, "_resolve_git_root", return_value=root),
                mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(mb, "_stage_paths") as stage_mock,
            ):
                blocked_missing = mb.git(action="commit", message="ui change")
            self.assertIn("does not exist", blocked_missing)
            self.assertIn("ui-gallery.sh", blocked_missing)
            stage_mock.assert_not_called()

            # Unrelated explicit path is not blocked by unstaged UI edit
            ok_other, _ = hooks._check_ui_gallery_freshness(root, ["README.md"])
            self.assertTrue(ok_other)

            # Stale contact_sheet.png (older than ui_file) -> blocked
            sheet = root / "game/build/ui_gallery/contact_sheet.png"
            sheet.parent.mkdir(parents=True)
            sheet.write_bytes(b"png")
            os.utime(sheet, (1_700_000_000, 1_700_000_000))
            os.utime(ui_file, (1_700_000_100, 1_700_000_100))
            ok_stale, stale_msg = hooks._check_ui_gallery_freshness(root)
            self.assertFalse(ok_stale)
            self.assertIn("edited after", stale_msg)
            self.assertIn("game/client/ui/hud.gd", stale_msg)

            # Fresh contact_sheet.png (newer than ui_file) -> allowed with visual inspection reminder
            os.utime(sheet, (1_700_000_200, 1_700_000_200))
            with (
                mock.patch.object(mb, "_resolve_git_root", return_value=root),
                mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(mb, "_stage_paths", return_value="exit_code=0\n"),
                mock.patch.object(mb, "_run", return_value="exit_code=0\ncommitted"),
            ):
                out_fresh = mb.git(action="commit", message="ui change")
            self.assertIn("committed", out_fresh)
            self.assertIn("confirm you visually inspected", out_fresh)


if __name__ == "__main__":
    unittest.main()
