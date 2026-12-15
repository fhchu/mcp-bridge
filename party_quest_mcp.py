#!/usr/bin/env python3
"""Guardrailed local stdio MCP server for party-quest."""

import base64
import concurrent.futures
import hashlib
import importlib.util
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Literal

from mcp.server.mcpserver import MCPServer
from mcp_types import ImageContent, TextContent

import github_api as _gh
import hooks as _hooks
import session as _session
import shell_runner as _runner
from github_api import (
    GITHUB_API_VERSION,
    GITHUB_STACKS_API_VERSION,
    _github_repo_slug,
    _github_token,
    _ssl_context,
)
from hooks import (
    _append_mcp_review_hint,
    _is_ui_turn_event,
    _load_hooks_config,
    _load_review_store,
    _resolve_branch_tip,
)
from session import (
    NAMED_STALE_TTL_SECONDS,
    PPID_STALE_TTL_SECONDS,
    SECRET_ENV_KEYS,
    STAGED_IMAGE_TTL_SECONDS,
    STATE_DIR_PREFIX,
    SessionState,
    _atomic_write_bytes,
    _atomic_write_text,
    _pid_is_dead,
    _resolve_staged_images_dir,
    _scrub,
)
from shell_parser import (
    _git_subcommand_index,
    _parse_shell_commands,
    _shell_bypasses_git_hooks,
    _shell_git_push_has_bulk_flag,
    _shell_git_push_targets as _shell_parser_git_push_targets,
    _shell_invokes_blocked_review,
    _shell_invokes_gh_pr_create,
    _shell_invokes_git_commit,
)
from shell_runner import (
    SHELL_JOB_TTL_SECONDS,
    SHELL_MAX_JOBS,
    SHELL_MAX_OUTPUT_CHARS,
    SHELL_MAX_WAIT_SECONDS,
    _SHELL_JOBS,
    _SHELL_JOBS_LOCK,
    _ShellJob,
    _cleanup_shell_jobs,
    _dirty_ui_files,
    _format_shell_result,
    _prune_shell_jobs,
    _resolve_shell_cwd,
    _sandbox_enabled,
    _snapshot_ui_files,
)
from text_utils import (
    _ANSI_RE,
    MAX_PR_SECTION_CHARS,
    _format_pr_detail,
    _format_pr_list,
    _match_rule_glob,
    _parse_frontmatter,
    _parse_rule_paths,
    _rewrite_workflow_for_mcp,
    _sbpl_escape,
    _strip_ansi,
    _strip_frontmatter_tools,
    _truncate_text,
    _validate_ref,
)

REPO_ROOT = Path(os.environ.get("REPO_ROOT", Path.home() / "Documents/party-quest")).resolve()
MCP_DIR = Path(__file__).resolve().parent
WORKTREES_DIR = (REPO_ROOT / ".claude/worktrees").resolve()
EXTRA_ROOTS = [
    MCP_DIR,
    *(Path(p).expanduser().resolve() for p in os.environ.get("EXTRA_ROOTS", "").split(":") if p.strip()),
]

BLOCKED_PREFIXES = (".git",)
BLOCKED_NAMES = {".env", "build.env"}
BLOCKED_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".secret")
IMAGE_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
BINARY_IMAGE_SUFFIXES = set(IMAGE_MIME_TYPES)
MAX_READ_BYTES = 2_000_000
MAX_READ_OUTPUT_CHARS = 100_000
MAX_IMAGE_BYTES = 10_000_000
STAGED_IMAGES_DIR = _resolve_staged_images_dir()

_STATE = SessionState(lambda: REPO_ROOT, lambda: WORKTREES_DIR)


def _active_repo_root() -> Path:
    return _STATE.active_repo_root()


def _set_active_repo_root(path: Path) -> None:
    _STATE.set_active_repo_root(path)


def _reset_turn_id(root: Path | None = None) -> None:
    _STATE.reset_turn_id(root=root)


def _load_mcp_env() -> dict[str, str]:
    return _session._load_mcp_env(MCP_DIR)


def _mcp_env() -> tuple[dict[str, str], dict[str, str]]:
    return _session._mcp_env(MCP_DIR)


def _shell_env() -> tuple[dict[str, str], dict[str, str]]:
    return _session._shell_env(MCP_DIR)


def _cleanup_stale_state_dirs(
    base_dir: Path | None = None,
    *,
    ppid_ttl_seconds: float = PPID_STALE_TTL_SECONDS,
    named_ttl_seconds: float = NAMED_STALE_TTL_SECONDS,
) -> int:
    return _session._cleanup_stale_state_dirs(
        _STATE.state_dir(),
        base_dir=base_dir,
        ppid_ttl_seconds=ppid_ttl_seconds,
        named_ttl_seconds=named_ttl_seconds,
    )


def _cleanup_stale_staged_images(
    images_dir: Path | None = None,
    *,
    ttl_seconds: float = STAGED_IMAGE_TTL_SECONDS,
) -> int:
    target_dir = images_dir if images_dir is not None else STAGED_IMAGES_DIR
    return _session._cleanup_stale_staged_images(target_dir, ttl_seconds=ttl_seconds)


def _load_matching_conditional_rules(touched_path: Path, root: Path) -> str:
    return _hooks._load_matching_conditional_rules(touched_path, root, _STATE)


