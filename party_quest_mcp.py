#!/usr/bin/env python3
"""Guardrailed local stdio MCP server for party-quest."""

import concurrent.futures
import hashlib
import importlib.util
import os
import re
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Literal

from mcp.server.mcpserver import MCPServer

import github_api as _gh
import hooks as _hooks
import session as _session
import shell_parser as _parser
import shell_runner as _runner
from text_utils import (
    _format_pr_detail,
    _format_pr_list,
    _parse_frontmatter,
    _strip_frontmatter_tools,
    _validate_ref,
)

REPO_ROOT = Path(os.environ.get("REPO_ROOT", Path.home() / "Documents/party-quest")).resolve()
MCP_DIR = Path(__file__).resolve().parent
WORKTREES_DIR = (REPO_ROOT / ".claude/worktrees").resolve()

BLOCKED_PREFIXES = (".git",)
BLOCKED_NAMES = {".env", "build.env"}
BLOCKED_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".secret")

_STATE = _session.SessionState(lambda: REPO_ROOT, lambda: WORKTREES_DIR)


def _active_repo_root() -> Path:
    return _STATE.active_repo_root()


def _set_active_repo_root(path: Path) -> None:
    _STATE.set_active_repo_root(path)


def _maybe_prepend_context(result: str, root: Path | None = None) -> str:
    target_root = root if root is not None else _active_repo_root()
    ctx = _hooks._load_always_on_context(target_root)
    if not ctx:
        return result
    digest = hashlib.sha256(ctx.encode("utf-8")).hexdigest()
    if not _STATE.claim_context_digest(digest):
        return result
    return ctx + result


def _prepend_context_for(result: str, root: Path, worktree: str) -> str:
    if worktree.strip() or root != _active_repo_root():
        return _maybe_prepend_context(result, root=root)
    return _maybe_prepend_context(result)


def _check_blocked_path(rel: Path, suffix: str) -> str | None:
    parts = rel.parts
    rel_str = rel.as_posix()
    for prefix in BLOCKED_PREFIXES:
        if rel_str == prefix or rel_str.startswith(prefix + "/"):
            return f"Access blocked for {prefix}"
    if any(part.startswith(".env") or part in BLOCKED_NAMES for part in parts):
        return "Access blocked for env/secret file"
    if suffix.lower() in BLOCKED_SUFFIXES:
        return "Access blocked for key/cert file"
    return None


def _owning_party_quest_root(p: Path) -> Path | None:
    """Return the party-quest worktree root (or REPO_ROOT) that owns path p, or None if outside party-quest."""
    if p.is_relative_to(WORKTREES_DIR):
        rel = p.relative_to(WORKTREES_DIR)
        if not rel.parts:
            return REPO_ROOT
        cur = p if p.is_dir() else p.parent
        while cur != WORKTREES_DIR and cur.is_relative_to(WORKTREES_DIR):
            if (cur / ".git").exists():
                return cur.resolve()
            cur = cur.parent
        return (WORKTREES_DIR / rel.parts[0]).resolve()
    if p.is_relative_to(REPO_ROOT):
        return REPO_ROOT
    return None


def _run(
    cmd: list[str],
    cwd: Path | None = None,
    timeout: int = 180,
    max_chars: int = 20_000,
    extra_env: dict[str, str] | None = None,
) -> str:
    run_cwd = cwd if cwd is not None else _active_repo_root()
    return _runner._run_subprocess(
        cmd, run_cwd, MCP_DIR, timeout=timeout, max_chars=max_chars, extra_env=extra_env
    )


def _current_branch(cwd: Path) -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd, text=True, stderr=subprocess.PIPE
        ).strip()
    except (subprocess.CalledProcessError, OSError) as err:
        raise ValueError(f"Failed to determine current git branch in {cwd}: {err}") from err


def _resolve_party_quest_root(worktree: str = "") -> Path:
    """Resolve an explicit worktree override (branch name, 'main', or absolute path)
    or fall back to the session's active party-quest root."""
    cleaned = worktree.strip()
    if not cleaned:
        return _active_repo_root()
    raw_path = Path(cleaned).expanduser()
    if raw_path.is_absolute():
        resolved = raw_path.resolve()
        if resolved == REPO_ROOT and resolved.is_dir():
            return resolved
        if resolved.is_relative_to(WORKTREES_DIR) and resolved.is_dir():
            owning = _owning_party_quest_root(resolved)
            if owning is not None and owning != REPO_ROOT:
                return owning
        raise ValueError(
            f"Worktree path must be REPO_ROOT or inside an existing worktree under .claude/worktrees: {worktree}"
        )
    if cleaned == "main":
        return REPO_ROOT
    target = _validate_ref(cleaned, "worktree name")
    wt_path = (WORKTREES_DIR / target).resolve()
    if not wt_path.is_dir() or not wt_path.is_relative_to(WORKTREES_DIR):
        raise ValueError(f"Worktree not found: {wt_path}")
    return wt_path


