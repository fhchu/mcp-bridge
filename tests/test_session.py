"""Unit tests for session.py (session state, env scrubbing, worktree isolation) (runnable via pytest or python -m unittest)."""

import base64
import concurrent.futures
import json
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
import party_quest_mcp as pqm
import session
import shell_runner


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
            mock.patch.object(session, "_load_mcp_env", return_value={}),
        ):
            _, secrets = pqm._mcp_env()
            self.assertEqual(secrets.get("GH_TOKEN"), "ghp_inherited_secret")
            scrubbed = pqm._scrub("fatal: auth failed for ghp_inherited_secret", secrets)
            self.assertEqual(scrubbed, "fatal: auth failed for [REDACTED]")

class SessionStateAndWorktreeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.root = self.base / "repo"
        self.worktrees = self.root / ".claude/worktrees"
        self.wt_a = self.worktrees / "feat-a"
        self.wt_b = self.worktrees / "feat-b"
        self.turns_dir = self.base / "turns"
        self.tmp_state_base = self.base / "tmp"
        for d in (self.root, self.wt_a, self.wt_b, self.turns_dir, self.tmp_state_base):
            d.mkdir(parents=True)
        self.state = pqm.SessionState(lambda: pqm.REPO_ROOT, lambda: pqm.WORKTREES_DIR)
        self._patches = [
            mock.patch.object(pqm, "REPO_ROOT", self.root),
            mock.patch.object(pqm, "WORKTREES_DIR", self.worktrees),
            mock.patch.object(pqm, "_STATE", self.state),
            mock.patch.dict(
                os.environ,
                {"MCP_SESSION_ID": "test-session", "MCP_IN_MEMORY_STATE": ""},
                clear=False,
            ),
            mock.patch.object(tempfile, "gettempdir", return_value=str(self.tmp_state_base)),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_parallel_log_turn_event_uses_single_turn_id_and_loses_no_events(self) -> None:
        fake_cfg = types.SimpleNamespace(TURNS_DIR=str(self.turns_dir))
        n = 16
        with mock.patch.object(pqm, "_load_hooks_config", return_value=fake_cfg):
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                futs = [
                    pool.submit(
                        pqm._log_turn_event,
                        "edit",
                        str(self.root / f"game/client/ui/panel_{i}.gd"),
                    )
                    for i in range(n)
                ]
                for f in futs:
                    f.result()

        jsonl_files = list(self.turns_dir.glob("*.jsonl"))
        self.assertEqual(len(jsonl_files), 1, f"Expected 1 turn log, got {jsonl_files}")
        lines = [json.loads(line) for line in jsonl_files[0].read_text(encoding="utf-8").splitlines()]
        # 1 header line + n event lines
        self.assertEqual(len(lines), n + 1)
        self.assertIn("start", lines[0])
        logged_paths = {entry["path"] for entry in lines[1:]}
        self.assertEqual(len(logged_paths), n)

    def test_atomic_active_worktree_writes_never_expose_partial_reads(self) -> None:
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
        leftover_tmps = list(self.state.state_dir().glob("*.tmp"))
        self.assertEqual(leftover_tmps, [])

    def test_worktree_override_isolates_file_ops_and_turn_ids(self) -> None:
        (self.root / "f.txt").write_text("main-content\n", encoding="utf-8")
        (self.wt_a / "f.txt").write_text("wt-a-content\n", encoding="utf-8")
        (self.wt_b / "f.txt").write_text("wt-b-content\n", encoding="utf-8")
        pqm._set_active_repo_root(self.wt_a)

        with mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s):
            # Explicit worktree override reads wt_b without changing active_root (wt_a)
            out_b = pqm.read_file("f.txt", worktree="feat-b")
            self.assertIn("wt-b-content", out_b)
            self.assertEqual(pqm._active_repo_root(), self.wt_a)

            # Explicit 'main' override reads REPO_ROOT
            out_main = pqm.read_file("f.txt", worktree="main")
            self.assertIn("main-content", out_main)

            # Explicit absolute worktree path works
            pqm.write_file("new.txt", "hello", worktree=str(self.wt_b))
            self.assertEqual((self.wt_b / "new.txt").read_text(encoding="utf-8"), "hello")
            self.assertFalse((self.wt_a / "new.txt").exists())

        # Invalid / missing worktree or worktree with repo='mcp-bridge' raises ValueError
        with self.assertRaises(ValueError):
            pqm._resolve_party_quest_root("does-not-exist")
        with self.assertRaises(ValueError):
            pqm._resolve_git_root("mcp-bridge", worktree="feat-a")

        # Turn IDs are isolated per root and peek_turn_id does not create one
        self.assertIsNone(self.state.peek_turn_id(root=self.wt_a))
        self.assertIsNone(self.state.peek_turn_id(root=self.wt_b))
        tid_a, is_new_a = pqm._STATE.get_turn_id(root=self.wt_a)
        tid_b, is_new_b = pqm._STATE.get_turn_id(root=self.wt_b)
        self.assertTrue(is_new_a)
        self.assertTrue(is_new_b)
        self.assertNotEqual(tid_a, tid_b)
        pqm._reset_turn_id(root=self.wt_a)
        self.assertIsNone(self.state.peek_turn_id(root=self.wt_a))
        self.assertEqual(self.state.peek_turn_id(root=self.wt_b), tid_b)

    def test_cleanup_stale_state_dirs_prunes_dead_and_expired_only(self) -> None:
        now = 1_700_000_000.0
        old_time = now - (10 * 24 * 60 * 60)
        recent_time = now - 60

        def make_dir(name: str, mtime: float) -> Path:
            d = self.tmp_state_base / name
            d.mkdir(parents=True, exist_ok=True)
            f = d / "active_worktree"
            f.write_text(str(self.root), encoding="utf-8")
            os.utime(f, (mtime, mtime))
            os.utime(d, (mtime, mtime))
            return d

        # Own state dir (even if old) must never be deleted
        own = make_dir(self.state.state_dir().name, old_time)
        dead_old = make_dir("party_quest_mcp_ppid-999999", old_time)
        dead_recent = make_dir("party_quest_mcp_ppid-999998", recent_time)
        alive_old = make_dir(f"party_quest_mcp_ppid-{os.getpid()}", old_time)
        named_old = make_dir("party_quest_mcp_old-session", old_time)
        named_recent = make_dir("party_quest_mcp_fresh-session", recent_time)

        def fake_pid_dead(pid: int) -> bool:
            return pid != os.getpid()

        with (
            mock.patch.object(session.time, "time", return_value=now),
            mock.patch.object(pqm, "_pid_is_dead", side_effect=fake_pid_dead),
        ):
            removed = pqm._cleanup_stale_state_dirs(base_dir=self.tmp_state_base)

        self.assertEqual(removed, 2)
        self.assertFalse(dead_old.exists())
        self.assertFalse(named_old.exists())
        self.assertTrue(own.exists())
        self.assertTrue(dead_recent.exists())
        self.assertTrue(alive_old.exists())
        self.assertTrue(named_recent.exists())

if __name__ == "__main__":
    unittest.main()
