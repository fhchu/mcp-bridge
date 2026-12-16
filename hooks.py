"""Repo hook runners (.githooks/, no-pkill.py), review workflow, and compact rules pointer injection."""

import datetime
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable, Literal

import github_api as _gh
from session import _scrub, _shell_env, _strip_ansi, _validate_ref

_MCP_REVIEW_HINT = (
    "\n\nMCP workflow: Do NOT run review.py or agy. Instead call "
    "review(action='context', base=...), delegate the review to an independent "
    "invoke_subagent (role 'Code Reviewer'), and save its report via "
    "review(action='record', report=..., base=...)."
)


def _parse_frontmatter(text: str) -> dict[str, str]:
    m = re.match(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", text, flags=re.DOTALL)
    if not m:
        return {}
    meta: dict[str, str] = {}
    for line in m.group(1).splitlines():
        km = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.+?)\s*$", line)
        if km:
            val = km.group(2).strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            meta[km.group(1)] = val
    return meta


def _strip_frontmatter_tools(text: str) -> str:
    """Remove the `tools:` line from leading YAML frontmatter (subagents have no MCP/filesystem tools)."""
    match = re.match(r"^(---\s*\n)(.*?)(\n---(?:\s*\n|$))", text, flags=re.DOTALL)
    if not match:
        return text
    fm_lines = [
        line for line in match.group(2).splitlines() if not re.match(r"^\s*tools\s*:", line)
    ]
    return match.group(1) + "\n".join(fm_lines) + match.group(3) + text[match.end() :]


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
    return _load_python_module(root / ".agents/hooks/config.py", "repo_hooks_config")