def _resolve_git_root(repo: Literal["party-quest", "mcp-bridge"], worktree: str = "") -> Path:
    if repo == "party-quest":
        return _resolve_party_quest_root(worktree)
    if repo == "mcp-bridge":
        if worktree.strip():
            raise ValueError("worktree parameter is only valid when repo='party-quest'")
        return MCP_DIR
    raise ValueError(f"Invalid repo: {repo} (expected 'party-quest' or 'mcp-bridge')")


def _check_staging_secrets(root: Path, rels: list[str] | None = None) -> None:
    """Fail closed if git status shows any non-deleted blocked/secret file in the staging scope."""
    cmd = ["git", "status", "--porcelain", "-uall", "-z"]
    if rels:
        cmd.extend(["--", *rels])
    action_label = "git add" if rels else "git add -A"
    try:
        st = subprocess.run(cmd, cwd=root, stdin=subprocess.DEVNULL, capture_output=True, text=True, shell=False)
    except OSError as err:
        raise ValueError(f"Failed to inspect working tree before {action_label}: {err}") from err
    if st.returncode != 0:
        err_detail = (st.stderr or st.stdout or "").strip()
        raise ValueError(f"git status failed before {action_label} (exit {st.returncode}): {err_detail}")
    if not st.stdout:
        return
    tokens = st.stdout.split("\0")
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if len(entry) < 4:
            continue
        code = entry[:2]
        rel_str = entry[3:]
        if code[0] in {"R", "C"} and i < len(tokens):
            i += 1
        if code in {" D", "D "}:
            continue
        rel_path = Path(rel_str)
        reason = _check_blocked_path(rel_path, rel_path.suffix)
        if reason:
            raise ValueError(f"{reason} (refusing {action_label}): {rel_str}")


def _stage_paths(
    root: Path,
    repo: Literal["party-quest", "mcp-bridge"],
    paths: list[str] | None,
) -> str:
    if not paths:
        _check_staging_secrets(root)
        return _run(["git", "add", "-A"], cwd=root)
    base_dir = MCP_DIR if repo == "mcp-bridge" else root
    rels: list[str] = []
    for raw_path in paths:
        raw = Path(raw_path).expanduser()
        target = (raw if raw.is_absolute() else base_dir / raw).resolve()
        if not target.is_relative_to(base_dir):
            label = "MCP_DIR" if repo == "mcp-bridge" else "active repo root"
            raise ValueError(f"Path escapes {label}: {raw_path}")
        if repo == "party-quest":
            owning_pq = _owning_party_quest_root(target)
            if owning_pq is not None and owning_pq != root:
                raise ValueError(f"Path is outside active repo root: {raw_path}")
        rel_path = target.relative_to(base_dir)
        reason = _check_blocked_path(rel_path, target.suffix)
        if reason:
            raise ValueError(f"{reason}: {raw_path}")
        rels.append(rel_path.as_posix())
    _check_staging_secrets(root, rels)
    return _run(["git", "add", "--", *rels], cwd=root)


def _py_compile_mcp_bridge() -> tuple[bool, str]:
    """Compile all top-level Python files in MCP_DIR using a temporary pycache directory."""
    py_files = sorted(str(p) for p in MCP_DIR.glob("*.py") if p.is_file())
    if not py_files:
        return True, ""
    env, secrets = _session._shell_env(MCP_DIR)
    with tempfile.TemporaryDirectory(prefix="mcp_pyc_") as tmp_pycache:
        env["PYTHONPYCACHEPREFIX"] = tmp_pycache
        try:
            check = subprocess.run(
                [sys.executable, "-m", "py_compile", *py_files],
                cwd=MCP_DIR,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                shell=False,
            )
        except OSError as err:
            return False, _session._scrub(f"Refused: failed to run py_compile: {err}", secrets)
    if check.returncode != 0:
        out = _session._scrub(f"{check.stdout}{check.stderr}".strip(), secrets)
        return False, f"Refused: py_compile failed:\n{out}"
    return True, ""


