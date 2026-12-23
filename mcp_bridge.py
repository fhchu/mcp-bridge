#!/usr/bin/env python3
"""Minimal stdio MCP server bridging Gemini desktop to an unsandboxed macOS Aqua shell runner."""

import hashlib
import os
import re
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Literal

from mcp.server.mcpserver import MCPServer

import gui_runner as _gui
import hooks as _hooks
import session as _session

MCP_DIR = Path(__file__).resolve().parent
DEFAULT_WORKTREE_DIR = ".worktrees"


def _default_repo_root() -> Path:
    raw = (
        os.environ.get("REPO_ROOT", "").strip()
        or _session._load_mcp_config(MCP_DIR).get("REPO_ROOT", "").strip()
    )
    return Path(raw).expanduser().resolve() if raw else (Path.home() / "Documents").resolve()


def _default_repos_search_dirs() -> list[Path]:
    raw = (
        os.environ.get("MCP_REPOS_DIRS", "").strip()
        or _session._load_mcp_config(MCP_DIR).get("MCP_REPOS_DIRS", "").strip()
    )
    if raw:
        return [Path(p).expanduser().resolve() for p in raw.split(os.pathsep) if p.strip()]
    return [(Path.home() / "Documents/GitHub").resolve(), (Path.home() / "Documents").resolve()]


REPO_ROOT = _default_repo_root()
REPOS_SEARCH_DIRS = _default_repos_search_dirs()

_SENT_RULE_DIGESTS: set[str] = set()
_SENT_RULE_LOCK = threading.Lock()


def _claim_rule_digest(digest: str) -> bool:
    with _SENT_RULE_LOCK:
        if digest in _SENT_RULE_DIGESTS:
            return False
        _SENT_RULE_DIGESTS.add(digest)
        return True


def _maybe_prepend_context(result: str, root: Path | None = None) -> str:
    target_root = root if root is not None else REPO_ROOT
    session_note = _hooks._run_session_start_hooks(target_root, MCP_DIR)
    prefix_parts: list[str] = []
    ctx = _hooks._load_always_on_context(target_root)
    if ctx:
        digest = hashlib.sha256(ctx.encode("utf-8")).hexdigest()
        if _claim_rule_digest(digest):
            prefix_parts.append(ctx)
    if session_note:
        prefix_parts.append(session_note + "\n")
    if not prefix_parts:
        return result
    return "".join(prefix_parts) + result