def _load_review_store(root: Path):
    return _load_python_module(root / ".agents/bin/review_store.py", "repo_review_store")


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
            timeout=120,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return False, "Blocked: .githooks/pre-commit timed out after 120s"
    except OSError as err:
        return False, _scrub(f"Blocked: failed to run .githooks/pre-commit: {err}", secrets)
    combined = _scrub(
        _strip_ansi(((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()),
        secrets,
    )
    if proc.returncode != 0:
        return False, combined or f"Blocked by .githooks/pre-commit (exit {proc.returncode})"
    return True, combined


_UI_GALLERY_SCRIPT = "game/ui-gallery.sh"
_UI_ON_SCREEN_PREFIX = "game/client/ui/"
_UI_CONTACT_SHEET = "game/build/ui_gallery/contact_sheet.png"


def _changed_ui_files(root: Path, paths: list[str] | None = None) -> list[str]:
    """Return relative paths under game/client/ui/ that would be included in a commit."""
    changed: set[str] = set()
    try:
        st_cached = subprocess.run(
            ["git", "diff", "--cached", "--name-only", "-z"],
            cwd=root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            shell=False,
        )
    except OSError:
        return []
    if st_cached.returncode == 0 and st_cached.stdout:
        for entry in st_cached.stdout.split("\0"):
            if entry.startswith(_UI_ON_SCREEN_PREFIX):
                changed.add(entry)

    status_cmd = ["git", "status", "--porcelain", "-uall", "-z"]
    if paths:
        rels: list[str] = []
        for raw_path in paths:
            raw = Path(raw_path).expanduser()
            target = (raw if raw.is_absolute() else root / raw).resolve()
            if target.is_relative_to(root):
                rels.append(target.relative_to(root).as_posix())
        if not rels:
            return sorted(changed)
        status_cmd.extend(["--", *rels])

    try:
        st = subprocess.run(
            status_cmd,
            cwd=root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            shell=False,
        )
    except OSError:
        return sorted(changed)
    if st.returncode == 0 and st.stdout:
        tokens = st.stdout.split("\0")
        i = 0
        while i < len(tokens):
            entry = tokens[i]
            i += 1
            if len(entry) < 4:
                continue
            code = entry[:2]
            rel_str = entry[3:]
            if rel_str.startswith(_UI_ON_SCREEN_PREFIX):
                changed.add(rel_str)
            if code[0] in {"R", "C"} and i < len(tokens):
                old_str = tokens[i]
                i += 1
                if old_str.startswith(_UI_ON_SCREEN_PREFIX):
                    changed.add(old_str)

    return sorted(changed)


def _check_ui_gallery_freshness(root: Path, paths: list[str] | None = None) -> tuple[bool, str]:
    """Block commit if game/client/ui/ changed and contact_sheet.png is missing or older than the edits."""
    if not (root / _UI_GALLERY_SCRIPT).is_file():
        return True, ""
    ui_files = _changed_ui_files(root, paths)
    if not ui_files:
        return True, ""
    sheet = root / _UI_CONTACT_SHEET
    if not sheet.is_file():
        return (
            False,
            f"Blocked: UI files under {_UI_ON_SCREEN_PREFIX} changed ({', '.join(ui_files[:5])}), "
            f"but {_UI_CONTACT_SHEET} does not exist. Run shell('./ui-gallery.sh', cwd='game'), "
            f"inspect {_UI_CONTACT_SHEET} via client:view_file, then retry git(action='commit').",
        )
    try:
        sheet_mtime = sheet.stat().st_mtime
    except OSError:
        return (
            False,
            f"Blocked: could not stat {_UI_CONTACT_SHEET}. Run shell('./ui-gallery.sh', cwd='game') "
            "and inspect the contact sheet via client:view_file before committing.",
        )
    stale: list[str] = []
    for rel in ui_files:
        fp = root / rel
        if fp.is_file():
            try:
                if fp.stat().st_mtime > sheet_mtime:
                    stale.append(rel)
            except OSError:
                continue
    if stale:
        return (
            False,
            f"Blocked: UI files edited after {_UI_CONTACT_SHEET} was last generated ({', '.join(stale[:5])}). "
            f"Run shell('./ui-gallery.sh', cwd='game'), inspect {_UI_CONTACT_SHEET} via client:view_file, "
            "then retry git(action='commit').",
        )
    return (
        True,
        f"Note: UI files changed ({len(ui_files)} file(s)); confirm you visually inspected "
        f"{_UI_CONTACT_SHEET} via client:view_file.",
    )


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
            "Run git(action='fetch') first if the branch only exists on origin.",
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


def _run_review(
    action: Literal["context", "record"],
    active_root: Path,
    branch: str,
    *,
    base: str,
    previous_sha: str,
    report: str,
    run_fn: Callable[..., str],
) -> str:
    """Gather context for ('context') or validate and record ('record') an independent subagent code review."""
    if branch in {"main", "master", "HEAD"}:
        return f"Refused: currently on '{branch}'. Switch to a feature branch first."
    base_ref = _validate_ref(base, "base ref")
    try:
        cfg = _load_hooks_config(active_root)
        store = _load_review_store(active_root)
    except (FileNotFoundError, RuntimeError, OSError):
        return f"Refused: {active_root} does not configure .agents/ review scripts (config.py / review_store.py)."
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
        ctx_out = run_fn(cmd, cwd=active_root, timeout=120, max_chars=120_000)
        if not ctx_out.startswith("exit_code=0\n"):
            return f"Refused: review-context.sh failed:\n{ctx_out}"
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
        return "\n\n".join(parts)

    if action == "record":
        cleaned = report.strip()
        if not cleaned:
            raise ValueError("report must be non-empty when action='record'")
        ok, msg = store.record_review_report(str(active_root), branch, base_ref, cleaned, expected_sha=tip)
        if not ok:
            return f"Refused: {msg}"
        has_blocking_fn = getattr(cfg, "has_blocking_findings", lambda t: cfg.BLOCKING_TAG in t)
        blocking = has_blocking_fn(cleaned)
        status = "has blocking findings" if blocking else "clean (no blocking findings)"
        return f"Recorded review for {branch}@{tip} against {base_ref} ({status})."

    raise ValueError(f"Invalid review action: {action}")


def _load_always_on_context(target_root: Path) -> str:
    """Return a compact rules pointer for repos with .agents/ files (read via client:view_file once per chat).

    Capability-driven: emits review/UI-gallery hints only when the corresponding scripts exist in target_root.
    """
    always_on_paths: list[str] = []
    if (target_root / ".agents/AGENTS.md").is_file():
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
        f'<repo_rules root="{target_root}">',
        f"- Read once via client:view_file (if not yet read in this chat): {', '.join(always_on_paths)}",
    ]
    if conditional_paths:
        lines.append(f"- Conditional rules (read when touching matching files): {', '.join(conditional_paths)}")
    if skill_paths:
        lines.append(f"- Repo skills: {', '.join(skill_paths)}")
    lines.append(
        "- Link files as bare Markdown `[path](file:///abs/path)` (never in backticks); "
        "pass `worktree=...` explicitly across turns."
    )
    if (target_root / ".agents/bin/review.py").is_file():
        lines.append(
            "- Reviews: NEVER run `.agents/bin/review.py` or `agy`; use `review(action='context')` -> "
            "`invoke_subagent(role='Code Reviewer')` -> `review(action='record')`."
        )
    if (target_root / "game/ui-gallery.sh").is_file():
        lines.append(
            "- UI edits (`game/client/ui/`): run `shell('./ui-gallery.sh', cwd='game')` and inspect "
            "`game/build/ui_gallery/contact_sheet.png` via `client:view_file`."
        )
    lines.append("</repo_rules>\n\n")
    return "\n".join(lines)
