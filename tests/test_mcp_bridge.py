"""Unit tests for mcp_bridge.py (single-tool MCP surface, repo/worktree/cwd resolution, job lifecycle)."""

import os
import subprocess
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import gui_runner
import hooks
import mcp_bridge as mb
import session


class McpBridgeCoreTests(unittest.TestCase):
    def test_single_tool_surface(self) -> None:
        registered = {t.name for t in mb.mcp._tool_manager.list_tools()}
        self.assertEqual(registered, {"shell"})
        self.assertEqual(mb.mcp.name, "mcp-bridge")
        for removed in ("git", "worktree", "pr", "review"):
            self.assertFalse(hasattr(mb, removed), f"{removed} should not be on mcp_bridge")

    def test_shell_action_validation(self) -> None:
        with self.assertRaisesRegex(ValueError, "command must be non-empty"):
            mb.shell(command="   ")
        with self.assertRaisesRegex(ValueError, "Invalid shell action"):
            mb.shell(action="nope")  # type: ignore[arg-type]

    def test_multiline_shell_blocks_agy_only(self) -> None:
        self.assertIsNotNone(mb._shell_invokes_agy("echo hi\nagy chat"))
        self.assertIsNotNone(mb._shell_invokes_agy("env agy -p hi"))
        self.assertIsNone(mb._shell_invokes_agy("git diff agy"))
        self.assertIsNone(mb._shell_invokes_agy("echo agy"))

    def test_resolve_shell_cwd_allows_parent_and_rejects_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            sub = base / "repo"
            sub.mkdir()
            self.assertEqual(mb._resolve_shell_cwd(sub, ""), sub)
            self.assertEqual(mb._resolve_shell_cwd(sub, ".."), base)
            self.assertEqual(mb._resolve_shell_cwd(sub, str(base)), base)
            with self.assertRaisesRegex(ValueError, "cwd directory not found"):
                mb._resolve_shell_cwd(sub, "does-not-exist")

    def test_shell_poll_does_not_drop_job_on_completion_race(self) -> None:
        fake_job = types.SimpleNamespace(
            job_id="race123",
            done_event=threading.Event(),
            killed=False,
            exit_code=None,
            started_at=time.time(),
            raw_output=lambda: "partial",
        )
        with gui_runner._SHELL_JOBS_LOCK:
            gui_runner._SHELL_JOBS["race123"] = fake_job
        try:
            def flip_done_after_format(job):
                res = ("status=running\njob_id=race123", False)
                job.done_event.set()
                return res

            with mock.patch.object(gui_runner, "_format_shell_result", side_effect=flip_done_after_format):
                out = mb.shell(action="poll", job_id="race123", wait_seconds=0)
            self.assertIn("status=running", out)
            with gui_runner._SHELL_JOBS_LOCK:
                self.assertIn("race123", gui_runner._SHELL_JOBS)
        finally:
            with gui_runner._SHELL_JOBS_LOCK:
                gui_runner._SHELL_JOBS.pop("race123", None)

    def test_shell_kill_keeps_job_if_not_done_and_cleanup_kills_active(self) -> None:
        class _StubJob:
            def __init__(self) -> None:
                self.done_event = threading.Event()
                self.killed = False
                self.kill_calls = 0

            def kill(self) -> None:
                self.kill_calls += 1
                self.killed = True

        stub = _StubJob()
        with gui_runner._SHELL_JOBS_LOCK:
            gui_runner._SHELL_JOBS["stub_kill"] = stub
        try:
            with mock.patch.object(gui_runner, "_format_shell_result", return_value=("status=running\njob_id=stub_kill", False)):
                out = mb.shell(action="kill", job_id="stub_kill")
            self.assertIn("status=running", out)
            with gui_runner._SHELL_JOBS_LOCK:
                self.assertIn("stub_kill", gui_runner._SHELL_JOBS)
            gui_runner._cleanup_shell_jobs()
            self.assertEqual(stub.kill_calls, 2)
            with gui_runner._SHELL_JOBS_LOCK:
                self.assertNotIn("stub_kill", gui_runner._SHELL_JOBS)
        finally:
            with gui_runner._SHELL_JOBS_LOCK:
                gui_runner._SHELL_JOBS.pop("stub_kill", None)

    def test_repo_rules_injected_once_per_turn_per_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            root = base / "repo"
            other_repo = base / "other-repo"
            (root / ".agents").mkdir(parents=True)
            (root / ".agents/AGENTS.md").write_text("# Rules\nRead docs first.\n", encoding="utf-8")
            (other_repo / ".agents").mkdir(parents=True)
            (other_repo / ".agents/AGENTS.md").write_text("# Other Repo\nOther rules.\n", encoding="utf-8")
            ss_cache = base / "ss-cache.json"

            token = "rules_test_token"
            server = gui_runner.GuiRunnerServer((gui_runner.DEFAULT_GUI_RUNNER_HOST, 0), token=token, mcp_dir=base)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                with (
                    mock.patch.object(mb, "REPO_ROOT", root),
                    mock.patch.object(mb, "_SENT_RULE_DIGESTS", set()),
                    mock.patch.object(hooks, "_SESSION_START_CACHE_FILE", ss_cache),
                    mock.patch.object(gui_runner, "_gui_runner_token", return_value=token),
                    mock.patch.object(gui_runner, "_gui_runner_port", return_value=port),
                ):
                    out1 = mb.shell("echo hi")
                    self.assertIn("<repo_rules", out1)
                    self.assertIn("Read docs first.", out1)

                    out2 = mb.shell("echo again")
                    self.assertNotIn("<repo_rules", out2)

                    out_other = mb.shell("echo other", repo=str(other_repo))
                    self.assertIn("Other rules.", out_other)
            finally:
                server.shutdown()
                server.server_close()

    def test_owning_worktree_root_and_resolve_worktree_subdirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            wt_dir = root / ".worktrees"
            nested_wt = (wt_dir / "feat/sub").resolve()
            (nested_wt / ".git").mkdir(parents=True)
            (nested_wt / ".git/config").write_text("[core]\n", encoding="utf-8")
            sub = nested_wt / "game"
            sub.mkdir()
            self.assertEqual(mb._owning_worktree_root(root, sub), nested_wt)
            self.assertEqual(mb._resolve_worktree(root, str(sub)), nested_wt)
            with self.assertRaises(ValueError):
                mb._resolve_worktree(root, str(wt_dir))

    def test_resolve_root_and_default_repo_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            gh_dir = base / "GitHub"
            other_repo = gh_dir / "example.dev"
            other_repo.mkdir(parents=True)
            subprocess.run(["git", "init"], cwd=other_repo, stdin=subprocess.DEVNULL, check=True, capture_output=True)
            non_git = base / "scratch"
            non_git.mkdir()

            with (
                mock.patch.object(mb, "REPO_ROOT", other_repo),
                mock.patch.object(mb, "REPOS_SEARCH_DIRS", [gh_dir, base]),
            ):
                self.assertEqual(mb._resolve_root(""), other_repo)
                self.assertEqual(mb._resolve_root("example.dev"), other_repo)
                self.assertEqual(mb._resolve_root(str(other_repo)), other_repo)
                self.assertEqual(mb._resolve_root(str(non_git)), non_git)
                with self.assertRaisesRegex(ValueError, "Repository 'nonexistent' not found"):
                    mb._resolve_root("nonexistent")

            mcp_dir = base / "mcp"
            mcp_dir.mkdir()
            custom = (mcp_dir / "my-proj").resolve()
            custom.mkdir()
            override = (mcp_dir / "env-proj").resolve()
            override.mkdir()
            with (
                mock.patch.object(mb, "MCP_DIR", mcp_dir),
                mock.patch.dict(os.environ, {}, clear=False),
            ):
                os.environ.pop("REPO_ROOT", None)
                self.assertEqual(mb._default_repo_root(), (Path.home() / "Documents").resolve())
                (mcp_dir / ".env").write_text(f"GUI_RUNNER_TOKEN=tok\nREPO_ROOT={custom}\n", encoding="utf-8")
                self.assertEqual(mb._default_repo_root(), custom)
                _, secrets = session._mcp_env(mcp_dir)
                self.assertNotIn("REPO_ROOT", secrets)
                self.assertEqual(secrets.get("GUI_RUNNER_TOKEN"), "tok")
                os.environ["REPO_ROOT"] = str(override)
                self.assertEqual(mb._default_repo_root(), override)


if __name__ == "__main__":
    unittest.main()