def _run_mcp_bridge_tests() -> tuple[bool, str]:
    tests_dir = MCP_DIR / "tests"
    if not tests_dir.is_dir():
        return True, ""
    env, secrets = _session._shell_env(MCP_DIR)
    has_pytest = importlib.util.find_spec("pytest") is not None
    cmd = (
        [sys.executable, "-m", "pytest", "-q"]
        if has_pytest
        else [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]
    )
    try:
        proc = subprocess.run(
            cmd,
            cwd=MCP_DIR,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return False, "Refused: mcp-bridge tests timed out after 120s"
    except OSError as err:
        return False, _session._scrub(f"Refused: failed to run mcp-bridge tests: {err}", secrets)
    if proc.returncode != 0:
        out = _session._scrub((proc.stdout + ("\n" + proc.stderr if proc.stderr else "")).strip(), secrets)
        return False, f"Refused: mcp-bridge tests failed:\n{out}"
    return True, ""


mcp = MCPServer("party-quest-local")


@mcp.tool()
def worktree(
    action: Literal["list", "new", "use", "done"] = "list",
    branch: str = "",
    base: str = "origin/main",
) -> str:
    """Manage party-quest git worktrees and roots: list, new, use, or done."""
    if action == "list":
        sandbox_desc = "enabled" if _runner._sandbox_enabled() else "disabled"
        lines = [
            f"ACTIVE_ROOT={_active_repo_root()}",
            f"REPO_ROOT={REPO_ROOT}",
            f"MCP_FILE={Path(__file__).resolve()}",
            f"SANDBOX={sandbox_desc}",
            f"PID={os.getpid()}",
            _run(["git", "worktree", "list"], cwd=REPO_ROOT),
        ]
        return _maybe_prepend_context("\n".join(lines))

    if action == "new":
        target = _validate_ref(branch, "branch name", disallow_main=True)
        base_ref = _validate_ref(base, "base ref")
        out = _run(["./.agents/bin/worktree.sh", "new", target, base_ref], cwd=REPO_ROOT, timeout=120)
        if out.startswith("exit_code=0\n"):
            wt_path = (WORKTREES_DIR / target).resolve()
            if wt_path.is_dir():
                _set_active_repo_root(wt_path)
                _STATE.reset_sent_rules()
                return _maybe_prepend_context(f"{out}\nACTIVE_ROOT={wt_path}")
        return _maybe_prepend_context(out)

    if action == "use":
        if not branch.strip() or branch.strip() == "main":
            _set_active_repo_root(REPO_ROOT)
            return _maybe_prepend_context(f"ACTIVE_ROOT={REPO_ROOT}")
        target = _validate_ref(branch, "branch name")
        wt_path = (WORKTREES_DIR / target).resolve()
        if not wt_path.is_dir() or not wt_path.is_relative_to(WORKTREES_DIR):
            raise ValueError(f"Worktree not found: {wt_path}")
        _set_active_repo_root(wt_path)
        wt_script = wt_path / ".agents/bin/worktree.sh"
        if wt_script.is_file():
            inc_out = _run(["./.agents/bin/worktree.sh", "include"], cwd=wt_path, timeout=30)
            if not inc_out.startswith("exit_code=0\n"):
                return _maybe_prepend_context(f"ACTIVE_ROOT={wt_path}\nWARNING: worktree.sh include failed:\n{inc_out}")
        return _maybe_prepend_context(f"ACTIVE_ROOT={wt_path}")

    if action == "done":
        target = _validate_ref(branch, "branch name")
        wt_path = (WORKTREES_DIR / target).resolve()
        was_active = _active_repo_root() == wt_path
        out = _run(["./.agents/bin/worktree.sh", "done", target], cwd=REPO_ROOT, timeout=120)
        if out.startswith("exit_code=0\n") and was_active:
            _set_active_repo_root(REPO_ROOT)
            return _maybe_prepend_context(f"{out}\nACTIVE_ROOT={REPO_ROOT}")
        return _maybe_prepend_context(out)

    raise ValueError(f"Invalid worktree action: {action}")


def _check_party_quest_shell_guards(cleaned: str, run_cwd: Path, root: Path) -> tuple[bool, list[str], str]:
    """Run party-quest shell guardrails and hooks. Returns (allowed, pre_notes, block_reason)."""
    pre_notes: list[str] = []
    blocked_review = _parser._shell_invokes_blocked_review(cleaned)
    if blocked_review:
        return False, pre_notes, blocked_review
    hook_bypass = _parser._shell_bypasses_git_hooks(cleaned)
    if hook_bypass:
        return False, pre_notes, hook_bypass
    bulk_push_flag = _parser._shell_git_push_has_bulk_flag(cleaned)
    if bulk_push_flag:
        return False, pre_notes, f"Refused: git push {bulk_push_flag} is blocked. Push a single feature branch."

    push_targets = _parser._shell_git_push_targets(cleaned, run_cwd, _current_branch)
    ok_pkill, pkill_note = _hooks._run_no_pkill_hook(cleaned, run_cwd, root, MCP_DIR)
    if not ok_pkill:
        return False, pre_notes, pkill_note
    if pkill_note:
        pre_notes.append(pkill_note)
    if push_targets is not None:
        for target_branch in push_targets:
            if target_branch in {"main", "master", "HEAD"}:
                return False, pre_notes, f"Refused: cannot push '{target_branch}'. Use a feature branch."
            ok_push, push_note = _hooks._run_pre_push_hook(target_branch, root, MCP_DIR)
            if not ok_push:
                return False, pre_notes, push_note
            if push_note:
                pre_notes.append(push_note)
    return True, pre_notes, ""


@mcp.tool()
def shell(
    command: str,
    cwd: str = "",
    repo: Literal["party-quest", "mcp-bridge"] = "party-quest",
    worktree: str = "",
    wait_seconds: int = 25,
    background: bool = False,
) -> str:
    """Run a sandboxed bash command in party-quest (active/specified worktree) or mcp-bridge.

    Strips GH_TOKEN, wraps in macOS sandbox-exec when available, and enforces
    .agents/hooks/no-pkill.py and .githooks/ guards for party-quest.
    If the command is still running after wait_seconds (or background=True), returns a job_id to poll
    or kill via shell_job so long commands like check.sh or ui-gallery.sh never hit MCP timeouts.
    """
    cleaned = command.strip()
    if not cleaned:
        raise ValueError("command must be non-empty")
    wait = max(0, min(_runner.SHELL_MAX_WAIT_SECONDS, int(wait_seconds)))
    root = _resolve_git_root(repo, worktree=worktree)
    run_cwd = _runner._resolve_shell_cwd(root, cwd)

    pre_notes: list[str] = []
    if repo == "party-quest":
        allowed, pre_notes, block_reason = _check_party_quest_shell_guards(cleaned, run_cwd, root)
        if not allowed:
            return _prepend_context_for(block_reason, root, worktree)

    _runner._prune_shell_jobs()
    env, secrets = _session._shell_env(MCP_DIR)
    if _runner._sandbox_enabled():
        profile = _runner._build_sandbox_profile(root, repo, repo_root=REPO_ROOT, mcp_dir=MCP_DIR)
        argv = ["/usr/bin/sandbox-exec", "-p", profile, "/bin/bash", "-lc", cleaned]
    else:
        argv = ["/bin/bash", "-lc", cleaned]

    try:
        proc = subprocess.Popen(
            argv,
            cwd=run_cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            shell=False,
            start_new_session=True,
        )
    except OSError as err:
        out = _session._scrub(f"exit_code=127\nFailed to execute shell command: {err}", secrets)
        return _prepend_context_for(out, root, worktree) if repo == "party-quest" else out

    job_id = uuid.uuid4().hex[:10]
    job = _runner._ShellJob(job_id, cleaned, run_cwd, repo, root, worktree, proc, secrets)
    with _runner._SHELL_JOBS_LOCK:
        _runner._SHELL_JOBS[job_id] = job

    if not background and wait > 0:
        job.done_event.wait(timeout=wait)

    res, done = _runner._format_shell_result(job)
    if pre_notes:
        res = "\n".join(pre_notes + [res]).strip()
    if done:
        with _runner._SHELL_JOBS_LOCK:
            _runner._SHELL_JOBS.pop(job_id, None)
    return _prepend_context_for(res, root, worktree) if repo == "party-quest" else res


@mcp.tool()
def shell_job(
    job_id: str,
    action: Literal["poll", "kill"] = "poll",
    wait_seconds: int = 25,
) -> str:
    """Poll output/completion of a background shell job or kill it."""
    jid = job_id.strip()
    with _runner._SHELL_JOBS_LOCK:
        job = _runner._SHELL_JOBS.get(jid)
    if job is None:
        raise ValueError(f"Unknown or expired shell job_id: {job_id}")
    if action == "kill":
        job.kill()
        res, done = _runner._format_shell_result(job)
        if done:
            with _runner._SHELL_JOBS_LOCK:
                _runner._SHELL_JOBS.pop(jid, None)
        return res
    if action == "poll":
        wait = max(0, min(_runner.SHELL_MAX_WAIT_SECONDS, int(wait_seconds)))
        if wait > 0 and not job.done_event.is_set():
            job.done_event.wait(timeout=wait)
        res, done = _runner._format_shell_result(job)
        if done:
            with _runner._SHELL_JOBS_LOCK:
                _runner._SHELL_JOBS.pop(jid, None)
        return res
    raise ValueError(f"Invalid shell_job action: {action}")


@mcp.tool()
def git_commit(
    message: str,
    repo: Literal["party-quest", "mcp-bridge"] = "party-quest",
    paths: list[str] | None = None,
    worktree: str = "",
) -> str:
    """Run repo checks/hooks, then stage (all or specified paths) and commit in party-quest or mcp-bridge."""
    if not message.strip():
        raise ValueError("message must be non-empty")
    root = _resolve_git_root(repo, worktree=worktree)
    if repo == "mcp-bridge":
        ok_compile, compile_err = _py_compile_mcp_bridge()
        if not ok_compile:
            return compile_err
        ok_tests, test_err = _run_mcp_bridge_tests()
        if not ok_tests:
            return test_err
        add_out = _stage_paths(MCP_DIR, "mcp-bridge", paths)
        if not add_out.startswith("exit_code=0\n"):
            return f"Refused: git add failed:\n{add_out}"
        return _run(["git", "commit", "-m", message], cwd=MCP_DIR)

    has_pre_commit = (root / ".githooks/pre-commit").is_file()
    ok_hook, hook_note = _hooks._run_pre_commit_hook(root, MCP_DIR)
    if not ok_hook:
        return _prepend_context_for(hook_note, root, worktree)
    add_out = _stage_paths(root, "party-quest", paths)
    if not add_out.startswith("exit_code=0\n"):
        return _prepend_context_for(f"Refused: git add failed:\n{add_out}", root, worktree)
    # Skip re-running .githooks/pre-commit inside git commit when we just ran it above.
    commit_cmd = ["git", "commit", "--no-verify", "-m", message] if has_pre_commit else ["git", "commit", "-m", message]
    out = _run(commit_cmd, cwd=root)
    res = f"{hook_note}\n{out}".strip() if (hook_note and hook_note not in out) else out
    return _prepend_context_for(res, root, worktree)


@mcp.tool()
def git_fetch(
    remote: str = "origin",
    ref: str = "",
    prune: bool = False,
    repo: Literal["party-quest", "mcp-bridge"] = "party-quest",
    worktree: str = "",
) -> str:
    """Fetch remote refs from a git remote without modifying the working tree."""
    root = _resolve_git_root(repo, worktree=worktree)
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", remote):
        raise ValueError("Invalid remote name")
    cmd = ["git", "fetch"]
    if prune:
        cmd.append("--prune")
    cmd.extend(["--", remote])
    target_ref = ref.strip()
    if target_ref:
        cmd.append(_validate_ref(target_ref, "ref"))
    out = _run(cmd, cwd=root, timeout=60)
    return out if repo == "mcp-bridge" else _prepend_context_for(out, root, worktree)


@mcp.tool()
def git_push(
    remote: str = "origin",
    branch: str = "",
    force_with_lease: bool = False,
    repo: Literal["party-quest", "mcp-bridge"] = "party-quest",
    worktree: str = "",
) -> str:
    """Run hooks (for party-quest), then push the current (or specified) branch (optionally with --force-with-lease)."""
    root = _resolve_git_root(repo, worktree=worktree)
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", remote):
        raise ValueError("Invalid remote name")
    target_branch = branch.strip() or _current_branch(root)
    if target_branch.startswith("refs/heads/"):
        target_branch = target_branch[len("refs/heads/") :]
    if repo == "mcp-bridge":
        if target_branch == "HEAD":
            raise ValueError(f"Invalid or detached branch: {target_branch}")
        if force_with_lease and target_branch in {"main", "master"}:
            return f"Refused: cannot force-push '{target_branch}' on mcp-bridge."
        target_branch = _validate_ref(target_branch, "branch name")
        cmd = ["git", "push"]
        if force_with_lease:
            cmd.append("--force-with-lease")
        cmd.extend(["--", remote, target_branch])
        return _run(cmd, cwd=MCP_DIR, timeout=60)

    if target_branch in {"main", "master", "HEAD"}:
        return _prepend_context_for(
            f"Refused: cannot push '{target_branch}'. Use a feature branch.", root, worktree
        )
    target_branch = _validate_ref(target_branch, "branch name")
    has_pre_push = (root / ".githooks/pre-push").is_file()
    ok_hook, hook_note = _hooks._run_pre_push_hook(target_branch, root, MCP_DIR)
    if not ok_hook:
        return _prepend_context_for(hook_note, root, worktree)
    # Skip re-running .githooks/pre-push inside git push when we just ran it above.
    push_cmd = ["git", "push", "-u"]
    if has_pre_push:
        push_cmd.append("--no-verify")
    if force_with_lease:
        push_cmd.append("--force-with-lease")
    push_cmd.extend(["--", remote, target_branch])
    out = _run(push_cmd, cwd=root, timeout=60)
    if not out.startswith("exit_code=0\n"):
        out = _hooks._append_mcp_review_hint(out)
    res = f"{hook_note}\n{out}".strip() if (hook_note and hook_note not in out) else out
    return _prepend_context_for(res, root, worktree)


@mcp.tool()
def create_pr(
    title: str, body: str, base: str = "main", draft: bool = False, worktree: str = ""
) -> str:
    """Run reviewer gate hooks, then open a GitHub PR for the active (or specified) party-quest branch."""
    active_root = _resolve_party_quest_root(worktree)
    branch = _current_branch(active_root)
    if branch in {"main", "master", "HEAD"}:
        return _prepend_context_for(
            f"Refused: currently on '{branch}'. Switch to a feature branch first.", active_root, worktree
        )
    base_ref = _validate_ref(base, "base branch")
    hook_note = ""
    if not draft:
        ok_hook, hook_note = _hooks._run_pre_push_hook(branch, active_root, MCP_DIR)
        if not ok_hook:
            return _prepend_context_for(hook_note, active_root, worktree)
    out = _gh._create_github_pr_api(active_root, branch, base_ref, title, body, draft)
    res = f"{hook_note}\n{out}".strip() if hook_note else out
    return _prepend_context_for(res, active_root, worktree)


@mcp.tool()
def update_pr(
    number: int,
    title: str = "",
    body: str | None = None,
    base: str = "",
    draft: bool | None = None,
    repo: Literal["party-quest", "mcp-bridge"] = "party-quest",
    worktree: str = "",
) -> str:
    """Update an existing GitHub PR's title, body, base branch, or draft status via the GitHub API."""
    if number <= 0:
        raise ValueError("number must be > 0")
    root = _resolve_git_root(repo, worktree=worktree)
    patch_payload: dict[str, object] = {}
    if title.strip():
        patch_payload["title"] = title
    if body is not None:
        patch_payload["body"] = body
    if base.strip():
        patch_payload["base"] = _validate_ref(base, "base branch")
    if not patch_payload and draft is None:
        raise ValueError("Provide at least one of title, body, base, or draft to update")

    def _finish(text: str) -> str:
        return _prepend_context_for(text, root, worktree) if repo == "party-quest" else text

    pr_dict: dict = {}
    pre_notes: list[str] = []
    needs_pr_gate_check = repo == "party-quest" and (draft is False or "base" in patch_payload)
    if needs_pr_gate_check:
        ok_get, get_data = _gh._github_api_get(root, f"pulls/{number}")
        if not ok_get:
            return _finish(str(get_data))
        if isinstance(get_data, dict):
            pr_dict = get_data
        current_draft = bool(pr_dict.get("draft"))
        head_ref = ((pr_dict.get("head") or {}).get("ref") or "").strip()
        current_base = ((pr_dict.get("base") or {}).get("ref") or "").strip()
        effective_base = str(patch_payload.get("base") or current_base)
        transitioning_ready = draft is False and current_draft
        effective_draft = current_draft if draft is None else draft
        retargeting_non_draft = (
            "base" in patch_payload
            and str(patch_payload["base"]) != current_base
            and not effective_draft
        )
        if transitioning_ready or retargeting_non_draft:
            if not head_ref or not effective_base:
                return _finish(f"Refused: PR #{number} response missing head/base ref for review gate.")
            ok_hook, hook_note = _hooks._run_pre_push_hook(head_ref, root, MCP_DIR)
            if not ok_hook:
                return _finish(hook_note)
            if hook_note:
                pre_notes.append(hook_note)

    rest_patched = False
    if patch_payload:
        ok, data = _gh._github_api_request(root, "PATCH", f"pulls/{number}", payload=patch_payload, timeout=30)
        if not ok:
            return _finish(str(data))
        rest_patched = True
        if isinstance(data, dict):
            pr_dict = data

    if draft is not None:
        if not pr_dict:
            ok_get, get_data = _gh._github_api_get(root, f"pulls/{number}")
            if not ok_get:
                return _finish(str(get_data))
            if isinstance(get_data, dict):
                pr_dict = get_data
        current_draft = pr_dict.get("draft")
        node_id = (pr_dict.get("node_id") or "").strip()
        if current_draft is not draft:
            prefix = (
                "Note: PR metadata (title/body/base) was updated via REST PATCH, "
                "but the draft status toggle failed.\n"
                if rest_patched
                else ""
            )
            if not node_id:
                return _finish(f"{prefix}exit_code=1\nPR #{number} response missing node_id for draft status update.")
            mutation = (
                "mutation($id: ID!) { convertPullRequestToDraft(input: {pullRequestId: $id}) "
                "{ pullRequest { isDraft url } } }"
                if draft
                else "mutation($id: ID!) { markPullRequestReadyForReview(input: {pullRequestId: $id}) "
                "{ pullRequest { isDraft url } } }"
            )
            ok_gql, gql_data = _gh._github_graphql_request(root, mutation, variables={"id": node_id}, timeout=30)
            if not ok_gql:
                return _finish(f"{prefix}{gql_data}")

    url = (pr_dict.get("html_url") or "").strip()
    out = f"exit_code=0\nUpdated PR #{number}" + (f"\n{url}" if url else "")
    if pre_notes:
        out = "\n".join(pre_notes + [out]).strip()
    return _finish(out)


@mcp.tool()
def view_prs(
    number: int = 0,
    state: Literal["open", "closed", "all"] = "open",
    base: str = "",
    head: str = "",
    limit: int = 20,
    include_files: bool = False,
    include_comments: bool = False,
    include_diff: bool = False,
    repo: Literal["party-quest", "mcp-bridge"] = "party-quest",
    worktree: str = "",
) -> str:
    """List GitHub PRs (number=0) or view details for a specific PR (number>0) via the GitHub REST API."""
    if number < 0:
        raise ValueError("number must be >= 0")
    if limit < 1 or limit > 100:
        raise ValueError("limit must be between 1 and 100")
    root = _resolve_git_root(repo, worktree=worktree)

    def _finish(text: str) -> str:
        return _prepend_context_for(text, root, worktree) if repo == "party-quest" else text

    if number == 0:
        params: dict[str, str | int] = {"state": state, "per_page": limit}
        if base.strip():
            params["base"] = _validate_ref(base, "base branch")
        if head.strip():
            cleaned_head = head.strip()
            if ":" in cleaned_head:
                owner_part, branch_part = cleaned_head.split(":", 1)
                if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner_part):
                    raise ValueError(f"Invalid head owner: {owner_part}")
                params["head"] = f"{owner_part}:{_validate_ref(branch_part, 'head branch')}"
            else:
                branch_part = _validate_ref(cleaned_head, "head branch")
                slug = _gh._github_repo_slug(root)
                owner_part = slug.split("/", 1)[0] if slug and "/" in slug else ""
                params["head"] = f"{owner_part}:{branch_part}" if owner_part else branch_part
        ok, data = _gh._github_api_get(root, "pulls", params=params)
        out = str(data) if not ok else _format_pr_list(data if isinstance(data, list) else [], state)
        return _finish(out)

    ok, pr_data = _gh._github_api_get(root, f"pulls/{number}")
    if not ok:
        return _finish(str(pr_data))
    pr_dict = pr_data if isinstance(pr_data, dict) else {}

    full_head_sha = ((pr_dict.get("head") or {}).get("sha") or "").strip()
    fetch_specs: list[tuple[str, tuple, dict]] = []
    if include_files:
        fetch_specs.append(("files", (root, f"pulls/{number}/files"), {"params": {"per_page": 100}}))
    if include_comments:
        fetch_specs.append(("reviews", (root, f"pulls/{number}/reviews"), {"params": {"per_page": 100}}))
        fetch_specs.append(("review_comments", (root, f"pulls/{number}/comments"), {"params": {"per_page": 100}}))
        fetch_specs.append(("issue_comments", (root, f"issues/{number}/comments"), {"params": {"per_page": 100}}))
    if full_head_sha:
        fetch_specs.append(("check_runs", (root, f"commits/{full_head_sha}/check-runs"), {"params": {"per_page": 100}}))
    if include_diff:
        fetch_specs.append(("diff", (root, f"pulls/{number}"), {"accept": "application/vnd.github.v3.diff", "timeout": 30}))

    fetched: dict[str, tuple[bool, object]] = {}
    if len(fetch_specs) == 1:
        key, args, kwargs = fetch_specs[0]
        fetched[key] = _gh._github_api_get(*args, **kwargs)
    elif fetch_specs:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(fetch_specs)) as pool:
            futs = {key: pool.submit(_gh._github_api_get, *args, **kwargs) for key, args, kwargs in fetch_specs}
            for key, fut in futs.items():
                fetched[key] = fut.result()

    files: list[dict] | None = None
    if include_files:
        ok_f, f_data = fetched["files"]
        if not ok_f:
            return _finish(str(f_data))
        files = f_data if isinstance(f_data, list) else []

    reviews: list[dict] | None = None
    review_comments: list[dict] | None = None
    issue_comments: list[dict] | None = None
    if include_comments:
        for req_key in ("reviews", "review_comments", "issue_comments"):
            ok_c, c_data = fetched[req_key]
            if not ok_c:
                return _finish(str(c_data))
        reviews = fetched["reviews"][1] if isinstance(fetched["reviews"][1], list) else []
        review_comments = fetched["review_comments"][1] if isinstance(fetched["review_comments"][1], list) else []
        issue_comments = fetched["issue_comments"][1] if isinstance(fetched["issue_comments"][1], list) else []

    check_runs: list[dict] | None = None
    if full_head_sha:
        ok_chk, chk_data = fetched["check_runs"]
        if ok_chk and isinstance(chk_data, dict) and isinstance(chk_data.get("check_runs"), list):
            check_runs = chk_data["check_runs"]

    diff: str | None = None
    if include_diff:
        ok_d, d_data = fetched["diff"]
        if not ok_d:
            return _finish(str(d_data))
        diff = str(d_data)

    return _finish(
        _format_pr_detail(
            pr_dict,
            files=files,
            reviews=reviews,
            review_comments=review_comments,
            issue_comments=issue_comments,
            check_runs=check_runs,
            diff=diff,
        )
    )


