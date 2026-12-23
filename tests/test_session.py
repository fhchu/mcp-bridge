"""Unit tests for session.py (git HTTPS auth env, secret scrubbing, stateless worktree resolution) (runnable via pytest or python -m unittest)."""

import base64
import concurrent.futures
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import gui_runner
import hooks
import mcp_bridge as mb
import session


class RefAndScrubTests(unittest.TestCase):
    def test_validate_ref_rejects_leading_hyphen_and_dotdot(self) -> None:
        self.assertEqual(session._validate_ref("feat/my-branch_1.0"), "feat/my-branch_1.0")
        for bad in ("", "   ", "-f", "--delete", "--exec=foo", "a..b", "bad ref"):
            with self.subTest(ref=bad):
                with self.assertRaises(ValueError):
                    session._validate_ref(bad)
        with self.assertRaises(ValueError):
            session._validate_ref("main", disallow_main=True)

    def test_parse_frontmatter(self) -> None:
        text = "---\ntrigger: always_on\ndescription: 'Test rule'\n---\n# Body\n"
        self.assertEqual(
            hooks._parse_frontmatter(text),
            {"trigger": "always_on", "description": "Test rule"},
        )
        self.assertEqual(hooks._parse_frontmatter("# No frontmatter"), {})

    def test_scrub_redacts_env_and_dotenv_secrets(self) -> None:
        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": "ghp_inherited_secret"}, clear=False),
            mock.patch.object(session, "_load_mcp_env", return_value={}),
        ):
            _, secrets = session._mcp_env(mb.MCP_DIR)
            self.assertEqual(secrets.get("GH_TOKEN"), "ghp_inherited_secret")
            scrubbed = session._scrub("fatal: auth failed for ghp_inherited_secret", secrets)
            self.assertEqual(scrubbed, "fatal: auth failed for [REDACTED]")

    def test_strip_ansi_collapses_cr_progress_and_osc(self) -> None:
        raw = "\x1b]0;Window Title\x07Downloading 10%\rDownloading 50%\rDownloading 100%\n\x1b[32mDone\x1b[0m"
        self.assertEqual(session._strip_ansi(raw), "Downloading 100%\nDone")

    def test_truncate_text_is_tail_biased(self) -> None:
        text = ("H" * 2000) + ("T" * 2000)
        out = session._truncate_text(text, 1000)
        self.assertLessEqual(len(out), 1000)
        self.assertIn("...[truncated]...", out)
        head_part, tail_part = out.split("\n...[truncated]...\n")
        self.assertGreater(len(tail_part), len(head_part) * 3)


class GitAuthAndStatelessWorktreeTests(unittest.TestCase):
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
        self._patches = [
            mock.patch.object(mb, "REPO_ROOT", self.root),
            mock.patch.object(gui_runner, "_gui_runner_token", return_value=""),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_git_auth_env_injects_extra_header_preserves_count_and_scrubs_b64(self) -> None:
        token = "ghp_test_token_12345"
        expected_b64 = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")

        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": token}, clear=True),
            mock.patch.object(session, "_load_mcp_env", return_value={}),
        ):
            env, secrets = session._git_auth_env(mb.MCP_DIR)
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["GIT_CONFIG_COUNT"], "1")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "http.https://github.com/.extraHeader")
        self.assertEqual(env["GIT_CONFIG_VALUE_0"], f"Authorization: Basic {expected_b64}")
        self.assertEqual(secrets["_GH_BASIC_AUTH_B64"], expected_b64)
        self.assertEqual(
            session._scrub(f"Authorization: Basic {expected_b64} ({token})", secrets),
            "Authorization: Basic [REDACTED] ([REDACTED])",
        )

        with (
            mock.patch.dict(
                os.environ,
                {"GH_TOKEN": token, "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "foo.bar"},
                clear=True,
            ),
            mock.patch.object(session, "_load_mcp_env", return_value={}),
        ):
            env2, _ = session._git_auth_env(mb.MCP_DIR)
        self.assertEqual(env2["GIT_CONFIG_COUNT"], "3")
        self.assertEqual(env2["GIT_CONFIG_KEY_0"], "foo.bar")
        self.assertEqual(env2["GIT_CONFIG_KEY_2"], "http.https://github.com/.extraHeader")

        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(session, "_load_mcp_env", return_value={}),
        ):
            env3, secrets3 = session._git_auth_env(mb.MCP_DIR)
        self.assertEqual(env3["GIT_TERMINAL_PROMPT"], "0")
        self.assertNotIn("GIT_CONFIG_COUNT", env3)
        self.assertNotIn("_GH_BASIC_AUTH_B64", secrets3)

    def test_in_turn_rule_digest_dedup_is_thread_safe(self) -> None:
        with mock.patch.object(mb, "_SENT_RULE_DIGESTS", set()):
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(lambda _: mb._claim_rule_digest("same-digest"), range(24)))
            self.assertEqual(results.count(True), 1)
            self.assertEqual(results.count(False), 23)
            self.assertTrue(mb._claim_rule_digest("other-digest"))

    def test_audit_log_writes_scrubbed_jsonl_and_respects_disable(self) -> None:
        log_path = self.base / "audit.jsonl"
        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": "ghp_secret999", "MCP_AUDIT_LOG": str(log_path)}, clear=False),
            mock.patch.object(session, "_load_mcp_env", return_value={}),
        ):
            session._append_audit_log(
                mb.MCP_DIR,
                tool="shell",
                action="run",
                repo=str(self.root),
                summary="echo ghp_secret999",
                rules_injected=True,
                ok=True,
            )
        records = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["summary"], "echo [REDACTED]")
        self.assertTrue(records[0]["rules_injected"])
        self.assertTrue(records[0]["ok"])

        with mock.patch.dict(os.environ, {"MCP_AUDIT_LOG": "off"}, clear=False):
            self.assertIsNone(session._audit_log_path(mb.MCP_DIR))

    def test_stateless_worktree_resolution_defaults_to_repo_root_and_accepts_overrides(self) -> None:
        (self.root / "f.txt").write_text("main-content\n", encoding="utf-8")
        (self.wt_a / "f.txt").write_text("wt-a-content\n", encoding="utf-8")
        (self.wt_b / "f.txt").write_text("wt-b-content\n", encoding="utf-8")

        self.assertEqual(mb._resolve_worktree(self.root, ""), self.root)
        self.assertEqual(mb._resolve_worktree(self.root, "main"), self.root)
        self.assertEqual(mb._resolve_worktree(self.root, "feat-a"), self.wt_a)
        self.assertEqual(mb._resolve_worktree(self.root, str(self.wt_b)), self.wt_b)
        with mock.patch.object(mb, "_registered_worktrees", return_value=[(self.external_wt, "feat-ext")]):
            self.assertEqual(mb._resolve_worktree(self.root, "feat-ext"), self.external_wt)

        with mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s):
            out_b = mb.shell("cat f.txt", worktree="feat-b")
            self.assertIn("wt-b-content", out_b)

            out_default = mb.shell("cat f.txt")
            self.assertIn("main-content", out_default)

            out_abs = mb.shell("cat f.txt", worktree=str(self.wt_a))
            self.assertIn("wt-a-content", out_abs)

        with self.assertRaises(ValueError):
            mb._resolve_worktree(self.root, "does-not-exist")
        with self.assertRaises(ValueError):
            mb._resolve_git_root("mcp-bridge", worktree="does-not-exist")


if __name__ == "__main__":
    unittest.main()
