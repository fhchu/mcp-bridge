"""Repo hook runners (.githooks/, no-pkill.py) and compact rules pointer injection."""

import datetime
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import github_api as _gh
from session import _scrub, _shell_env
from text_utils import _parse_frontmatter, _strip_ansi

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
    """Run .githooks/pre-commit directly so commits fail before staging."""
    hook = target_root / ".githooks/pre-commit"
    if not hook.is_file():
        return True, ""
    env, secrets = _shell_env(mcp_dir)
    try:
        proc = subprocess.run(
            ["/bin/bash", str(hook)],
            cwd=target_root,
            env=env,
            stdin=subprocess.DEVNULL,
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
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            shell=False,
        )
        if proc.returncode == 0:
            sha = proc.stdout.strip()
            if re.fullmatch(r"[0-9a-f]{40}", sha):
                return sha
    return None


def _drop_stale_review_records(root: Path, branch: str) -> None:
    """Prune review records for `branch` written before its last closed PR via GraphQL.

    .githooks/pre-push's own drop_stale_records() calls `gh api graphql`, which fails
    silently in sandboxed MCP subprocesses due to macOS Keychain TLS errors.
    """
    if not branch or not (root / ".agents/hooks/config.py").is_file():
        return
    try:
        cfg = _load_hooks_config(root)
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
    slug = _gh._github_repo_slug(root)
    if not slug or "/" not in slug:
        return
    owner, name = slug.split("/", 1)
    ok, data = _gh._github_graphql_request(
        root,
        _gh._LAST_PR_CLOSES_QUERY,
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
) -> tuple[bool, str]:
    """Run .githooks/pre-push for a branch, pruning stale review records via GraphQL first."""
    hook = target_root / ".githooks/pre-push"
    if not hook.is_file():
        return True, ""
    resolved_tip = tip.strip() or _resolve_branch_tip(target_root, branch)
    if not resolved_tip:
        return (
            False,
            f"Blocked: could not resolve commit SHA for branch '{branch}' before running .githooks/pre-push. "
            "Run git_fetch first if the branch only exists on origin.",
        )
    _drop_stale_review_records(target_root, branch)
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


def _load_always_on_context(target_root: Path, *, is_party_quest: bool = False) -> str:
    """Return a compact rules pointer for repos with .agents/ files (read via client:view_file once per chat).

    Because Gemini desktop spawns a fresh stdio process per turn, emitting a compact pointer
    instead of inlining full rule bodies avoids re-dumping ~5 KB on every turn.
    """
    always_on_paths: list[str] = []
    agents_md = target_root / ".agents/AGENTS.md"
    if agents_md.is_file():
        always_on_paths.append(".agents/AGENTS.md")

    conditional_paths: list[str] = []
    rules_dir = target_root / ".agents/rules"
    if rules_dir.is_dir():
        for rule_file in sorted(rules_dir.glob("*.md")):
            try:
                text = rule_file.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            rel = rule_file.relative_to(target_root).as_posix()
            if _parse_frontmatter(text).get("trigger") == "always_on":
                always_on_paths.append(rel)
            else:
                conditional_paths.append(rel)

    skill_paths: list[str] = []
    skills_dir = target_root / ".agents/skills"
    if skills_dir.is_dir():
        for skill_file in sorted(skills_dir.glob("*/SKILL.md")):
            if skill_file.is_file():
                skill_paths.append(skill_file.relative_to(target_root).as_posix())

    if not always_on_paths:
        return ""

    lines = [
        f"<repo_rules root=\"{target_root}\">",
        f"- Read once via client:view_file (if not yet read in this chat): {', '.join(always_on_paths)}",
    ]
    if conditional_paths:
        lines.append(f"- Conditional rules (read when touching matching files): {', '.join(conditional_paths)}")
    if skill_paths:
        lines.append(f"- Repo skills: {', '.join(skill_paths)}")
    lines.append("- Link files as bare Markdown `[path](file:///abs/path)` (never in backticks); pass `worktree=...` explicitly across turns.")
    if (target_root / ".agents/bin/review.py").is_file() or is_party_quest:
        lines.append(
            "- Reviews: NEVER run `.agents/bin/review.py` or `agy`; use `review(action='context')` -> "
            "`invoke_subagent(role='Code Reviewer')` -> `review(action='record')`."
        )
    if is_party_quest:
        lines.append(
            "- UI edits (`game/client/ui/`): run `shell('./ui-gallery.sh', cwd='game')` and inspect "
            "`game/build/ui_gallery/contact_sheet.png` via `client:view_file`."
        )
    lines.append("</repo_rules>\n\n")
    return "\n".join(lines)
