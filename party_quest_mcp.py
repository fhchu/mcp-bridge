#!/usr/bin/env python3
"""Guardrailed local stdio MCP server for local git repos (with Antigravity parity for party-quest)."""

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


def _default_repos_search_dirs() -> list[Path]:
    raw = os.environ.get("MCP_REPOS_DIRS", "").strip()
    if raw:
        return [Path(p).expanduser().resolve() for p in raw.split(os.pathsep) if p.strip()]
    return [(Path.home() / "Documents/GitHub").resolve(), (Path.home() / "Documents").resolve()]


REPOS_SEARCH_DIRS = _default_repos_search_dirs()

_GITHUB_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

BLOCKED_PREFIXES = (".git",)
BLOCKED_NAMES = {".env", "build.env"}
BLOCKED_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".secret")

_STATE = _session.SessionState(lambda: REPO_ROOT, lambda: WORKTREES_DIR)


def _active_repo_root() -> Path:
    return _STATE.active_repo_root()


def _set_active_repo_root(path: Path) -> None:
    _STATE.set_active_repo_root(path)


def _is_party_quest_root(root: Path) -> bool:
    resolved = root.resolve()
    return resolved == REPO_ROOT or resolved.is_relative_to(WORKTREES_DIR)


def _is_party_quest(repo: str, root: Path) -> bool:
    return repo.strip() in {"", "party-quest"} or _is_party_quest_root(root)


def _is_mcp_bridge(repo: str, root: Path) -> bool:
    return repo.strip() == "mcp-bridge" or root.resolve() == MCP_DIR.resolve()


def _repo_has_agent_rules(root: Path) -> bool:
    return (root / ".agents/AGENTS.md").is_file() or (root / ".agents/rules").is_dir()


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


def _maybe_attach_rules(result: str, repo: str, root: Path, worktree: str = "") -> str:
    if _is_party_quest(repo, root) or _repo_has_agent_rules(root):
        return _prepend_context_for(result, root, worktree)
    return result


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


