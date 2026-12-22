#!/usr/bin/env python3
"""Local stdio MCP server for git repos, GitHub PRs, and host tooling (4 capability-driven tools)."""

import hashlib
import os
import re
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Literal

from mcp.server.mcpserver import MCPServer

import github_api as _gh
import gui_runner as _gui
import hooks as _hooks
import session as _session
import shell_parser as _parser
import shell_runner as _runner

MCP_DIR = Path(__file__).resolve().parent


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

_GITHUB_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

BLOCKED_PREFIXES = (".git",)
BLOCKED_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".secret")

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


def _result_ok(result: str) -> bool:
    stripped = result.lstrip()
    if stripped.startswith(("Blocked:", "Refused:")):
        return False
    m = re.match(r"^exit_code=(\d+)", stripped)
    if m:
        return m.group(1) == "0"
    return True


def _finalize_result(
    result: str,
    *,
    tool: str,
    action: str,
    repo_label: str,
    worktree: str = "",
    summary: str = "",
    root: Path | None = None,
    inject_rules: bool = True,
) -> str:
    out = _maybe_prepend_context(result, root=root) if (inject_rules and root is not None) else result
    rules_injected = out is not result and "<repo_rules " in out
    _session._append_audit_log(
        MCP_DIR,
        tool=tool,
        action=action,
        repo=repo_label,
        worktree=worktree,
        summary=summary,
        rules_injected=rules_injected,
        ok=_result_ok(result),
    )
    return out


ALLOWED_ENV_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template"})


def _check_blocked_path(rel: Path, suffix: str) -> str | None:
    parts = rel.parts
    rel_str = rel.as_posix()
    for prefix in BLOCKED_PREFIXES:
        if rel_str == prefix or rel_str.startswith(prefix + "/"):
            return f"Access blocked for {prefix}"
    if any(
        (part.startswith(".env") or part.endswith(".env")) and part.lower() not in ALLOWED_ENV_TEMPLATES
        for part in parts
    ):
        return "Access blocked for env/secret file"
    if suffix.lower() in BLOCKED_SUFFIXES:
        return "Access blocked for key/cert file"
    return None