def _registered_worktrees(repo_root: Path) -> list[tuple[Path, str]]:
    """Return `(resolved_path, branch_name)` pairs from `git worktree list --porcelain`."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "list", "--porcelain"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            shell=False,
        )
    except OSError:
        return []
    if proc.returncode != 0:
        return []
    entries: list[tuple[Path, str]] = []
    cur_path: Path | None = None
    cur_branch = ""
    for line in proc.stdout.splitlines():
        if line.startswith("worktree "):
            if cur_path is not None:
                entries.append((cur_path, cur_branch))
            cur_path = Path(line[len("worktree ") :]).resolve()
            cur_branch = ""
        elif line.startswith("branch refs/heads/"):
            cur_branch = line[len("branch refs/heads/") :].strip()
        elif not line.strip() and cur_path is not None:
            entries.append((cur_path, cur_branch))
            cur_path = None
            cur_branch = ""
    if cur_path is not None:
        entries.append((cur_path, cur_branch))
    return entries


def _owning_worktree_root(repo_root: Path, p: Path) -> Path | None:
    resolved_root = repo_root.resolve()
    if not p.is_relative_to(resolved_root):
        return None
    cur = p if p.is_dir() else p.parent
    while cur != resolved_root and cur.is_relative_to(resolved_root):
        if (cur / ".git").exists():
            return cur.resolve()
        cur = cur.parent
    return resolved_root


def _resolve_worktree(repo_root: Path, worktree: str = "") -> Path:
    """Resolve an optional worktree (branch name, 'main', or path) relative to `repo_root`."""
    cleaned = worktree.strip()
    if not cleaned or cleaned == "main":
        return repo_root
    resolved_root = repo_root.resolve()
    raw_path = Path(cleaned).expanduser()
    if raw_path.is_absolute():
        resolved = raw_path.resolve()
        if not resolved.is_dir():
            raise ValueError(f"Worktree not found: {resolved}")
        if resolved == resolved_root:
            return resolved_root
        if resolved.is_relative_to(resolved_root):
            owning = _owning_worktree_root(resolved_root, resolved)
            if owning is not None and owning != resolved_root:
                return owning
            raise ValueError(f"Worktree path must be inside an existing worktree: {worktree}")
        return _session._git_toplevel(resolved) or resolved
    for wt_path, wt_branch in _registered_worktrees(resolved_root):
        if wt_branch == cleaned and wt_path.is_dir():
            return wt_path
    default_wt_dir = (resolved_root / DEFAULT_WORKTREE_DIR).resolve()
    wt_path = (default_wt_dir / cleaned).resolve()
    if wt_path.is_dir() and wt_path.is_relative_to(default_wt_dir):
        return wt_path
    raise ValueError(f"Worktree not found: {cleaned}")


def _resolve_root(repo: str = "", worktree: str = "") -> Path:
    """Resolve `repo` (default '' -> REPO_ROOT, short name in REPOS_SEARCH_DIRS, or path) + `worktree`."""
    cleaned = repo.strip()
    if not cleaned or cleaned == REPO_ROOT.name:
        return _resolve_worktree(REPO_ROOT, worktree)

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
            raise ValueError(f"Repository '{repo}' not found in {searched}. Pass an absolute path.")
    else:
        resolved = raw_path.resolve()
        if resolved.is_dir():
            candidate = resolved
        else:
            raise ValueError(f"Repo directory not found: {repo}")

    return _resolve_worktree(candidate, worktree)


def _resolve_shell_cwd(root: Path, cwd: str) -> Path:
    cleaned = cwd.strip()
    if not cleaned or cleaned == ".":
        return root
    raw = Path(cleaned).expanduser()
    target = (raw if raw.is_absolute() else root / raw).resolve()
    if not target.is_dir():
        raise ValueError(f"cwd directory not found: {cwd}")
    return target


_QUOTED_RE = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")
_AGY_CMD_RE = re.compile(
    r"(?:^|[;&|(\n`])\s*(?:(?:\w+=\S+|env|nohup|time|command|exec|sudo)\s+)*(?:\S*/)?agy(?=$|[;&|)\s`])"
)


def _shell_invokes_agy(command: str) -> str | None:
    """Return a block message if the shell command invokes agy (to avoid spending agy quota)."""
    if _AGY_CMD_RE.search(_QUOTED_RE.sub(" ", command)):
        return (
            "Blocked: Do not invoke agy in shell (to avoid spending agy quota). "
            "Review changes directly in the main session, or ask the user to run it externally."
        )
    return None


def _check_shell_guards(cleaned: str, run_cwd: Path, root: Path) -> tuple[bool, list[str], str]:
    """Run agy quota guard and .agents/hooks.json PreToolUse hooks. Returns (allowed, pre_notes, block_reason)."""
    pre_notes: list[str] = []
    blocked_agy = _shell_invokes_agy(cleaned)
    if blocked_agy:
        return False, pre_notes, blocked_agy

    ok_hooks, hook_note = _hooks._run_pre_tool_use_hooks(cleaned, run_cwd, root, MCP_DIR)
    if not ok_hooks:
        return False, pre_notes, hook_note
    if hook_note:
        pre_notes.append(hook_note)

    return True, pre_notes, ""


mcp = MCPServer("mcp-bridge")


@mcp.tool()
def shell(
    command: str = "",
    action: Literal["run", "poll", "kill"] = "run",
    job_id: str = "",
    cwd: str = "",
    repo: str = "",
    worktree: str = "",
    wait_seconds: int = 25,
    background: bool = False,
) -> str:
    """Run an unsandboxed bash command in any local repo/directory (action='run'), or poll/kill an in-turn background job — check .agents/AGENTS.md when orienting in a repo.

    Routes through the macOS Aqua LaunchAgent (so git, gh, GUI apps, and host dev tools work natively),
    blocks agy, enforces .agents/hooks.json PreToolUse hooks when present, and returns a job_id if still
    running after wait_seconds (or background=True).
    """
    wait = max(0, min(_gui.SHELL_MAX_WAIT_SECONDS, int(wait_seconds)))

    if action in {"poll", "kill"}:
        jid = job_id.strip()
        with _gui._SHELL_JOBS_LOCK:
            job = _gui._SHELL_JOBS.get(jid)
        if job is None:
            raise ValueError(f"Unknown or expired shell job_id: {job_id}")
        if action == "kill":
            job.kill()
        elif wait > 0 and not job.done_event.is_set():
            job.done_event.wait(timeout=wait)
        res, done = _gui._format_shell_result(job)
        if done:
            with _gui._SHELL_JOBS_LOCK:
                _gui._SHELL_JOBS.pop(jid, None)
        return res

    if action != "run":
        raise ValueError(f"Invalid shell action: {action}")

    cleaned = command.strip()
    if not cleaned:
        raise ValueError("command must be non-empty when action='run'")
    root = _resolve_root(repo, worktree=worktree)
    run_cwd = _resolve_shell_cwd(root, cwd)

    allowed, pre_notes, block_reason = _check_shell_guards(cleaned, run_cwd, root)
    if not allowed:
        return block_reason

    gui_token = _gui._gui_runner_token(MCP_DIR)
    if not gui_token:
        return (
            f"exit_code=1\nGUI_RUNNER_TOKEN is not set. Run {MCP_DIR / 'setup.sh'} in Terminal "
            "to install and start the macOS Aqua LaunchAgent."
        )

    _gui._prune_shell_jobs()
    _, secrets = _session._shell_env(MCP_DIR)
    jid = uuid.uuid4().hex[:10]
    job = _gui._GuiJob(
        jid,
        cleaned,
        cwd=run_cwd,
        token=gui_token,
        port=_gui._gui_runner_port(MCP_DIR),
        mcp_dir=MCP_DIR,
        secrets=secrets,
    )

    with _gui._SHELL_JOBS_LOCK:
        _gui._SHELL_JOBS[jid] = job

    if not background and wait > 0:
        job.done_event.wait(timeout=wait)

    res, done = _gui._format_shell_result(job)
    if pre_notes:
        res = "\n".join(pre_notes + [res]).strip()
    if done:
        with _gui._SHELL_JOBS_LOCK:
            _gui._SHELL_JOBS.pop(jid, None)
    return _maybe_prepend_context(res, root=root)


if __name__ == "__main__":
    mcp.run(transport="stdio")