def _load_always_on_context(root: Path | None = None) -> str:
    target_root = root if root is not None else _active_repo_root()
    return _hooks._load_always_on_context(target_root, STAGED_IMAGES_DIR)


def _maybe_prepend_context(result: str, root: Path | None = None) -> str:
    target_root = root if root is not None else _active_repo_root()
    ctx = _load_always_on_context(target_root)
    if not ctx:
        return result
    digest = hashlib.sha256(ctx.encode("utf-8")).hexdigest()
    if not _STATE.claim_context_digest(digest):
        return result
    return ctx + result


def _prepend_context_for(
    result: str, root: Path, worktree: str, *, touched_path: Path | None = None
) -> str:
    out = result
    if touched_path is not None:
        cond = _load_matching_conditional_rules(touched_path, root)
        if cond:
            out = cond + out
    if worktree.strip() or root != _active_repo_root():
        return _maybe_prepend_context(out, root=root)
    return _maybe_prepend_context(out)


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


def _safe_path(rel_path: str, for_write: bool = False, root: Path | None = None) -> Path:
    active_root = root if root is not None else _active_repo_root()
    allowed_roots = list(dict.fromkeys([active_root, REPO_ROOT, *EXTRA_ROOTS]))
    raw = Path(rel_path).expanduser()
    p = (raw if raw.is_absolute() else active_root / raw).resolve()
    matched_root = next((r for r in allowed_roots if p.is_relative_to(r)), None)
    if matched_root is None:
        raise ValueError("Path escapes ALLOWED_ROOTS")
    owning_pq = _owning_party_quest_root(p)
    rel = p.relative_to(owning_pq) if owning_pq is not None else p.relative_to(matched_root)
    reason = _check_blocked_path(rel, p.suffix)
    if reason:
        raise ValueError(reason)
    if for_write and (p in allowed_roots or (owning_pq is not None and p == owning_pq)):
        raise ValueError("Cannot overwrite a root directory")
    return p


def _github_api_request(
    cwd: Path,
    method: str,
    endpoint: str,
    *,
    params: dict[str, str | int] | None = None,
    payload: dict | list | None = None,
    accept: str = "application/vnd.github+json",
    api_version: str = GITHUB_API_VERSION,
    timeout: int = 20,
) -> tuple[bool, object]:
    return _gh._github_api_request(
        cwd,
        method,
        endpoint,
        params=params,
        payload=payload,
        accept=accept,
        api_version=api_version,
        timeout=timeout,
        env_fn=_mcp_env,
    )


def _github_api_get(
    cwd: Path,
    endpoint: str,
    *,
    params: dict[str, str | int] | None = None,
    accept: str = "application/vnd.github+json",
    api_version: str = GITHUB_API_VERSION,
    timeout: int = 20,
) -> tuple[bool, object]:
    return _github_api_request(
        cwd,
        "GET",
        endpoint,
        params=params,
        accept=accept,
        api_version=api_version,
        timeout=timeout,
    )


def _github_graphql_request(
    cwd: Path,
    query: str,
    variables: dict | None = None,
    *,
    timeout: int = 30,
) -> tuple[bool, object]:
    return _gh._github_graphql_request(cwd, query, variables, timeout=timeout, env_fn=_mcp_env)


# TODO(cleanup): Remove legacy before-bash.py / _open_pr_base_api fallback once all
# party-quest worktrees are rebased past f766b7b (PR #415).
def _open_pr_base_api(cwd: Path, branch: str) -> str | None:
    return _gh._open_pr_base_api(cwd, branch, api_get_fn=_github_api_get)


def _create_github_pr_api(
    cwd: Path, head: str, base: str, title: str, body: str, draft: bool
) -> str:
    return _gh._create_github_pr_api(
        cwd, head, base, title, body, draft, api_request_fn=_github_api_request
    )


def _link_pr_stack_api(cwd: Path, top_branch: str) -> str:
    return _gh._link_pr_stack_api(
        cwd, top_branch, api_get_fn=_github_api_get, api_request_fn=_github_api_request
    )


def _drop_stale_review_records(root: Path, branch: str) -> None:
    _hooks._drop_stale_review_records(
        root,
        branch,
        load_hooks_config_fn=_load_hooks_config,
        graphql_fn=_github_graphql_request,
    )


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


def _run_no_pkill_hook(command_line: str, cwd: Path, root: Path | None = None) -> tuple[bool, str]:
    target_root = root if root is not None else _active_repo_root()
    return _hooks._run_no_pkill_hook(command_line, cwd, target_root, MCP_DIR)


def _run_pre_commit_hook(root: Path | None = None) -> tuple[bool, str]:
    target_root = root if root is not None else _active_repo_root()
    return _hooks._run_pre_commit_hook(target_root, MCP_DIR)


def _run_pre_push_hook(branch: str, root: Path | None = None, tip: str = "") -> tuple[bool, str]:
    target_root = root if root is not None else _active_repo_root()
    return _hooks._run_pre_push_hook(
        branch,
        target_root,
        MCP_DIR,
        tip=tip,
        resolve_tip_fn=_resolve_branch_tip,
        drop_stale_fn=_drop_stale_review_records,
    )


