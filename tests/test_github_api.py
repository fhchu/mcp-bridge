"""Unit tests for github_api.py (GitHub REST/GraphQL PR and stack actions) (runnable via pytest or python -m unittest)."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import github_api
import hooks
import mcp_bridge as mb


class PrViewTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "repo"
        self.root.mkdir(parents=True)
        self._patches = [
            mock.patch.object(mb, "REPO_ROOT", self.root),
            mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            mock.patch.object(github_api, "_github_repo_slug", return_value="owner/demo-repo"),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_pr_view_lists_open_prs_and_normalizes_head(self) -> None:
        sample = [
            {
                "number": 42,
                "state": "open",
                "draft": True,
                "title": "Add lobby chat",
                "head": {"ref": "feat/lobby-chat"},
                "base": {"ref": "main"},
                "user": {"login": "alice"},
                "updated_at": "2026-12-13T10:00:00Z",
                "html_url": "https://example.com/pull/42",
            }
        ]
        with mock.patch.object(github_api, "_github_api_get", return_value=(True, sample)) as api_mock:
            out = mb.pr(action="view", state="open", head="feat/lobby-chat", base="main", limit=10)
        api_mock.assert_called_once_with(
            self.root,
            "pulls",
            params={"state": "open", "per_page": 10, "base": "main", "head": "owner:feat/lobby-chat"},
        )
        self.assertIn("#42 (open [draft]) Add lobby chat", out)
        self.assertIn("feat/lobby-chat -> main | by @alice", out)

    def test_pr_view_detail_with_files_comments_and_diff(self) -> None:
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

        with mock.patch.object(github_api, "_github_api_get", side_effect=fake_get) as api_mock:
            out = mb.pr(action="view", number=7, include_files=True, include_comments=True, include_diff=True)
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

    def test_pr_view_validates_args_and_handles_missing_token(self) -> None:
        with self.assertRaises(ValueError):
            mb.pr(action="view", number=-1)
        with self.assertRaises(ValueError):
            mb.pr(action="view", limit=0)
        with self.assertRaises(ValueError):
            mb.pr(action="view", limit=101)
        with mock.patch.object(github_api, "_mcp_env", return_value=({}, {})):
            out = mb.pr(action="view")
        self.assertIn("GH_TOKEN is not configured", out)

    def test_pr_view_filters_resolved_threads_collapses_passing_ci_and_omits_lockfile_diff(self) -> None:
        pr_obj = {
            "number": 7,
            "state": "open",
            "draft": False,
            "title": "Perf improvements",
            "body": "Body text",
            "head": {"ref": "feat/perf", "sha": "deadbeef12345678"},
            "base": {"ref": "main"},
            "user": {"login": "alice"},
            "additions": 500,
            "deletions": 200,
            "changed_files": 2,
            "created_at": "2026-12-19T00:00:00Z",
            "updated_at": "2026-12-19T01:00:00Z",
            "html_url": "https://example.com/pull/7",
        }
        gql_payload = {
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviews": {"nodes": []},
                        "reviewThreads": {
                            "nodes": [
                                {
                                    "isResolved": True,
                                    "isOutdated": True,
                                    "path": "app.py",
                                    "line": 10,
                                    "originalLine": 10,
                                    "comments": {
                                        "nodes": [
                                            {"author": {"login": "bob"}, "body": "OLD_RESOLVED_NOTE", "createdAt": "2026-12-19T00:10:00Z"}
                                        ]
                                    },
                                },
                                {
                                    "isResolved": False,
                                    "isOutdated": False,
                                    "path": "app.py",
                                    "line": 42,
                                    "originalLine": 42,
                                    "comments": {
                                        "nodes": [
                                            {"author": {"login": "bob"}, "body": "STILL_OPEN_NOTE", "createdAt": "2026-12-19T00:20:00Z"}
                                        ]
                                    },
                                },
                            ]
                        },
                        "comments": {"nodes": []},
                    }
                }
            }
        }
        checks = {
            "check_runs": [
                {"name": "lint", "status": "completed", "conclusion": "success", "output": {"title": "ok"}},
                {"name": "unit", "status": "completed", "conclusion": "success", "output": {"title": "ok"}},
                {"name": "build", "status": "completed", "conclusion": "success", "output": {"title": "ok"}},
                {"name": "e2e", "status": "completed", "conclusion": "failure", "output": {"title": "1 failed"}},
            ]
        }
        raw_diff = (
            "diff --git a/package-lock.json b/package-lock.json\n"
            + ("+  \"foo\": \"bar\",\n" * 200)
            + "diff --git a/app.py b/app.py\n+real_fix()\n"
        )

        def fake_get(_cwd, endpoint, *, accept="application/vnd.github+json", **_kwargs):
            if endpoint == "pulls/7" and accept == "application/vnd.github.v3.diff":
                return True, raw_diff
            if endpoint == "pulls/7":
                return True, pr_obj
            if endpoint == "commits/deadbeef12345678/check-runs":
                return True, checks
            raise AssertionError(f"Unexpected GET {endpoint}")

        with (
            mock.patch.object(github_api, "_github_api_get", side_effect=fake_get),
            mock.patch.object(github_api, "_github_graphql_request", return_value=(True, gql_payload)),
        ):
            out = mb.pr(action="view", number=7, include_comments=True, include_diff=True)

        self.assertIn("STILL_OPEN_NOTE", out)
        self.assertNotIn("OLD_RESOLVED_NOTE", out)
        self.assertIn("1 resolved inline thread(s) omitted", out)
        self.assertIn("- e2e: completed/failure — 1 failed", out)
        self.assertIn("- 3 checks passed", out)
        self.assertNotIn("- lint: completed/success", out)
        self.assertIn("[omitted noisy diff: +200/-0 lines]", out)
        self.assertIn("+real_fix()", out)

    def test_pr_view_head_current_returns_detail_in_one_call(self) -> None:
        pr_obj = {
            "number": 42,
            "state": "open",
            "draft": False,
            "title": "Current branch PR",
            "body": "Details",
            "head": {"ref": "feat/cur", "sha": "1111222233334444"},
            "base": {"ref": "main"},
            "user": {"login": "alice"},
            "additions": 5,
            "deletions": 1,
            "changed_files": 1,
            "created_at": "2026-12-19T00:00:00Z",
            "updated_at": "2026-12-19T01:00:00Z",
            "html_url": "https://example.com/pull/42",
        }

        def fake_get(_cwd, endpoint, *, params=None, **_kwargs):
            if endpoint == "pulls":
                return True, [pr_obj]
            if endpoint == "pulls/42":
                return True, pr_obj
            if endpoint == "commits/1111222233334444/check-runs":
                return True, {"check_runs": []}
            raise AssertionError(f"Unexpected GET {endpoint}")

        with (
            mock.patch.object(mb, "_current_branch", return_value="feat/cur"),
            mock.patch.object(github_api, "_github_api_get", side_effect=fake_get),
        ):
            out = mb.pr(action="view", head="current")
        self.assertIn("PR #42: Current branch PR", out)

    def test_pr_create_with_stack_link_links_stack_in_one_call(self) -> None:
        with (
            mock.patch.object(mb, "_current_branch", return_value="feat/top"),
            mock.patch.object(
                github_api,
                "_github_api_request",
                return_value=(True, {"html_url": "https://example.com/pull/99"}),
            ),
            mock.patch.object(
                github_api,
                "_link_pr_stack_api",
                return_value="exit_code=0\nLinked stack #9 with PRs #98 #99 (bottom to top).",
            ) as link_mock,
        ):
            out = mb.pr(action="create", title="Top PR", body="Body", base="feat/base", draft=True, stack_link=True)
        self.assertIn("https://example.com/pull/99", out)
        self.assertIn("Linked stack #9 with PRs #98 #99", out)
        link_mock.assert_called_once_with(self.root, "feat/top")


class GitHubRestToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "repo"
        self.root.mkdir(parents=True)
        self._patches = [
            mock.patch.object(mb, "REPO_ROOT", self.root),
            mock.patch.object(mb, "_maybe_prepend_context", side_effect=lambda s, **_: s),
            mock.patch.object(github_api, "_github_repo_slug", return_value="owner/demo-repo"),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_github_token_supports_gh_token_and_github_token(self) -> None:
        self.assertEqual(github_api._github_token({"GH_TOKEN": "a", "GITHUB_TOKEN": "b"}), "a")
        self.assertEqual(github_api._github_token({"GITHUB_TOKEN": "b"}), "b")
        self.assertEqual(github_api._github_token({}), "")

    def test_github_api_request_sets_mcp_bridge_user_agent_and_loads_env_once(self) -> None:
        captured_req = {}

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"ok": true}'

        def fake_urlopen(req, **_kwargs):
            captured_req["user_agent"] = req.get_header("User-agent")
            return _FakeResp()

        with (
            mock.patch.object(
                github_api, "_mcp_env", return_value=({"GH_TOKEN": "ghp_tok"}, {"GH_TOKEN": "ghp_tok"})
            ) as env_mock,
            mock.patch.object(github_api.urllib.request, "urlopen", side_effect=fake_urlopen),
        ):
            ok, data = github_api._github_api_request(self.root, "GET", "pulls", slug="owner/repo")
        self.assertTrue(ok)
        self.assertEqual(data, {"ok": True})
        self.assertEqual(captured_req["user_agent"], "mcp-bridge")
        env_mock.assert_called_once()
        self.assertIs(github_api._ssl_context(), github_api._ssl_context())

    def test_pr_create_uses_rest_api_only_and_never_falls_back_to_gh_cli(self) -> None:
        with (
            mock.patch.object(mb, "_current_branch", return_value="feat/rest-only"),
            mock.patch.object(hooks, "_run_pre_push_hook", return_value=(True, "")),
            mock.patch.object(github_api, "_mcp_env", return_value=({}, {})),
            mock.patch.object(mb, "_run") as run_mock,
        ):
            out = mb.pr(action="create", title="Test PR", body="Body", base="main")
        self.assertIn("GH_TOKEN is not configured", out)
        run_mock.assert_not_called()

        with (
            mock.patch.object(mb, "_current_branch", return_value="feat/rest-only"),
            mock.patch.object(hooks, "_run_pre_push_hook", return_value=(True, "")),
            mock.patch.object(
                github_api,
                "_github_api_request",
                return_value=(True, {"html_url": "https://example.com/pull/99"}),
            ) as req_mock,
            mock.patch.object(mb, "_run") as run_mock,
        ):
            out = mb.pr(action="create", title="Test PR", body="Body", base="main", draft=True)
        self.assertEqual(
            out,
            "exit_code=0\nhttps://example.com/pull/99\n"
            "Reminder: close the worktree when done with worktree(action='done', branch='feat/rest-only').",
        )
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

    def test_pr_stack_link_creates_new_stack_bottom_to_top_via_rest(self) -> None:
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
            mock.patch.object(github_api, "_github_api_get", side_effect=fake_get),
            mock.patch.object(
                github_api, "_github_api_request", return_value=(True, {"number": 7})
            ) as req_mock,
            mock.patch.object(mb, "_run") as run_mock,
        ):
            out = mb.pr(action="stack_link", top_branch="feat/top")

        self.assertEqual(
            out,
            "exit_code=0\nLinked stack #7 with PRs #101 #102 #103 (bottom to top).\n"
            "Reminder: close any finished worktrees in this stack with worktree(action='done', branch='<branch>').",
        )
        req_mock.assert_called_once_with(
            self.root,
            "POST",
            "stacks",
            payload={"pull_requests": [101, 102, 103]},
            api_version=github_api.GITHUB_STACKS_API_VERSION,
            timeout=30,
        )
        run_mock.assert_not_called()

    def test_pr_stack_link_appends_to_existing_stack_and_is_idempotent(self) -> None:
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

        with (
            mock.patch.object(github_api, "_github_api_get", side_effect=fake_get_with_existing([101, 102])),
            mock.patch.object(
                github_api, "_github_api_request", return_value=(True, {"number": 7})
            ) as req_mock,
        ):
            out = mb.pr(action="stack_link", top_branch="feat/top")
        self.assertIn("Appended PRs #103 to stack #7", out)
        req_mock.assert_called_once_with(
            self.root,
            "POST",
            "stacks/7/add",
            payload={"pull_requests": [103]},
            api_version=github_api.GITHUB_STACKS_API_VERSION,
            timeout=30,
        )

        with (
            mock.patch.object(
                github_api, "_github_api_get", side_effect=fake_get_with_existing([101, 102, 103])
            ),
            mock.patch.object(github_api, "_github_api_request") as req_mock,
        ):
            out = mb.pr(action="stack_link", top_branch="feat/top")
        self.assertEqual(
            out,
            "exit_code=0\nStack #7 already links PRs #101 #102 #103 (bottom to top).\n"
            "Reminder: close any finished worktrees in this stack with worktree(action='done', branch='<branch>').",
        )
        req_mock.assert_not_called()

        with (
            mock.patch.object(
                github_api, "_github_api_get", side_effect=fake_get_with_existing([101, 102, 103])
            ),
            mock.patch.object(github_api, "_github_api_request") as req_mock,
        ):
            out = mb.pr(action="stack_link", top_branch="feat/mid")
        self.assertEqual(
            out,
            "exit_code=0\nStack #7 already links PRs #101 #102 #103 (bottom to top).\n"
            "Reminder: close any finished worktrees in this stack with worktree(action='done', branch='<branch>').",
        )
        req_mock.assert_not_called()

    def test_pr_stack_link_unstacks_divergent_stack_and_recreates_or_reappends(self) -> None:
        def fake_get(cwd, endpoint, *, params=None, **kwargs):
            if endpoint == "pulls":
                head = (params or {}).get("head", "")
                if head == "owner:feat/top":
                    return True, [{"number": 103, "base": {"ref": "feat/base"}}]
                if head == "owner:feat/base":
                    return True, [{"number": 101, "base": {"ref": "main"}}]
            if endpoint == "stacks":
                return True, [{"number": 7, "pull_requests": [{"number": 101}, {"number": 102}]}]
            raise AssertionError(f"Unexpected GET {endpoint} {params}")

        with (
            mock.patch.object(github_api, "_github_api_get", side_effect=fake_get),
            mock.patch.object(
                github_api,
                "_github_api_request",
                side_effect=[(True, {}), (True, {"number": 8})],
            ) as req_mock,
        ):
            out = mb.pr(action="stack_link", top_branch="feat/top")
        self.assertEqual(
            out,
            "exit_code=0\nUnstacked stale stack #7 and linked stack #8 with PRs #101 #103 (bottom to top).\n"
            "Reminder: close any finished worktrees in this stack with worktree(action='done', branch='<branch>').",
        )
        self.assertEqual(req_mock.call_count, 2)
        self.assertEqual(
            req_mock.call_args_list[0],
            mock.call(
                self.root,
                "POST",
                "stacks/7/unstack",
                api_version=github_api.GITHUB_STACKS_API_VERSION,
                timeout=30,
            ),
        )
        self.assertEqual(
            req_mock.call_args_list[1],
            mock.call(
                self.root,
                "POST",
                "stacks",
                payload={"pull_requests": [101, 103]},
                api_version=github_api.GITHUB_STACKS_API_VERSION,
                timeout=30,
            ),
        )

        with (
            mock.patch.object(github_api, "_github_api_get", side_effect=fake_get),
            mock.patch.object(
                github_api,
                "_github_api_request",
                side_effect=[
                    (True, {"number": 7, "pull_requests": [{"number": 101}]}),
                    (True, {"number": 7}),
                ],
            ) as req_mock,
        ):
            out = mb.pr(action="stack_link", top_branch="feat/top")
        self.assertIn("Unstacked stale PRs from stack #7 and appended PRs #103", out)
        self.assertEqual(req_mock.call_count, 2)
        self.assertEqual(
            req_mock.call_args_list[1],
            mock.call(
                self.root,
                "POST",
                "stacks/7/add",
                payload={"pull_requests": [103]},
                api_version=github_api.GITHUB_STACKS_API_VERSION,
                timeout=30,
            ),
        )

    def test_pr_stack_link_errors_on_single_pr_missing_pr_and_cycle(self) -> None:
        with mock.patch.object(
            github_api, "_github_api_get", return_value=(True, [{"number": 101, "base": {"ref": "main"}}])
        ):
            out = mb.pr(action="stack_link", top_branch="feat/solo")
        self.assertIn("no stack to link", out)

        with mock.patch.object(github_api, "_github_api_get", return_value=(True, [])):
            out = mb.pr(action="stack_link", top_branch="feat/missing")
        self.assertIn("feat/missing has no open PR", out)

        def fake_cycle(cwd, endpoint, *, params=None, **kwargs):
            head = (params or {}).get("head", "")
            if head == "owner:feat/a":
                return True, [{"number": 1, "base": {"ref": "feat/b"}}]
            return True, [{"number": 2, "base": {"ref": "feat/a"}}]

        with mock.patch.object(github_api, "_github_api_get", side_effect=fake_cycle):
            out = mb.pr(action="stack_link", top_branch="feat/a")
        self.assertIn("Cycle detected", out)


if __name__ == "__main__":
    unittest.main()