DEFAULT_WORKTREE_DIR = ".worktrees"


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
    """Return the nearest worktree root (dir containing `.git`) at or under `repo_root` owning `p`, or None."""
    resolved_root = repo_root.resolve()
    if not p.is_relative_to(resolved_root):
        return None
    cur = p if p.is_dir() else p.parent
    while cur != resolved_root and cur.is_relative_to(resolved_root):
        if (cur / ".git").exists():
            return cur.resolve()
        cur = cur.parent
    return resolved_root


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
    use_git_auth: bool = False,
) -> str:
    run_cwd = cwd if cwd is not None else REPO_ROOT
    return _runner._run_subprocess(
        cmd,
        run_cwd,
        MCP_DIR,
        timeout=timeout,
        max_chars=max_chars,
        extra_env=extra_env,
        use_git_auth=use_git_auth,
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
        return _git_toplevel(resolved) or resolved
    target = _session._validate_ref(cleaned, "worktree name")
    for wt_path, wt_branch in _registered_worktrees(resolved_root):
        if wt_branch == target and wt_path.is_dir():
            return wt_path
    default_wt_dir = (resolved_root / DEFAULT_WORKTREE_DIR).resolve()
    wt_path = (default_wt_dir / target).resolve()
    if wt_path.is_dir() and wt_path.is_relative_to(default_wt_dir):
        return wt_path
    raise ValueError(f"Worktree not found: {target}")


def _resolve_git_root(
    repo: str = "",
    worktree: str = "",
    *,
    require_git: bool = True,
) -> Path:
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

    if require_git:
        top = _git_toplevel(candidate)
        if top is None:
            raise ValueError(f"Not a git repository: {candidate}")
        return _resolve_worktree(top, worktree)
    return _resolve_worktree(candidate, worktree)


def _resolve_github_target(repo: str = "", worktree: str = "") -> tuple[Path | None, str | None]:
    """Resolve `repo` to either (local_root, None) or (None, 'owner/repo') for GitHub API tools."""
    cleaned = repo.strip()
    if (
        cleaned
        and cleaned != REPO_ROOT.name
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


def _stage_paths(root: Path, paths: list[str] | None) -> str:
    if not paths:
        _check_staging_secrets(root)
        return _run(["git", "add", "-A"], cwd=root)
    rels: list[str] = []
    for raw_path in paths:
        raw = Path(raw_path).expanduser()
        target = (raw if raw.is_absolute() else root / raw).resolve()
        if not target.is_relative_to(root):
            raise ValueError(f"Path escapes repo root: {raw_path}")
        owning = _owning_worktree_root(root, target)
        if owning is not None and owning != root:
            raise ValueError(f"Path is outside repo root: {raw_path}")
        rel_path = target.relative_to(root)
        reason = _check_blocked_path(rel_path, target.suffix)
        if reason:
            raise ValueError(f"{reason}: {raw_path}")
        rels.append(rel_path.as_posix())
    _check_staging_secrets(root, rels)
    return _run(["git", "add", "--", *rels], cwd=root)


def _check_shell_guards(cleaned: str, run_cwd: Path, root: Path) -> tuple[bool, list[str], str]:
    """Run capability-driven shell guardrails and repo hooks. Returns (allowed, pre_notes, block_reason)."""
    pre_notes: list[str] = []
    blocked_review = _parser._shell_invokes_blocked_review(cleaned)
    if blocked_review:
        return False, pre_notes, blocked_review

    if "git" in cleaned:
        has_pre_commit = _hooks._resolve_git_hook(root, "pre-commit") is not None
        has_pre_push = _hooks._resolve_git_hook(root, "pre-push") is not None

        if has_pre_commit or has_pre_push:
            hook_bypass = _parser._shell_bypasses_git_hooks(cleaned)
            if hook_bypass:
                return False, pre_notes, hook_bypass

        if has_pre_push:
            blocked_push = _parser._shell_invokes_git_push(cleaned)
            if blocked_push:
                return False, pre_notes, blocked_push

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
    """Run a bash command in any local repo/directory (action='run'), or poll/kill an in-turn background job — check .agents/AGENTS.md when orienting in a repo.

    Strips GH_TOKEN, blocks agy, enforces .agents/hooks.json PreToolUse hooks and git hook guards when present,
    and returns a job_id if still running after wait_seconds (or background=True).
    """
    wait = max(0, min(_runner.SHELL_MAX_WAIT_SECONDS, int(wait_seconds)))

    if action in {"poll", "kill"}:
        jid = job_id.strip()
        with _runner._SHELL_JOBS_LOCK:
            job = _runner._SHELL_JOBS.get(jid)
        if job is None:
            raise ValueError(f"Unknown or expired shell job_id: {job_id}")
        if action == "kill":
            job.kill()
        elif wait > 0 and not job.done_event.is_set():
            job.done_event.wait(timeout=wait)
        res, done = _runner._format_shell_result(job)
        if done:
            with _runner._SHELL_JOBS_LOCK:
                _runner._SHELL_JOBS.pop(jid, None)
        return _finalize_result(
            res,
            tool="shell",
            action=action,
            repo_label=repo.strip() or str(REPO_ROOT),
            worktree=worktree,
            summary=f"job_id={jid}",
            inject_rules=False,
        )

    if action != "run":
        raise ValueError(f"Invalid shell action: {action}")

    cleaned = command.strip()
    if not cleaned:
        raise ValueError("command must be non-empty when action='run'")
    root = _resolve_git_root(repo, worktree=worktree, require_git=False)
    run_cwd = _runner._resolve_shell_cwd(root, cwd)

    allowed, pre_notes, block_reason = _check_shell_guards(cleaned, run_cwd, root)
    if not allowed:
        return _finalize_result(
            block_reason,
            tool="shell",
            action="run",
            repo_label=str(root),
            worktree=worktree,
            summary=cleaned,
            root=root,
            inject_rules=False,
        )

    _runner._prune_shell_jobs()
    env, secrets = _session._shell_env(MCP_DIR)
    jid = uuid.uuid4().hex[:10]
    gui_scripts = _gui._gui_runner_scripts(MCP_DIR)
    gui_call = _gui._parse_gui_invocation(cleaned, run_cwd, root, gui_scripts) if gui_scripts else None
    gui_token = _gui._gui_runner_token(MCP_DIR) if gui_call is not None else ""
    if gui_call is not None and gui_token:
        gui_script, gui_args = gui_call
        job: _runner._ShellJob | _gui._GuiJob = _gui._GuiJob(
            jid,
            gui_script,
            gui_args,
            cwd=run_cwd,
            token=gui_token,
            port=_gui._gui_runner_port(MCP_DIR),
            mcp_dir=MCP_DIR,
            secrets=secrets,
        )
    else:
        try:
            proc = subprocess.Popen(
                ["/bin/bash", "-lc", cleaned],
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
            err_out = _session._scrub(f"exit_code=127\nFailed to execute shell command: {err}", secrets)
            return _finalize_result(
                err_out,
                tool="shell",
                action="run",
                repo_label=str(root),
                worktree=worktree,
                summary=cleaned,
                root=root,
                inject_rules=True,
            )
        job = _runner._ShellJob(jid, proc, secrets)

    with _runner._SHELL_JOBS_LOCK:
        _runner._SHELL_JOBS[jid] = job

    if not background and wait > 0:
        job.done_event.wait(timeout=wait)

    res, done = _runner._format_shell_result(job)
    if pre_notes:
        res = "\n".join(pre_notes + [res]).strip()
    if done:
        with _runner._SHELL_JOBS_LOCK:
            _runner._SHELL_JOBS.pop(jid, None)
    return _finalize_result(
        res,
        tool="shell",
        action="run",
        repo_label=str(root),
        worktree=worktree,
        summary=cleaned,
        root=root,
        inject_rules=True,
    )


def _git_push_impl(
    root: Path,
    *,
    remote: str,
    branch: str,
    force_with_lease: bool,
    repo: str,
) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", remote):
        raise ValueError("Invalid remote name")
    target_branch = branch.strip() or _current_branch(root)
    if target_branch.startswith("refs/heads/"):
        target_branch = target_branch[len("refs/heads/") :]

    if target_branch == "HEAD":
        raise ValueError(f"Invalid or detached branch: {target_branch}")
    if force_with_lease and target_branch in {"main", "master"}:
        target_label = repo.strip() or root.name
        return f"Refused: cannot force-push '{target_branch}' on {target_label}."

    target_branch = _session._validate_ref(target_branch, "branch name")
    pre_push_hook = _hooks._resolve_git_hook(root, "pre-push")
    if pre_push_hook is None:
        cmd = ["git", "push", "-u"]
        if force_with_lease:
            cmd.append("--force-with-lease")
        cmd.extend(["--", remote, target_branch])
        return _run(cmd, cwd=root, timeout=60, use_git_auth=True)

    ok_hook, hook_note = _hooks._run_pre_push_hook(
        target_branch, root, MCP_DIR, remote=remote, hook=pre_push_hook
    )
    if not ok_hook:
        return hook_note
    push_cmd = ["git", "push", "-u", "--no-verify"]
    if force_with_lease:
        push_cmd.append("--force-with-lease")
    push_cmd.extend(["--", remote, target_branch])
    out = _run(push_cmd, cwd=root, timeout=60, use_git_auth=True)
    return f"{hook_note}\n{out}".strip() if (hook_note and hook_note not in out) else out


@mcp.tool()
def git(
    action: Literal["commit", "fetch", "push"],
    message: str = "",
    paths: list[str] | None = None,
    push: bool = False,
    remote: str = "origin",
    ref: str = "",
    branch: str = "",
    prune: bool = False,
    force_with_lease: bool = False,
    repo: str = "",
    worktree: str = "",
) -> str:
    """Run guarded git operations in any local repo: 'commit' (optional push=True), 'fetch', or 'push'.

    - 'commit': blocks secret files, stages, runs resolved pre-commit hook once (when present), commits, and optionally pushes.
    - 'fetch': fetches remote refs using GH_TOKEN for github.com HTTPS remotes.
    - 'push': runs resolved pre-push hook once (when present) and pushes using GH_TOKEN HTTPS auth.
    """
    root = _resolve_git_root(repo, worktree=worktree)

    if action == "commit":
        if not message.strip():
            raise ValueError("message must be non-empty when action='commit'")
        add_out = _stage_paths(root, paths)
        if not add_out.startswith("exit_code=0\n"):
            return _finalize_result(
                f"Refused: git add failed:\n{add_out}",
                tool="git",
                action="commit",
                repo_label=str(root),
                worktree=worktree,
                summary=message,
                root=root,
                inject_rules=False,
            )
        pre_commit_hook = _hooks._resolve_git_hook(root, "pre-commit")
        hook_note = ""
        if pre_commit_hook is not None:
            ok_hook, hook_note = _hooks._run_pre_commit_hook(root, MCP_DIR, hook=pre_commit_hook)
            if not ok_hook:
                return _finalize_result(
                    hook_note,
                    tool="git",
                    action="commit",
                    repo_label=str(root),
                    worktree=worktree,
                    summary=message,
                    root=root,
                    inject_rules=False,
                )
        commit_cmd = (
            ["git", "commit", "--no-verify", "-m", message]
            if pre_commit_hook is not None
            else ["git", "commit", "-m", message]
        )
        out = _run(commit_cmd, cwd=root)
        res = f"{hook_note}\n{out}".strip() if (hook_note and hook_note not in out) else out
        if push and out.startswith("exit_code=0\n"):
            push_out = _git_push_impl(
                root,
                remote=remote,
                branch=branch,
                force_with_lease=force_with_lease,
                repo=repo,
            )
            res = f"{res}\n\n== Push ==\n{push_out}".strip()
        return _finalize_result(
            res,
            tool="git",
            action="commit",
            repo_label=str(root),
            worktree=worktree,
            summary=message,
            root=root,
            inject_rules=True,
        )

    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", remote):
        raise ValueError("Invalid remote name")

    if action == "fetch":
        cmd = ["git", "fetch"]
        if prune:
            cmd.append("--prune")
        cmd.extend(["--", remote])
        target_ref = ref.strip()
        if target_ref:
            cmd.append(_session._validate_ref(target_ref, "ref"))
        out = _run(cmd, cwd=root, timeout=60, use_git_auth=True)
        return _finalize_result(
            out,
            tool="git",
            action="fetch",
            repo_label=str(root),
            worktree=worktree,
            summary=f"{remote} {target_ref}".strip(),
            root=root,
            inject_rules=True,
        )

    if action == "push":
        out = _git_push_impl(
            root,
            remote=remote,
            branch=branch,
            force_with_lease=force_with_lease,
            repo=repo,
        )
        return _finalize_result(
            out,
            tool="git",
            action="push",
            repo_label=str(root),
            worktree=worktree,
            summary=f"{remote} {branch}".strip(),
            root=root,
            inject_rules=True,
        )

    raise ValueError(f"Invalid git action: {action}")


@mcp.tool()
def worktree(
    action: Literal["list", "new", "done"] = "list",
    branch: str = "",
    base: str = "origin/main",
    fetch: bool = False,
    repo: str = "",
) -> str:
    """Manage git worktrees (list, new, done) — before editing a repo, read its agents rules and open a worktree; pass worktree on follow-up calls."""
    target_root = _resolve_git_root(repo)
    default_wt_dir = (target_root / DEFAULT_WORKTREE_DIR).resolve()
    wt_script = target_root / ".agents/bin/worktree.sh"

    if action == "list":
        lines = [
            f"REPO_ROOT={target_root}",
            _run(["git", "worktree", "list"], cwd=target_root),
        ]
        return _finalize_result(
            "\n".join(lines),
            tool="worktree",
            action="list",
            repo_label=str(target_root),
            root=target_root,
            inject_rules=True,
        )

    if action == "new":
        target = _session._validate_ref(branch, "branch name", disallow_main=True)
        base_ref = _session._validate_ref(base, "base ref")
        if fetch:
            fetch_out = _run(["git", "fetch", "--", "origin"], cwd=target_root, timeout=60, use_git_auth=True)
            if not fetch_out.startswith("exit_code=0\n"):
                return _finalize_result(
                    f"Refused: git fetch failed:\n{fetch_out}",
                    tool="worktree",
                    action="new",
                    repo_label=str(target_root),
                    worktree=target,
                    summary=f"{target} <- {base_ref}",
                    root=target_root,
                    inject_rules=True,
                )
        if wt_script.is_file():
            out = _run(
                ["./.agents/bin/worktree.sh", "new", target, base_ref],
                cwd=target_root,
                timeout=120,
                use_git_auth=True,
            )
        else:
            default_wt_dir.mkdir(parents=True, exist_ok=True)
            wt_path = (default_wt_dir / target).resolve()
            out = _run(
                ["git", "worktree", "add", "-b", target, str(wt_path), base_ref],
                cwd=target_root,
                timeout=120,
                use_git_auth=True,
            )
        wt_path: Path | None = None
        if out.startswith("exit_code=0\n"):
            for reg_path, reg_branch in _registered_worktrees(target_root):
                if reg_branch == target and reg_path.is_dir():
                    wt_path = reg_path
                    break
            if wt_path is None:
                last_line = next((ln.strip() for ln in reversed(out.splitlines()[1:]) if ln.strip()), "")
                if last_line:
                    cand = Path(last_line).expanduser()
                    if cand.is_absolute() and cand.is_dir():
                        wt_path = cand.resolve()
            if wt_path is None:
                cand = (default_wt_dir / target).resolve()
                if cand.is_dir():
                    wt_path = cand
        if wt_path is not None:
            repo_hint = "" if repo.strip() in {"", REPO_ROOT.name} else f"repo='{repo}', "
            hint = f"Pass {repo_hint}worktree='{target}' (or repo='{wt_path}') on follow-up calls."
            return _finalize_result(
                f"{out}\nWORKTREE_PATH={wt_path}\n{hint}",
                tool="worktree",
                action="new",
                repo_label=str(wt_path),
                worktree=target,
                summary=f"{target} <- {base_ref}",
                root=wt_path,
                inject_rules=True,
            )
        return _finalize_result(
            out,
            tool="worktree",
            action="new",
            repo_label=str(target_root),
            worktree=target,
            summary=f"{target} <- {base_ref}",
            root=target_root,
            inject_rules=True,
        )

    if action == "done":
        target = _session._validate_ref(branch, "branch name")
        if wt_script.is_file():
            out = _run(
                ["./.agents/bin/worktree.sh", "done", target],
                cwd=target_root,
                timeout=120,
                use_git_auth=True,
            )
        else:
            wt_path = next(
                (p for p, b in _registered_worktrees(target_root) if b == target and p.is_dir()),
                (default_wt_dir / target).resolve(),
            )
            out = _run(["git", "worktree", "remove", str(wt_path)], cwd=target_root, timeout=120, use_git_auth=True)
        return _finalize_result(
            out,
            tool="worktree",
            action="done",
            repo_label=str(target_root),
            worktree=target,
            summary=target,
            inject_rules=False,
        )

    raise ValueError(f"Invalid worktree action: {action}")


@mcp.tool()
def pr(
    action: Literal["view", "create", "update", "stack_link"] = "view",
    number: int = 0,
    title: str = "",
    body: str | None = None,
    base: str = "",
    head: str = "",
    draft: bool | None = None,
    stack_link: bool = False,
    state: Literal["open", "closed", "all"] = "open",
    limit: int = 20,
    include_files: bool = False,
    include_comments: bool = False,
    include_diff: bool = False,
    top_branch: str = "",
    repo: str = "",
    worktree: str = "",
) -> str:
    """Manage GitHub PRs via REST/GraphQL for any local repo or remote 'owner/repo' slug.

    Actions: 'view' (list, detail, or head='current' 1-call detail), 'create' (optional stack_link=True), 'update' (title/body/base/draft), 'stack_link'.
    """
    root, slug = _resolve_github_target(repo, worktree=worktree)
    repo_hint = "" if repo.strip() in {"", REPO_ROOT.name} else f"repo='{repo.strip()}', "
    repo_label = str(root) if root is not None else (slug or repo)
    pre_push_hook = _hooks._resolve_git_hook(root, "pre-push") if root is not None else None
    pre_push_hook_fn = (
        (lambda b, r, _h=pre_push_hook: _hooks._run_pre_push_hook(b, r, MCP_DIR, hook=_h, use_cache=True))
        if pre_push_hook is not None
        else None
    )

    if action == "view":
        out = _gh._pr_view(
            root,
            slug,
            number=number,
            state=state,
            base=base,
            head=head,
            limit=limit,
            include_files=include_files,
            include_comments=include_comments,
            include_diff=include_diff,
            current_branch_fn=_current_branch,
        )
        summary = f"#{number}" if number else (head or state)
    elif action == "create":
        out = _gh._pr_create(
            root,
            slug,
            title=title,
            body=body,
            base=base,
            head=head,
            draft=draft,
            stack_link=stack_link,
            current_branch_fn=_current_branch,
            pre_push_hook_fn=pre_push_hook_fn,
            repo_hint=repo_hint,
        )
        summary = title
    elif action == "update":
        out = _gh._pr_update(
            root,
            slug,
            number=number,
            title=title,
            body=body,
            base=base,
            draft=draft,
            pre_push_hook_fn=pre_push_hook_fn,
            repo_hint=repo_hint,
        )
        summary = f"#{number} {title}".strip()
    elif action == "stack_link":
        out = _gh._pr_stack_link(
            root,
            slug,
            top_branch=top_branch,
            head=head,
            current_branch_fn=_current_branch,
            repo_hint=repo_hint,
        )
        summary = top_branch or head
    else:
        raise ValueError(f"Invalid pr action: {action}")

    return _finalize_result(
        out,
        tool="pr",
        action=action,
        repo_label=repo_label,
        worktree=worktree,
        summary=summary,
        root=root,
        inject_rules=(root is not None),
    )


if __name__ == "__main__":
    mcp.run(transport="stdio")
