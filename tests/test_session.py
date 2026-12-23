"""Unit tests for session.py (secret scrubbing, ANSI stripping, truncation, worktree resolution)."""

import concurrent.futures
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import hooks
import mcp_bridge as mb
import session


class TextAndScrubTests(unittest.TestCase):
    def test_parse_frontmatter(self) -> None:
        text = "---\ntrigger: always_on\ndescription: 'Test rule'\n---\n# Body\n"
        self.assertEqual(
            hooks._parse_frontmatter(text),
            {"trigger": "always_on", "description": "Test rule"},
        )
        self.assertEqual(hooks._parse_frontmatter("# No frontmatter"), {})

    def test_scrub_redacts_env_and_dotenv_secrets(self) -> None:
        with (
            mock.patch.dict(os.environ, {"GUI_RUNNER_TOKEN": "tok_inherited_secret"}, clear=False),
            mock.patch.object(session, "_load_mcp_env", return_value={}),
        ):
            _, secrets = session._mcp_env(mb.MCP_DIR)
            self.assertEqual(secrets.get("GUI_RUNNER_TOKEN"), "tok_inherited_secret")
            scrubbed = session._scrub("fatal: auth failed for tok_inherited_secret", secrets)
            self.assertEqual(scrubbed, "fatal: auth failed for [REDACTED]")

    def test_strip_ansi_collapses_cr_progress_and_osc(self) -> None:
        raw = "\x1b]0;Window Title\x07Downloading 10%\rDownloading 50%\rDownloading 100%\n\x1b[32mDone\x1b[0m"
        self.assertEqual(session._strip_ansi(raw), "Downloading 100%\nDone")

    def test_truncate_text_is_tail_biased_and_handles_small_limits(self) -> None:
        text = ("H" * 2000) + ("T" * 2000)
        out = session._truncate_text(text, 1000)
        self.assertLessEqual(len(out), 1000)
        self.assertIn("...[truncated]...", out)
        head_part, tail_part = out.split("\n...[truncated]...\n")
        self.assertGreater(len(tail_part), len(head_part) * 3)
        self.assertEqual(len(session._truncate_text(text, 10)), 10)
        self.assertEqual(session._truncate_text(text, 0), "")
        self.assertEqual(session._truncate_text("short", 100), "short")


class WorktreeAndRuleDedupTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.root = self.base / "repo"
        self.worktrees = self.root / ".worktrees"
        self.wt_a = self.worktrees / "feat-a"
        self.wt_b = self.worktrees / "feat-b"
        self.external_wt = self.base / "other-tool-worktrees/feat-ext"
        for d in (self.root, self.wt_a, self.wt_b, self.external_wt):
            d.mkdir(parents=True)
        for d in (self.wt_a, self.wt_b, self.external_wt):
            (d / ".git").write_text("gitdir: /dev/null\n", encoding="utf-8")
        self._patches = [mock.patch.object(mb, "REPO_ROOT", self.root)]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_in_turn_rule_digest_dedup_is_thread_safe(self) -> None:
        with mock.patch.object(mb, "_SENT_RULE_DIGESTS", set()):
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(lambda _: mb._claim_rule_digest("same-digest"), range(24)))
            self.assertEqual(results.count(True), 1)
            self.assertEqual(results.count(False), 23)
            self.assertTrue(mb._claim_rule_digest("other-digest"))

    def test_stateless_worktree_resolution_defaults_to_repo_root_and_accepts_overrides(self) -> None:
        self.assertEqual(mb._resolve_worktree(self.root, ""), self.root)
        self.assertEqual(mb._resolve_worktree(self.root, "main"), self.root)
        self.assertEqual(mb._resolve_worktree(self.root, "feat-a"), self.wt_a)
        self.assertEqual(mb._resolve_worktree(self.root, str(self.wt_b)), self.wt_b)
        with mock.patch.object(mb, "_registered_worktrees", return_value=[(self.external_wt, "feat-ext")]):
            self.assertEqual(mb._resolve_worktree(self.root, "feat-ext"), self.external_wt)

        with self.assertRaises(ValueError):
            mb._resolve_worktree(self.root, "does-not-exist")
        with self.assertRaises(ValueError):
            mb._resolve_root("mcp-bridge", worktree="does-not-exist")


if __name__ == "__main__":
    unittest.main()
