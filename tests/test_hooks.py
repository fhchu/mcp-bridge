"""Unit tests for hooks.py (capability-driven rules pointer, PreToolUse & SessionStart hooks)."""

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import gui_runner
import hooks
import mcp_bridge as mb


class AlwaysOnContextTests(unittest.TestCase):
    def test_repo_rules_inlines_agents_md_and_includes_frontmatter_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / ".agents/rules").mkdir(parents=True)
            (root / ".agents/skills/s1").mkdir(parents=True)
            (root / ".agents/AGENTS.md").write_text("# Agents\nStart at notes/Home.md.\n", encoding="utf-8")
            (root / ".agents/rules/workflow.md").write_text(
                "---\ntrigger: always_on\n---\n# Workflow body should stay pointer-only\n", encoding="utf-8"
            )
            (root / ".agents/rules/ui.md").write_text(
                '---\ntrigger: model_decision\ndescription: "UI rules"\npaths:\n  - "client/**"\n  - "**/*.ui"\n---\n# UI\n',
                encoding="utf-8",
            )
            (root / ".agents/skills/s1/SKILL.md").write_text(
                '---\ndescription: "Stack PR workflow"\n---\n# Skill\n', encoding="utf-8"
            )
            (root / ".agents/rules/broken.md").symlink_to(root / "nonexistent.md")

            ctx_basic = hooks._load_always_on_context(root)

            (root / ".agents/AGENTS.md").write_text("A" * (hooks._MAX_INLINE_AGENTS_CHARS + 500), encoding="utf-8")
            ctx_trunc = hooks._load_always_on_context(root)

        self.assertTrue(ctx_basic.startswith(f'<repo_rules root="{root}">\n'))
        self.assertTrue(ctx_basic.endswith("</repo_rules>\n\n"))
        self.assertIn("## .agents/AGENTS.md", ctx_basic)
        self.assertIn("Start at notes/Home.md.", ctx_basic)
        self.assertNotIn("Workflow body should stay pointer-only", ctx_basic)
        self.assertIn("- Read once via client:view_file: .agents/rules/workflow.md", ctx_basic)
        self.assertIn(".agents/rules/ui.md (UI rules [client/**, **/*.ui])", ctx_basic)
        self.assertIn(".agents/skills/s1/SKILL.md (Stack PR workflow)", ctx_basic)
        self.assertIn("...[truncated]", ctx_trunc)
        self.assertIn("- Read once via client:view_file: .agents/AGENTS.md, .agents/rules/workflow.md", ctx_trunc)

    def test_session_start_hooks_run_once_per_root_and_are_non_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / ".agents").mkdir(parents=True)
            cache_file = root / "session-start-cache.json"
            counter = root / "runs.txt"
            (root / ".agents/hooks.json").write_text(
                json.dumps(
                    {
                        "repo": {
                            "SessionStart": [
                                {
                                    "type": "command",
                                    "command": (
                                        f"python3 -c \"import json, os, sys; from pathlib import Path; "
                                        f"assert os.path.basename(os.getcwd()) == '.agents'; "
                                        f"d = json.load(sys.stdin); assert d['workspacePaths'] == [{str(root)!r}]; "
                                        f"p = Path({str(counter)!r}); "
                                        f"p.write_text(str((int(p.read_text()) if p.exists() else 0) + 1))\""
                                    ),
                                    "timeout": 10,
                                },
                                {
                                    "type": "command",
                                    "command": "echo 'soft warning' >&2; exit 2",
                                    "timeout": 10,
                                },
                            ]
                        }
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(hooks, "_SESSION_START_CACHE_FILE", cache_file):
                note1 = hooks._run_session_start_hooks(root, mb.MCP_DIR)
                self.assertEqual(counter.read_text(), "1")
                self.assertIn("exited 2: soft warning", note1)

                note2 = hooks._run_session_start_hooks(root, mb.MCP_DIR)
                self.assertEqual(note2, "")
                self.assertEqual(counter.read_text(), "1")

                hooks._run_session_start_hooks(root, mb.MCP_DIR, force=True)
                self.assertEqual(counter.read_text(), "2")


class GitHooksWorkflowTests(unittest.TestCase):
    def test_mcp_bridge_repo_has_executable_pre_commit_hook(self) -> None:
        hook = mb.MCP_DIR / ".githooks/pre-commit"
        self.assertTrue(hook.is_file())
        self.assertTrue(os.access(hook, os.X_OK))

    def test_shell_blocks_agy_and_allows_non_invocations(self) -> None:
        self.assertIsNotNone(mb._shell_invokes_agy("agy chat"))
        self.assertIsNotNone(mb._shell_invokes_agy("echo ok && exec agy -p hi"))
        self.assertIsNotNone(mb._shell_invokes_agy("echo `agy`"))
        self.assertIsNone(mb._shell_invokes_agy("echo agy"))
        self.assertIsNone(mb._shell_invokes_agy("git diff agy"))
        self.assertIsNone(mb._shell_invokes_agy("echo 'agy chat'"))


class DynamicHooksTests(unittest.TestCase):
    def test_pre_tool_use_hooks_from_hooks_json_supports_groups_matchers_chaining_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            hooks_dir = root / ".agents/hooks"
            hooks_dir.mkdir(parents=True)

            (hooks_dir / "note.py").write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "payload = json.load(sys.stdin)\n"
                "assert os.path.basename(os.getcwd()) == '.agents'\n"
                "assert payload['toolCall']['name'] == 'run_command'\n"
                "print(json.dumps({'decision': 'allow', 'reason': 'note-from-hook1'}))\n",
                encoding="utf-8",
            )
            block_sh = hooks_dir / "no-rm-rf.sh"
            block_sh.write_text(
                "#!/usr/bin/env bash\n"
                "payload=\"$(cat)\"\n"
                "if [[ \"$payload\" == *'rm -rf'* ]]; then\n"
                "  echo '{\"decision\": \"deny\", \"reason\": \"Blocked: no rm -rf\"}'\n"
                "else\n"
                "  echo '{\"decision\": \"allow\"}'\n"
                "fi\n",
                encoding="utf-8",
            )
            block_sh.chmod(0o755)
            (hooks_dir / "should-not-run.py").write_text(
                "#!/usr/bin/env python3\nimport sys\nsys.exit(9)\n", encoding="utf-8"
            )

            (root / ".agents/hooks.json").write_text(
                json.dumps(
                    {
                        "my-repo": {
                            "PreToolUse": [
                                {
                                    "matcher": "^write_file$",
                                    "hooks": [{"type": "command", "command": "python3 hooks/should-not-run.py"}],
                                },
                                {
                                    "matcher": "^run_command$",
                                    "hooks": [
                                        {"type": "command", "command": "python3 hooks/note.py", "timeout": 10},
                                        {"type": "command", "command": "./hooks/no-rm-rf.sh", "timeout": 10},
                                    ],
                                },
                            ]
                        }
                    }
                ),
                encoding="utf-8",
            )

            token = "hook_test_token"
            server = gui_runner.GuiRunnerServer(
                (gui_runner.DEFAULT_GUI_RUNNER_HOST, 0),
                token=token,
                mcp_dir=root,
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with (
                    mock.patch.object(mb, "_resolve_root", return_value=root),
                    mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
                    mock.patch.object(gui_runner, "_gui_runner_token", return_value=token),
                    mock.patch.object(gui_runner, "_gui_runner_port", return_value=port),
                ):
                    blocked = mb.shell("rm -rf /tmp/nope")
                    self.assertEqual(blocked, "Blocked: no rm -rf")

                    allowed = mb.shell("echo hello")
                    self.assertIn("note-from-hook1", allowed)
                    self.assertIn("exit_code=0\nhello", allowed)
            finally:
                server.shutdown()
                server.server_close()

            (root / ".agents/hooks.json").write_text(
                json.dumps({"PreToolUse": [{"hooks": [{"type": "command", "command": "./hooks/no-rm-rf.sh"}]}]}),
                encoding="utf-8",
            )
            ok, reason = hooks._run_pre_tool_use_hooks("rm -rf /tmp/x", root, root, mb.MCP_DIR)
            self.assertFalse(ok)
            self.assertEqual(reason, "Blocked: no rm -rf")

            (root / ".agents/hooks.json").write_text("{not json", encoding="utf-8")
            ok_bad, msg_bad = hooks._run_pre_tool_use_hooks("echo ok", root, root, mb.MCP_DIR)
            self.assertFalse(ok_bad)
            self.assertIn("invalid .agents/hooks.json", msg_bad)

            (root / ".agents/hooks.json").write_text(
                json.dumps({"PreToolUse": [{"matcher": "[unclosed", "hooks": [{"command": "echo {}"}]}]}),
                encoding="utf-8",
            )
            ok_re, msg_re = hooks._run_pre_tool_use_hooks("echo ok", root, root, mb.MCP_DIR)
            self.assertFalse(ok_re)
            self.assertIn("invalid PreToolUse matcher", msg_re)


if __name__ == "__main__":
    unittest.main()
