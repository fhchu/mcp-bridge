"""Repo hook runners (.agents/hooks.json, git hooks) and compact rules pointer injection."""

import datetime
import json
import os
import re
import subprocess
from pathlib import Path

from session import _git_auth_env, _scrub, _shell_env, _strip_ansi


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


def _parse_frontmatter_list(text: str, key: str) -> list[str]:
    """Extract a YAML string list (block `- item` or inline `[a, b]`) for `key` from frontmatter."""
    m = re.match(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", text, flags=re.DOTALL)
    if not m:
        return []
    lines = m.group(1).splitlines()
    items: list[str] = []
    collecting = False
    for line in lines:
        if collecting:
            lm = re.match(r"^\s+-\s+(.+?)\s*$", line)
            if lm:
                val = lm.group(1).strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                    val = val[1:-1]
                if val:
                    items.append(val)
                continue
            if line.strip() == "":
                continue
            break
        km = re.match(rf"^\s*{re.escape(key)}\s*:\s*(.*?)\s*$", line)
        if km:
            rest = km.group(1).strip()
            if rest.startswith("[") and rest.endswith("]"):
                for part in rest[1:-1].split(","):
                    val = part.strip()
                    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                        val = val[1:-1]
                    if val:
                        items.append(val)
                break
            if not rest:
                collecting = True
    return items


def _hook_display_name(hook: Path, target_root: Path) -> str:
    return hook.relative_to(target_root).as_posix() if hook.is_relative_to(target_root) else str(hook)


def _resolve_git_hook(target_root: Path, hook_name: str) -> Path | None:
    """Resolve an executable git hook via core.hooksPath, .githooks/ fallback, or git's hooks dir."""
    try:
        cfg_proc = subprocess.run(
            ["git", "-C", str(target_root), "config", "--path", "--get", "core.hooksPath"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            shell=False,
        )
    except OSError:
        cfg_proc = None

    if cfg_proc is not None and cfg_proc.returncode == 0 and cfg_proc.stdout.strip():
        raw_dir = Path(cfg_proc.stdout.strip())
        hooks_dir = raw_dir if raw_dir.is_absolute() else (target_root / raw_dir)
        candidate = hooks_dir / hook_name
        return candidate if candidate.is_file() and os.access(candidate, os.X_OK) else None

    githooks_candidate = target_root / ".githooks" / hook_name
    if githooks_candidate.is_file() and os.access(githooks_candidate, os.X_OK):
        return githooks_candidate

    try:
        path_proc = subprocess.run(
            ["git", "-C", str(target_root), "rev-parse", "--git-path", f"hooks/{hook_name}"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            shell=False,
        )
    except OSError:
        return None
    if path_proc.returncode == 0 and path_proc.stdout.strip():
        raw_hook = Path(path_proc.stdout.strip())
        candidate = raw_hook if raw_hook.is_absolute() else (target_root / raw_hook)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def _load_pre_tool_use_hooks(
    target_root: Path, tool_name: str = "run_command"
) -> tuple[list[tuple[list[str], int, Path, str]], str]:
    """Load matching PreToolUse command hooks from .agents/hooks.json."""
    hooks_json = target_root / ".agents/hooks.json"
    if not hooks_json.is_file():
        return [], ""

    try:
        data = json.loads(hooks_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as err:
        return [], f"Blocked: invalid .agents/hooks.json: {err}"
    if not isinstance(data, dict):
        return [], "Blocked: invalid .agents/hooks.json: top-level JSON must be an object"

    entries: list[object] = []
    if isinstance(data.get("PreToolUse"), list):
        entries.extend(data["PreToolUse"])
    for key, group in data.items():
        if key != "PreToolUse" and isinstance(group, dict) and isinstance(group.get("PreToolUse"), list):
            entries.extend(group["PreToolUse"])

    agents_dir = target_root / ".agents"
    specs: list[tuple[list[str], int, Path, str]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        matcher = entry.get("matcher")
        if isinstance(matcher, str) and matcher:
            try:
                if not re.search(matcher, tool_name):
                    continue
            except re.error as err:
                return [], f"Blocked: invalid PreToolUse matcher {matcher!r} in .agents/hooks.json: {err}"

        raw_hooks = entry.get("hooks")
        if isinstance(raw_hooks, list):
            items = raw_hooks
        elif entry.get("type", "command") == "command" and entry.get("command"):
            items = [entry]
        else:
            continue

        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("type", "command") != "command":
                continue
            cmd = str(item.get("command") or "").strip()
            if not cmd:
                continue
            try:
                timeout = max(1, min(300, int(item.get("timeout", 15))))
            except (TypeError, ValueError):
                timeout = 15
            label = cmd if len(cmd) <= 80 else cmd[:77] + "..."
            specs.append((["/bin/bash", "-c", cmd], timeout, agents_dir, label))

    return specs, ""


def _run_json_hook(
    cmd: list[str],
    payload: dict,
    cwd: Path,
    *,
    label: str,
    env: dict[str, str],
    secrets: dict[str, str],
    timeout: int,
    block_decision: str,
) -> tuple[bool, str]:
    """Run an Antigravity-protocol JSON hook command and return (allowed, message)."""
    try:
        proc = subprocess.run(
            cmd,
            input=json.dumps(payload),
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"Blocked: hook '{label}' timed out after {timeout}s"
    except OSError as err:
        return False, _scrub(f"Blocked: failed to run hook '{label}': {err}", secrets)
    raw = _scrub(proc.stdout.strip(), secrets)
    try:
        data = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        err = _scrub((proc.stderr or proc.stdout).strip(), secrets)
        return False, f"Blocked: hook '{label}' returned invalid JSON (exit {proc.returncode}): {err}"
    if not isinstance(data, dict):
        return False, f"Blocked: hook '{label}' returned non-object JSON"
    decision = data.get("decision")
    reason = _scrub(str(data.get("reason") or ""), secrets)
    if decision == block_decision:
        return False, reason or f"Blocked by hook '{label}'"
    if proc.returncode != 0:
        err = _scrub((proc.stderr or proc.stdout).strip(), secrets)
        return False, f"Blocked: hook '{label}' exited {proc.returncode}: {err}"
    return True, reason


def _run_pre_tool_use_hooks(
    command_line: str,
    cwd: Path,
    target_root: Path,
    mcp_dir: Path,
    *,
    tool_name: str = "run_command",
) -> tuple[bool, str]:
    """Run matching PreToolUse hooks from .agents/hooks.json via Antigravity's JSON contract."""
    specs, load_err = _load_pre_tool_use_hooks(target_root, tool_name=tool_name)
    if load_err:
        return False, load_err
    if not specs:
        return True, ""
    env, secrets = _shell_env(mcp_dir)
    payload = {
        "workspacePaths": [str(target_root)],
        "toolCall": {
            "name": tool_name,
            "args": {"CommandLine": command_line, "Cwd": str(cwd)},
        },
    }
    notes: list[str] = []
    for cmd, timeout, hook_cwd, label in specs:
        ok, msg = _run_json_hook(
            cmd,
            payload,
            hook_cwd,
            label=label,
            env=env,
            secrets=secrets,
            timeout=timeout,
            block_decision="deny",
        )
        if not ok:
            return False, msg
        if msg:
            notes.append(msg)
    return True, "\n".join(notes)


def _run_pre_commit_hook(
    target_root: Path, mcp_dir: Path, *, hook: Path | None = None
) -> tuple[bool, str]:
    """Run the repo's resolved pre-commit hook directly using its shebang."""
    resolved = hook if hook is not None else _resolve_git_hook(target_root, "pre-commit")
    if resolved is None:
        return True, ""
    label = _hook_display_name(resolved, target_root)
    env, secrets = _shell_env(mcp_dir)
    try:
        proc = subprocess.run(
            [str(resolved)],
            cwd=target_root,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"Blocked: {label} timed out after 120s"
    except OSError as err:
        return False, _scrub(f"Blocked: failed to run {label}: {err}", secrets)
    combined = _scrub(
        _strip_ansi(((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()),
        secrets,
    )
    if proc.returncode != 0:
        return False, combined or f"Blocked by {label} (exit {proc.returncode})"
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


def _resolve_remote_ref_sha(root: Path, remote: str, branch: str) -> str:
    """Resolve the remote-tracking commit SHA for remote/branch, or 40 zeros if absent."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--verify", "-q", f"refs/remotes/{remote}/{branch}^{{commit}}"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            shell=False,
        )
    except OSError:
        return "0" * 40
    if proc.returncode == 0:
        sha = proc.stdout.strip()
        if re.fullmatch(r"[0-9a-f]{40}", sha):
            return sha
    return "0" * 40


def _resolve_remote_url(root: Path, remote: str) -> str:
    """Resolve git remote URL for passing as pre-push argv[2], or empty string if unknown."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "remote", "get-url", remote],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            shell=False,
        )
    except OSError:
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


_PRE_PUSH_CACHE_TTL_SECONDS = 120
_PRE_PUSH_CACHE_FILE = Path(os.environ.get("TMPDIR", "/tmp")) / "mcp-bridge-logs" / "pre-push-cache.json"


def _pre_push_cache_key(root: Path, branch: str, tip: str, hook: Path) -> str:
    return f"{root.resolve()}|{branch}|{tip}|{hook.resolve()}"


def _is_pre_push_recently_passed(key: str) -> bool:
    try:
        if not _PRE_PUSH_CACHE_FILE.is_file():
            return False
        data = json.loads(_PRE_PUSH_CACHE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return False
        ts = data.get(key)
        return isinstance(ts, (int, float)) and (datetime.datetime.now().timestamp() - ts) <= _PRE_PUSH_CACHE_TTL_SECONDS
    except (OSError, json.JSONDecodeError):
        return False


def _record_pre_push_passed(key: str) -> None:
    now = datetime.datetime.now().timestamp()
    try:
        _PRE_PUSH_CACHE_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        data: dict[str, float] = {}
        if _PRE_PUSH_CACHE_FILE.is_file():
            try:
                loaded = json.loads(_PRE_PUSH_CACHE_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = {
                        k: float(v)
                        for k, v in loaded.items()
                        if isinstance(v, (int, float)) and (now - float(v)) <= _PRE_PUSH_CACHE_TTL_SECONDS
                    }
            except (OSError, json.JSONDecodeError):
                data = {}
        data[key] = now
        fd = os.open(_PRE_PUSH_CACHE_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
    except OSError:
        pass


def _run_pre_push_hook(
    branch: str,
    target_root: Path,
    mcp_dir: Path,
    *,
    tip: str = "",
    remote: str = "origin",
    hook: Path | None = None,
    use_cache: bool = False,
) -> tuple[bool, str]:
    """Run the repo's resolved pre-push hook directly using its shebang."""
    resolved = hook if hook is not None else _resolve_git_hook(target_root, "pre-push")
    if resolved is None:
        return True, ""
    label = _hook_display_name(resolved, target_root)
    resolved_tip = tip.strip() or _resolve_branch_tip(target_root, branch)
    if not resolved_tip:
        return (
            False,
            f"Blocked: could not resolve commit SHA for branch '{branch}' before running {label}. "
            "Run git(action='fetch') first if the branch only exists on origin.",
        )
    cache_key = _pre_push_cache_key(target_root, branch, resolved_tip, resolved)
    if use_cache and _is_pre_push_recently_passed(cache_key):
        return True, ""
    env, secrets = _git_auth_env(mcp_dir)
    remote_sha = _resolve_remote_ref_sha(target_root, remote, branch)
    remote_url = _resolve_remote_url(target_root, remote)
    stdin_line = f"refs/heads/{branch} {resolved_tip} refs/heads/{branch} {remote_sha}\n"
    try:
        proc = subprocess.run(
            [str(resolved), remote, remote_url],
            input=stdin_line,
            cwd=target_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"Blocked: {label} timed out after 60s"
    except OSError as err:
        return False, _scrub(f"Blocked: failed to run {label}: {err}", secrets)
    combined = _scrub(
        _strip_ansi(((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()),
        secrets,
    )
    if proc.returncode != 0:
        return False, combined or f"Blocked by {label} (exit {proc.returncode})"
    _record_pre_push_passed(cache_key)
    return True, combined


_SESSION_START_CACHE_TTL_SECONDS = 900
_SESSION_START_CACHE_FILE = Path(os.environ.get("TMPDIR", "/tmp")) / "mcp-bridge-logs" / "session-start-cache.json"
_MAX_INLINE_AGENTS_CHARS = 4000


def _load_session_start_hooks(target_root: Path) -> list[tuple[list[str], int, Path, str]]:
    """Load SessionStart command hooks from .agents/hooks.json (supports top-level, grouped, and flat entries)."""
    hooks_json = target_root / ".agents/hooks.json"
    if not hooks_json.is_file():
        return []
    try:
        data = json.loads(hooks_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, dict):
        return []

    entries: list[object] = []
    if isinstance(data.get("SessionStart"), list):
        entries.extend(data["SessionStart"])
    for key, group in data.items():
        if key != "SessionStart" and isinstance(group, dict) and isinstance(group.get("SessionStart"), list):
            entries.extend(group["SessionStart"])

    agents_dir = target_root / ".agents"
    specs: list[tuple[list[str], int, Path, str]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw_hooks = entry.get("hooks")
        if isinstance(raw_hooks, list):
            items = raw_hooks
        elif entry.get("type", "command") == "command" and entry.get("command"):
            items = [entry]
        else:
            continue
        for item in items:
            if not isinstance(item, dict) or item.get("type", "command") != "command":
                continue
            cmd = str(item.get("command") or "").strip()
            if not cmd:
                continue
            try:
                timeout = max(1, min(30, int(item.get("timeout", 15))))
            except (TypeError, ValueError):
                timeout = 15
            label = cmd if len(cmd) <= 80 else cmd[:77] + "..."
            specs.append((["/bin/bash", "-c", cmd], timeout, agents_dir, label))
    return specs


def _session_start_recently_ran(key: str) -> bool:
    try:
        if not _SESSION_START_CACHE_FILE.is_file():
            return False
        data = json.loads(_SESSION_START_CACHE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return False
        ts = data.get(key)
        return isinstance(ts, (int, float)) and (
            datetime.datetime.now().timestamp() - ts
        ) <= _SESSION_START_CACHE_TTL_SECONDS
    except (OSError, json.JSONDecodeError):
        return False


def _record_session_start_ran(key: str) -> None:
    now = datetime.datetime.now().timestamp()
    try:
        _SESSION_START_CACHE_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        data: dict[str, float] = {}
        if _SESSION_START_CACHE_FILE.is_file():
            try:
                loaded = json.loads(_SESSION_START_CACHE_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = {
                        k: float(v)
                        for k, v in loaded.items()
                        if isinstance(v, (int, float)) and (now - float(v)) <= _SESSION_START_CACHE_TTL_SECONDS
                    }
            except (OSError, json.JSONDecodeError):
                data = {}
        data[key] = now
        fd = os.open(_SESSION_START_CACHE_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
    except OSError:
        pass


def _run_session_start_hooks(target_root: Path, mcp_dir: Path, *, force: bool = False) -> str:
    """Run .agents/hooks.json SessionStart command hooks once per resolved root (debounced, non-blocking)."""
    specs = _load_session_start_hooks(target_root)
    if not specs:
        return ""
    cache_key = str(target_root.resolve())
    if not force and _session_start_recently_ran(cache_key):
        return ""
    env, secrets = _shell_env(mcp_dir)
    payload = json.dumps({"workspacePaths": [str(target_root)]})
    notes: list[str] = []
    for cmd, timeout, hook_cwd, label in specs:
        try:
            proc = subprocess.run(
                cmd,
                input=payload,
                cwd=hook_cwd,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
                shell=False,
            )
        except subprocess.TimeoutExpired:
            notes.append(f"SessionStart hook '{label}' timed out after {timeout}s")
            continue
        except OSError as err:
            notes.append(_scrub(f"SessionStart hook '{label}' failed: {err}", secrets))
            continue
        if proc.returncode != 0:
            err_txt = _scrub((proc.stderr or proc.stdout).strip(), secrets)
            if err_txt:
                notes.append(f"SessionStart hook '{label}' exited {proc.returncode}: {err_txt[:200]}")
    _record_session_start_ran(cache_key)
    return "\n".join(notes)


def _format_rule_entry(rel: str, text: str) -> str:
    meta = _parse_frontmatter(text)
    desc = meta.get("description", "").strip()
    paths = _parse_frontmatter_list(text, "paths")
    parts: list[str] = []
    if desc:
        parts.append(desc)
    if paths:
        parts.append(f"[{', '.join(paths)}]")
    return f"{rel} ({' '.join(parts)})" if parts else rel


def _load_always_on_context(target_root: Path) -> str:
    """Return repo rules context for repos with .agents/ files.

    Inlines .agents/AGENTS.md verbatim (capped at _MAX_INLINE_AGENTS_CHARS) so orientation rules
    take effect immediately, and lists always-on rules, conditional rules (with descriptions/paths),
    and skills (with descriptions) for on-demand reads via client:view_file.
    """
    agents_md_file = target_root / ".agents/AGENTS.md"
    agents_md_body = ""
    agents_md_truncated = False
    if agents_md_file.is_file():
        try:
            raw_agents = agents_md_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            raw_agents = ""
        if len(raw_agents) > _MAX_INLINE_AGENTS_CHARS:
            agents_md_body = raw_agents[:_MAX_INLINE_AGENTS_CHARS].rstrip() + "\n...[truncated]"
            agents_md_truncated = True
        else:
            agents_md_body = raw_agents

    always_on_paths: list[str] = []
    if agents_md_truncated:
        always_on_paths.append(".agents/AGENTS.md")

    conditional_entries: list[str] = []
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
                conditional_entries.append(_format_rule_entry(rel, text))

    skill_entries: list[str] = []
    skills_dir = target_root / ".agents/skills"
    if skills_dir.is_dir():
        for skill_file in sorted(skills_dir.glob("*/SKILL.md")):
            if not skill_file.is_file():
                continue
            rel = skill_file.relative_to(target_root).as_posix()
            try:
                text = skill_file.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                text = ""
            skill_entries.append(_format_rule_entry(rel, text))

    if not agents_md_body and not always_on_paths and not conditional_entries and not skill_entries:
        return ""

    lines = [f'<repo_rules root="{target_root}">']
    if agents_md_body:
        lines.append("## .agents/AGENTS.md")
        lines.append(agents_md_body)
    if always_on_paths:
        lines.append(f"- Read once via client:view_file: {', '.join(always_on_paths)}")
    if conditional_entries:
        lines.append("- Conditional rules (read via client:view_file when matching):")
        for entry in conditional_entries:
            lines.append(f"  - {entry}")
    if skill_entries:
        lines.append("- Skills (read via client:view_file when matching):")
        for entry in skill_entries:
            lines.append(f"  - {entry}")
    lines.append("- Link files as `[path](file:///abs/path)`; pass `worktree=...` across turns.")
    lines.append("</repo_rules>\n\n")
    return "\n".join(lines)
