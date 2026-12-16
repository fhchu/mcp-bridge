"""Unit tests for session.py (in-memory session state, env scrubbing, worktree isolation) (runnable via pytest or python -m unittest)."""

import concurrent.futures
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import party_quest_mcp as pqm
import session
import shell_runner
import text_utils


class RefAndScrubTests(unittest.TestCase):
    def test_validate_ref_rejects_leading_hyphen_and_dotdot(self) -> None:
        self.assertEqual(text_utils._validate_ref("feat/my-branch_1.0"), "feat/my-branch_1.0")
        for bad in ("", "   ", "-f", "--delete", "--exec=foo", "a..b", "bad ref"):
            with self.subTest(ref=bad):
                with self.assertRaises(ValueError):
                    text_utils._validate_ref(bad)
        with self.assertRaises(ValueError):
            text_utils._validate_ref("main", disallow_main=True)

    def test_parse_frontmatter(self) -> None:
        text = "---\ntrigger: always_on\ndescription: 'Test rule'\n---\n# Body\n"
        self.assertEqual(
            text_utils._parse_frontmatter(text),
            {"trigger": "always_on", "description": "Test rule"},
        )
        self.assertEqual(text_utils._parse_frontmatter("# No frontmatter"), {})

    def test_scrub_redacts_env_and_dotenv_secrets(self) -> None:
        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": "ghp_inherited_secret"}, clear=False),
            mock.patch.object(session, "_load_mcp_env", return_value={}),
        ):
            _, secrets = session._mcp_env(pqm.MCP_DIR)
            self.assertEqual(secrets.get("GH_TOKEN"), "ghp_inherited_secret")
            scrubbed = session._scrub("fatal: auth failed for ghp_inherited_secret", secrets)
            self.assertEqual(scrubbed, "fatal: auth failed for [REDACTED]")


class SessionStateAndWorktreeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.root = self.base / "repo"
        self.worktrees = self.root / ".claude/worktrees"
        self.wt_a = self.worktrees / "feat-a"
        self.wt_b = self.worktrees / "feat-b"
        for d in (self.root, self.wt_a, self.wt_b):
            d.mkdir(parents=True)
        self.state = session.SessionState(lambda: pqm.REPO_ROOT, lambda: pqm.WORKTREES_DIR)
        self._patches = [
            mock.patch.object(pqm, "REPO_ROOT", self.root),
            mock.patch.object(pqm, "WORKTREES_DIR", self.worktrees),
            mock.patch.object(pqm, "_STATE", self.state),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_in_memory_active_worktree_is_thread_safe_and_isolated_per_instance(self) -> None:
        pqm._set_active_repo_root(self.wt_a)
        valid_roots = {self.wt_a, self.wt_b}
        seen_invalid: list[Path] = []

        def writer() -> None:
            for i in range(40):
                pqm._set_active_repo_root(self.wt_a if i % 2 == 0 else self.wt_b)

        def reader() -> None:
            for _ in range(80):
                got = pqm._active_repo_root()
                if got not in valid_roots:
                    seen_invalid.append(got)

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(writer), pool.submit(reader), pool.submit(reader)]
            for f in futs:
                f.result()

        self.assertEqual(seen_invalid, [])

        # A fresh SessionState (new chat/server process) starts at REPO_ROOT and gets fresh rules
        other = session.SessionState(lambda: pqm.REPO_ROOT, lambda: pqm.WORKTREES_DIR)
        self.assertEqual(other.active_repo_root(), self.root)
        self.assertTrue(self.state.claim_context_digest("d1"))
        self.assertFalse(self.state.claim_context_digest("d1"))
        self.assertTrue(other.claim_context_digest("d1"))
        self.state.reset_sent_rules()
        self.assertTrue(self.state.claim_context_digest("d1"))

    def test_worktree_override_isolates_shell_without_mutating_active_root(self) -> None:
        (self.root / "f.txt").write_text("main-content\n", encoding="utf-8")
        (self.wt_a / "f.txt").write_text("wt-a-content\n", encoding="utf-8")
        (self.wt_b / "f.txt").write_text("wt-b-content\n", encoding="utf-8")
        pqm._set_active_repo_root(self.wt_a)

        with (
            mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            mock.patch.object(shell_runner, "_sandbox_enabled", return_value=False),
        ):
            out_b = pqm.shell("cat f.txt", worktree="feat-b")
            self.assertIn("wt-b-content", out_b)
            self.assertEqual(pqm._active_repo_root(), self.wt_a)

            out_main = pqm.shell("cat f.txt", worktree="main")
            self.assertIn("main-content", out_main)

            out_abs = pqm.shell("cat f.txt", worktree=str(self.wt_b))
            self.assertIn("wt-b-content", out_abs)

        with self.assertRaises(ValueError):
            pqm._resolve_party_quest_root("does-not-exist")
        with self.assertRaises(ValueError):
            pqm._resolve_git_root("mcp-bridge", worktree="feat-a")


if __name__ == "__main__":
    unittest.main()