def _git_toplevel(path: Path) -> Path | None:
    """Return the git worktree toplevel for `path`, or None if it is not inside a git repo."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            shell=False,
        )
    except OSError:
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return Path(proc.stdout.strip()).resolve()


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
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            text=True,
            stderr=subprocess.PIPE,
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


def _resolve_generic_worktree(repo_root: Path, worktree: str) -> Path:
    cleaned = worktree.strip()
    if not cleaned or cleaned == "main":
        return repo_root
    raw_path = Path(cleaned).expanduser()
    if raw_path.is_absolute():
        resolved = raw_path.resolve()
        if not resolved.is_dir():
            raise ValueError(f"Worktree not found: {resolved}")
        return _git_toplevel(resolved) or resolved
    wt_dir = (repo_root / ".claude/worktrees").resolve()
    target = _validate_ref(cleaned, "worktree name")
    wt_path = (wt_dir / target).resolve()
    if not wt_path.is_dir() or not wt_path.is_relative_to(wt_dir):
        raise ValueError(f"Worktree not found: {wt_path}")
    return wt_path


def _resolve_git_root(
    repo: str = "party-quest",
    worktree: str = "",
    *,
    require_git: bool = True,
) -> Path:
    """Resolve `repo` to a local directory.

    Accepts:
    - 'party-quest' (or empty): active party-quest root / worktree
    - 'mcp-bridge': MCP_DIR
    - Any existing absolute / '~' / relative path (resolved to git toplevel when require_git=True)
    - Any directory name found under REPOS_SEARCH_DIRS (default ~/Documents/GitHub, ~/Documents)
    """
    cleaned = repo.strip() or "party-quest"
    if cleaned == "party-quest":
        return _resolve_party_quest_root(worktree)
    if cleaned == "mcp-bridge":
        if worktree.strip():
            raise ValueError("worktree parameter is not valid when repo='mcp-bridge'")
        return MCP_DIR

    candidate: Path | None = None
    raw_path = Path(cleaned).expanduser()
    if raw_path.is_absolute() or cleaned.startswith((".", "~")):
        resolved = raw_path.resolve()
        if not resolved.is_dir():
            raise ValueError(f"Repo directory not found: {repo}")
        candidate = resolved
    elif "/" not in cleaned:
        for base_dir in REPOS_SEARCH_DIRS:
            probe = (base_dir / cleaned).resolve()
            if probe.is_dir() and probe.is_relative_to(base_dir.resolve()):
                candidate = probe
                break
        if candidate is None:
            searched = ", ".join(str(d) for d in REPOS_SEARCH_DIRS)
            raise ValueError(
                f"Repository '{repo}' not found in {searched}. "
                "Pass an absolute path or (for GitHub PR tools) an 'owner/repo' slug."
            )
    else:
        resolved = raw_path.resolve()
        if resolved.is_dir():
            candidate = resolved
        else:
            raise ValueError(f"Repo directory not found: {repo}")

    if _is_party_quest_root(candidate):
        if worktree.strip():
            return _resolve_party_quest_root(worktree)
        return _owning_party_quest_root(candidate) or candidate

    if require_git:
        top = _git_toplevel(candidate)
        if top is None:
            raise ValueError(f"Not a git repository: {candidate}")
        return _resolve_generic_worktree(top, worktree) if worktree.strip() else top

    return _resolve_generic_worktree(candidate, worktree) if worktree.strip() else candidate


def _resolve_github_target(repo: str = "party-quest", worktree: str = "") -> tuple[Path | None, str | None]:
    """Resolve `repo` to either (local_root, None) or (None, 'owner/repo') for GitHub API tools."""
    cleaned = repo.strip() or "party-quest"
    if (
        cleaned not in {"party-quest", "mcp-bridge"}
        and _GITHUB_SLUG_RE.fullmatch(cleaned)
        and not Path(cleaned).expanduser().is_dir()
    ):
        if worktree.strip():
            raise ValueError("worktree cannot be combined with a remote 'owner/repo' slug")
        return None, cleaned
    return _resolve_git_root(cleaned, worktree=worktree), None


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
    repo: str,
    paths: list[str] | None,
) -> str:
    if not paths:
        _check_staging_secrets(root)
        return _run(["git", "add", "-A"], cwd=root)
    base_dir = MCP_DIR if _is_mcp_bridge(repo, root) else root
    is_pq = _is_party_quest(repo, root)
    rels: list[str] = []
    for raw_path in paths:
        raw = Path(raw_path).expanduser()
        target = (raw if raw.is_absolute() else base_dir / raw).resolve()
        if not target.is_relative_to(base_dir):
            label = "MCP_DIR" if _is_mcp_bridge(repo, root) else "active repo root"
            raise ValueError(f"Path escapes {label}: {raw_path}")
        if is_pq:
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
    repo: str = "party-quest",
) -> str:
    """Manage git worktrees: list, new, use (party-quest active root), or done.

    Defaults to party-quest; pass any local repo name or path in `repo` to manage its worktrees.
    """
    is_pq = repo.strip() in {"", "party-quest"}
    target_root = REPO_ROOT if is_pq else _resolve_git_root(repo)
    if not is_pq and _is_party_quest_root(target_root):
        is_pq = True
        target_root = REPO_ROOT

    if not is_pq:
        wt_dir = (target_root / ".claude/worktrees").resolve()
        wt_script = target_root / ".agents/bin/worktree.sh"
        if action == "list":
            sandbox_desc = "enabled" if _runner._sandbox_enabled() else "disabled"
            lines = [
                f"TARGET_ROOT={target_root}",
                f"ACTIVE_ROOT={_active_repo_root()}",
                f"MCP_FILE={Path(__file__).resolve()}",
                f"SANDBOX={sandbox_desc}",
                f"PID={os.getpid()}",
                _run(["git", "worktree", "list"], cwd=target_root),
            ]
            return _maybe_attach_rules("\n".join(lines), repo, target_root)
        if action == "new":
            target = _validate_ref(branch, "branch name", disallow_main=True)
            base_ref = _validate_ref(base, "base ref")
            if wt_script.is_file():
                out = _run(["./.agents/bin/worktree.sh", "new", target, base_ref], cwd=target_root, timeout=120)
            else:
                wt_dir.mkdir(parents=True, exist_ok=True)
                wt_path = (wt_dir / target).resolve()
                out = _run(["git", "worktree", "add", "-b", target, str(wt_path), base_ref], cwd=target_root, timeout=120)
            return _maybe_attach_rules(out, repo, target_root)
        if action == "done":
            target = _validate_ref(branch, "branch name")
            if wt_script.is_file():
                out = _run(["./.agents/bin/worktree.sh", "done", target], cwd=target_root, timeout=120)
            else:
                wt_path = (wt_dir / target).resolve()
                out = _run(["git", "worktree", "remove", str(wt_path)], cwd=target_root, timeout=120)
            return _maybe_attach_rules(out, repo, target_root)
        if action == "use":
            raise ValueError(
                "worktree(action='use') sets the default party-quest active worktree; "
                f"for '{repo}', pass repo='{repo}' (and optional worktree=...) directly to tools."
            )
        raise ValueError(f"Invalid worktree action: {action}")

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


def _check_shell_guards(
    cleaned: str, run_cwd: Path, root: Path, repo: str
) -> tuple[bool, list[str], str]:
    """Run applicable shell guardrails and repo hooks. Returns (allowed, pre_notes, block_reason)."""
    pre_notes: list[str] = []
    # Never allow shell to invoke review.py or agy (protects agy quota across all repos).
    blocked_review = _parser._shell_invokes_blocked_review(cleaned)
    if blocked_review:
        return False, pre_notes, blocked_review

    is_pq = _is_party_quest(repo, root)
    has_githooks = (root / ".githooks/pre-commit").is_file() or (root / ".githooks/pre-push").is_file()
    has_pre_push = (root / ".githooks/pre-push").is_file()

    if is_pq or has_githooks:
        hook_bypass = _parser._shell_bypasses_git_hooks(cleaned)
        if hook_bypass:
            return False, pre_notes, hook_bypass

    if is_pq or has_pre_push:
        bulk_push_flag = _parser._shell_git_push_has_bulk_flag(cleaned)
        if bulk_push_flag:
            return False, pre_notes, f"Refused: git push {bulk_push_flag} is blocked. Push a single feature branch."

    ok_pkill, pkill_note = _hooks._run_no_pkill_hook(cleaned, run_cwd, root, MCP_DIR)
    if not ok_pkill:
        return False, pre_notes, pkill_note
    if pkill_note:
        pre_notes.append(pkill_note)

    if is_pq or has_pre_push:
        push_targets = _parser._shell_git_push_targets(cleaned, run_cwd, _current_branch)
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
    repo: str = "party-quest",
    worktree: str = "",
    wait_seconds: int = 25,
    background: bool = False,
) -> str:
    """Run a bash command in any local repo/directory (defaults to party-quest).

    Pass a repo name (e.g. 'party-quest', 'mcp-bridge', 'felichu.dev') or any local path in `repo`.
    Strips GH_TOKEN, wraps in macOS sandbox-exec when available, blocks review.py/agy, and enforces
    repo hooks (.agents/hooks/no-pkill.py, .githooks/) when present in the target repo.
    If the command is still running after wait_seconds (or background=True), returns a job_id to poll
    or kill via shell_job so long commands never hit MCP timeouts.
    """
    cleaned = command.strip()
    if not cleaned:
        raise ValueError("command must be non-empty")
    wait = max(0, min(_runner.SHELL_MAX_WAIT_SECONDS, int(wait_seconds)))
    root = _resolve_git_root(repo, worktree=worktree, require_git=False)
    run_cwd = _runner._resolve_shell_cwd(root, cwd)

    allowed, pre_notes, block_reason = _check_shell_guards(cleaned, run_cwd, root, repo)
    if not allowed:
        return _maybe_attach_rules(block_reason, repo, root, worktree)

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
        return _maybe_attach_rules(out, repo, root, worktree)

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
    return _maybe_attach_rules(res, repo, root, worktree)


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
    repo: str = "party-quest",
    paths: list[str] | None = None,
    worktree: str = "",
) -> str:
    """Run repo checks/hooks (when configured), then stage (all or specified paths) and commit in any local git repo."""
    if not message.strip():
        raise ValueError("message must be non-empty")
    root = _resolve_git_root(repo, worktree=worktree)
    if _is_mcp_bridge(repo, root):
        ok_compile, compile_err = _py_compile_mcp_bridge()
        if not ok_compile:
            return compile_err
        ok_tests, test_err = _run_mcp_bridge_tests()
        if not ok_tests:
            return test_err
        add_out = _stage_paths(MCP_DIR, repo, paths)
        if not add_out.startswith("exit_code=0\n"):
            return f"Refused: git add failed:\n{add_out}"
        return _run(["git", "commit", "-m", message], cwd=MCP_DIR)

    has_pre_commit = (root / ".githooks/pre-commit").is_file()
    ok_hook, hook_note = _hooks._run_pre_commit_hook(root, MCP_DIR)
    if not ok_hook:
        return _maybe_attach_rules(hook_note, repo, root, worktree)
    add_out = _stage_paths(root, repo, paths)
    if not add_out.startswith("exit_code=0\n"):
        return _maybe_attach_rules(f"Refused: git add failed:\n{add_out}", repo, root, worktree)
    # Skip re-running .githooks/pre-commit inside git commit when we just ran it above.
    commit_cmd = ["git", "commit", "--no-verify", "-m", message] if has_pre_commit else ["git", "commit", "-m", message]
    out = _run(commit_cmd, cwd=root)
    res = f"{hook_note}\n{out}".strip() if (hook_note and hook_note not in out) else out
    return _maybe_attach_rules(res, repo, root, worktree)


@mcp.tool()
def git_fetch(
    remote: str = "origin",
    ref: str = "",
    prune: bool = False,
    repo: str = "party-quest",
    worktree: str = "",
) -> str:
    """Fetch remote refs from a git remote without modifying the working tree in any local git repo."""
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
    return _maybe_attach_rules(out, repo, root, worktree)


@mcp.tool()
def git_push(
    remote: str = "origin",
    branch: str = "",
    force_with_lease: bool = False,
    repo: str = "party-quest",
    worktree: str = "",
) -> str:
    """Run repo pre-push hooks (when configured), then push the current (or specified) branch in any local git repo."""
    root = _resolve_git_root(repo, worktree=worktree)
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", remote):
        raise ValueError("Invalid remote name")
    target_branch = branch.strip() or _current_branch(root)
    if target_branch.startswith("refs/heads/"):
        target_branch = target_branch[len("refs/heads/") :]

    is_mcp = _is_mcp_bridge(repo, root)
    has_pre_push = (root / ".githooks/pre-push").is_file()
    enforces_pr_workflow = (not is_mcp) and (_is_party_quest(repo, root) or has_pre_push)

    if not enforces_pr_workflow:
        if target_branch == "HEAD":
            raise ValueError(f"Invalid or detached branch: {target_branch}")
        if force_with_lease and target_branch in {"main", "master"}:
            return f"Refused: cannot force-push '{target_branch}' on {repo}."
        target_branch = _validate_ref(target_branch, "branch name")
        cmd = ["git", "push"] if is_mcp else ["git", "push", "-u"]
        if force_with_lease:
            cmd.append("--force-with-lease")
        cmd.extend(["--", remote, target_branch])
        out = _run(cmd, cwd=MCP_DIR if is_mcp else root, timeout=60)
        return _maybe_attach_rules(out, repo, root, worktree)

    if target_branch in {"main", "master", "HEAD"}:
        return _maybe_attach_rules(
            f"Refused: cannot push '{target_branch}'. Use a feature branch.", repo, root, worktree
        )
    target_branch = _validate_ref(target_branch, "branch name")
    ok_hook, hook_note = _hooks._run_pre_push_hook(target_branch, root, MCP_DIR)
    if not ok_hook:
        return _maybe_attach_rules(hook_note, repo, root, worktree)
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
    return _maybe_attach_rules(res, repo, root, worktree)


@mcp.tool()
def create_pr(
    title: str,
    body: str,
    base: str = "main",
    draft: bool = False,
    head: str = "",
    repo: str = "party-quest",
    worktree: str = "",
) -> str:
    """Open a GitHub PR via the REST API for any local repo or 'owner/repo' slug (runs pre-push gate when configured)."""
    root, slug = _resolve_github_target(repo, worktree=worktree)

    def _finish(text: str) -> str:
        return _maybe_attach_rules(text, repo, root, worktree) if root is not None else text

    if head.strip():
        raw_head = head.strip()
        if raw_head.startswith("refs/heads/"):
            raw_head = raw_head[len("refs/heads/") :]
        branch = _validate_ref(raw_head, "head branch")
    elif root is not None:
        branch = _current_branch(root)
    else:
        raise ValueError("head branch is required when creating a PR with a remote 'owner/repo' slug")

    if branch in {"main", "master", "HEAD"}:
        return _finish(f"Refused: currently on '{branch}'. Switch to a feature branch first.")
    base_ref = _validate_ref(base, "base branch")

    hook_note = ""
    if root is not None and not draft and (_is_party_quest(repo, root) or (root / ".githooks/pre-push").is_file()):
        ok_hook, hook_note = _hooks._run_pre_push_hook(branch, root, MCP_DIR)
        if not ok_hook:
            return _finish(hook_note)

    out = (
        _gh._create_github_pr_api(root, branch, base_ref, title, body, draft, slug=slug)
        if slug is not None
        else _gh._create_github_pr_api(root, branch, base_ref, title, body, draft)
    )
    res = f"{hook_note}\n{out}".strip() if hook_note else out
    return _finish(res)


@mcp.tool()
def update_pr(
    number: int,
    title: str = "",
    body: str | None = None,
    base: str = "",
    draft: bool | None = None,
    repo: str = "party-quest",
    worktree: str = "",
) -> str:
    """Update an existing GitHub PR's title, body, base branch, or draft status for any local repo or 'owner/repo' slug."""
    if number <= 0:
        raise ValueError("number must be > 0")
    root, slug = _resolve_github_target(repo, worktree=worktree)
    slug_kw: dict[str, object] = {"slug": slug} if slug is not None else {}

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
        return _maybe_attach_rules(text, repo, root, worktree) if root is not None else text

    pr_dict: dict = {}
    pre_notes: list[str] = []
    has_review_gate = root is not None and (_is_party_quest(repo, root) or (root / ".githooks/pre-push").is_file())
    needs_pr_gate_check = has_review_gate and (draft is False or "base" in patch_payload)
    if needs_pr_gate_check:
        ok_get, get_data = _gh._github_api_get(root, f"pulls/{number}", **slug_kw)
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
            assert root is not None
            ok_hook, hook_note = _hooks._run_pre_push_hook(head_ref, root, MCP_DIR)
            if not ok_hook:
                return _finish(hook_note)
            if hook_note:
                pre_notes.append(hook_note)

    rest_patched = False
    if patch_payload:
        ok, data = _gh._github_api_request(
            root, "PATCH", f"pulls/{number}", payload=patch_payload, timeout=30, **slug_kw
        )
        if not ok:
            return _finish(str(data))
        rest_patched = True
        if isinstance(data, dict):
            pr_dict = data

    if draft is not None:
        if not pr_dict:
            ok_get, get_data = _gh._github_api_get(root, f"pulls/{number}", **slug_kw)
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
    repo: str = "party-quest",
    worktree: str = "",
) -> str:
    """List GitHub PRs (number=0) or view details for a specific PR (number>0) for any local repo or 'owner/repo' slug."""
    if number < 0:
        raise ValueError("number must be >= 0")
    if limit < 1 or limit > 100:
        raise ValueError("limit must be between 1 and 100")
    root, slug = _resolve_github_target(repo, worktree=worktree)
    slug_kw: dict[str, object] = {"slug": slug} if slug is not None else {}

    def _finish(text: str) -> str:
        return _maybe_attach_rules(text, repo, root, worktree) if root is not None else text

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
                resolved_slug = slug or (_gh._github_repo_slug(root) if root is not None else None)
                owner_part = resolved_slug.split("/", 1)[0] if resolved_slug and "/" in resolved_slug else ""
                params["head"] = f"{owner_part}:{branch_part}" if owner_part else branch_part
        ok, data = _gh._github_api_get(root, "pulls", params=params, **slug_kw)
        out = str(data) if not ok else _format_pr_list(data if isinstance(data, list) else [], state)
        return _finish(out)

    ok, pr_data = _gh._github_api_get(root, f"pulls/{number}", **slug_kw)
    if not ok:
        return _finish(str(pr_data))
    pr_dict = pr_data if isinstance(pr_data, dict) else {}

    full_head_sha = ((pr_dict.get("head") or {}).get("sha") or "").strip()
    fetch_specs: list[tuple[str, tuple, dict]] = []
    if include_files:
        fetch_specs.append(("files", (root, f"pulls/{number}/files"), {"params": {"per_page": 100}, **slug_kw}))
    if include_comments:
        fetch_specs.append(("reviews", (root, f"pulls/{number}/reviews"), {"params": {"per_page": 100}, **slug_kw}))
        fetch_specs.append(("review_comments", (root, f"pulls/{number}/comments"), {"params": {"per_page": 100}, **slug_kw}))
        fetch_specs.append(("issue_comments", (root, f"issues/{number}/comments"), {"params": {"per_page": 100}, **slug_kw}))
    if full_head_sha:
        fetch_specs.append(
            ("check_runs", (root, f"commits/{full_head_sha}/check-runs"), {"params": {"per_page": 100}, **slug_kw})
        )
    if include_diff:
        fetch_specs.append(
            ("diff", (root, f"pulls/{number}"), {"accept": "application/vnd.github.v3.diff", "timeout": 30, **slug_kw})
        )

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
def stack_link(top_branch: str = "", repo: str = "party-quest", worktree: str = "") -> str:
    """Link a stack of open GitHub PRs bottom-to-top via the GitHub REST API for any local repo or 'owner/repo' slug."""
    root, slug = _resolve_github_target(repo, worktree=worktree)
    if top_branch.strip():
        raw_branch = top_branch.strip()
    elif root is not None:
        raw_branch = _current_branch(root)
    else:
        raise ValueError("top_branch is required when linking a stack with a remote 'owner/repo' slug")
    if raw_branch.startswith("refs/heads/"):
        raw_branch = raw_branch[len("refs/heads/") :]
    branch = _validate_ref(raw_branch, "top branch", disallow_main=True)
    out = (
        _gh._link_pr_stack_api(root, branch, slug=slug)
        if slug is not None
        else _gh._link_pr_stack_api(root, branch)
    )
    return _maybe_attach_rules(out, repo, root, worktree) if root is not None else out


