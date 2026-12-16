"""Unit tests for retired.py (opt-in file/image/diagnostics/UI-shots tools) (runnable via pytest or python -m unittest)."""

import base64
import concurrent.futures
import json
import os
import shlex
import subprocess
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from mcp.server.mcpserver import MCPServer

import party_quest_mcp as pqm
import retired


class RetiredRegistrationTests(unittest.TestCase):
    def test_is_enabled_defaults_false_and_opts_in_via_env(self) -> None:
        with mock.patch.dict(os.environ, {"MCP_ENABLE_RETIRED_TOOLS": ""}, clear=False):
            self.assertFalse(retired.is_enabled())
        with mock.patch.dict(os.environ, {"MCP_ENABLE_RETIRED_TOOLS": "0"}, clear=False):
            self.assertFalse(retired.is_enabled())
        with mock.patch.dict(os.environ, {"MCP_ENABLE_RETIRED_TOOLS": "1"}, clear=False):
            self.assertTrue(retired.is_enabled())

    def test_register_tools_adds_retired_file_tools(self) -> None:
        srv = MCPServer("test-retired")
        retired.register_tools(srv, pqm)
        names = {t.name for t in srv._tool_manager.list_tools()}
        self.assertEqual(names, {"read_file", "write_file", "edit_file"})

    def test_worktree_list_context_and_ui_shots_respect_retired_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / ".agents/hooks").mkdir(parents=True)
            (root / ".agents/AGENTS.md").write_text("# Agents\n", encoding="utf-8")
            bad_hook = root / ".agents/hooks/ui-shots-on-stop.py"
            bad_hook.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(1)\n", encoding="utf-8")

            with (
                mock.patch.dict(os.environ, {"MCP_ENABLE_RETIRED_TOOLS": ""}, clear=False),
                mock.patch.object(pqm, "REPO_ROOT", root),
                mock.patch.object(pqm, "_active_repo_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_sandbox_enabled", return_value=False),
                mock.patch.object(pqm, "_run", return_value="exit_code=0\n"),
                mock.patch.object(pqm._STATE, "peek_turn_id", return_value="mcp-123"),
            ):
                ok_off, msg_off = pqm._run_ui_shots_hook(root=root)
                self.assertTrue(ok_off)
                self.assertEqual(msg_off, "")
                list_off = pqm.worktree(action="list")
                self.assertNotIn("EXTRA_ROOT=", list_off)
                ctx_off = pqm._load_always_on_context(root)
                self.assertIn("client:view_file", ctx_off)
                self.assertNotIn("STAGED_IMAGE", ctx_off)

            with (
                mock.patch.dict(os.environ, {"MCP_ENABLE_RETIRED_TOOLS": "1"}, clear=False),
                mock.patch.object(pqm, "REPO_ROOT", root),
                mock.patch.object(pqm, "_active_repo_root", return_value=root),
                mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                mock.patch.object(pqm, "_sandbox_enabled", return_value=False),
                mock.patch.object(pqm, "_run", return_value="exit_code=0\n"),
                mock.patch.object(pqm._STATE, "peek_turn_id", return_value="mcp-123"),
            ):
                ok_on, msg_on = pqm._run_ui_shots_hook(root=root)
                self.assertFalse(ok_on)
                self.assertIn("ui-shots-on-stop.py exited 1", msg_on)
                list_on = pqm.worktree(action="list")
                self.assertIn("EXTRA_ROOT=", list_on)
                ctx_on = pqm._load_always_on_context(root)
                self.assertIn("STAGED_IMAGE", ctx_on)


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
            mock.patch.object(pqm, "_active_repo_root", return_value=self.root),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _safe_path(self, rel_path: str, *, for_write: bool = False, root: Path | None = None) -> Path:
        return retired._safe_path(
            rel_path,
            for_write=for_write,
            root=root or self.root,
            repo_root=self.root,
            extra_roots=[self.extra],
            check_blocked_path_fn=pqm._check_blocked_path,
            owning_party_quest_root_fn=pqm._owning_party_quest_root,
        )

    def test_allows_file_in_repo_and_extra_root(self) -> None:
        f1 = self.root / "src/app.py"
        self.assertEqual(self._safe_path("src/app.py"), f1)
        f2 = self.extra / "notes.txt"
        self.assertEqual(self._safe_path(str(f2)), f2)

    def test_blocks_escape_outside_allowed_roots(self) -> None:
        with self.assertRaisesRegex(ValueError, "escapes ALLOWED_ROOTS"):
            self._safe_path("../outside.txt")

    def test_blocks_git_env_and_key_files(self) -> None:
        for blocked in (".git/config", ".env", ".env.local", "sub/build.env", "cert.pem", "id.key"):
            with self.subTest(path=blocked):
                with self.assertRaises(ValueError):
                    self._safe_path(blocked)

    def test_blocks_root_overwrite(self) -> None:
        with self.assertRaisesRegex(ValueError, "Cannot overwrite a root directory"):
            self._safe_path(".", for_write=True)

    def test_blocks_git_config_inside_nested_slash_worktree(self) -> None:
        nested_wt = self.root / ".claude/worktrees/feat/sub"
        (nested_wt / ".git").mkdir(parents=True)
        (nested_wt / ".git/config").write_text("[core]\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            self._safe_path(str(nested_wt / ".git/config"))


class FileToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "repo"
        self.extra = Path(self._tmp.name).resolve() / "extra"
        self.worktrees = self.root / ".claude/worktrees"
        self.wt_a = self.worktrees / "feat-a"
        self.wt_b = self.worktrees / "feat-b"
        for d in (self.root, self.extra, self.wt_a, self.wt_b):
            d.mkdir(parents=True)
        self.state = pqm.SessionState(lambda: pqm.REPO_ROOT, lambda: pqm.WORKTREES_DIR)
        self._patches = [
            mock.patch.object(pqm, "REPO_ROOT", self.root),
            mock.patch.object(pqm, "WORKTREES_DIR", self.worktrees),
            mock.patch.object(pqm, "_STATE", self.state),
            mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            mock.patch.object(retired, "_extra_roots", return_value=[self.extra]),
            mock.patch.object(retired, "_log_turn_event"),
            mock.patch.dict(os.environ, {"MCP_IN_MEMORY_STATE": "1"}, clear=False),
        ]
        for p in self._patches:
            p.start()
        self.read_file, self.write_file, self.edit_file = retired.create_file_tools(pqm)

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_read_file_empty_and_out_of_range(self) -> None:
        (self.root / "empty.txt").write_text("", encoding="utf-8")
        self.assertEqual(self.read_file("empty.txt"), "# empty.txt (empty file, 0 lines)")

        (self.root / "short.txt").write_text("a\nb\n", encoding="utf-8")
        self.assertEqual(
            self.read_file("short.txt", start_line=10),
            "# short.txt (start_line 10 exceeds 2 lines)",
        )
        self.assertIn("1: a\n2: b", self.read_file("short.txt", start_line=1, end_line=10))

    def test_read_file_size_cap_and_single_line_output_cap(self) -> None:
        big = self.root / "big.txt"
        big.write_bytes(b"x" * 100)
        with mock.patch.object(retired, "MAX_READ_BYTES", 50):
            with self.assertRaisesRegex(ValueError, "exceeds 50 byte limit"):
                self.read_file("big.txt")

        minified = self.root / "minified.js"
        minified.write_text("a" * 5000, encoding="utf-8")
        with mock.patch.object(retired, "MAX_READ_OUTPUT_CHARS", 500):
            out = self.read_file("minified.js")
        self.assertLessEqual(len(out), 500)
        self.assertIn("...[truncated]...", out)

    def test_read_file_returns_image_content_and_logs_turn_event(self) -> None:
        png_bytes = b"\x89PNG\r\n\x1a\nfake"
        img_path = self.root / "game/build/ui_gallery/contact_sheet.png"
        img_path.parent.mkdir(parents=True)
        img_path.write_bytes(png_bytes)
        with (
            mock.patch.object(retired, "STAGED_IMAGES_DIR", self.root / "staged_imgs"),
            mock.patch.object(retired, "_log_turn_event") as log_mock,
        ):
            res = self.read_file("game/build/ui_gallery/contact_sheet.png")
        self.assertIsInstance(res, list)
        self.assertEqual(len(res), 2)
        self.assertEqual(res[0].type, "text")
        self.assertIn("STAGED_IMAGE=", res[0].text)
        self.assertEqual(res[1].type, "image")
        self.assertEqual(res[1].mime_type, "image/png")
        self.assertEqual(base64.b64decode(res[1].data), png_bytes)
        log_mock.assert_called_once()
        self.assertEqual(log_mock.call_args.args[:3], ("read", str(img_path), self.root))

    def test_staged_images_use_unique_hash_and_cleanup_stale(self) -> None:
        img_dir = self.root / "staged_imgs"
        a = self.root / "dir_a/contact_sheet.png"
        b = self.root / "dir_b/contact_sheet.png"
        a.parent.mkdir(parents=True)
        b.parent.mkdir(parents=True)
        a.write_bytes(b"\x89PNG\r\n\x1a\naaa")
        b.write_bytes(b"\x89PNG\r\n\x1a\nbbb")

        with mock.patch.object(retired, "STAGED_IMAGES_DIR", img_dir):
            res_a = self.read_file("dir_a/contact_sheet.png")
            res_b = self.read_file("dir_b/contact_sheet.png")

        line_a = [ln for ln in res_a[0].text.splitlines() if ln.startswith("STAGED_IMAGE=")][0]
        line_b = [ln for ln in res_b[0].text.splitlines() if ln.startswith("STAGED_IMAGE=")][0]
        path_a = Path(line_a.split("=", 1)[1])
        path_b = Path(line_b.split("=", 1)[1])
        self.assertNotEqual(path_a, path_b)
        self.assertEqual(path_a.read_bytes(), b"\x89PNG\r\n\x1a\naaa")
        self.assertEqual(path_b.read_bytes(), b"\x89PNG\r\n\x1a\nbbb")

        old_ts = time.time() - 7200
        os.utime(path_a, (old_ts, old_ts))
        removed = retired._cleanup_stale_staged_images(img_dir, ttl_seconds=3600)
        self.assertEqual(removed, 1)
        self.assertFalse(path_a.exists())
        self.assertTrue(path_b.exists())

    def test_resolve_staged_images_dir_respects_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"MCP_IMAGE_STAGE_DIR": tmp}):
                self.assertEqual(retired._resolve_staged_images_dir(), Path(tmp).resolve())
            with mock.patch.dict(os.environ, {"MCP_IMAGE_STAGE_DIR": ""}):
                self.assertEqual(
                    retired._resolve_staged_images_dir(),
                    Path(tempfile.gettempdir()) / "party_quest_mcp_images",
                )

    def test_write_file_reports_utf8_byte_length_and_rejects_directory(self) -> None:
        out = self.write_file("utf8.txt", "é")
        self.assertEqual(out, "Wrote 2 bytes to utf8.txt")

        sub_dir = self.root / "subdir"
        sub_dir.mkdir()
        with self.assertRaisesRegex(ValueError, "Path is a directory"):
            self.write_file("subdir", "hello")

    def test_edit_file_single_and_replace_all(self) -> None:
        (self.root / "a.txt").write_text("foo bar foo", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "matched 2 times"):
            self.edit_file("a.txt", "foo", "baz")
        out = self.edit_file("a.txt", "foo", "baz", replace_all=True)
        self.assertIn("2 replacement(s)", out)
        self.assertEqual((self.root / "a.txt").read_text(encoding="utf-8"), "baz bar baz")

    def test_worktree_override_isolates_file_ops(self) -> None:
        (self.root / "f.txt").write_text("main-content\n", encoding="utf-8")
        (self.wt_a / "f.txt").write_text("wt-a-content\n", encoding="utf-8")
        (self.wt_b / "f.txt").write_text("wt-b-content\n", encoding="utf-8")
        pqm._set_active_repo_root(self.wt_a)

        out_b = self.read_file("f.txt", worktree="feat-b")
        self.assertIn("wt-b-content", out_b)
        self.assertEqual(pqm._active_repo_root(), self.wt_a)

        out_main = self.read_file("f.txt", worktree="main")
        self.assertIn("main-content", out_main)

        self.write_file("new.txt", "hello", worktree=str(self.wt_b))
        self.assertEqual((self.wt_b / "new.txt").read_text(encoding="utf-8"), "hello")
        self.assertFalse((self.wt_a / "new.txt").exists())

    def test_cross_worktree_paths_route_to_owning_worktree_and_block_git(self) -> None:
        (self.wt_a / ".git").mkdir(parents=True)
        (self.wt_a / ".git/HEAD").write_text("ref: refs/heads/feat-a\n", encoding="utf-8")
        ui_file = self.wt_a / "game/client/ui/panel.gd"
        ui_file.parent.mkdir(parents=True)
        ui_file.write_text("extends Control\n", encoding="utf-8")

        with (
            mock.patch.object(retired, "_run_edit_diagnostics", return_value="") as diag_mock,
            mock.patch.object(retired, "_log_turn_event") as log_mock,
        ):
            with self.assertRaisesRegex(ValueError, "Access blocked for .git"):
                self.read_file(".claude/worktrees/feat-a/.git/HEAD")
            with self.assertRaisesRegex(ValueError, "Cannot overwrite a root directory"):
                self.write_file(".claude/worktrees/feat-a", "nope")
            self.edit_file(".claude/worktrees/feat-a/game/client/ui/panel.gd", "Control", "Panel")
        log_mock.assert_called_once()
        self.assertEqual(log_mock.call_args.args[:3], ("edit", str(ui_file), self.wt_a))
        diag_mock.assert_called_once_with(ui_file, self.wt_a, pqm.MCP_DIR)


class EditDiagnosticsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "repo"
        self.root.mkdir(parents=True)
        self.state = pqm.SessionState(lambda: pqm.REPO_ROOT, lambda: pqm.WORKTREES_DIR)
        self._patches = [
            mock.patch.object(pqm, "REPO_ROOT", self.root),
            mock.patch.object(pqm, "WORKTREES_DIR", self.root / ".claude/worktrees"),
            mock.patch.object(pqm, "_active_repo_root", return_value=self.root),
            mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            mock.patch.object(retired, "_log_turn_event"),
            mock.patch.object(pqm, "_STATE", self.state),
            mock.patch.dict(os.environ, {"MCP_IN_MEMORY_STATE": "1"}, clear=False),
        ]
        for p in self._patches:
            p.start()
        _, self.write_file, self.edit_file = retired.create_file_tools(pqm)

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_python_diagnostics_report_syntax_error_and_stay_silent_when_clean(self) -> None:
        bad = self.write_file("broken.py", "def f(:\n    pass\n")
        self.assertIn("[diagnostics: py_compile failed", bad)

        good = self.edit_file("broken.py", "def f(:", "def f():")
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
                retired.shutil,
                "which",
                side_effect=lambda name, **_: f"/usr/local/bin/{name}" if name in ("gdstyle", "godot") else None,
            ),
            mock.patch.object(
                subprocess, "run", side_effect=[fake_gdstyle_fail, fake_godot_parse_err]
            ) as run_mock,
        ):
            diag = retired._run_edit_diagnostics(gd_path, self.root, pqm.MCP_DIR)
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
            mock.patch.object(retired.shutil, "which", return_value="/usr/local/bin/go"),
            mock.patch.object(subprocess, "run", return_value=fake_gdstyle_fail) as run_mock,
        ):
            diag_go = retired._run_edit_diagnostics(go_path, self.root, pqm.MCP_DIR)
        self.assertIn("[diagnostics: go vet (relay) failed (exit 1)]", diag_go)
        self.assertEqual(run_mock.call_args.args[0], ["go", "vet", "./internal/net"])

    def test_edit_diagnostics_checks_shebang_on_extensionless_githooks(self) -> None:
        githooks = self.root / ".githooks"
        githooks.mkdir(parents=True)
        bad_py = githooks / "pre-push"
        bad_py.write_text("#!/usr/bin/env python3\ndef broken(:\n", encoding="utf-8")
        diag = retired._run_edit_diagnostics(bad_py, self.root, pqm.MCP_DIR)
        self.assertIn("py_compile failed", diag)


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
        self.state = pqm.SessionState(lambda: pqm.REPO_ROOT, lambda: pqm.WORKTREES_DIR)
        self._patches = [
            mock.patch.object(pqm, "REPO_ROOT", self.root),
            mock.patch.object(pqm, "WORKTREES_DIR", self.root / ".claude/worktrees"),
            mock.patch.object(pqm, "_active_repo_root", return_value=self.root),
            mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            mock.patch.object(retired, "_log_turn_event"),
            mock.patch.object(pqm, "_STATE", self.state),
            mock.patch.dict(os.environ, {"MCP_IN_MEMORY_STATE": "1"}, clear=False),
        ]
        for p in self._patches:
            p.start()
        self.read_file, self.write_file, _ = retired.create_file_tools(pqm)

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_auto_injects_matching_rules_once_per_session(self) -> None:
        test_file = self.root / "game/tests/foo_test.gd"
        test_file.parent.mkdir(parents=True)
        test_file.write_text("extends GdUnitTestSuite\n", encoding="utf-8")

        first = self.read_file("game/tests/foo_test.gd")
        self.assertIn("<party_quest_conditional_rules>", first)
        self.assertIn("# Test Rules Body", first)
        self.assertNotIn("# UI Rules Body", first)
        self.assertNotIn("# Always On", first)

        second = self.read_file("game/tests/foo_test.gd")
        self.assertNotIn("<party_quest_conditional_rules>", second)

        ui_out = self.write_file("game/client/hud.tscn", "[gd_scene]\n")
        self.assertIn("<party_quest_conditional_rules>", ui_out)
        self.assertIn("# UI Rules Body", ui_out)


class UiShotsAndShellTrackingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.root = self.base / "repo"
        self.turns_dir = self.base / "turns"
        self.tmp_state_base = self.base / "tmp"
        for d in (self.root, self.turns_dir, self.tmp_state_base):
            d.mkdir(parents=True)
        self.state = pqm.SessionState(lambda: pqm.REPO_ROOT, lambda: pqm.WORKTREES_DIR)
        self._patches = [
            mock.patch.object(pqm, "REPO_ROOT", self.root),
            mock.patch.object(pqm, "WORKTREES_DIR", self.root / ".claude/worktrees"),
            mock.patch.object(pqm, "_STATE", self.state),
            mock.patch.dict(
                os.environ,
                {"MCP_SESSION_ID": "test-retired-session", "MCP_IN_MEMORY_STATE": ""},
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
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futs = [
                pool.submit(
                    retired._log_turn_event,
                    "edit",
                    str(self.root / f"game/client/ui/panel_{i}.gd"),
                    self.root,
                    self.state,
                    load_hooks_config_fn=lambda _: fake_cfg,
                )
                for i in range(n)
            ]
            for f in futs:
                f.result()

        jsonl_files = list(self.turns_dir.glob("*.jsonl"))
        self.assertEqual(len(jsonl_files), 1, f"Expected 1 turn log, got {jsonl_files}")
        lines = [json.loads(line) for line in jsonl_files[0].read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(lines), n + 1)
        self.assertIn("start", lines[0])
        logged_paths = {entry["path"] for entry in lines[1:]}
        self.assertEqual(len(logged_paths), n)

    def test_ui_shots_latch_bypass_surfaces_warning(self) -> None:
        (self.root / ".agents/hooks").mkdir(parents=True)
        hook = self.root / ".agents/hooks/ui-shots-on-stop.py"
        hook.write_text("#!/usr/bin/env python3\nimport json\nprint(json.dumps({'decision': 'stop'}))\n", encoding="utf-8")
        sid = "mcp-latch123"
        log_path = self.turns_dir / f"{sid}.jsonl"
        log_path.write_text(
            "\n".join([
                json.dumps({"start": 1.0, "prompt": "t"}),
                json.dumps({"tool": "edit", "path": f"{self.root}/game/client/ui/hud.gd"}),
                json.dumps({"kept_going": True}),
            ]) + "\n",
            encoding="utf-8",
        )
        fake_cfg = types.SimpleNamespace(TURNS_DIR=str(self.turns_dir))
        with (
            mock.patch.dict(os.environ, {"MCP_ENABLE_RETIRED_TOOLS": "1"}, clear=False),
            mock.patch.object(pqm._STATE, "peek_turn_id", return_value=sid),
            mock.patch.object(pqm, "_load_hooks_config", return_value=fake_cfg),
        ):
            ok, note = pqm._run_ui_shots_hook(root=self.root)
        self.assertTrue(ok)
        self.assertIn("WARNING: UI screenshot gate", note)
        self.assertIn("retry latch", note)

        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"tool": "shell", "command": "./ui-gallery.sh"}) + "\n")
            f.write(json.dumps({"tool": "read", "path": f"{self.root}/game/build/ui_gallery/contact_sheet.png"}) + "\n")
        with (
            mock.patch.dict(os.environ, {"MCP_ENABLE_RETIRED_TOOLS": "1"}, clear=False),
            mock.patch.object(pqm._STATE, "peek_turn_id", return_value=sid),
            mock.patch.object(pqm, "_load_hooks_config", return_value=fake_cfg),
        ):
            ok2, note2 = pqm._run_ui_shots_hook(root=self.root)
        self.assertTrue(ok2)
        self.assertEqual(note2, "")

    def test_shell_ui_tracking_and_commit_turn_reset_when_retired_enabled(self) -> None:
        ui_dir = self.root / "game/client/ui"
        ui_dir.mkdir(parents=True)
        hud = ui_dir / "hud.gd"
        hud.write_text("extends Control\n", encoding="utf-8")

        fake_bin = self.root / "fake_bin"
        fake_bin.mkdir()
        fake_git = fake_bin / "git"
        fake_git.write_text("#!/bin/sh\necho committed\nexit 0\n", encoding="utf-8")
        fake_git.chmod(0o755)

        with (
            mock.patch.dict(os.environ, {"MCP_ENABLE_RETIRED_TOOLS": "1"}, clear=False),
            mock.patch.object(pqm, "_resolve_git_root", return_value=self.root),
            mock.patch.object(pqm, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            mock.patch.object(pqm, "_sandbox_enabled", return_value=False),
            mock.patch.object(pqm, "_run_no_pkill_hook", return_value=(True, "")),
            mock.patch.object(pqm, "_run_pre_commit_hook", return_value=(True, "")),
            mock.patch.object(retired, "_log_turn_event") as log_mock,
        ):
            out_gallery = pqm.shell("true # ui-gallery.sh")
            self.assertIn("exit_code=0", out_gallery)
            self.assertEqual(log_mock.call_args.args[:3], ("shell", "true # ui-gallery.sh", self.root))

            log_mock.reset_mock()
            out_edit = pqm.shell("echo '# edit' >> game/client/ui/hud.gd")
            self.assertIn("exit_code=0", out_edit)
            self.assertEqual(log_mock.call_args.args[:3], ("edit", str(hud), self.root))

            with (
                mock.patch.object(pqm, "_run_ui_shots_hook", return_value=(True, "WARNING: UI latch bypassed")),
                mock.patch.object(pqm, "_reset_turn_id") as reset_mock,
            ):
                out_ok = pqm.shell(f"PATH={shlex.quote(str(fake_bin))}:$PATH git commit -m ok")
            self.assertIn("WARNING: UI latch bypassed", out_ok)
            self.assertIn("exit_code=0", out_ok)
            reset_mock.assert_called_once_with(root=self.root)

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
            snap_before = retired._snapshot_ui_files(root)
            proc = subprocess.Popen(
                ["git", "rebase", "main"],
                cwd=root,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            log_mock = mock.MagicMock()
            on_finish = retired._make_shell_ui_finish_hook(
                "git rebase main",
                root,
                ui_snapshot_before=snap_before,
                log_turn_event_fn=log_mock,
                reset_turn_id_fn=mock.MagicMock(),
            )
            job = pqm._ShellJob(
                job_id="j1",
                command="git rebase main",
                cwd=root,
                repo="party-quest",
                root=root,
                worktree="",
                proc=proc,
                secrets={},
                on_finish=on_finish,
            )
            self.assertTrue(job.done_event.wait(timeout=10))
            log_mock.assert_not_called()

            # 2. A genuine working-tree edit via shell MUST still log a UI edit.
            snap_before2 = retired._snapshot_ui_files(root)
            proc2 = subprocess.Popen(
                ["/bin/sh", "-c", "echo 'local edit' >> game/client/ui/touch_joystick.gd"],
                cwd=root,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            log_mock2 = mock.MagicMock()
            on_finish2 = retired._make_shell_ui_finish_hook(
                "echo 'local edit' >> game/client/ui/touch_joystick.gd",
                root,
                ui_snapshot_before=snap_before2,
                log_turn_event_fn=log_mock2,
                reset_turn_id_fn=mock.MagicMock(),
            )
            job2 = pqm._ShellJob(
                job_id="j2",
                command="echo 'local edit' >> game/client/ui/touch_joystick.gd",
                cwd=root,
                repo="party-quest",
                root=root,
                worktree="",
                proc=proc2,
                secrets={},
                on_finish=on_finish2,
            )
            self.assertTrue(job2.done_event.wait(timeout=10))
            log_mock2.assert_called_once_with("edit", str(ui_file), root=root)


if __name__ == "__main__":
    unittest.main()
