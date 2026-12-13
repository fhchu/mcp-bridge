"""Unit tests for party_quest_mcp.py (runnable via pytest or python -m unittest)."""

import base64
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import party_quest_mcp as pqm


class SafePathTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "repo"
        self.extra = Path(self._tmp.name).resolve() / "extra"
        self.root.mkdir(parents=True)
        self.extra.mkdir(parents=True)
        self._patches = [
            mock.patch.object(pqm, "REPO_ROOT", self.root),
            mock.patch.object(pqm, "WORKTREES_DIR", self.root / ".claude/worktrees"),
            mock.patch.object(pqm, "EXTRA_ROOTS", [self.extra]),
            mock.patch.object(pqm, "_active_repo_root", return_value=self.root),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_allows_file_in_repo_and_extra_root(self) -> None:
        f1 = self.root / "src/app.py"
        self.assertEqual(pqm._safe_path("src/app.py"), f1)
        f2 = self.extra / "notes.txt"
        self.assertEqual(pqm._safe_path(str(f2)), f2)

    def test_blocks_escape_outside_allowed_roots(self) -> None:
        with self.assertRaisesRegex(ValueError, "escapes ALLOWED_ROOTS"):
            pqm._safe_path("../outside.txt")

    def test_blocks_git_env_and_key_files(self) -> None:
        for blocked in (".git/config", ".env", ".env.local", "sub/build.env", "cert.pem", "id.key"):
            with self.subTest(path=blocked):
                with self.assertRaises(ValueError):
                    pqm._safe_path(blocked)

    def test_blocks_write_prefixes_and_root_overwrite(self) -> None:
        with mock.patch.object(pqm, "BLOCKED_WRITE_PREFIXES", (".agents/hooks",)):
            pqm._safe_path(".agents/hooks/before-bash.py", for_write=False)
            with self.assertRaisesRegex(ValueError, "Write access blocked"):
                pqm._safe_path(".agents/hooks/before-bash.py", for_write=True)
        with self.assertRaisesRegex(ValueError, "Cannot overwrite a root directory"):
            pqm._safe_path(".", for_write=True)


class RefAndScrubTests(unittest.TestCase):
    def test_validate_ref_rejects_leading_hyphen_and_dotdot(self) -> None:
        self.assertEqual(pqm._validate_ref("feat/my-branch_1.0"), "feat/my-branch_1.0")
        for bad in ("", "   ", "-f", "--delete", "--exec=foo", "a..b", "bad ref"):
            with self.subTest(ref=bad):
                with self.assertRaises(ValueError):
                    pqm._validate_ref(bad)
        with self.assertRaises(ValueError):
            pqm._validate_ref("main", disallow_main=True)

    def test_parse_frontmatter(self) -> None:
        text = "---\ntrigger: always_on\ndescription: 'Test rule'\n---\n# Body\n"
        self.assertEqual(
            pqm._parse_frontmatter(text),
            {"trigger": "always_on", "description": "Test rule"},
        )
        self.assertEqual(pqm._parse_frontmatter("# No frontmatter"), {})

    def test_scrub_redacts_env_and_dotenv_secrets(self) -> None:
        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": "ghp_inherited_secret"}, clear=False),
            mock.patch.object(pqm, "_load_mcp_env", return_value={}),
        ):
            _, secrets = pqm._mcp_env()
            self.assertEqual(secrets.get("GH_TOKEN"), "ghp_inherited_secret")
            scrubbed = pqm._scrub("fatal: auth failed for ghp_inherited_secret", secrets)
            self.assertEqual(scrubbed, "fatal: auth failed for [REDACTED]")


class FileToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "repo"
        self.extra = Path(self._tmp.name).resolve() / "extra"
        self.root.mkdir(parents=True)
        self.extra.mkdir(parents=True)
        self._patches = [
            mock.patch.object(pqm, "REPO_ROOT", self.root),
            mock.patch.object(pqm, "WORKTREES_DIR", self.root / ".claude/worktrees"),
            mock.patch.object(pqm, "EXTRA_ROOTS", [self.extra]),
            mock.patch.object(pqm, "_active_repo_root", return_value=self.root),
            mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s: s),
            mock.patch.object(pqm, "_log_turn_event"),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_read_file_empty_and_out_of_range(self) -> None:
        (self.root / "empty.txt").write_text("", encoding="utf-8")
        self.assertEqual(pqm.read_file("empty.txt"), "# empty.txt (empty file, 0 lines)")

        (self.root / "short.txt").write_text("a\nb\n", encoding="utf-8")
        self.assertEqual(
            pqm.read_file("short.txt", start_line=10),
            "# short.txt (start_line 10 exceeds 2 lines)",
        )
        self.assertIn("1: a\n2: b", pqm.read_file("short.txt", start_line=1, end_line=10))

    def test_read_file_size_cap(self) -> None:
        big = self.root / "big.txt"
        big.write_bytes(b"x" * 100)
        with mock.patch.object(pqm, "MAX_READ_BYTES", 50):
            with self.assertRaisesRegex(ValueError, "exceeds 50 byte limit"):
                pqm.read_file("big.txt")

    def test_read_file_returns_image_content_and_logs_turn_event(self) -> None:
        png_bytes = b"\x89PNG\r\n\x1a\nfake"
        img_path = self.root / "game/build/ui_gallery/contact_sheet.png"
        img_path.parent.mkdir(parents=True)
        img_path.write_bytes(png_bytes)
        with mock.patch.object(pqm, "_log_turn_event") as log_mock:
            res = pqm.read_file("game/build/ui_gallery/contact_sheet.png")
        self.assertIsInstance(res, list)
        self.assertEqual(len(res), 2)
        self.assertEqual(res[0].type, "text")
        self.assertEqual(res[1].type, "image")
        self.assertEqual(res[1].mime_type, "image/png")
        self.assertEqual(base64.b64decode(res[1].data), png_bytes)
        log_mock.assert_called_once_with("read", str(img_path))

    def test_write_file_reports_utf8_byte_length(self) -> None:
        # "é" is 1 char, 2 UTF-8 bytes
        out = pqm.write_file("utf8.txt", "é")
        self.assertEqual(out, "Wrote 2 bytes to utf8.txt")

    def test_edit_file_single_and_replace_all(self) -> None:
        (self.root / "a.txt").write_text("foo bar foo", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "matched 2 times"):
            pqm.edit_file("a.txt", "foo", "baz")
        out = pqm.edit_file("a.txt", "foo", "baz", replace_all=True)
        self.assertIn("2 replacement(s)", out)
        self.assertEqual((self.root / "a.txt").read_text(encoding="utf-8"), "baz bar baz")

    def test_list_files_filters_blocked_files_in_extra_roots(self) -> None:
        (self.extra / ".env").write_text("GH_TOKEN=secret", encoding="utf-8")
        (self.extra / ".DS_Store").write_text("junk", encoding="utf-8")
        (self.extra / "secret.pem").write_text("key", encoding="utf-8")
        (self.extra / "keep.py").write_text("print(1)\n", encoding="utf-8")
        out = pqm.list_files(str(self.extra))
        self.assertEqual(out.splitlines(), [str(self.extra / "keep.py")])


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

    def test_search_code_uses_dash_e_for_pattern(self) -> None:
        with mock.patch.object(pqm, "_run", return_value="exit_code=0\n") as run_mock:
            pqm.search_code("-f", ".")
        cmd = run_mock.call_args.args[0]
        self.assertEqual(cmd[:5], ["git", "grep", "--untracked", "-nIE", "-e"])
        self.assertEqual(cmd[5], "-f")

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

        # Open PR -> runs gh pr create hook and passes -- before remote
        with (
            mock.patch.object(pqm, "_has_open_pr_api", return_value=True),
            mock.patch.object(pqm, "_run_before_bash_hook", return_value=(True, "")) as hook_mock,
            mock.patch.object(pqm, "_run", return_value="exit_code=0\nok") as run_mock,
        ):
            out = pqm.git_push(remote="origin", branch="feat/x")
        self.assertIn("exit_code=0", out)
        self.assertIn("gh pr create --head feat/x", hook_mock.call_args.args[0])
        self.assertEqual(run_mock.call_args.args[0], ["git", "push", "-u", "--", "origin", "feat/x"])

        # No open PR -> skips before-bash.py (documented) and pushes
        with (
            mock.patch.object(pqm, "_has_open_pr_api", return_value=False),
            mock.patch.object(pqm, "_run_before_bash_hook") as hook_mock,
            mock.patch.object(pqm, "_run", return_value="exit_code=0\nok"),
        ):
            pqm.git_push(remote="origin", branch="feat/x")
        hook_mock.assert_not_called()

        # Unknown PR status (None) -> falls back to git push before-bash.py check
        with (
            mock.patch.object(pqm, "_has_open_pr_api", return_value=None),
            mock.patch.object(pqm, "_run_before_bash_hook", return_value=(False, "Blocked")) as hook_mock,
            mock.patch.object(pqm, "_run") as run_mock,
        ):
            out = pqm.git_push(remote="origin", branch="feat/x")
        self.assertEqual(out, "Blocked")
        hook_mock.assert_called_once()
        run_mock.assert_not_called()

    def test_git_commit_aborts_when_git_add_fails(self) -> None:
        with (
            mock.patch.object(pqm, "_run_ui_shots_hook", return_value=(True, "")),
            mock.patch.object(pqm, "_run_before_bash_hook", return_value=(True, "")),
            mock.patch.object(pqm, "_run", return_value="exit_code=128\nfatal: index.lock") as run_mock,
        ):
            out = pqm.git_commit("msg", repo="party-quest")
        self.assertIn("Refused: git add failed", out)
        # Should not have called git commit after git add failed
        self.assertEqual(run_mock.call_count, 1)


if __name__ == "__main__":
    unittest.main()