@mcp.tool()
def review(
    action: Literal["context", "record"],
    base: str = "origin/main",
    previous_sha: str = "",
    report: str = "",
    repo: str = "party-quest",
    worktree: str = "",
) -> str:
    """Gather context for ('context') or validate and record ('record') an independent subagent code review."""
    active_root = _resolve_git_root(repo, worktree=worktree)
    branch = _current_branch(active_root)
    if branch in {"main", "master", "HEAD"}:
        return _maybe_attach_rules(
            f"Refused: currently on '{branch}'. Switch to a feature branch first.", repo, active_root, worktree
        )
    base_ref = _validate_ref(base, "base ref")
    try:
        cfg = _hooks._load_hooks_config(active_root)
        store = _hooks._load_review_store(active_root)
    except (FileNotFoundError, RuntimeError, OSError):
        return _maybe_attach_rules(
            f"Refused: {active_root} does not configure .agents/ review scripts (config.py / review_store.py).",
            repo,
            active_root,
            worktree,
        )
    try:
        tip = subprocess.check_output(
            ["git", "-C", str(active_root), "rev-parse", branch],
            stdin=subprocess.DEVNULL,
            text=True,
            stderr=subprocess.PIPE,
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
            return _maybe_attach_rules(
                f"Refused: review-context.sh failed:\n{ctx_out}", repo, active_root, worktree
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
        return _maybe_attach_rules("\n\n".join(parts), repo, active_root, worktree)

    if action == "record":
        cleaned = report.strip()
        if not cleaned:
            raise ValueError("report must be non-empty when action='record'")
        ok, msg = store.record_review_report(str(active_root), branch, base_ref, cleaned, expected_sha=tip)
        if not ok:
            return _maybe_attach_rules(f"Refused: {msg}", repo, active_root, worktree)
        has_blocking_fn = getattr(cfg, "has_blocking_findings", lambda t: cfg.BLOCKING_TAG in t)
        blocking = has_blocking_fn(cleaned)
        status = "has blocking findings" if blocking else "clean (no blocking findings)"
        return _maybe_attach_rules(
            f"Recorded review for {branch}@{tip} against {base_ref} ({status}).", repo, active_root, worktree
        )

    raise ValueError(f"Invalid review action: {action}")


if __name__ == "__main__":
    mcp.run(transport="stdio")
