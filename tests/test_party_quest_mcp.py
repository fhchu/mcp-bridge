"""Unit tests for party_quest_mcp.py (runnable via pytest or python -m unittest)."""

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
        self.assertIn("STAGED_IMAGE=", res[0].text)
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

        # Open stacked PR -> runs gh pr create hook with --base and passes -- before remote
        with (
            mock.patch.object(pqm, "_open_pr_base_api", return_value="feat/parent"),
            mock.patch.object(pqm, "_run_before_bash_hook", return_value=(True, "")) as hook_mock,
            mock.patch.object(pqm, "_run", return_value="exit_code=0\nok") as run_mock,
        ):
            out = pqm.git_push(remote="origin", branch="feat/x")
        self.assertIn("exit_code=0", out)
        self.assertIn("gh pr create --head feat/x --base feat/parent", hook_mock.call_args.args[0])
        self.assertEqual(run_mock.call_args.args[0], ["git", "push", "-u", "--", "origin", "feat/x"])

        # No open PR -> skips before-bash.py (documented) and pushes
        with (
            mock.patch.object(pqm, "_open_pr_base_api", return_value=""),
            mock.patch.object(pqm, "_run_before_bash_hook") as hook_mock,
            mock.patch.object(pqm, "_run", return_value="exit_code=0\nok"),
        ):
            pqm.git_push(remote="origin", branch="feat/x")
        hook_mock.assert_not_called()

        # Unknown PR status (None) -> falls back to git push before-bash.py check
        with (
            mock.patch.object(pqm, "_open_pr_base_api", return_value=None),
            mock.patch.object(pqm, "_run_before_bash_hook", return_value=(False, "Blocked")) as hook_mock,
            mock.patch.object(pqm, "_run") as run_mock,
        ):
            out = pqm.git_push(remote="origin", branch="feat/x")
        self.assertEqual(out, "Blocked")
        hook_mock.assert_called_once()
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
            mock.patch.object(pqm, "_run_before_bash_hook", return_value=(True, "")),
            mock.patch.object(subprocess, "run", return_value=clean_status),
            mock.patch.object(pqm, "_run", return_value="exit_code=128\nfatal: index.lock") as run_mock,
        ):
            out = pqm.git_commit("msg", repo="party-quest")
        self.assertIn("Refused: git add failed", out)
        # Should not have called git commit after git add failed
        self.assertEqual(run_mock.call_count, 1)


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
        self.state = pqm.SessionState()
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
        tid_a, is_new_a = pqm._get_turn_id(root=self.wt_a)
        tid_b, is_new_b = pqm._get_turn_id(root=self.wt_b)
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
            mock.patch.object(pqm.time, "time", return_value=now),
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


class ViewPrsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "repo"
        self.root.mkdir(parents=True)
        self._patches = [
            mock.patch.object(pqm, "REPO_ROOT", self.root),
            mock.patch.object(pqm, "WORKTREES_DIR", self.root / ".claude/worktrees"),
            mock.patch.object(pqm, "_active_repo_root", return_value=self.root),
            mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            mock.patch.object(pqm, "_github_repo_slug", return_value="owner/party-quest"),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_view_prs_lists_open_prs_and_normalizes_head(self) -> None:
        sample = [
            {
                "number": 42,
                "state": "open",
                "draft": True,
                "title": "Add lobby chat",
                "head": {"ref": "feat/lobby-chat"},
                "base": {"ref": "main"},
                "user": {"login": "felicity"},
                "updated_at": "2026-12-13T10:00:00Z",
                "html_url": "https://example.com/pull/42",
            }
        ]
        with mock.patch.object(pqm, "_github_api_get", return_value=(True, sample)) as api_mock:
            out = pqm.view_prs(state="open", head="feat/lobby-chat", base="main", limit=10)
        api_mock.assert_called_once_with(
            self.root,
            "pulls",
            params={"state": "open", "per_page": 10, "base": "main", "head": "owner:feat/lobby-chat"},
        )
        self.assertIn("#42 (open [draft]) Add lobby chat", out)
        self.assertIn("feat/lobby-chat -> main | by @felicity", out)

    def test_view_prs_detail_with_files_comments_and_diff(self) -> None:
        pr_obj = {
            "number": 7,
            "state": "closed",
            "merged_at": "2026-12-12T12:00:00Z",
            "draft": False,
            "title": "Fix relay reconnect",
            "body": "Handles transient disconnects.",
            "head": {"ref": "fix/reconnect", "sha": "abcdef1234567890"},
            "base": {"ref": "main"},
            "user": {"login": "alice"},
            "labels": [{"name": "bug"}],
            "mergeable_state": "clean",
            "additions": 12,
            "deletions": 3,
            "changed_files": 1,
            "created_at": "2026-12-11T00:00:00Z",
            "updated_at": "2026-12-12T12:00:00Z",
            "html_url": "https://example.com/pull/7",
        }
        def fake_get(_cwd, endpoint, *, params=None, accept="application/vnd.github+json", **_kwargs):
            if endpoint == "pulls/7" and accept == "application/vnd.github.v3.diff":
                return True, "diff --git a/relay/main.go b/relay/main.go\n+retry()\n"
            table = {
                "pulls/7": (True, pr_obj),
                "pulls/7/files": (
                    True,
                    [{"filename": "relay/main.go", "status": "modified", "additions": 12, "deletions": 3}],
                ),
                "pulls/7/reviews": (
                    True,
                    [{"user": {"login": "bob"}, "state": "APPROVED", "body": "LGTM", "submitted_at": "2026-12-12T11:00:00Z"}],
                ),
                "pulls/7/comments": (
                    True,
                    [{"user": {"login": "bob"}, "path": "relay/main.go", "line": 42, "body": "Nice catch", "created_at": "2026-12-12T10:30:00Z"}],
                ),
                "issues/7/comments": (
                    True,
                    [{"user": {"login": "alice"}, "body": "Ready for review", "created_at": "2026-12-11T01:00:00Z"}],
                ),
                "commits/abcdef1234567890/check-runs": (
                    True,
                    {"check_runs": [{"name": "ci / tests", "status": "completed", "conclusion": "success", "output": {"title": "All 42 passed"}}]},
                ),
            }
            return table[endpoint]

        with mock.patch.object(pqm, "_github_api_get", side_effect=fake_get) as api_mock:
            out = pqm.view_prs(number=7, include_files=True, include_comments=True, include_diff=True)
        self.assertEqual(api_mock.call_count, 7)
        self.assertIn("PR #7: Fix relay reconnect", out)
        self.assertIn("State: merged", out)
        self.assertIn("Labels: bug", out)
        self.assertIn("relay/main.go (modified, +12/-3)", out)
        self.assertIn("[Review: APPROVED] @bob", out)
        self.assertIn("[Inline relay/main.go:42] @bob", out)
        self.assertIn("[Comment] @alice", out)
        self.assertIn("== CI Checks ==", out)
        self.assertIn("ci / tests: completed/success — All 42 passed", out)
        self.assertIn("+retry()", out)

    def test_view_prs_validates_args_and_handles_missing_token(self) -> None:
        with self.assertRaises(ValueError):
            pqm.view_prs(number=-1)
        with self.assertRaises(ValueError):
            pqm.view_prs(limit=0)
        with self.assertRaises(ValueError):
            pqm.view_prs(limit=101)
        with mock.patch.object(pqm, "_mcp_env", return_value=({}, {})):
            out = pqm.view_prs()
        self.assertIn("GH_TOKEN is not configured", out)


class GitHubRestToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "repo"
        self.root.mkdir(parents=True)
        self._patches = [
            mock.patch.object(pqm, "REPO_ROOT", self.root),
            mock.patch.object(pqm, "WORKTREES_DIR", self.root / ".claude/worktrees"),
            mock.patch.object(pqm, "_active_repo_root", return_value=self.root),
            mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            mock.patch.object(pqm, "_github_repo_slug", return_value="owner/party-quest"),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_github_token_supports_gh_token_and_github_token(self) -> None:
        self.assertEqual(pqm._github_token({"GH_TOKEN": "a", "GITHUB_TOKEN": "b"}), "a")
        self.assertEqual(pqm._github_token({"GITHUB_TOKEN": "b"}), "b")
        self.assertEqual(pqm._github_token({}), "")

    def test_create_pr_uses_rest_api_only_and_never_falls_back_to_gh_cli(self) -> None:
        with (
            mock.patch.object(pqm, "_current_branch", return_value="feat/rest-only"),
            mock.patch.object(pqm, "_run_ui_shots_hook", return_value=(True, "")),
            mock.patch.object(pqm, "_run_before_bash_hook", return_value=(True, "")),
            mock.patch.object(pqm, "_mcp_env", return_value=({}, {})),
            mock.patch.object(pqm, "_run") as run_mock,
        ):
            out = pqm.create_pr(title="Test PR", body="Body", base="main")
        self.assertIn("GH_TOKEN is not configured", out)
        run_mock.assert_not_called()

        with (
            mock.patch.object(pqm, "_current_branch", return_value="feat/rest-only"),
            mock.patch.object(pqm, "_run_ui_shots_hook", return_value=(True, "")),
            mock.patch.object(pqm, "_run_before_bash_hook", return_value=(True, "")),
            mock.patch.object(
                pqm,
                "_github_api_request",
                return_value=(True, {"html_url": "https://example.com/pull/99"}),
            ) as req_mock,
            mock.patch.object(pqm, "_run") as run_mock,
        ):
            out = pqm.create_pr(title="Test PR", body="Body", base="main", draft=True)
        self.assertEqual(out, "exit_code=0\nhttps://example.com/pull/99")
        req_mock.assert_called_once_with(
            self.root,
            "POST",
            "pulls",
            payload={
                "title": "Test PR",
                "body": "Body",
                "head": "feat/rest-only",
                "base": "main",
                "draft": True,
            },
            timeout=30,
        )
        run_mock.assert_not_called()

    def test_stack_link_creates_new_stack_bottom_to_top_via_rest(self) -> None:
        def fake_get(cwd, endpoint, *, params=None, **kwargs):
            if endpoint == "pulls":
                head = (params or {}).get("head", "")
                if head == "owner:feat/top":
                    return True, [{"number": 103, "base": {"ref": "feat/mid"}}]
                if head == "owner:feat/mid":
                    return True, [{"number": 102, "base": {"ref": "feat/base"}}]
                if head == "owner:feat/base":
                    return True, [{"number": 101, "base": {"ref": "main"}}]
            if endpoint == "stacks":
                return True, []
            raise AssertionError(f"Unexpected GET {endpoint} {params}")

        with (
            mock.patch.object(pqm, "_github_api_get", side_effect=fake_get),
            mock.patch.object(
                pqm, "_github_api_request", return_value=(True, {"number": 7})
            ) as req_mock,
            mock.patch.object(pqm, "_run") as run_mock,
        ):
            out = pqm.stack_link(top_branch="feat/top")

        self.assertEqual(out, "exit_code=0\nLinked stack #7 with PRs #101 #102 #103 (bottom to top).")
        req_mock.assert_called_once_with(
            self.root,
            "POST",
            "stacks",
            payload={"pull_requests": [101, 102, 103]},
            api_version=pqm.GITHUB_STACKS_API_VERSION,
            timeout=30,
        )
        run_mock.assert_not_called()

    def test_stack_link_appends_to_existing_stack_and_is_idempotent(self) -> None:
        def fake_get_with_existing(existing_prs):
            def _get(cwd, endpoint, *, params=None, **kwargs):
                if endpoint == "pulls":
                    head = (params or {}).get("head", "")
                    if head == "owner:feat/top":
                        return True, [{"number": 103, "base": {"ref": "feat/mid"}}]
                    if head == "owner:feat/mid":
                        return True, [{"number": 102, "base": {"ref": "feat/base"}}]
                    if head == "owner:feat/base":
                        return True, [{"number": 101, "base": {"ref": "main"}}]
                if endpoint == "stacks":
                    return True, [{"number": 7, "pull_requests": [{"number": n} for n in existing_prs]}]
                raise AssertionError(f"Unexpected GET {endpoint} {params}")

            return _get

        # Appends PR #103 onto existing stack #7 ([101, 102])
        with (
            mock.patch.object(pqm, "_github_api_get", side_effect=fake_get_with_existing([101, 102])),
            mock.patch.object(
                pqm, "_github_api_request", return_value=(True, {"number": 7})
            ) as req_mock,
        ):
            out = pqm.stack_link(top_branch="feat/top")
        self.assertIn("Appended PRs #103 to stack #7", out)
        req_mock.assert_called_once_with(
            self.root,
            "POST",
            "stacks/7/add",
            payload={"pull_requests": [103]},
            api_version=pqm.GITHUB_STACKS_API_VERSION,
            timeout=30,
        )

        # Already linked -> idempotent no-op
        with (
            mock.patch.object(
                pqm, "_github_api_get", side_effect=fake_get_with_existing([101, 102, 103])
            ),
            mock.patch.object(pqm, "_github_api_request") as req_mock,
        ):
            out = pqm.stack_link(top_branch="feat/top")
        self.assertEqual(
            out, "exit_code=0\nStack #7 already links PRs #101 #102 #103 (bottom to top)."
        )
        req_mock.assert_not_called()

    def test_stack_link_errors_on_single_pr_missing_pr_and_cycle(self) -> None:
        # Single PR based on main
        with mock.patch.object(
            pqm, "_github_api_get", return_value=(True, [{"number": 101, "base": {"ref": "main"}}])
        ):
            out = pqm.stack_link(top_branch="feat/solo")
        self.assertIn("no stack to link", out)

        # Missing open PR
        with mock.patch.object(pqm, "_github_api_get", return_value=(True, [])):
            out = pqm.stack_link(top_branch="feat/missing")
        self.assertIn("feat/missing has no open PR", out)

        # Cycle detection
        def fake_cycle(cwd, endpoint, *, params=None, **kwargs):
            head = (params or {}).get("head", "")
            if head == "owner:feat/a":
                return True, [{"number": 1, "base": {"ref": "feat/b"}}]
            return True, [{"number": 2, "base": {"ref": "feat/a"}}]

        with mock.patch.object(pqm, "_github_api_get", side_effect=fake_cycle):
            out = pqm.stack_link(top_branch="feat/a")
        self.assertIn("Cycle detected", out)


class ConditionalRuleInjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "repo"
        (self.root / ".agents/rules").mkdir(parents=True)
        (self.root / ".agents/rules/workflow.md").write_text(
            "---\ntrigger: always_on\n---\n# Always On\n", encoding="utf-8"
        )
        (self.root / ".agents/rules/tests.md").write_text(
            '---\ntrigger: model_decision\ndescription: "Test rules"\npaths:\n  - "game/tests/**"\n  - "**/*_test.go"\n---\n# Test Rules Body\n',
            encoding="utf-8",
        )
        (self.root / ".agents/rules/ui.md").write_text(
            '---\ntrigger: model_decision\ndescription: "UI rules"\npaths:\n  - "game/client/**"\n  - "**/*.tscn"\n---\n# UI Rules Body\n',
            encoding="utf-8",
        )
        self.state = pqm.SessionState()
        self._patches = [
            mock.patch.object(pqm, "REPO_ROOT", self.root),
            mock.patch.object(pqm, "WORKTREES_DIR", self.root / ".claude/worktrees"),
            mock.patch.object(pqm, "_active_repo_root", return_value=self.root),
            mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            mock.patch.object(pqm, "_log_turn_event"),
            mock.patch.object(pqm, "_STATE", self.state),
            mock.patch.dict(os.environ, {"MCP_IN_MEMORY_STATE": "1"}, clear=False),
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

    def test_auto_injects_matching_rules_once_per_session(self) -> None:
        test_file = self.root / "game/tests/foo_test.gd"
        test_file.parent.mkdir(parents=True)
        test_file.write_text("extends GdUnitTestSuite\n", encoding="utf-8")

        first = pqm.read_file("game/tests/foo_test.gd")
        self.assertIn("<party_quest_conditional_rules>", first)
        self.assertIn("# Test Rules Body", first)
        self.assertNotIn("# UI Rules Body", first)
        self.assertNotIn("# Always On", first)

        # Second read of a matching test file should not re-inject the same rule
        second = pqm.read_file("game/tests/foo_test.gd")
        self.assertNotIn("<party_quest_conditional_rules>", second)

        # Writing a matching UI file injects ui.md
        ui_out = pqm.write_file("game/client/hud.tscn", "[gd_scene]\n")
        self.assertIn("<party_quest_conditional_rules>", ui_out)
        self.assertIn("# UI Rules Body", ui_out)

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
            s1 = pqm.SessionState()
            self.assertTrue(s1.claim_context_digest("ctx-hash-1"))
            self.assertFalse(s1.claim_context_digest("ctx-hash-1"))
            self.assertTrue(s1.claim_conditional_rule(".agents/rules/tests.md", "rule-hash-1"))

            # A fresh SessionState (simulating a new per-turn process) sees persisted digests
            s2 = pqm.SessionState()
            self.assertFalse(s2.claim_context_digest("ctx-hash-1"))
            self.assertFalse(s2.claim_conditional_rule(".agents/rules/tests.md", "rule-hash-1"))
            # Updating the rule content hash causes re-injection
            self.assertTrue(s2.claim_conditional_rule(".agents/rules/tests.md", "rule-hash-2"))


class EditDiagnosticsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "repo"
        self.root.mkdir(parents=True)
        self.state = pqm.SessionState()
        self._patches = [
            mock.patch.object(pqm, "REPO_ROOT", self.root),
            mock.patch.object(pqm, "WORKTREES_DIR", self.root / ".claude/worktrees"),
            mock.patch.object(pqm, "_active_repo_root", return_value=self.root),
            mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            mock.patch.object(pqm, "_log_turn_event"),
            mock.patch.object(pqm, "_STATE", self.state),
            mock.patch.dict(os.environ, {"MCP_IN_MEMORY_STATE": "1"}, clear=False),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_python_diagnostics_report_syntax_error_and_stay_silent_when_clean(self) -> None:
        bad = pqm.write_file("broken.py", "def f(:\n    pass\n")
        self.assertIn("[diagnostics: py_compile failed", bad)

        good = pqm.edit_file("broken.py", "def f(:", "def f():")
        self.assertNotIn("[diagnostics:", good)

    def test_gdscript_and_go_diagnostics_invoke_expected_commands(self) -> None:
        gd_path = self.root / "game/client/foo.gd"
        gd_path.parent.mkdir(parents=True)
        gd_path.write_text("extends Node\n", encoding="utf-8")

        fake_gdstyle_fail = types.SimpleNamespace(returncode=1, stdout="foo.gd:1: bad style", stderr="")
        fake_godot_parse_err = types.SimpleNamespace(
            returncode=0,
            stdout='SCRIPT ERROR: Parse Error: Cannot return a value of type "String" as "int".',
            stderr="",
        )
        with (
            mock.patch.object(
                pqm.shutil,
                "which",
                side_effect=lambda name, **_: f"/usr/local/bin/{name}" if name in ("gdstyle", "godot") else None,
            ),
            mock.patch.object(
                subprocess, "run", side_effect=[fake_gdstyle_fail, fake_godot_parse_err]
            ) as run_mock,
        ):
            diag = pqm._run_edit_diagnostics(gd_path, self.root)
        self.assertIn("[diagnostics: gdstyle failed (exit 1)]", diag)
        self.assertIn("foo.gd:1: bad style", diag)
        self.assertIn("[diagnostics: godot --check-only failed (exit 0)]", diag)
        self.assertIn("SCRIPT ERROR: Parse Error", diag)
        self.assertEqual(
            run_mock.call_args_list[0].args[0],
            ["gdstyle", "check", "--no-color", "--max-warnings", "0", "client/foo.gd"],
        )
        self.assertEqual(
            run_mock.call_args_list[1].args[0],
            ["godot", "--headless", "--path", ".", "--check-only", "--script", "res://client/foo.gd"],
        )

        go_path = self.root / "relay/internal/net/conn.go"
        go_path.parent.mkdir(parents=True)
        go_path.write_text("package net\n", encoding="utf-8")
        with (
            mock.patch.object(pqm.shutil, "which", return_value="/usr/local/bin/go"),
            mock.patch.object(subprocess, "run", return_value=fake_gdstyle_fail) as run_mock,
        ):
            diag_go = pqm._run_edit_diagnostics(go_path, self.root)
        self.assertIn("[diagnostics: go vet (relay) failed (exit 1)]", diag_go)
        self.assertEqual(run_mock.call_args.args[0], ["go", "vet", "./internal/net"])


class ShellToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "repo"
        self.root.mkdir(parents=True)
        (self.root / "sub").mkdir()
        self._patches = [
            mock.patch.object(pqm, "REPO_ROOT", self.root),
            mock.patch.object(pqm, "WORKTREES_DIR", self.root / ".claude/worktrees"),
            mock.patch.object(pqm, "_active_repo_root", return_value=self.root),
            mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            mock.patch.object(pqm, "_run_before_bash_hook", return_value=(True, "")),
            mock.patch.object(pqm, "_log_turn_event"),
            mock.patch.object(pqm, "_sandbox_enabled", return_value=False),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        with pqm._SHELL_JOBS_LOCK:
            jobs = list(pqm._SHELL_JOBS.values())
            pqm._SHELL_JOBS.clear()
        for job in jobs:
            if not job.done_event.is_set():
                job.kill()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_shell_runs_command_strips_secrets_and_validates_cwd(self) -> None:
        with mock.patch.dict(os.environ, {"GH_TOKEN": "ghp_secret_value"}, clear=False):
            out = pqm.shell("echo hi && echo token=$GH_TOKEN", cwd="sub")
        self.assertIn("exit_code=0", out)
        self.assertIn("hi", out)
        self.assertIn("token=", out)
        self.assertNotIn("ghp_secret_value", out)

        with self.assertRaisesRegex(ValueError, "cwd escapes repo root"):
            pqm.shell("pwd", cwd="..")

    def test_shell_enforces_before_bash_hook_and_logs_ui_gallery(self) -> None:
        with mock.patch.object(pqm, "_run_before_bash_hook", return_value=(False, "Denied by hook")):
            out = pqm.shell("git commit -m test")
        self.assertEqual(out, "Denied by hook")

        with mock.patch.object(pqm, "_log_turn_event") as log_mock:
            out = pqm.shell("true # ui-gallery.sh")
        self.assertIn("exit_code=0", out)
        log_mock.assert_called_once_with("shell", "true # ui-gallery.sh", root=self.root)

    def test_shell_background_poll_and_kill(self) -> None:
        started = pqm.shell("sleep 0.2 && echo done_bg", background=True)
        self.assertIn("status=running", started)
        m = pqm.re.search(r"job_id=([0-9a-f]+)", started)
        self.assertIsNotNone(m)
        jid = m.group(1)
        finished = pqm.shell_job(jid, action="poll", wait_seconds=5)
        self.assertIn("exit_code=0", finished)
        self.assertIn("done_bg", finished)

        long_started = pqm.shell("sleep 30", background=True)
        m2 = pqm.re.search(r"job_id=([0-9a-f]+)", long_started)
        self.assertIsNotNone(m2)
        killed = pqm.shell_job(m2.group(1), action="kill")
        self.assertIn("status=killed", killed)

    def test_sandbox_profile_blocks_secrets_writes_and_outbound_net(self) -> None:
        profile = pqm._build_sandbox_profile(self.root, "party-quest")
        self.assertIn("(deny network-outbound (remote ip))", profile)
        self.assertIn('(allow network-outbound (remote ip "localhost:*"))', profile)
        self.assertIn("(deny file-write*)", profile)
        self.assertIn(f'(allow file-write* (subpath "{self.root}"))', profile)
        self.assertIn(".ssh", profile)
        self.assertIn(".env", profile)

    def test_sandbox_exec_live_enforcement_on_macos(self) -> None:
        if pqm.sys.platform != "darwin" or not os.path.isfile("/usr/bin/sandbox-exec"):
            self.skipTest("macOS sandbox-exec not available")
        probe = subprocess.run(
            ["/usr/bin/sandbox-exec", "-p", "(version 1) (allow default)", "/usr/bin/true"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if probe.returncode != 0:
            # Inside an already-sandboxed host (e.g. Gemini desktop), macOS rejects nested sandbox_apply
            with mock.patch.object(pqm, "_SANDBOX_AVAILABLE", None):
                self.assertFalse(pqm._sandbox_enabled())
            self.skipTest(f"Nested sandbox-exec not permitted in host sandbox: {probe.stderr.strip()}")

        profile = pqm._build_sandbox_profile(self.root, "party-quest")
        # Writing inside active repo root succeeds
        ok_proc = subprocess.run(
            ["/usr/bin/sandbox-exec", "-p", profile, "/bin/bash", "-lc", f"echo hi > {pqm.shlex.quote(str(self.root / 'ok.txt'))}"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)
        self.assertEqual((self.root / "ok.txt").read_text(encoding="utf-8").strip(), "hi")

        # Writing outside active repo root / tmp / caches fails
        outside = Path.home() / ".mcp_bridge_sandbox_should_not_exist"
        bad_write = subprocess.run(
            ["/usr/bin/sandbox-exec", "-p", profile, "/bin/bash", "-lc", f"touch {pqm.shlex.quote(str(outside))}"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(bad_write.returncode, 0)
        self.assertFalse(outside.exists())

        # Reading mcp-bridge/.env (if present) is denied
        env_file = pqm.MCP_DIR / ".env"
        if env_file.is_file():
            bad_read = subprocess.run(
                ["/usr/bin/sandbox-exec", "-p", profile, "/bin/cat", str(env_file)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertNotEqual(bad_read.returncode, 0)

    def test_shell_strips_ansi_escape_codes(self) -> None:
        out = pqm.shell(r"printf '\033[38;2;34;139;34mPASSED\033[0m\n'")
        self.assertIn("exit_code=0", out)
        self.assertIn("PASSED", out)
        self.assertNotIn("\x1b[", out)

    def test_trimmed_tool_surface(self) -> None:
        for removed in ("list_files", "search_code", "git_status", "git_diff", "run_tests"):
            self.assertFalse(hasattr(pqm, removed), f"{removed} should be trimmed")
        for kept in ("worktree", "read_file", "write_file", "edit_file", "shell", "shell_job",
                     "git_commit", "git_push", "create_pr", "update_pr", "view_prs", "stack_link", "review"):
            self.assertTrue(hasattr(pqm, kept), f"{kept} should exist")

    def test_shell_blocks_review_py_and_agy(self) -> None:
        out_rev = pqm.shell("python3 .agents/bin/review.py /tmp/wt feat origin/main")
        self.assertIn("Blocked: Do not invoke .agents/bin/review.py or agy", out_rev)
        self.assertIn("review(action='context'", out_rev)

        out_agy = pqm.shell("FOO=1 agy chat --prompt hi")
        self.assertIn("Blocked: Do not invoke .agents/bin/review.py or agy", out_agy)

    def test_shell_runs_ui_shots_hook_on_commit_and_pr_create_and_resets_turn_id(self) -> None:
        with mock.patch.object(pqm, "_run_ui_shots_hook", return_value=(False, "Blocked by UI shots")) as ui_mock:
            out = pqm.shell("git commit -m 'msg'")
        self.assertEqual(out, "Blocked by UI shots")
        ui_mock.assert_called_once()

        with mock.patch.object(pqm, "_run_ui_shots_hook", return_value=(False, "Blocked PR by UI shots")) as ui_mock:
            out_pr = pqm.shell("gh pr create --title x --body y")
        self.assertEqual(out_pr, "Blocked PR by UI shots")
        ui_mock.assert_called_once()

        # When UI shots passes with a latch bypass warning, surface it and reset turn_id on exit 0
        with (
            mock.patch.object(pqm, "_run_ui_shots_hook", return_value=(True, "WARNING: UI latch bypassed")),
            mock.patch.object(pqm, "_reset_turn_id") as reset_mock,
        ):
            # Use a fake `git` in PATH that succeeds for `git commit`
            fake_bin = self.root / "fake_bin"
            fake_bin.mkdir()
            fake_git = fake_bin / "git"
            fake_git.write_text("#!/bin/sh\necho committed\nexit 0\n", encoding="utf-8")
            fake_git.chmod(0o755)
            out_ok = pqm.shell(f"PATH={pqm.shlex.quote(str(fake_bin))}:$PATH git commit -m ok")
        self.assertIn("WARNING: UI latch bypassed", out_ok)
        self.assertIn("exit_code=0", out_ok)
        reset_mock.assert_called_once_with(root=self.root)


class ParityFixesTests(unittest.TestCase):
    def test_sent_rules_only_persists_with_explicit_mcp_session_id(self) -> None:
        # Without MCP_SESSION_ID (ppid fallback), two SessionState instances must NOT share sent_rules.json
        with mock.patch.dict(os.environ, {"MCP_IN_MEMORY_STATE": "0"}, clear=False):
            os.environ.pop("MCP_SESSION_ID", None)
            s1 = pqm.SessionState()
            s2 = pqm.SessionState()
            self.assertFalse(s1._persist_sent_rules())
            self.assertTrue(s1.claim_context_digest("d1"))
            self.assertFalse(s1.claim_context_digest("d1"))
            # Fresh process (s2) in same ppid still receives rules!
            self.assertTrue(s2.claim_context_digest("d1"))
            self.assertTrue(s1.claim_conditional_rule(".agents/rules/ui.md", "h1"))
            self.assertTrue(s2.claim_conditional_rule(".agents/rules/ui.md", "h1"))

        # With explicit MCP_SESSION_ID, sent_rules.json persists across instances and resets cleanly
        sid = f"test-persist-{pqm.uuid.uuid4().hex[:8]}"
        with mock.patch.dict(os.environ, {"MCP_IN_MEMORY_STATE": "0", "MCP_SESSION_ID": sid}, clear=False):
            s1 = pqm.SessionState()
            s2 = pqm.SessionState()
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

    def test_ui_shots_latch_bypass_surfaces_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            turns_dir = Path(td) / "turns"
            (root / ".agents/hooks").mkdir(parents=True)
            turns_dir.mkdir(parents=True)
            hook = root / ".agents/hooks/ui-shots-on-stop.py"
            hook.write_text("#!/usr/bin/env python3\nimport json\nprint(json.dumps({'decision': 'stop'}))\n", encoding="utf-8")
            sid = "mcp-latch123"
            log_path = turns_dir / f"{sid}.jsonl"
            log_path.write_text(
                "\n".join([
                    pqm.json.dumps({"start": 1.0, "prompt": "t"}),
                    pqm.json.dumps({"tool": "edit", "path": f"{root}/game/client/ui/hud.gd"}),
                    pqm.json.dumps({"kept_going": True}),
                ]) + "\n",
                encoding="utf-8",
            )
            fake_cfg = types.SimpleNamespace(TURNS_DIR=str(turns_dir))
            with (
                mock.patch.object(pqm._STATE, "peek_turn_id", return_value=sid),
                mock.patch.object(pqm, "_load_hooks_config", return_value=fake_cfg),
            ):
                ok, note = pqm._run_ui_shots_hook(root=root)
            self.assertTrue(ok)
            self.assertIn("WARNING: UI screenshot gate", note)
            self.assertIn("retry latch", note)

            # Once ui-gallery.sh + contact_sheet.png read are logged after the edit, no warning
            with log_path.open("a", encoding="utf-8") as f:
                f.write(pqm.json.dumps({"tool": "shell", "command": "./ui-gallery.sh"}) + "\n")
                f.write(pqm.json.dumps({"tool": "read", "path": f"{root}/game/build/ui_gallery/contact_sheet.png"}) + "\n")
            with (
                mock.patch.object(pqm._STATE, "peek_turn_id", return_value=sid),
                mock.patch.object(pqm, "_load_hooks_config", return_value=fake_cfg),
            ):
                ok2, note2 = pqm._run_ui_shots_hook(root=root)
            self.assertTrue(ok2)
            self.assertEqual(note2, "")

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

                with (
                    mock.patch.object(pqm, "_open_pr_base_api", return_value="feat/parent"),
                    mock.patch.object(pqm, "_run_before_bash_hook", return_value=(False, "Need review")) as hook_mock,
                ):
                    out_pr = pqm.shell("git push origin feat/child")
                self.assertEqual(out_pr, "Need review")
                self.assertIn("gh pr create --head feat/child --base feat/parent", hook_mock.call_args.args[0])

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
        # Compound keywords, subshells, braces, time
        self.assertTrue(pqm._shell_invokes_git_commit("if true; then git commit -m 'ok'; fi"))
        self.assertTrue(pqm._shell_invokes_git_commit("time git commit -m 'ok'"))
        self.assertIsNotNone(pqm._shell_invokes_blocked_review("./.agents/bin/review.py"))
        # Benign git inspection of review.py is allowed
        self.assertIsNone(pqm._shell_invokes_blocked_review("git diff .agents/bin/review.py"))
        self.assertIsNone(pqm._shell_invokes_blocked_review("git log -p .agents/bin/review.py"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            with mock.patch.object(pqm, "_current_branch", return_value="feat/demo"):
                # git push origin HEAD resolves to current feature branch
                self.assertEqual(pqm._shell_git_push_targets("git push -u origin HEAD", root), ["feat/demo"])
                # --repo flag must not hide refspec
                self.assertEqual(pqm._shell_git_push_targets("git push --repo origin main", root), ["main"])
                self.assertEqual(pqm._shell_git_push_targets("git push --repo=origin main", root), ["main"])
                # Subshell and brace grouping
                self.assertEqual(pqm._shell_git_push_targets("(cd . && git push origin main)", root), ["main"])
                self.assertEqual(pqm._shell_git_push_targets("{ git push origin main; }", root), ["main"])
            self.assertEqual(pqm._shell_git_push_has_bulk_flag("git push --all"), "--all")
            self.assertEqual(pqm._shell_git_push_has_bulk_flag("git push --mirror origin"), "--mirror")

    def test_shell_git_push_skips_redundant_before_bash_and_blocks_bulk_flags(self) -> None:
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

                # No open PR (pr_base == ""): before-bash.py should NOT be called at all
                with (
                    mock.patch.object(pqm, "_open_pr_base_api", return_value=""),
                    mock.patch.object(pqm, "_run_before_bash_hook") as hook_mock,
                ):
                    out_ok = pqm.shell(f"PATH={pqm.shlex.quote(str(fake_bin))}:$PATH git push origin feat/x")
                self.assertIn("exit_code=0", out_ok)
                hook_mock.assert_not_called()

                # Open PR (pr_base == "main"): before-bash.py called ONCE with synthetic gh pr create
                with (
                    mock.patch.object(pqm, "_open_pr_base_api", return_value="main"),
                    mock.patch.object(pqm, "_run_before_bash_hook", return_value=(True, "")) as hook_mock,
                ):
                    out_pr = pqm.shell(f"PATH={pqm.shlex.quote(str(fake_bin))}:$PATH git push origin feat/x")
                self.assertIn("exit_code=0", out_pr)
                hook_mock.assert_called_once()
                self.assertIn("gh pr create --head feat/x --base main", hook_mock.call_args.args[0])

    def test_shell_ui_edit_logging_and_ui_hook_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ui_dir = root / "game/client/ui"
            ui_dir.mkdir(parents=True)
            hud = ui_dir / "hud.gd"
            hud.write_text("extends Control\n", encoding="utf-8")
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_sandbox_enabled", return_value=False),
                mock.patch.object(pqm, "_run_before_bash_hook", return_value=(True, "")),
                mock.patch.object(pqm, "_log_turn_event") as log_mock,
            ):
                out = pqm.shell("echo '# edit' >> game/client/ui/hud.gd")
            self.assertIn("exit_code=0", out)
            log_mock.assert_called_once_with("edit", str(hud), root=root)

            # Fail-closed on non-zero exit / invalid JSON from ui-shots-on-stop.py
            hooks_dir = root / ".agents/hooks"
            hooks_dir.mkdir(parents=True)
            bad_hook = hooks_dir / "ui-shots-on-stop.py"
            bad_hook.write_text("#!/usr/bin/env python3\nimport sys\nprint('boom', file=sys.stderr)\nsys.exit(1)\n", encoding="utf-8")
            with mock.patch.object(pqm._STATE, "peek_turn_id", return_value="mcp-crash1"):
                ok, reason = pqm._run_ui_shots_hook(root=root)
            self.assertFalse(ok)
            self.assertIn("ui-shots-on-stop.py exited 1", reason)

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
                mock.patch.object(pqm, "_run_before_bash_hook", return_value=(True, "")) as hook_mock,
                mock.patch.object(pqm, "_github_api_request", return_value=(True, pr_meta)) as api_mock,
                mock.patch.object(pqm, "_github_graphql_request", return_value=(True, {"data": {}})) as gql_mock,
            ):
                out = pqm.update_pr(number=42, title="New title", base="main", draft=False)
            self.assertIn("exit_code=0", out)
            self.assertIn("Updated PR #42", out)
            self.assertIn("https://github.com/o/r/pull/42", out)
            ui_mock.assert_called_once()
            hook_mock.assert_called_once()
            self.assertIn("gh pr create --head feat/x --base main", hook_mock.call_args.args[0])
            api_mock.assert_called_once()
            self.assertEqual(api_mock.call_args.args[1], "PATCH")
            self.assertEqual(api_mock.call_args.kwargs["payload"], {"title": "New title", "base": "main"})
            gql_mock.assert_called_once()
            self.assertIn("markPullRequestReadyForReview", gql_mock.call_args.args[1])

    def test_shell_mcp_bridge_commit_runs_tests_gate(self) -> None:
        with (
            mock.patch.object(pqm, "_run_mcp_bridge_tests", return_value=(False, "Refused: mcp-bridge tests failed:\nboom")) as tests_mock,
        ):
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
            # Marking draft ready is refused when UI shots gate fails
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

            # Retargeting base on a non-draft PR runs review gate against the new base
            open_pr = {**draft_pr, "draft": False}
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_github_api_get", return_value=(True, open_pr)),
                mock.patch.object(pqm, "_run_before_bash_hook", return_value=(False, "Review new base")) as hook_mock,
                mock.patch.object(pqm, "_github_api_request") as patch_mock,
            ):
                out_base = pqm.update_pr(number=7, base="feat/parent")
            self.assertEqual(out_base, "Review new base")
            self.assertIn("gh pr create --head feat/ui --base feat/parent", hook_mock.call_args.args[0])
            patch_mock.assert_not_called()

    def test_cross_worktree_paths_route_to_owning_worktree_and_block_git(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td).resolve() / "repo"
            wt = repo / ".claude/worktrees/feat-a"
            (wt / ".git").mkdir(parents=True)
            (wt / ".git/HEAD").write_text("ref: refs/heads/feat-a\n", encoding="utf-8")
            (wt / ".agents/hooks").mkdir(parents=True)
            (wt / ".agents/hooks/before-bash.py").write_text("# hook\n", encoding="utf-8")
            ui_file = wt / "game/client/ui/panel.gd"
            ui_file.parent.mkdir(parents=True)
            ui_file.write_text("extends Control\n", encoding="utf-8")
            with (
                mock.patch.object(pqm, "REPO_ROOT", repo),
                mock.patch.object(pqm, "WORKTREES_DIR", repo / ".claude/worktrees"),
                mock.patch.object(pqm, "_active_repo_root", return_value=repo),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_run_edit_diagnostics", return_value="") as diag_mock,
                mock.patch.object(pqm, "_log_turn_event") as log_mock,
            ):
                with self.assertRaisesRegex(ValueError, "Access blocked for .git"):
                    pqm._safe_path(".claude/worktrees/feat-a/.git/HEAD", root=repo)
                with self.assertRaisesRegex(ValueError, "Cannot overwrite a root directory"):
                    pqm._safe_path(".claude/worktrees/feat-a", for_write=True, root=repo)
                pqm.edit_file(".claude/worktrees/feat-a/game/client/ui/panel.gd", "Control", "Panel")
            log_mock.assert_called_once_with("edit", str(ui_file), root=wt)
            diag_mock.assert_called_once_with(ui_file, wt)

    def test_shell_job_poll_does_not_drop_job_on_completion_race(self) -> None:
        fake_job = types.SimpleNamespace(
            job_id="race123",
            done_event=pqm.threading.Event(),
            killed=False,
            exit_code=None,
            started_at=pqm.time.time(),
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

    def test_staged_images_use_unique_hash_and_cleanup_stale(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            img_dir = root / "staged_imgs"
            a = root / "dir_a/contact_sheet.png"
            b = root / "dir_b/contact_sheet.png"
            a.parent.mkdir(parents=True)
            b.parent.mkdir(parents=True)
            a.write_bytes(b"\x89PNG\r\n\x1a\naaa")
            b.write_bytes(b"\x89PNG\r\n\x1a\nbbb")

            with (
                mock.patch.object(pqm, "REPO_ROOT", root),
                mock.patch.object(pqm, "WORKTREES_DIR", root / ".claude/worktrees"),
                mock.patch.object(pqm, "_active_repo_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_log_turn_event"),
                mock.patch.object(pqm, "STAGED_IMAGES_DIR", img_dir),
            ):
                res_a = pqm.read_file("dir_a/contact_sheet.png")
                res_b = pqm.read_file("dir_b/contact_sheet.png")

            line_a = [ln for ln in res_a[0].text.splitlines() if ln.startswith("STAGED_IMAGE=")][0]
            line_b = [ln for ln in res_b[0].text.splitlines() if ln.startswith("STAGED_IMAGE=")][0]
            path_a = Path(line_a.split("=", 1)[1])
            path_b = Path(line_b.split("=", 1)[1])
            self.assertNotEqual(path_a, path_b)
            self.assertEqual(path_a.read_bytes(), b"\x89PNG\r\n\x1a\naaa")
            self.assertEqual(path_b.read_bytes(), b"\x89PNG\r\n\x1a\nbbb")

            # Make path_a stale and verify cleanup removes only path_a
            old_ts = time.time() - 7200
            os.utime(path_a, (old_ts, old_ts))
            removed = pqm._cleanup_stale_staged_images(img_dir, ttl_seconds=3600)
            self.assertEqual(removed, 1)
            self.assertFalse(path_a.exists())
            self.assertTrue(path_b.exists())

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
            mock.patch.object(pqm, "_load_mcp_env", return_value={}),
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
                # Deliberately do NOT set done_event to simulate timeout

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
                mock.patch.object(pqm, "_run_before_bash_hook", return_value=(True, "")),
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

    def test_read_file_caps_oversized_single_line_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            f = root / "minified.js"
            f.write_text("a" * 5000, encoding="utf-8")
            with (
                mock.patch.object(pqm, "REPO_ROOT", root),
                mock.patch.object(pqm, "WORKTREES_DIR", root / ".claude/worktrees"),
                mock.patch.object(pqm, "_active_repo_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_log_turn_event"),
                mock.patch.object(pqm, "MAX_READ_OUTPUT_CHARS", 500),
            ):
                out = pqm.read_file("minified.js")
            self.assertLessEqual(len(out), 500)
            self.assertIn("...[truncated]...", out)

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

                with (
                    mock.patch.object(pqm, "_open_pr_base_api", return_value="main") as pr_mock,
                    mock.patch.object(pqm, "_run_before_bash_hook", return_value=(False, "Need review")) as hook_mock,
                ):
                    out_pr = pqm.git_push(branch="refs/heads/feat-pr")
                self.assertEqual(out_pr, "Need review")
                pr_mock.assert_called_once_with(root, "feat-pr")
                self.assertIn("gh pr create --head feat-pr --base main", hook_mock.call_args.args[0])

    def test_shell_refused_command_does_not_burn_ui_shots_latch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_sandbox_enabled", return_value=False),
                mock.patch.object(pqm, "_run_before_bash_hook", return_value=(False, "Denied by before-bash")),
                mock.patch.object(pqm, "_run_ui_shots_hook") as ui_mock,
            ):
                out = pqm.shell("git commit -m 'fix'")
            self.assertEqual(out, "Denied by before-bash")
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
                    pqm._safe_path(str(nested_wt / ".git/config"))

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

    def test_pass2_hook_order_empty_commit_dir_write_broken_rule_and_stack_ref(self) -> None:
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

            # 2. before-bash.py runs before ui-shots-on-stop.py in git_commit, create_pr, update_pr
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_resolve_party_quest_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_current_branch", return_value="feat/x"),
                mock.patch.object(pqm, "_run_before_bash_hook", return_value=(False, "Denied")),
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

            # 4. write_file on a directory raises ValueError
            sub_dir = root / "subdir"
            sub_dir.mkdir()
            with (
                mock.patch.object(pqm, "REPO_ROOT", root),
                mock.patch.object(pqm, "WORKTREES_DIR", root / ".claude/worktrees"),
                mock.patch.object(pqm, "_active_repo_root", return_value=root),
            ):
                with self.assertRaisesRegex(ValueError, "Path is a directory"):
                    pqm.write_file("subdir", "hello")

            # 5. stack_link strips refs/heads/ prefix
            with (
                mock.patch.object(pqm, "_resolve_party_quest_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_link_pr_stack_api", return_value="exit_code=0\nLinked") as link_mock,
            ):
                pqm.stack_link(top_branch="refs/heads/feat-2")
            link_mock.assert_called_once_with(root, "feat-2")

    def test_shell_ui_snapshot_ignores_clean_git_sync_but_logs_dirty_edits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui_file = root / "game/client/ui/touch_joystick.gd"
            ui_file.parent.mkdir(parents=True)
            ui_file.write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
            subprocess.run(["git", "add", "."], cwd=root, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True)
            subprocess.run(["git", "checkout", "-q", "-b", "feat"], cwd=root, check=True)
            subprocess.run(["git", "checkout", "-q", "main"], cwd=root, check=True)
            ui_file.write_text("v2 from main\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-q", "-am", "main ui change"], cwd=root, check=True)
            subprocess.run(["git", "checkout", "-q", "feat"], cwd=root, check=True)

            # 1. Clean git rebase bringing in main's UI change must NOT log a UI edit.
            snap_before = pqm._snapshot_ui_files(root)
            proc = subprocess.Popen(
                ["git", "rebase", "main"],
                cwd=root,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            with mock.patch.object(pqm, "_log_turn_event") as log_mock:
                job = pqm._ShellJob(
                    job_id="j1",
                    command="git rebase main",
                    cwd=root,
                    repo="party-quest",
                    root=root,
                    worktree="",
                    proc=proc,
                    secrets={},
                    ui_snapshot_before=snap_before,
                )
                self.assertTrue(job.done_event.wait(timeout=10))
            log_mock.assert_not_called()

            # 2. A genuine working-tree edit via shell MUST still log a UI edit.
            snap_before2 = pqm._snapshot_ui_files(root)
            proc2 = subprocess.Popen(
                ["/bin/sh", "-c", "echo 'local edit' >> game/client/ui/touch_joystick.gd"],
                cwd=root,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            with mock.patch.object(pqm, "_log_turn_event") as log_mock2:
                job2 = pqm._ShellJob(
                    job_id="j2",
                    command="echo 'local edit' >> game/client/ui/touch_joystick.gd",
                    cwd=root,
                    repo="party-quest",
                    root=root,
                    worktree="",
                    proc=proc2,
                    secrets={},
                    ui_snapshot_before=snap_before2,
                )
                self.assertTrue(job2.done_event.wait(timeout=10))
            log_mock2.assert_called_once_with("edit", str(ui_file), root=root)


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

            # Set old_sha mtime before ClosedEvent, new_sha after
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
                mock.patch.object(pqm, "_github_repo_slug", return_value="owner/repo"),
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
                mock.patch.object(pqm, "_run_before_bash_hook", return_value=(True, "")),
                mock.patch.object(pqm, "_run_ui_shots_hook", return_value=(True, "")) as ui_mock,
            ):
                out = pqm.update_pr(number=7, draft=False)
            self.assertIn("Updated PR #7", out)
            ui_mock.assert_called_once_with(root=wt)

    def test_prepend_context_for_uses_effective_root_on_cross_worktree_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            wt = (root / ".claude/worktrees/feat-x").resolve()
            wt.mkdir(parents=True)
            with (
                mock.patch.object(pqm, "_active_repo_root", return_value=root),
                mock.patch.object(pqm, "_load_matching_conditional_rules", return_value=""),
                mock.patch.object(pqm, "_maybe_prepend_context", return_value="ok") as ctx_mock,
            ):
                pqm._prepend_context_for("body", wt, "", touched_path=wt / "README.md")
            ctx_mock.assert_called_once_with("body", root=wt)


class SandboxErgonomicsTests(unittest.TestCase):
    def test_git_push_force_with_lease_and_protections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Feature branch on party-quest with force_with_lease=True passes --force-with-lease
            # and still runs the open-PR review gate.
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_current_branch", return_value="feat-branch"),
                mock.patch.object(pqm, "_open_pr_base_api", return_value="main"),
                mock.patch.object(pqm, "_drop_stale_review_records"),
                mock.patch.object(pqm, "_run_before_bash_hook", return_value=(True, "")) as hook_mock,
                mock.patch.object(pqm, "_run", return_value="exit_code=0\nforced") as run_mock,
                mock.patch.object(pqm, "_prepend_context_for", side_effect=lambda s, *_, **__: s),
            ):
                out = pqm.git_push(force_with_lease=True)
            self.assertIn("exit_code=0", out)
            hook_mock.assert_called_once()
            run_mock.assert_called_once_with(
                ["git", "push", "-u", "--force-with-lease", "--", "origin", "feat-branch"],
                cwd=root,
                timeout=60,
            )

            # mcp-bridge refuses force_with_lease on main, allows on feature branch.
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_current_branch", return_value="main"),
                mock.patch.object(pqm, "_run") as run_mock2,
            ):
                res = pqm.git_push(repo="mcp-bridge", force_with_lease=True)
            self.assertIn("Refused: cannot force-push 'main'", res)
            run_mock2.assert_not_called()

            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_current_branch", return_value="feat-mcp"),
                mock.patch.object(pqm, "_run", return_value="exit_code=0\nok") as run_mock3,
            ):
                res2 = pqm.git_push(repo="mcp-bridge", force_with_lease=True)
            self.assertIn("exit_code=0", res2)
            run_mock3.assert_called_once_with(
                ["git", "push", "--force-with-lease", "--", "origin", "feat-mcp"],
                cwd=pqm.MCP_DIR,
                timeout=60,
            )

    def test_git_fetch_command_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (
                mock.patch.object(pqm, "_resolve_git_root", return_value=root),
                mock.patch.object(pqm, "_run", return_value="exit_code=0\nfetched") as run_mock,
                mock.patch.object(pqm, "_prepend_context_for", side_effect=lambda s, *_, **__: s),
            ):
                out = pqm.git_fetch(remote="origin", ref="main", prune=True)
            self.assertIn("fetched", out)
            run_mock.assert_called_once_with(
                ["git", "fetch", "--prune", "--", "origin", "main"],
                cwd=root,
                timeout=60,
            )

            with mock.patch.object(pqm, "_resolve_git_root", return_value=root):
                with self.assertRaises(ValueError):
                    pqm.git_fetch(remote="-bad")
                with self.assertRaises(ValueError):
                    pqm.git_fetch(ref="--upload-pack=evil")

    def test_resolve_staged_images_dir_respects_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"MCP_IMAGE_STAGE_DIR": tmp}):
                self.assertEqual(pqm._resolve_staged_images_dir(), Path(tmp).resolve())
            with mock.patch.dict(os.environ, {"MCP_IMAGE_STAGE_DIR": ""}):
                self.assertEqual(
                    pqm._resolve_staged_images_dir(),
                    Path(tempfile.gettempdir()) / "party_quest_mcp_images",
                )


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

    def test_edit_diagnostics_checks_shebang_on_extensionless_githooks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            githooks = root / ".githooks"
            githooks.mkdir(parents=True)
            bad_py = githooks / "pre-push"
            bad_py.write_text("#!/usr/bin/env python3\ndef broken(:\n", encoding="utf-8")
            diag = pqm._run_edit_diagnostics(bad_py, root)
            self.assertIn("py_compile failed", diag)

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