@mcp.tool()
def stack_link(top_branch: str = "", worktree: str = "") -> str:
    """Link a stack of open GitHub PRs bottom-to-top via the GitHub REST API."""
    active_root = _resolve_party_quest_root(worktree)
    raw_branch = top_branch.strip() or _current_branch(active_root)
    if raw_branch.startswith("refs/heads/"):
        raw_branch = raw_branch[len("refs/heads/") :]
    branch = _validate_ref(raw_branch, "top branch", disallow_main=True)
    out = _gh._link_pr_stack_api(active_root, branch)
    return _prepend_context_for(out, active_root, worktree)


@mcp.tool()
def review(
    action: Literal["context", "record"],
    base: str = "origin/main",
    previous_sha: str = "",
    report: str = "",
    worktree: str = "",
) -> str:
    """Gather context for ('context') or validate and record ('record') an independent subagent code review."""
    active_root = _resolve_party_quest_root(worktree)
    branch = _current_branch(active_root)
    if branch in {"main", "master", "HEAD"}:
        return _prepend_context_for(
            f"Refused: currently on '{branch}'. Switch to a feature branch first.", active_root, worktree
        )
    base_ref = _validate_ref(base, "base ref")
    cfg = _hooks._load_hooks_config(active_root)
    store = _hooks._load_review_store(active_root)
    try:
        tip = subprocess.check_output(
            ["git", "-C", str(active_root), "rev-parse", branch], text=True, stderr=subprocess.PIPE
        ).strip()
    except (subprocess.CalledProcessError, OSError) as err:
        raise ValueError(f"Failed to resolve tip SHA for branch {branch}: {err}") from err

    if action == "context":
        if previous_sha and not re.fullmatch(r"[0-9a-f]{40}", previous_sha):
            raise ValueError(f"Invalid previous_sha: {previous_sha}")
        prev = previous_sha or store.latest_ancestor_review(str(active_root), branch, base_ref, tip)
        cmd = ["./.agents/bin/review-context.sh", str(active_root), branch, base_ref]
        if prev:
            cmd.extend([prev, os.path.join(cfg.REVIEWED_DIR, prev + cfg.REPORT_SUFFIX)])
        ctx_out = _run(cmd, cwd=active_root, timeout=120, max_chars=120_000)
        if not ctx_out.startswith("exit_code=0\n"):
            return _prepend_context_for(
                f"Refused: review-context.sh failed:\n{ctx_out}", active_root, worktree
            )
        reviewer_md_path = active_root / ".agents/agents/reviewer.md"
        reviewer_md = (
            _strip_frontmatter_tools(
                reviewer_md_path.read_text(encoding="utf-8", errors="replace").strip()
            )
            if reviewer_md_path.is_file()
            else ""
        )
        expected_last = store.expected_last_line(branch, tip, base_ref)
        header = (
            f"WORKTREE={active_root}\n"
            f"BRANCH={branch}\n"
            f"TIP_SHA={tip}\n"
            f"BASE={base_ref}\n"
            f"PREVIOUS_SHA={prev or 'none'}\n"
            f"REQUIRED_LAST_LINE={expected_last}\n"
            "INSTRUCTIONS: Delegate this review to an independent invoke_subagent (role 'Code Reviewer'). "
            "Do NOT run review.py or agy. "
            "IMPORTANT: The Code Reviewer subagent has NO MCP or local filesystem tools and can ONLY read "
            "what you inline into its prompt. The review-context.sh output is attached below; if it omits "
            "any large files (>40 KB) or truncates (>120,000 chars), YOU (the parent agent) must fetch the "
            "omitted files/diff hunks via client:view_file or shell('git diff ...') and inline them into the "
            "subagent prompt (or split the review by file group) before invoking it. "
            "Focus on real behavioral bugs, missing edge cases, and test quality (tautological assertions, "
            "untested failure paths, or tests that wouldn't fail without the fix)—not just style. "
            "The subagent must follow reviewer.md and the rules below and end its report with "
            "REQUIRED_LAST_LINE verbatim. "
            "Then pass the subagent's full report to review(action='record', report=..., base=...)."
        )
        parts = [header]
        if "\n...[truncated]...\n" in ctx_out:
            parts.append(
                "WARNING: review-context.sh output exceeded 120,000 chars and was truncated in the middle. "
                "The Code Reviewer subagent has no MCP or filesystem tools—fetch omitted files or diff hunks "
                "yourself via client:view_file or shell('git diff ...') and inline them into the subagent prompt "
                "(or split the review by file group)."
            )
        if reviewer_md:
            parts.append(f"== .agents/agents/reviewer.md ==\n{reviewer_md}")
        # review-context.sh already appends all conditional rules (design, style, tests, ui);
        # add AGENTS.md and always_on rules (except workflow.md) so the reviewer sees them too.
        extra_rules: list[Path] = []
        agents_md = active_root / ".agents/AGENTS.md"
        if agents_md.is_file():
            extra_rules.append(agents_md)
        rules_dir = active_root / ".agents/rules"
        if rules_dir.is_dir():
            for rule_file in sorted(rules_dir.glob("*.md")):
                if rule_file.name == "workflow.md":
                    continue
                text = rule_file.read_text(encoding="utf-8", errors="replace").strip()
                rel_rule = rule_file.relative_to(active_root).as_posix()
                if f"== {rel_rule}" in ctx_out:
                    continue
                if _parse_frontmatter(text).get("trigger") == "always_on":
                    extra_rules.append(rule_file)
        for rule_path in extra_rules:
            rel_rule = rule_path.relative_to(active_root).as_posix()
            parts.append(f"== {rel_rule} ==\n{rule_path.read_text(encoding='utf-8', errors='replace').strip()}")
        parts.append(f"== review-context.sh ==\n{ctx_out}")
        return _prepend_context_for("\n\n".join(parts), active_root, worktree)

    if action == "record":
        cleaned = report.strip()
        if not cleaned:
            raise ValueError("report must be non-empty when action='record'")
        ok, msg = store.record_review_report(str(active_root), branch, base_ref, cleaned, expected_sha=tip)
        if not ok:
            return _prepend_context_for(f"Refused: {msg}", active_root, worktree)
        has_blocking_fn = getattr(cfg, "has_blocking_findings", lambda t: cfg.BLOCKING_TAG in t)
        blocking = has_blocking_fn(cleaned)
        status = "has blocking findings" if blocking else "clean (no blocking findings)"
        return _prepend_context_for(
            f"Recorded review for {branch}@{tip} against {base_ref} ({status}).", active_root, worktree
        )

    raise ValueError(f"Invalid review action: {action}")


if __name__ == "__main__":
    mcp.run(transport="stdio")
