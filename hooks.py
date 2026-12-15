"""Repo hook runners (.githooks/, no-pkill.py, ui-shots-on-stop.py, legacy before-bash.py) and rules injection."""

import datetime
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

from github_api import _LAST_PR_CLOSES_QUERY, _github_graphql_request, _github_repo_slug
from session import SessionState, _mcp_env, _scrub, _shell_env
from text_utils import (
    _match_rule_glob,
    _parse_frontmatter,
    _parse_rule_paths,
    _rewrite_workflow_for_mcp,
    _strip_ansi,
)

_MCP_REVIEW_HINT = (
    "\n\nMCP workflow: Do NOT run review.py or agy. Instead call "
    "review(action='context', base=...), delegate the review to an independent "
    "invoke_subagent (role 'Code Reviewer'), and save its report via "
    "review(action='record', report=..., base=...)."
)


def _append_mcp_review_hint(text: str) -> str:
    if ".agents/bin/review.py" in text and "MCP workflow: Do NOT run review.py" not in text:
        return text + _MCP_REVIEW_HINT
    return text


def _load_python_module(path: Path, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_hooks_config(root: Path):
    return _load_python_module(root / ".agents/hooks/config.py", "party_quest_hooks_config")


def _load_review_store(root: Path):
    return _load_python_module(root / ".agents/bin/review_store.py", "party_quest_review_store")


def _run_json_hook(
    hook: Path,
    payload: dict,
    target_root: Path,
    *,
    env: dict[str, str],
    secrets: dict[str, str],
    timeout: int,
    block_decision: str,
) -> tuple[bool, str]:
    """Run an Antigravity-protocol JSON hook script and return (allowed, message)."""
    rel_name = hook.name
    try:
        proc = subprocess.run(
            [sys.executable, str(hook)],
            input=json.dumps(payload),
            cwd=target_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"Blocked: .agents/hooks/{rel_name} timed out after {timeout}s"
    except OSError as err:
        return False, _scrub(f"Blocked: failed to run {rel_name}: {err}", secrets)
    raw = _scrub(proc.stdout.strip(), secrets)
    try:
        data = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        err = _scrub((proc.stderr or proc.stdout).strip(), secrets)
        return False, f"Blocked: {rel_name} returned invalid JSON (exit {proc.returncode}): {err}"
    decision = data.get("decision")
    reason = _scrub(str(data.get("reason") or ""), secrets)
    if decision == block_decision:
        return False, reason or f"Blocked by .agents/hooks/{rel_name}"
    if proc.returncode != 0:
        err = _scrub((proc.stderr or proc.stdout).strip(), secrets)
        return False, f"Blocked: {rel_name} exited {proc.returncode}: {err}"
    return True, reason


def _run_no_pkill_hook(
    command_line: str, cwd: Path, target_root: Path, mcp_dir: Path
) -> tuple[bool, str]:
    """Run .agents/hooks/no-pkill.py 1:1 with Antigravity's JSON contract."""
    hook = target_root / ".agents/hooks/no-pkill.py"
    if not hook.is_file():
        return True, ""
    env, secrets = _shell_env(mcp_dir)
    payload = {
        "workspacePaths": [str(target_root)],
        "toolCall": {"args": {"CommandLine": command_line, "Cwd": str(cwd)}},
    }
    return _run_json_hook(
        hook, payload, target_root, env=env, secrets=secrets, timeout=15, block_decision="deny"
    )


def _run_pre_commit_hook(target_root: Path, mcp_dir: Path) -> tuple[bool, str]:
    """Run .githooks/pre-commit directly so commits fail before staging or burning the UI latch."""
    hook = target_root / ".githooks/pre-commit"
    if not hook.is_file():
        return True, ""
    env, secrets = _shell_env(mcp_dir)
    try:
        proc = subprocess.run(
            ["/bin/bash", str(hook)],
            cwd=target_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return False, "Blocked: .githooks/pre-commit timed out after 60s"
    except OSError as err:
        return False, _scrub(f"Blocked: failed to run .githooks/pre-commit: {err}", secrets)
    combined = _scrub(
        _strip_ansi(((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()),
        secrets,
    )
    if proc.returncode != 0:
        return False, combined or f"Blocked by .githooks/pre-commit (exit {proc.returncode})"
    return True, combined


def _resolve_branch_tip(root: Path, branch: str) -> str | None:
    """Resolve branch to a full 40-char commit SHA (trying local branch then origin/<branch>)."""
    for ref in (f"refs/heads/{branch}^{{commit}}", f"refs/remotes/origin/{branch}^{{commit}}"):
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--verify", "-q", ref],
            capture_output=True,
            text=True,
            shell=False,
        )
        if proc.returncode == 0:
            sha = proc.stdout.strip()
            if re.fullmatch(r"[0-9a-f]{40}", sha):
                return sha
    return None


def _drop_stale_review_records(
    root: Path,
    branch: str,
    *,
    load_hooks_config_fn: Callable[[Path], object] = _load_hooks_config,
    graphql_fn: Callable[..., tuple[bool, object]] = _github_graphql_request,
) -> None:
    """Prune review records for `branch` written before its last closed PR via GraphQL.

    .githooks/pre-push's own drop_stale_records() calls `gh api graphql`, which fails
    silently in sandboxed MCP subprocesses due to macOS Keychain TLS errors.
    """
    if not branch or not (root / ".agents/hooks/config.py").is_file():
        return
    try:
        cfg = load_hooks_config_fn(root)
    except (RuntimeError, OSError):
        return
    reviewed_dir = Path(cfg.REVIEWED_DIR)
    if not reviewed_dir.is_dir():
        return
    matching_shas: list[str] = []
    for entry in reviewed_dir.iterdir():
        if not re.fullmatch(r"[0-9a-f]{40}", entry.name) or not entry.is_file():
            continue
        try:
            parts = entry.read_text(encoding="utf-8", errors="replace").split()
        except OSError:
            continue
        if parts and parts[0] == branch:
            matching_shas.append(entry.name)
    if not matching_shas:
        return
    slug = _github_repo_slug(root)
    if not slug or "/" not in slug:
        return
    owner, name = slug.split("/", 1)
    ok, data = graphql_fn(
        root,
        _LAST_PR_CLOSES_QUERY,
        variables={"owner": owner, "name": name, "branch": branch},
        timeout=15,
    )
    if not ok or not isinstance(data, dict):
        return
    try:
        prs = data["data"]["repository"]["pullRequests"]["nodes"]
        closed_ts = [
            datetime.datetime.fromisoformat(event["createdAt"].replace("Z", "+00:00")).timestamp()
            for pr in prs
            for event in pr["timelineItems"]["nodes"]
            if isinstance(event, dict) and isinstance(event.get("createdAt"), str)
        ]
    except (KeyError, TypeError, ValueError):
        return
    if not closed_ts:
        return
    latest_close = max(closed_ts)
    for sha in matching_shas:
        base_path = reviewed_dir / sha
        try:
            if base_path.stat().st_mtime < latest_close:
                for suffix in ("", cfg.REPORT_SUFFIX, cfg.HASH_SUFFIX):
                    (reviewed_dir / (sha + suffix)).unlink(missing_ok=True)
        except OSError:
            continue


def _run_pre_push_hook(
    branch: str,
    target_root: Path,
    mcp_dir: Path,
    *,
    tip: str = "",
    resolve_tip_fn: Callable[[Path, str], str | None] = _resolve_branch_tip,
    drop_stale_fn: Callable[[Path, str], None] = _drop_stale_review_records,
) -> tuple[bool, str]:
    """Run .githooks/pre-push for a branch, pruning stale review records via GraphQL first."""
    hook = target_root / ".githooks/pre-push"
    if not hook.is_file():
        return True, ""
    resolved_tip = tip.strip() or resolve_tip_fn(target_root, branch)
    if not resolved_tip:
        return (
            False,
            f"Blocked: could not resolve commit SHA for branch '{branch}' before running .githooks/pre-push. "
            "Run git_fetch first if the branch only exists on origin.",
        )
    drop_stale_fn(target_root, branch)
    env, secrets = _shell_env(mcp_dir)
    stdin_line = f"refs/heads/{branch} {resolved_tip} refs/heads/{branch} {'0' * 40}\n"
    try:
        proc = subprocess.run(
            [sys.executable, str(hook)],
            input=stdin_line,
            cwd=target_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return False, "Blocked: .githooks/pre-push timed out after 60s"
    except OSError as err:
        return False, _scrub(f"Blocked: failed to run .githooks/pre-push: {err}", secrets)
    combined = _scrub(
        _strip_ansi(((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()),
        secrets,
    )
    if proc.returncode != 0:
        reason = _append_mcp_review_hint(combined or f"Blocked by .githooks/pre-push (exit {proc.returncode})")
        return False, reason
    return True, combined


# TODO(cleanup): Remove legacy before-bash.py fallback once all party-quest worktrees
# are rebased past f766b7b (PR #415).
def _run_before_bash_hook(
    command_line: str, cwd: Path, target_root: Path, mcp_dir: Path
) -> tuple[bool, str]:
    """Run legacy .agents/hooks/before-bash.py 1:1 with Antigravity's JSON contract."""
    hook = target_root / ".agents/hooks/before-bash.py"
    if not hook.is_file():
        return True, ""
    env, secrets = _mcp_env(mcp_dir)
    payload = {
        "workspacePaths": [str(target_root)],
        "toolCall": {"args": {"CommandLine": command_line, "Cwd": str(cwd)}},
    }
    ok, msg = _run_json_hook(
        hook, payload, target_root, env=env, secrets=secrets, timeout=60, block_decision="deny"
    )
    return (True, msg) if ok else (False, _append_mcp_review_hint(msg))


def _is_ui_turn_event(kind: str, value: str) -> bool:
    norm = value.replace("\\", "/")
    if kind == "edit":
        return "/game/client/ui/" in norm
    if kind == "read":
        return norm.endswith("/game/build/ui_gallery/contact_sheet.png")
    if kind == "shell":
        return "ui-gallery.sh" in norm
    return False


def _log_turn_event(
    kind: str,
    value: str,
    target_root: Path,
    state: SessionState,
    *,
    load_hooks_config_fn: Callable[[Path], object] = _load_hooks_config,
) -> None:
    """Record UI-relevant tool events directly into config.TURNS_DIR for ui-shots-on-stop.py."""
    if not _is_ui_turn_event(kind, value):
        return
    try:
        cfg = load_hooks_config_fn(target_root)
        key = "command" if kind == "shell" else "path"
        entry = {"tool": kind, key: value}
        with state.locked():
            sid, is_new = state._get_turn_id_unlocked(root=target_root)
            os.makedirs(cfg.TURNS_DIR, exist_ok=True)
            log_path = Path(cfg.TURNS_DIR) / f"{sid}.jsonl"
            needs_header = is_new or not log_path.is_file() or log_path.stat().st_size == 0
            with log_path.open("a", encoding="utf-8") as f:
                if needs_header:
                    header = {"start": time.time(), "prompt": f"mcp-turn-{sid}", "model": "gemini-mcp"}
                    f.write(json.dumps(header) + "\n")
                f.write(json.dumps(entry) + "\n")
    except (OSError, RuntimeError):
        pass


def _ui_shots_latch_bypassed(
    target_root: Path,
    sid: str,
    *,
    load_hooks_config_fn: Callable[[Path], object] = _load_hooks_config,
) -> bool:
    """Return True if ui-shots-on-stop.py allowed stop via its retry latch without fresh screenshots."""
    try:
        cfg = load_hooks_config_fn(target_root)
        log_path = Path(cfg.TURNS_DIR) / f"{sid}.jsonl"
        if not log_path.is_file():
            return False
        entries: list[dict] = []
        for raw_line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                obj = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                entries.append(obj)
        last_ui_edit = -1
        for idx, entry in enumerate(entries):
            if entry.get("tool") == "edit" and "/game/client/ui/" in str(entry.get("path", "")).replace("\\", "/"):
                last_ui_edit = idx
        if last_ui_edit < 0:
            return False
        if not any(entry.get("kept_going") for entry in entries):
            return False
        gallery_idx = -1
        sheet_read_after_gallery = False
        for idx in range(last_ui_edit + 1, len(entries)):
            entry = entries[idx]
            tool = entry.get("tool")
            if tool == "shell" and "ui-gallery.sh" in str(entry.get("command", "")):
                gallery_idx = idx
            elif (
                tool == "read"
                and gallery_idx >= 0
                and str(entry.get("path", "")).replace("\\", "/").endswith("/game/build/ui_gallery/contact_sheet.png")
            ):
                sheet_read_after_gallery = True
        return not sheet_read_after_gallery
    except (OSError, RuntimeError):
        return False


def _run_ui_shots_hook(
    target_root: Path,
    state: SessionState,
    mcp_dir: Path,
    *,
    load_hooks_config_fn: Callable[[Path], object] = _load_hooks_config,
) -> tuple[bool, str]:
    """Run .agents/hooks/ui-shots-on-stop.py 1:1 with Antigravity's JSON contract."""
    hook = target_root / ".agents/hooks/ui-shots-on-stop.py"
    if not hook.is_file():
        return True, ""
    sid = state.peek_turn_id(root=target_root)
    if not sid:
        return True, ""
    env, secrets = _mcp_env(mcp_dir)
    payload = {"conversationId": sid, "workspacePaths": [str(target_root)]}
    ok, msg = _run_json_hook(
        hook, payload, target_root, env=env, secrets=secrets, timeout=30, block_decision="continue"
    )
    if not ok:
        return False, msg
    if _ui_shots_latch_bypassed(target_root, sid, load_hooks_config_fn=load_hooks_config_fn):
        return (
            True,
            "WARNING: UI screenshot gate (ui-shots-on-stop.py) was bypassed via its retry latch "
            "without fresh ui-gallery.sh / contact_sheet.png review after editing game/client/ui/. "
            "Tell the owner explicitly that the UI screenshot gate was bypassed.",
        )
    return True, ""


def _load_matching_conditional_rules(touched_path: Path, root: Path, state: SessionState) -> str:
    """Return newly matched conditional rules for touched_path (injected once per session)."""
    if not touched_path.is_relative_to(root):
        return ""
    rel_posix = touched_path.relative_to(root).as_posix()
    rules_dir = root / ".agents/rules"
    if not rules_dir.is_dir():
        return ""
    matched_sections: list[str] = []
    for rule_file in sorted(rules_dir.glob("*.md")):
        try:
            text = rule_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        meta = _parse_frontmatter(text)
        if meta.get("trigger") == "always_on":
            continue
        patterns = _parse_rule_paths(text)
        if not patterns or not any(_match_rule_glob(rel_posix, pat) for pat in patterns):
            continue
        rel_rule = rule_file.relative_to(root).as_posix()
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if not state.claim_conditional_rule(rel_rule, digest):
            continue
        matched_sections.append(f"## {rel_rule}\n{text}")
    if not matched_sections:
        return ""
    return (
        "<party_quest_conditional_rules>\n"
        + "\n\n".join(matched_sections)
        + "\n</party_quest_conditional_rules>\n\n"
    )


def _load_always_on_context(target_root: Path, staged_images_dir: Path) -> str:
    sections: list[str] = []
    agents_md = target_root / ".agents/AGENTS.md"
    if agents_md.is_file():
        try:
            sections.append(
                f"## .agents/AGENTS.md\n{agents_md.read_text(encoding='utf-8', errors='replace').strip()}"
            )
        except OSError:
            pass

    rules_dir = target_root / ".agents/rules"
    other_rules: list[str] = []
    if rules_dir.is_dir():
        for rule_file in sorted(rules_dir.glob("*.md")):
            try:
                text = rule_file.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            rel = rule_file.relative_to(target_root).as_posix()
            meta = _parse_frontmatter(text)
            if meta.get("trigger") == "always_on":
                if rule_file.name == "workflow.md":
                    text = _rewrite_workflow_for_mcp(text)
                sections.append(f"## {rel}\n{text}")
            else:
                desc = meta.get("description", "")
                other_rules.append(f"- {rel}: {desc}" if desc else f"- {rel}")

    skills_dir = target_root / ".agents/skills"
    skill_entries: list[str] = []
    if skills_dir.is_dir():
        for skill_file in sorted(skills_dir.glob("*/SKILL.md")):
            try:
                text = skill_file.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            rel = skill_file.relative_to(target_root).as_posix()
            meta = _parse_frontmatter(text)
            desc = meta.get("description", "")
            skill_entries.append(f"- {rel}: {desc}" if desc else f"- {rel}")

    if not sections:
        return ""

    if other_rules:
        sections.append(
            "## Conditional rules (auto-injected when reading/editing matching files; also readable via read_file)\n"
            + "\n".join(other_rules)
        )

    if skill_entries:
        sections.append(
            "## Repo skills (read via read_file when relevant)\n"
            + "\n".join(skill_entries)
        )

    sections.append(
        "## MCP notes\n"
        "- Format clickable file links as bare Markdown `[path](file:///abs/path)` "
        "(never wrapped in backticks).\n"
        "- Use `shell` (and `shell_job` if a command backgrounds) for running single tests "
        "(`./run-tests.sh res://tests/...` in `cwd='game'`, `go test ./...`), `./scripts/check.sh`, "
        "`git status`, `git diff`, `git log`, `git grep`, `git commit`, and file listing. `shell` runs in a "
        "sandbox without outbound internet or `GH_TOKEN` and enforces repo hooks (`no-pkill.py`, "
        "`.githooks/pre-commit`, `.githooks/pre-push`) plus the UI-shots gate on commits; use `git_fetch`, "
        "`git_push` (supports `force_with_lease=True` on feature branches), "
        "`create_pr`, `update_pr`, `view_prs`, and `stack_link` for remote git and GitHub operations.\n"
        "- Before pushing a non-trivial branch (over 120 non-test lines, over 300 total lines, or touching "
        "`.agents/`, `.claude/`, `.github/`, `.githooks/`, or `scripts/`) or calling `create_pr`, call "
        "`review(action='context', ...)`, "
        "delegate the review to an independent `invoke_subagent` (role `Code Reviewer`) using the "
        "returned instructions and context, and record its exact report via `review(action='record', ...)` "
        "(never self-review, and never invoke `review.py` or `agy`).\n"
        "- When editing `mcp-bridge` itself, always run `.venv/bin/python -m unittest discover -s tests`, "
        "commit (`git_commit(repo='mcp-bridge', ...)` or `shell('git add ... && git commit -m ...', repo='mcp-bridge')` "
        "if `git_commit` is blocked by client policy), and push (`git_push(repo='mcp-bridge')`).\n"
        "- After editing `game/client/ui/`, run `shell('./ui-gallery.sh', cwd='game')` and call "
        "`read_file('game/build/ui_gallery/contact_sheet.png')` to satisfy `ui-shots-on-stop.py`. "
        "The Gemini desktop client strips MCP `ImageContent` blocks, so `read_file` stages a copy at "
        f"`STAGED_IMAGE` under `{staged_images_dir}` (configurable via `MCP_IMAGE_STAGE_DIR` to point "
        "directly inside a connected folder so `client:view_file` can open it without a copy step; "
        "otherwise copy `STAGED_IMAGE` into `$GEMINI_WORKSPACE_DIR` via `client:run_command` and open it "
        "with `client:view_file`, and still link the contact sheet for the owner)."
    )

    return "<party_quest_repo_rules>\n" + "\n\n".join(sections) + "\n</party_quest_repo_rules>\n\n"