# TODO(cleanup): Remove legacy before-bash.py fallback once all party-quest worktrees
# are rebased past f766b7b (PR #415).
def _run_before_bash_hook(command_line: str, cwd: Path, root: Path | None = None) -> tuple[bool, str]:
    target_root = root if root is not None else _active_repo_root()
    return _hooks._run_before_bash_hook(command_line, cwd, target_root, MCP_DIR)


def _log_turn_event(kind: str, value: str, root: Path | None = None) -> None:
    target_root = root if root is not None else _active_repo_root()
    _hooks._log_turn_event(kind, value, target_root, _STATE, load_hooks_config_fn=_load_hooks_config)


def _run_ui_shots_hook(root: Path | None = None) -> tuple[bool, str]:
    target_root = root if root is not None else _active_repo_root()
    return _hooks._run_ui_shots_hook(
        target_root, _STATE, MCP_DIR, load_hooks_config_fn=_load_hooks_config
    )


def _build_sandbox_profile(root: Path, repo: Literal["party-quest", "mcp-bridge"]) -> str:
    return _runner._build_sandbox_profile(root, repo, repo_root=REPO_ROOT, mcp_dir=MCP_DIR)


def _current_branch(cwd: Path) -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd, text=True, stderr=subprocess.PIPE
        ).strip()
    except (subprocess.CalledProcessError, OSError) as err:
        raise ValueError(f"Failed to determine current git branch in {cwd}: {err}") from err


def _shell_git_push_targets(command: str, root: Path) -> list[str] | None:
    """If any command segment runs `git ... push`, return target branch names (or None)."""
    return _shell_parser_git_push_targets(command, root, _current_branch)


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


def _run_edit_diagnostics(path: Path, root: Path) -> str:
    """Run fast, non-blocking single-file static checks after write_file/edit_file."""
    suffix = path.suffix.lower()
    if not suffix:
        try:
            with path.open("r", encoding="utf-8", errors="replace") as f:
                first_line = f.readline(200)
        except OSError:
            first_line = ""
        if first_line.startswith("#!"):
            if "python" in first_line:
                suffix = ".py"
            elif re.search(r"\b(?:ba|da|k|z)?sh\b", first_line):
                suffix = ".sh"
    env, secrets = _shell_env()

    checks: list[tuple[str, list[str], Path, int, bool]] = []
    tmp_pycache: tempfile.TemporaryDirectory[str] | None = None

    if suffix == ".py":
        tmp_pycache = tempfile.TemporaryDirectory(prefix="mcp_pyc_")
        env["PYTHONPYCACHEPREFIX"] = tmp_pycache.name
        checks.append(("py_compile", [sys.executable, "-m", "py_compile", str(path)], root, 10, False))
    elif suffix == ".gd":
        game_dir = root / "game"
        if path.is_relative_to(game_dir):
            rel = path.relative_to(game_dir).as_posix()
            if shutil.which("gdstyle", path=env.get("PATH")):
                checks.append(
                    ("gdstyle", ["gdstyle", "check", "--no-color", "--max-warnings", "0", rel], game_dir, 10, False)
                )
            if shutil.which("godot", path=env.get("PATH")):
                checks.append(
                    (
                        "godot --check-only",
                        ["godot", "--headless", "--path", ".", "--check-only", "--script", f"res://{rel}"],
                        game_dir,
                        12,
                        True,
                    )
                )
    elif suffix == ".go":
        if shutil.which("go", path=env.get("PATH")):
            for sub in ("relay", "backend"):
                sub_dir = root / sub
                if path.is_relative_to(sub_dir):
                    rel_parent = path.parent.relative_to(sub_dir).as_posix()
                    pkg = "." if rel_parent in ("", ".") else f"./{rel_parent}"
                    checks.append((f"go vet ({sub})", ["go", "vet", pkg], sub_dir, 15, False))
                    break
    elif suffix == ".sh":
        if shutil.which("shellcheck", path=env.get("PATH")):
            checks.append(("shellcheck", ["shellcheck", "-x", str(path)], root, 10, False))

    if not checks:
        if tmp_pycache is not None:
            tmp_pycache.cleanup()
        return ""

    blocks: list[str] = []
    try:
        for tool_name, cmd, cwd, timeout, check_godot_errors in checks:
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=cwd,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    shell=False,
                )
            except subprocess.TimeoutExpired:
                blocks.append(f"[diagnostics: {tool_name} timed out after {timeout}s]")
                continue
            except OSError:
                continue

            combined = _scrub(
                _strip_ansi(((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()),
                secrets,
            )
            has_godot_err = check_godot_errors and (
                "SCRIPT ERROR:" in combined or "ERROR: Failed to load script" in combined
            )
            if proc.returncode == 0 and not has_godot_err:
                continue
            out = _truncate_text(combined, 4_000)
            blocks.append(f"[diagnostics: {tool_name} failed (exit {proc.returncode})]\n{out}")
    finally:
        if tmp_pycache is not None:
            tmp_pycache.cleanup()

    return ("\n\n" + "\n\n".join(blocks)) if blocks else ""


def _check_staging_secrets(root: Path, rels: list[str] | None = None) -> None:
    """Fail closed if git status shows any non-deleted blocked/secret file in the staging scope."""
    cmd = ["git", "status", "--porcelain", "-uall", "-z"]
    if rels:
        cmd.extend(["--", *rels])
    action_label = "git add" if rels else "git add -A"
    try:
        st = subprocess.run(cmd, cwd=root, capture_output=True, text=True, shell=False)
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
    rels: list[str] = []
    for raw_path in paths:
        if repo == "mcp-bridge":
            target = (MCP_DIR / raw_path).resolve()
            if not target.is_relative_to(MCP_DIR):
                raise ValueError(f"Path escapes MCP_DIR: {raw_path}")
            rel_path = target.relative_to(MCP_DIR)
            reason = _check_blocked_path(rel_path, target.suffix)
            if reason:
                raise ValueError(f"{reason}: {raw_path}")
            rels.append(rel_path.as_posix())
        else:
            target = _safe_path(raw_path, for_write=True, root=root)
            if not target.is_relative_to(root):
                raise ValueError(f"Path is outside active repo root: {raw_path}")
            rels.append(target.relative_to(root).as_posix())
    _check_staging_secrets(root, rels)
    return _run(["git", "add", "--", *rels], cwd=root)


def _py_compile_mcp_bridge() -> tuple[bool, str]:
    """Compile all top-level Python files in MCP_DIR using a temporary pycache directory."""
    py_files = sorted(str(p) for p in MCP_DIR.glob("*.py") if p.is_file())
    if not py_files:
        return True, ""
    env, secrets = _shell_env()
    with tempfile.TemporaryDirectory(prefix="mcp_pyc_") as tmp_pycache:
        env["PYTHONPYCACHEPREFIX"] = tmp_pycache
        try:
            check = subprocess.run(
                [sys.executable, "-m", "py_compile", *py_files],
                cwd=MCP_DIR,
                env=env,
                capture_output=True,
                text=True,
                shell=False,
            )
        except OSError as err:
            return False, _scrub(f"Refused: failed to run py_compile: {err}", secrets)
    if check.returncode != 0:
        out = _scrub(f"{check.stdout}{check.stderr}".strip(), secrets)
        return False, f"Refused: py_compile failed:\n{out}"
    return True, ""


def _run_mcp_bridge_tests() -> tuple[bool, str]:
    tests_dir = MCP_DIR / "tests"
    if not tests_dir.is_dir():
        return True, ""
    env, secrets = _shell_env()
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
            capture_output=True,
            text=True,
            timeout=120,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return False, "Refused: mcp-bridge tests timed out after 120s"
    except OSError as err:
        return False, _scrub(f"Refused: failed to run mcp-bridge tests: {err}", secrets)
    if proc.returncode != 0:
        out = _scrub((proc.stdout + ("\n" + proc.stderr if proc.stderr else "")).strip(), secrets)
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
        state_desc = "in-memory" if _STATE.use_in_memory() else str(_STATE.state_dir())
        sandbox_desc = "enabled" if _sandbox_enabled() else "disabled"
        lines = [
            f"ACTIVE_ROOT={_active_repo_root()}",
            f"REPO_ROOT={REPO_ROOT}",
            f"MCP_FILE={Path(__file__).resolve()}",
            f"STATE_DIR={state_desc}",
            f"SANDBOX={sandbox_desc}",
            f"PID={os.getpid()}",
            *(f"EXTRA_ROOT={r}" for r in EXTRA_ROOTS),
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
                _reset_turn_id(root=wt_path)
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
        if out.startswith("exit_code=0\n"):
            _reset_turn_id(root=wt_path)
            if was_active:
                _set_active_repo_root(REPO_ROOT)
                _reset_turn_id(root=REPO_ROOT)
                return _maybe_prepend_context(f"{out}\nACTIVE_ROOT={REPO_ROOT}")
        return _maybe_prepend_context(out)

    raise ValueError(f"Invalid worktree action: {action}")


@mcp.tool()
def read_file(
    path: str, start_line: int = 1, end_line: int = 300, worktree: str = ""
) -> str | list[TextContent | ImageContent]:
    """Read lines [start_line, end_line] (1-indexed) from a repo file, or return image content for images."""
    active_root = _resolve_party_quest_root(worktree)
    p = _safe_path(path, root=active_root)
    if not p.is_file():
        raise ValueError(f"File not found: {path}")
    owning_root = _owning_party_quest_root(p)
    in_party_quest = owning_root is not None
    effective_root = owning_root if owning_root is not None else active_root
    suffix = p.suffix.lower()
    if suffix in BINARY_IMAGE_SUFFIXES:
        size = p.stat().st_size
        if size > MAX_IMAGE_BYTES:
            raise ValueError(f"Image exceeds {MAX_IMAGE_BYTES} byte limit ({size} bytes): {path}")
        mime = IMAGE_MIME_TYPES[suffix]
        raw_bytes = p.read_bytes()
        encoded = base64.b64encode(raw_bytes).decode("ascii")
        staged_note = ""
        try:
            path_hash = hashlib.sha256(str(p).encode("utf-8")).hexdigest()[:10]
            staged_path = STAGED_IMAGES_DIR / f"{path_hash}_{p.name}"
            _atomic_write_bytes(staged_path, raw_bytes, mode=0o644, dir_mode=0o755)
            staged_note = f"\nSTAGED_IMAGE={staged_path}"
        except OSError:
            pass
        if in_party_quest:
            _log_turn_event("read", str(p), root=effective_root)
        header = f"# {path} (image, {size} bytes, {mime}){staged_note}"
        if in_party_quest:
            header = _prepend_context_for(header, effective_root, worktree, touched_path=p)
        return [
            TextContent(type="text", text=header),
            ImageContent(type="image", data=encoded, mime_type=mime),
        ]
    size = p.stat().st_size
    if size > MAX_READ_BYTES:
        raise ValueError(f"File exceeds {MAX_READ_BYTES} byte limit ({size} bytes): {path}")
    if in_party_quest:
        _log_turn_event("read", str(p), root=effective_root)
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    total = len(lines)
    start = max(1, start_line)
    if total == 0:
        out = f"# {path} (empty file, 0 lines)"
    elif start > total:
        out = f"# {path} (start_line {start} exceeds {total} lines)"
    else:
        end = min(total, max(start, end_line))
        numbered = [f"{i}: {lines[i - 1]}" for i in range(start, end + 1)]
        out = f"# {path} (lines {start}-{end} of {total})\n" + "\n".join(numbered)
        out = _truncate_text(out, MAX_READ_OUTPUT_CHARS)
    return _prepend_context_for(out, effective_root, worktree, touched_path=p) if in_party_quest else out


@mcp.tool()
def write_file(path: str, content: str, worktree: str = "") -> str:
    """Write full contents to a file inside the active (or specified) root or allowed extra root, running fast inline diagnostics."""
    active_root = _resolve_party_quest_root(worktree)
    p = _safe_path(path, for_write=True, root=active_root)
    if p.is_dir():
        raise ValueError(f"Path is a directory: {path}")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    owning_root = _owning_party_quest_root(p)
    in_party_quest = owning_root is not None
    effective_root = owning_root if owning_root is not None else active_root
    if in_party_quest:
        _log_turn_event("edit", str(p), root=effective_root)
    byte_count = len(content.encode("utf-8"))
    diag_root = effective_root if in_party_quest else (MCP_DIR if p.is_relative_to(MCP_DIR) else p.parent)
    diag = _run_edit_diagnostics(p, diag_root)
    out = f"Wrote {byte_count} bytes to {path}{diag}"
    return _prepend_context_for(out, effective_root, worktree, touched_path=p) if in_party_quest else out


@mcp.tool()
def edit_file(
    path: str, old_string: str, new_string: str, replace_all: bool = False, worktree: str = ""
) -> str:
    """Replace an exact substring in an existing file inside the active (or specified) root or allowed extra root, running fast inline diagnostics."""
    if not old_string:
        raise ValueError("old_string must be non-empty")
    active_root = _resolve_party_quest_root(worktree)
    p = _safe_path(path, for_write=True, root=active_root)
    if not p.is_file():
        raise ValueError(f"File not found: {path}")
    text = p.read_text(encoding="utf-8")
    count = text.count(old_string)
    if count == 0:
        raise ValueError(f"old_string not found in {path}")
    if count > 1 and not replace_all:
        raise ValueError(
            f"old_string matched {count} times in {path}; include more surrounding context or set replace_all=True"
        )
    updated = text.replace(old_string, new_string) if replace_all else text.replace(old_string, new_string, 1)
    p.write_text(updated, encoding="utf-8")
    owning_root = _owning_party_quest_root(p)
    in_party_quest = owning_root is not None
    effective_root = owning_root if owning_root is not None else active_root
    if in_party_quest:
        _log_turn_event("edit", str(p), root=effective_root)
    replaced = count if replace_all else 1
    diag_root = effective_root if in_party_quest else (MCP_DIR if p.is_relative_to(MCP_DIR) else p.parent)
    diag = _run_edit_diagnostics(p, diag_root)
    out = f"Updated {path} ({replaced} replacement(s)){diag}"
    return _prepend_context_for(out, effective_root, worktree, touched_path=p) if in_party_quest else out


def _check_party_quest_shell_guards(cleaned: str, run_cwd: Path, root: Path) -> tuple[bool, list[str], str]:
    """Run party-quest shell guardrails and hooks. Returns (allowed, pre_notes, block_reason)."""
    pre_notes: list[str] = []
    blocked_review = _shell_invokes_blocked_review(cleaned)
    if blocked_review:
        return False, pre_notes, blocked_review
    hook_bypass = _shell_bypasses_git_hooks(cleaned)
    if hook_bypass:
        return False, pre_notes, hook_bypass
    bulk_push_flag = _shell_git_push_has_bulk_flag(cleaned)
    if bulk_push_flag:
        return False, pre_notes, f"Refused: git push {bulk_push_flag} is blocked. Push a single feature branch."

    push_targets = _shell_git_push_targets(cleaned, run_cwd)
    uses_githooks = (
        (root / ".agents/hooks/no-pkill.py").is_file()
        or (root / ".githooks/pre-commit").is_file()
        or (root / ".githooks/pre-push").is_file()
    )
    if uses_githooks:
        ok_pkill, pkill_note = _run_no_pkill_hook(cleaned, run_cwd, root=root)
        if not ok_pkill:
            return False, pre_notes, pkill_note
        if pkill_note:
            pre_notes.append(pkill_note)
        if push_targets is not None:
            for target_branch in push_targets:
                if target_branch in {"main", "master", "HEAD"}:
                    return False, pre_notes, f"Refused: cannot push '{target_branch}'. Use a feature branch."
                ok_push, push_note = _run_pre_push_hook(target_branch, root=root)
                if not ok_push:
                    return False, pre_notes, push_note
                if push_note:
                    pre_notes.append(push_note)
        if _shell_invokes_git_commit(cleaned):
            ok_commit, commit_note = _run_pre_commit_hook(root=root)
            if not ok_commit:
                return False, pre_notes, commit_note
            if commit_note:
                pre_notes.append(commit_note)
        if _shell_invokes_gh_pr_create(cleaned):
            is_draft_pr = any(
                tok in {"--draft", "-d"}
                for seg in _parse_shell_commands(cleaned)
                if Path(seg[0]).name == "gh"
                for tok in seg[1:]
            )
            if not is_draft_pr:
                try:
                    pr_branch = _current_branch(run_cwd)
                except ValueError:
                    pr_branch = ""
                if pr_branch and pr_branch not in {"main", "master", "HEAD"}:
                    ok_pr, pr_note = _run_pre_push_hook(pr_branch, root=root)
                    if not ok_pr:
                        return False, pre_notes, pr_note
                    if pr_note:
                        pre_notes.append(pr_note)
    else:
        # TODO(cleanup): Remove legacy before-bash.py branch once all party-quest worktrees
        # are rebased past f766b7b (PR #415).
        all_push_resolved = False
        if push_targets is not None:
            all_push_resolved = True
            for target_branch in push_targets:
                if target_branch in {"main", "master", "HEAD"}:
                    return False, pre_notes, f"Refused: cannot push '{target_branch}'. Use a feature branch."
                pr_base = _open_pr_base_api(root, target_branch)
                if pr_base is None:
                    all_push_resolved = False
                elif pr_base:
                    _drop_stale_review_records(root, target_branch)
                    cmd_str = f"gh pr create --head {shlex.quote(target_branch)} --base {shlex.quote(pr_base)}"
                    ok_pr_gate, pr_note = _run_before_bash_hook(cmd_str, root, root=root)
                    if not ok_pr_gate:
                        return False, pre_notes, pr_note
                    if pr_note:
                        pre_notes.append(pr_note)
        hook_cmd: str | None = cleaned
        if push_targets is not None and all_push_resolved:
            non_push_segs = [
                seg
                for seg in _parse_shell_commands(cleaned)
                if not ((sub := _git_subcommand_index(seg)) is not None and sub[0] == "push")
            ]
            hook_cmd = " ; ".join(shlex.join(seg) for seg in non_push_segs) if non_push_segs else None
        if hook_cmd is not None:
            ok_hook, hook_note = _run_before_bash_hook(hook_cmd, run_cwd, root=root)
            if not ok_hook:
                return False, pre_notes, hook_note
            if hook_note:
                pre_notes.append(hook_note)

    # Run ui-shots-on-stop.py last so refused commands do not burn its one-time retry latch.
    if _shell_invokes_git_commit(cleaned) or _shell_invokes_gh_pr_create(cleaned):
        ok_ui, ui_note = _run_ui_shots_hook(root=root)
        if not ok_ui:
            return False, pre_notes, ui_note
        if ui_note:
            pre_notes.append(ui_note)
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

    Runs inside a macOS sandbox (no outbound internet, writes restricted to the active repo/tmp/caches,
    credentials and GH_TOKEN blocked) and enforces .agents/hooks/no-pkill.py and .githooks/
    (with .agents/hooks/before-bash.py fallback for older worktrees) for party-quest.
    If the command is still running after wait_seconds (or background=True), returns a job_id to poll
    or kill via shell_job so long commands like check.sh or ui-gallery.sh never hit MCP timeouts.
    """
    cleaned = command.strip()
    if not cleaned:
        raise ValueError("command must be non-empty")
    wait = max(0, min(SHELL_MAX_WAIT_SECONDS, int(wait_seconds)))
    root = _resolve_git_root(repo, worktree=worktree)
    run_cwd = _resolve_shell_cwd(root, cwd)

    pre_notes: list[str] = []
    if repo == "party-quest":
        allowed, pre_notes, block_reason = _check_party_quest_shell_guards(cleaned, run_cwd, root)
        if not allowed:
            return _prepend_context_for(block_reason, root, worktree)
    elif repo == "mcp-bridge" and _shell_invokes_git_commit(cleaned):
        ok_compile, compile_err = _py_compile_mcp_bridge()
        if not ok_compile:
            return compile_err
        ok_tests, test_err = _run_mcp_bridge_tests()
        if not ok_tests:
            return test_err

    ui_snapshot_before = _snapshot_ui_files(root) if repo == "party-quest" else None
    _prune_shell_jobs()
    env, secrets = _shell_env()
    if _sandbox_enabled():
        profile = _build_sandbox_profile(root, repo)
        argv = ["/usr/bin/sandbox-exec", "-p", profile, "/bin/bash", "-lc", cleaned]
    else:
        argv = ["/bin/bash", "-lc", cleaned]

    try:
        proc = subprocess.Popen(
            argv,
            cwd=run_cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            shell=False,
            start_new_session=True,
        )
    except OSError as err:
        out = _scrub(f"exit_code=127\nFailed to execute shell command: {err}", secrets)
        return _prepend_context_for(out, root, worktree) if repo == "party-quest" else out

    job_id = uuid.uuid4().hex[:10]
    job = _ShellJob(
        job_id,
        cleaned,
        run_cwd,
        repo,
        root,
        worktree,
        proc,
        secrets,
        ui_snapshot_before=ui_snapshot_before,
        log_turn_event_fn=_log_turn_event,
        reset_turn_id_fn=_reset_turn_id,
    )
    with _SHELL_JOBS_LOCK:
        _SHELL_JOBS[job_id] = job

    if not background and wait > 0:
        job.done_event.wait(timeout=wait)

    res, done = _format_shell_result(job)
    if pre_notes:
        res = "\n".join(pre_notes + [res]).strip()
    if done:
        with _SHELL_JOBS_LOCK:
            _SHELL_JOBS.pop(job_id, None)
    return _prepend_context_for(res, root, worktree) if repo == "party-quest" else res


@mcp.tool()
def shell_job(
    job_id: str,
    action: Literal["poll", "kill"] = "poll",
    wait_seconds: int = 25,
) -> str:
    """Poll output/completion of a background shell job or kill it."""
    jid = job_id.strip()
    with _SHELL_JOBS_LOCK:
        job = _SHELL_JOBS.get(jid)
    if job is None:
        raise ValueError(f"Unknown or expired shell job_id: {job_id}")
    if action == "kill":
        job.kill()
        res, done = _format_shell_result(job)
        if done:
            with _SHELL_JOBS_LOCK:
                _SHELL_JOBS.pop(jid, None)
        return res
    if action == "poll":
        wait = max(0, min(SHELL_MAX_WAIT_SECONDS, int(wait_seconds)))
        if wait > 0 and not job.done_event.is_set():
            job.done_event.wait(timeout=wait)
        res, done = _format_shell_result(job)
        if done:
            with _SHELL_JOBS_LOCK:
                _SHELL_JOBS.pop(jid, None)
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

    if (root / ".githooks/pre-commit").is_file():
        ok_hook, hook_note = _run_pre_commit_hook(root=root)
    else:
        # TODO(cleanup): Remove legacy before-bash.py fallback once all worktrees rebase past f766b7b.
        ok_hook, hook_note = _run_before_bash_hook(f"git commit -m {shlex.quote(message)}", root, root=root)
    if not ok_hook:
        return _prepend_context_for(hook_note, root, worktree)
    ok_ui, ui_reason = _run_ui_shots_hook(root=root)
    if not ok_ui:
        return _prepend_context_for(ui_reason, root, worktree)
    add_out = _stage_paths(root, "party-quest", paths)
    if not add_out.startswith("exit_code=0\n"):
        return _prepend_context_for(f"Refused: git add failed:\n{add_out}", root, worktree)
    out = _run(["git", "commit", "-m", message], cwd=root)
    if out.startswith("exit_code=0\n"):
        _reset_turn_id(root=root)
    notes = [n for n in (ui_reason, hook_note) if n and n not in out]
    res = "\n".join(notes + [out]).strip() if notes else out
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
    hook_note = ""
    if (root / ".githooks/pre-push").is_file():
        ok_hook, hook_note = _run_pre_push_hook(target_branch, root=root)
        if not ok_hook:
            return _prepend_context_for(hook_note, root, worktree)
    else:
        # TODO(cleanup): Remove legacy before-bash.py fallback once all worktrees rebase past f766b7b.
        pr_base = _open_pr_base_api(root, target_branch)
        if pr_base:
            _drop_stale_review_records(root, target_branch)
            cmd_str = f"gh pr create --head {shlex.quote(target_branch)} --base {shlex.quote(pr_base)}"
            ok_pr_gate, hook_note = _run_before_bash_hook(cmd_str, root, root=root)
            if not ok_pr_gate:
                return _prepend_context_for(hook_note, root, worktree)
        elif pr_base is None:
            lease_flag = " --force-with-lease" if force_with_lease else ""
            cmd_str = f"git push -u{lease_flag} {shlex.quote(remote)} {shlex.quote(target_branch)}"
            ok_hook, hook_note = _run_before_bash_hook(cmd_str, root, root=root)
            if not ok_hook:
                return _prepend_context_for(hook_note, root, worktree)
    push_cmd = ["git", "push", "-u"]
    if force_with_lease:
        push_cmd.append("--force-with-lease")
    push_cmd.extend(["--", remote, target_branch])
    out = _run(push_cmd, cwd=root, timeout=60)
    if not out.startswith("exit_code=0\n"):
        out = _append_mcp_review_hint(out)
    res = f"{hook_note}\n{out}".strip() if (hook_note and hook_note not in out) else out
    return _prepend_context_for(res, root, worktree)


@mcp.tool()
def create_pr(
    title: str, body: str, base: str = "main", draft: bool = False, worktree: str = ""
) -> str:
    """Run UI-shot and reviewer gate hooks, then open a GitHub PR for the active (or specified) party-quest branch."""
    active_root = _resolve_party_quest_root(worktree)
    branch = _current_branch(active_root)
    if branch in {"main", "master", "HEAD"}:
        return _prepend_context_for(
            f"Refused: currently on '{branch}'. Switch to a feature branch first.", active_root, worktree
        )
    base_ref = _validate_ref(base, "base branch")
    hook_note = ""
    if (active_root / ".githooks/pre-push").is_file():
        if not draft:
            ok_hook, hook_note = _run_pre_push_hook(branch, root=active_root)
            if not ok_hook:
                return _prepend_context_for(hook_note, active_root, worktree)
    else:
        # TODO(cleanup): Remove legacy before-bash.py fallback once all worktrees rebase past f766b7b.
        cmd = ["gh", "pr", "create", "--base", base_ref, "--title", title, "--body", body]
        if draft:
            cmd.append("--draft")
        _drop_stale_review_records(active_root, branch)
        ok_hook, hook_note = _run_before_bash_hook(shlex.join(cmd), active_root, root=active_root)
        if not ok_hook:
            return _prepend_context_for(hook_note, active_root, worktree)
    ok_ui, ui_reason = _run_ui_shots_hook(root=active_root)
    if not ok_ui:
        return _prepend_context_for(ui_reason, active_root, worktree)
    out = _create_github_pr_api(active_root, branch, base_ref, title, body, draft)
    notes = [n for n in (ui_reason, hook_note) if n]
    res = "\n".join(notes + [out]).strip() if notes else out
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
        ok_get, get_data = _github_api_get(root, f"pulls/{number}")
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
            if (root / ".githooks/pre-push").is_file():
                ok_hook, hook_note = _run_pre_push_hook(head_ref, root=root)
            else:
                # TODO(cleanup): Remove legacy before-bash.py fallback once all worktrees rebase past f766b7b.
                _drop_stale_review_records(root, head_ref)
                cmd_str = f"gh pr create --head {shlex.quote(head_ref)} --base {shlex.quote(effective_base)}"
                ok_hook, hook_note = _run_before_bash_hook(cmd_str, root, root=root)
            if not ok_hook:
                return _finish(hook_note)
            if hook_note:
                pre_notes.append(hook_note)
        if transitioning_ready:
            ui_root = root
            if not worktree.strip() and head_ref:
                candidate_wt = (WORKTREES_DIR / head_ref).resolve()
                if (
                    candidate_wt.is_dir()
                    and candidate_wt.is_relative_to(WORKTREES_DIR)
                    and (candidate_wt / ".git").exists()
                ):
                    ui_root = candidate_wt
            ok_ui, ui_note = _run_ui_shots_hook(root=ui_root)
            if not ok_ui:
                return _finish(ui_note)
            if ui_note:
                pre_notes.append(ui_note)

    rest_patched = False
    if patch_payload:
        ok, data = _github_api_request(root, "PATCH", f"pulls/{number}", payload=patch_payload, timeout=30)
        if not ok:
            return _finish(str(data))
        rest_patched = True
        if isinstance(data, dict):
            pr_dict = data

    if draft is not None:
        if not pr_dict:
            ok_get, get_data = _github_api_get(root, f"pulls/{number}")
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
            ok_gql, gql_data = _github_graphql_request(root, mutation, variables={"id": node_id}, timeout=30)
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
                slug = _github_repo_slug(root)
                owner_part = slug.split("/", 1)[0] if slug and "/" in slug else ""
                params["head"] = f"{owner_part}:{branch_part}" if owner_part else branch_part
        ok, data = _github_api_get(root, "pulls", params=params)
        out = str(data) if not ok else _format_pr_list(data if isinstance(data, list) else [], state)
        return _finish(out)

    ok, pr_data = _github_api_get(root, f"pulls/{number}")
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
        fetched[key] = _github_api_get(*args, **kwargs)
    elif fetch_specs:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(fetch_specs)) as pool:
            futs = {key: pool.submit(_github_api_get, *args, **kwargs) for key, args, kwargs in fetch_specs}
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
    out = _link_pr_stack_api(active_root, branch)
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
    cfg = _load_hooks_config(active_root)
    store = _load_review_store(active_root)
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
            "omitted files/diff hunks via read_file or shell('git diff ...') and inline them into the "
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
                "yourself via read_file or shell('git diff ...') and inline them into the subagent prompt "
                "(or split the review by file group)."
            )
        if reviewer_md:
            parts.append(f"== .agents/agents/reviewer.md ==\n{reviewer_md}")
        changed_paths: list[str] = []
        diff_range = f"{prev}..{tip}" if prev else f"{base_ref}...{tip}"
        try:
            diff_names = subprocess.check_output(
                ["git", "-C", str(active_root), "diff", "--name-only", diff_range],
                text=True,
                stderr=subprocess.PIPE,
            )
            changed_paths = [ln.strip() for ln in diff_names.splitlines() if ln.strip()]
        except (subprocess.CalledProcessError, OSError):
            changed_paths = []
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
                elif changed_paths:
                    patterns = _parse_rule_paths(text)
                    if patterns and any(
                        _match_rule_glob(cp, pat) for cp in changed_paths for pat in patterns
                    ):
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
    _cleanup_stale_state_dirs()
    _cleanup_stale_staged_images()
    mcp.run(transport="stdio")
