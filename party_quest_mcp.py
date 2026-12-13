#!/usr/bin/env python3
"""Locked-down local stdio MCP server for party-quest."""

import functools
import hashlib
import importlib.util
import json
import os
import re
import shlex
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from mcp.server.mcpserver import MCPServer

REPO_ROOT = Path(os.environ.get("REPO_ROOT", Path.home() / "Documents/party-quest")).resolve()
MCP_DIR = Path(__file__).resolve().parent
WORKTREES_DIR = (REPO_ROOT / ".claude/worktrees").resolve()
EXTRA_ROOTS = [
    MCP_DIR,
    *(Path(p).expanduser().resolve() for p in os.environ.get("EXTRA_ROOTS", "").split(":") if p.strip()),
]

BLOCKED_PREFIXES = (".git",)
BLOCKED_WRITE_PREFIXES = (".agents/hooks",)
BLOCKED_NAMES = {".env", "build.env"}
BLOCKED_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".secret")
BINARY_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
MAIN_REFS = frozenset({"main", "origin/main"})

ACTIVE_WORKTREE_FILE = Path("/tmp/party_quest_mcp_active_worktree")
TURN_ID_FILE = Path("/tmp/party_quest_mcp_turn_id")

# Per-server-process cache of (active_root, rules_digest) so each MCP session
# receives repo rules once per active root without cross-session TTL leaks.
_SENT_CONTEXT_KEY: tuple[str, str] | None = None


def _active_repo_root() -> Path:
    try:
        if ACTIVE_WORKTREE_FILE.is_file():
            saved = Path(ACTIVE_WORKTREE_FILE.read_text(encoding="utf-8").strip()).resolve()
            if saved.is_dir() and (saved == REPO_ROOT or saved.is_relative_to(WORKTREES_DIR)):
                return saved
    except OSError:
        pass
    return REPO_ROOT


def _set_active_repo_root(path: Path) -> None:
    resolved = path.resolve()
    if resolved != REPO_ROOT and not resolved.is_relative_to(WORKTREES_DIR):
        raise ValueError("Active root must be REPO_ROOT or inside .claude/worktrees")
    ACTIVE_WORKTREE_FILE.write_text(str(resolved), encoding="utf-8")


def _get_turn_id() -> tuple[str, bool]:
    try:
        if TURN_ID_FILE.is_file():
            saved = TURN_ID_FILE.read_text(encoding="utf-8").strip()
            if saved:
                return saved, False
        new_id = f"mcp-{uuid.uuid4().hex[:12]}"
        TURN_ID_FILE.write_text(new_id, encoding="utf-8")
        return new_id, True
    except OSError:
        return "mcp-fallback", True


def _reset_turn_id() -> None:
    try:
        TURN_ID_FILE.unlink(missing_ok=True)
    except OSError:
        pass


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


def _load_always_on_context() -> str:
    root = _active_repo_root()
    sections: list[str] = []
    agents_md = root / ".agents/AGENTS.md"
    if agents_md.is_file():
        sections.append(
            f"## .agents/AGENTS.md\n{agents_md.read_text(encoding='utf-8', errors='replace').strip()}"
        )

    rules_dir = root / ".agents/rules"
    other_rules: list[str] = []
    if rules_dir.is_dir():
        for rule_file in sorted(rules_dir.glob("*.md")):
            text = rule_file.read_text(encoding="utf-8", errors="replace").strip()
            rel = rule_file.relative_to(root).as_posix()
            meta = _parse_frontmatter(text)
            if meta.get("trigger") == "always_on":
                sections.append(f"## {rel}\n{text}")
            else:
                desc = meta.get("description", "")
                other_rules.append(f"- {rel}: {desc}" if desc else f"- {rel}")

    skills_dir = root / ".agents/skills"
    skill_entries: list[str] = []
    if skills_dir.is_dir():
        for skill_file in sorted(skills_dir.glob("*/SKILL.md")):
            text = skill_file.read_text(encoding="utf-8", errors="replace").strip()
            rel = skill_file.relative_to(root).as_posix()
            meta = _parse_frontmatter(text)
            desc = meta.get("description", "")
            skill_entries.append(f"- {rel}: {desc}" if desc else f"- {rel}")

    if not sections:
        return ""

    if other_rules:
        sections.append(
            "## Other conditional rules (read via read_file when relevant)\n"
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
        "- Before `create_pr` (or pushing to a branch with an open PR), call `get_review_context`, "
        "delegate the review to an independent `invoke_subagent` (role `Code Reviewer`) using the "
        "returned instructions and context, and record its exact report via `record_review` "
        "(never self-review, and never invoke `review.py` or `agy`)."
    )

    return "<party_quest_repo_rules>\n" + "\n\n".join(sections) + "\n</party_quest_repo_rules>\n\n"


def _maybe_prepend_context(result: str) -> str:
    global _SENT_CONTEXT_KEY
    ctx = _load_always_on_context()
    if not ctx:
        return result
    key = (str(_active_repo_root()), hashlib.sha256(ctx.encode("utf-8")).hexdigest())
    if _SENT_CONTEXT_KEY == key:
        return result
    _SENT_CONTEXT_KEY = key
    return ctx + result


def _with_repo_context(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return _maybe_prepend_context(fn(*args, **kwargs))
    return wrapper


def _safe_path(rel_path: str, for_write: bool = False) -> Path:
    active_root = _active_repo_root()
    allowed_roots = list(dict.fromkeys([active_root, REPO_ROOT, *EXTRA_ROOTS]))
    raw = Path(rel_path).expanduser()
    p = (raw if raw.is_absolute() else active_root / raw).resolve()
    matched_root = next((r for r in allowed_roots if p.is_relative_to(r)), None)
    if matched_root is None:
        raise ValueError("Path escapes ALLOWED_ROOTS")
    rel = p.relative_to(matched_root)
    parts = rel.parts
    rel_str = rel.as_posix()
    for prefix in BLOCKED_PREFIXES:
        if rel_str == prefix or rel_str.startswith(prefix + "/"):
            raise ValueError(f"Access blocked for {prefix}")
    if for_write:
        for prefix in BLOCKED_WRITE_PREFIXES:
            if rel_str == prefix or rel_str.startswith(prefix + "/"):
                raise ValueError(f"Write access blocked for {prefix}")
    if any(part.startswith(".env") or part in BLOCKED_NAMES for part in parts):
        raise ValueError("Access blocked for env/secret file")
    if p.suffix.lower() in BLOCKED_SUFFIXES:
        raise ValueError("Access blocked for key/cert file")
    if for_write and p in allowed_roots:
        raise ValueError("Cannot overwrite a root directory")
    return p


def _load_mcp_env() -> dict[str, str]:
    env_file = MCP_DIR / ".env"
    if not env_file.is_file():
        return {}
    loaded: dict[str, str] = {}
    for raw_line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip("\"'")
        if key in {"GH_TOKEN"} and val:
            loaded[key] = val
    return loaded


def _mcp_env() -> tuple[dict[str, str], dict[str, str]]:
    env = os.environ.copy()
    path_parts = [p for p in env.get("PATH", "").split(":") if p]
    for b in ("/usr/local/bin", "/opt/homebrew/bin"):
        if b not in path_parts:
            path_parts.insert(0, b)
    env["PATH"] = ":".join(path_parts)
    if "SSL_CERT_FILE" not in env and os.path.isfile("/etc/ssl/cert.pem"):
        env["SSL_CERT_FILE"] = "/etc/ssl/cert.pem"
    secrets = _load_mcp_env()
    env.update(secrets)
    return env, secrets


def _scrub(text: str, secrets: dict[str, str]) -> str:
    for secret in secrets.values():
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return text


def _github_repo_slug(cwd: Path) -> str | None:
    """Return 'owner/repo' parsed from origin remote URL, or None."""
    proc = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=cwd,
        capture_output=True,
        text=True,
        shell=False,
    )
    if proc.returncode != 0:
        return None
    url = proc.stdout.strip()
    m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?$", url)
    return m.group(1) if m else None


def _ssl_context() -> ssl.SSLContext:
    cafile = "/etc/ssl/cert.pem" if os.path.isfile("/etc/ssl/cert.pem") else None
    return ssl.create_default_context(cafile=cafile)


def _has_open_pr_api(cwd: Path, branch: str) -> bool | None:
    """Check whether branch has an open GitHub PR via REST API (bypasses gh CLI
    Keychain TLS failures in sandboxed MCP subprocesses). Returns None if
    unavailable."""
    env, _ = _mcp_env()
    token = env.get("GH_TOKEN", "").strip()
    slug = _github_repo_slug(cwd)
    if not token or not slug or "/" not in slug:
        return None
    owner = slug.split("/", 1)[0]
    query = urllib.parse.urlencode({"head": f"{owner}:{branch}", "state": "open"})
    req = urllib.request.Request(
        f"https://api.github.com/repos/{slug}/pulls?{query}",
        method="GET",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "party-quest-mcp",
        },
    )
    try:
        with urllib.request.urlopen(req, context=_ssl_context(), timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return bool(data)
    except (urllib.error.URLError, OSError, json.JSONDecodeError):
        return None


def _create_github_pr_api(
    cwd: Path, head: str, base: str, title: str, body: str, draft: bool
) -> str | None:
    """Create a GitHub PR via REST API using Python OpenSSL (bypasses Go/gh
    macOS Keychain TLS OSStatus -26276 in sandboxed MCP subprocesses).
    Returns formatted output string, or None to fall back to gh CLI."""
    env, secrets = _mcp_env()
    token = env.get("GH_TOKEN", "").strip()
    slug = _github_repo_slug(cwd)
    if not token or not slug:
        return None
    payload = json.dumps(
        {"title": title, "body": body, "head": head, "base": base, "draft": draft}
    ).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.github.com/repos/{slug}/pulls",
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "party-quest-mcp",
        },
    )
    try:
        with urllib.request.urlopen(req, context=_ssl_context(), timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            url = data.get("html_url", "")
            return f"exit_code=0\n{url}"
    except urllib.error.HTTPError as err:
        detail = _scrub(err.read().decode("utf-8", errors="replace").strip(), secrets)
        return f"exit_code=1\nGitHub API HTTP {err.code}: {detail}"
    except (urllib.error.URLError, OSError) as err:
        return f"exit_code=1\nGitHub API request failed: {_scrub(str(err), secrets)}"


def _run(
    cmd: list[str],
    cwd: Path | None = None,
    timeout: int = 180,
    max_chars: int = 20_000,
    extra_env: dict[str, str] | None = None,
) -> str:
    run_cwd = cwd if cwd is not None else _active_repo_root()
    env, secrets = _mcp_env()
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        cmd,
        cwd=run_cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        shell=False,
    )
    out = _scrub((proc.stdout + ("\n" + proc.stderr if proc.stderr else "")).strip(), secrets)
    if len(out) > max_chars:
        head = max_chars // 2 - 1_000
        tail = max_chars - head
        out = out[:head] + "\n...[truncated]...\n" + out[-tail:]
    return f"exit_code={proc.returncode}\n{out}"


def _load_hooks_config(root: Path):
    cfg_path = root / ".agents/hooks/config.py"
    spec = importlib.util.spec_from_file_location("party_quest_hooks_config", cfg_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load {cfg_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_review_store(root: Path):
    store_path = root / ".agents/bin/review_store.py"
    if not store_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("party_quest_review_store", store_path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _normalize_base(base: str) -> str:
    return "main" if base in MAIN_REFS else base


def _diff_hash(root: Path, base: str, sha: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(root), "diff", "--no-ext-diff", f"{base}...{sha}"],
        capture_output=True,
        check=True,
    )
    return hashlib.sha256(out.stdout).hexdigest()


def _latest_ancestor_review(root: Path, cfg, branch: str, base: str, tip: str) -> str | None:
    store = _load_review_store(root)
    if store is not None:
        return store.latest_ancestor_review(str(root), branch, base, tip)
    if not os.path.isdir(cfg.REVIEWED_DIR):
        return None
    want_base = _normalize_base(base)
    candidates: list[str] = []
    for sha in os.listdir(cfg.REVIEWED_DIR):
        if not re.fullmatch(r"[0-9a-f]{40}", sha) or sha == tip:
            continue
        path = os.path.join(cfg.REVIEWED_DIR, sha)
        if not os.path.isfile(path + cfg.REPORT_SUFFIX):
            continue
        try:
            parts = Path(path).read_text(encoding="utf-8", errors="replace").split()
        except OSError:
            continue
        if len(parts) < 2 or parts[0] != branch or _normalize_base(parts[1]) != want_base:
            continue
        is_anc = subprocess.run(
            ["git", "-C", str(root), "merge-base", "--is-ancestor", sha, tip],
            capture_output=True,
        ).returncode == 0
        if is_anc:
            candidates.append(sha)
    if not candidates:
        return None
    return max(candidates, key=lambda s: os.path.getmtime(os.path.join(cfg.REVIEWED_DIR, s)))


def _run_before_bash_hook(command_line: str, cwd: Path) -> tuple[bool, str]:
    """Run .agents/hooks/before-bash.py 1:1 with Antigravity's JSON contract."""
    root = _active_repo_root()
    hook = root / ".agents/hooks/before-bash.py"
    if not hook.is_file():
        return True, ""
    env, secrets = _mcp_env()
    payload = {
        "workspacePaths": [str(root)],
        "toolCall": {"args": {"CommandLine": command_line, "Cwd": str(cwd)}},
    }
    proc = subprocess.run(
        [sys.executable, str(hook)],
        input=json.dumps(payload),
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        shell=False,
    )
    raw = _scrub(proc.stdout.strip(), secrets)
    try:
        data = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        err = _scrub((proc.stderr or proc.stdout).strip(), secrets)
        return False, f"Blocked: before-bash.py returned invalid JSON (exit {proc.returncode}): {err}"
    decision = data.get("decision")
    reason = _scrub(str(data.get("reason") or ""), secrets)
    if decision == "deny":
        if ".agents/bin/review.py" in reason:
            reason += (
                "\n\nMCP workflow: Do NOT run review.py or agy. Instead call "
                "get_review_context(base=...), delegate the review to an independent "
                "invoke_subagent (role 'Code Reviewer'), and save its report via "
                "record_review(report=..., base=...)."
            )
        return False, reason or "Blocked by .agents/hooks/before-bash.py"
    if proc.returncode != 0:
        err = _scrub((proc.stderr or proc.stdout).strip(), secrets)
        return False, f"Blocked: before-bash.py exited {proc.returncode}: {err}"
    return True, reason


def _is_ui_turn_event(kind: str, value: str) -> bool:
    norm = value.replace("\\", "/")
    if kind == "edit":
        return "/game/client/ui/" in norm
    if kind == "read":
        return norm.endswith("/game/build/ui_gallery/contact_sheet.png")
    if kind == "shell":
        return "ui-gallery.sh" in norm
    return False


def _log_turn_event(kind: str, value: str) -> None:
    """Record UI-relevant tool events directly into config.TURNS_DIR for
    ui-shots-on-stop.py without spawning log-turn.py (which would invoke
    Antigravity's agy wiki-reminder hook)."""
    if not _is_ui_turn_event(kind, value):
        return
    root = _active_repo_root()
    try:
        cfg = _load_hooks_config(root)
        sid, is_new = _get_turn_id()
        os.makedirs(cfg.TURNS_DIR, exist_ok=True)
        log_path = Path(cfg.TURNS_DIR) / f"{sid}.jsonl"
        if is_new or not log_path.is_file():
            header = {"start": time.time(), "prompt": f"mcp-turn-{sid}", "model": "gemini-mcp"}
            log_path.write_text(json.dumps(header) + "\n", encoding="utf-8")
        key = "command" if kind == "shell" else "path"
        entry = {"tool": kind, key: value}
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except (OSError, RuntimeError):
        pass


def _run_ui_shots_hook() -> tuple[bool, str]:
    """Run .agents/hooks/ui-shots-on-stop.py 1:1 with Antigravity's JSON contract."""
    root = _active_repo_root()
    hook = root / ".agents/hooks/ui-shots-on-stop.py"
    if not hook.is_file():
        return True, ""
    sid, is_new = _get_turn_id()
    if is_new:
        return True, ""
    env, secrets = _mcp_env()
    payload = {"conversationId": sid, "workspacePaths": [str(root)]}
    proc = subprocess.run(
        [sys.executable, str(hook)],
        input=json.dumps(payload),
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        shell=False,
    )
    raw = _scrub(proc.stdout.strip(), secrets)
    try:
        data = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return True, ""
    if data.get("decision") == "continue":
        return False, _scrub(str(data.get("reason") or "Blocked by ui-shots-on-stop.py"), secrets)
    return True, ""


mcp = MCPServer("party-quest-local")


@mcp.tool()
def list_roots() -> str:
    """Show ACTIVE_ROOT, REPO_ROOT, MCP server file path, and extra allowed roots."""
    lines = [
        f"ACTIVE_ROOT={_active_repo_root()}",
        f"REPO_ROOT={REPO_ROOT}",
        f"MCP_FILE={Path(__file__).resolve()}",
    ]
    lines.extend(f"EXTRA_ROOT={r}" for r in EXTRA_ROOTS)
    return "\n".join(lines)


@mcp.tool()
@_with_repo_context
def worktree_list() -> str:
    """List git worktrees for party-quest and show which root is currently active."""
    return f"ACTIVE_ROOT={_active_repo_root()}\n" + _run(["git", "worktree", "list"], cwd=REPO_ROOT)


@mcp.tool()
@_with_repo_context
def worktree_new(branch: str, base: str = "origin/main") -> str:
    """Create a task worktree via .agents/bin/worktree.sh new and switch the active MCP root to it."""
    if not re.fullmatch(r"[A-Za-z0-9_./-]+", branch) or branch in {"main", "master", "HEAD"} or ".." in branch:
        raise ValueError(f"Invalid branch name: {branch}")
    if not re.fullmatch(r"[A-Za-z0-9_./-]+", base) or ".." in base:
        raise ValueError(f"Invalid base ref: {base}")
    out = _run(["./.agents/bin/worktree.sh", "new", branch, base], cwd=REPO_ROOT, timeout=120)
    if out.startswith("exit_code=0\n"):
        wt_path = (WORKTREES_DIR / branch).resolve()
        if wt_path.is_dir():
            _set_active_repo_root(wt_path)
            _reset_turn_id()
            return f"{out}\nACTIVE_ROOT={wt_path}"
    return out


@mcp.tool()
@_with_repo_context
def worktree_use(branch: str = "") -> str:
    """Switch active MCP root to an existing worktree under .claude/worktrees/<branch> (or main REPO_ROOT if empty)."""
    if not branch.strip():
        _set_active_repo_root(REPO_ROOT)
        _reset_turn_id()
        return f"ACTIVE_ROOT={REPO_ROOT}"
    if not re.fullmatch(r"[A-Za-z0-9_./-]+", branch) or ".." in branch:
        raise ValueError(f"Invalid branch name: {branch}")
    wt_path = (WORKTREES_DIR / branch).resolve()
    if not wt_path.is_dir() or not wt_path.is_relative_to(WORKTREES_DIR):
        raise ValueError(f"Worktree not found: {wt_path}")
    _set_active_repo_root(wt_path)
    _reset_turn_id()
    return f"ACTIVE_ROOT={wt_path}"


@mcp.tool()
@_with_repo_context
def worktree_done(branch: str) -> str:
    """Remove a pushed, clean worktree via .agents/bin/worktree.sh done and reset active root if needed."""
    if not re.fullmatch(r"[A-Za-z0-9_./-]+", branch) or ".." in branch:
        raise ValueError(f"Invalid branch name: {branch}")
    out = _run(["./.agents/bin/worktree.sh", "done", branch], cwd=REPO_ROOT, timeout=120)
    if out.startswith("exit_code=0\n"):
        wt_path = (WORKTREES_DIR / branch).resolve()
        if _active_repo_root() == wt_path:
            _set_active_repo_root(REPO_ROOT)
            _reset_turn_id()
            return f"{out}\nACTIVE_ROOT={REPO_ROOT}"
    return out


@mcp.tool()
def list_files(subdir: str = ".", max_results: int = 200) -> str:
    """List files under subdir (git-tracked/untracked inside active repo root, or directory walk in extra roots)."""
    active_root = _active_repo_root()
    target = _safe_path(subdir)
    if target.is_relative_to(active_root):
        rel = target.relative_to(active_root).as_posix()
        cmd = ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", rel]
        proc = subprocess.run(cmd, cwd=active_root, capture_output=True, text=True, shell=False)
        lines = [l for l in proc.stdout.splitlines() if not l.startswith("game/addons/")]
        return _maybe_prepend_context("\n".join(lines[:max_results]))
    skip = {".git", ".venv", "__pycache__", "node_modules"}
    lines = []
    for root, dirs, files in os.walk(target):
        dirs[:] = sorted(d for d in dirs if d not in skip)
        for f in sorted(files):
            lines.append(str(Path(root) / f))
            if len(lines) >= max_results:
                return "\n".join(lines)
    return "\n".join(lines)


@mcp.tool()
def read_file(path: str, start_line: int = 1, end_line: int = 300) -> str:
    """Read lines [start_line, end_line] (1-indexed) from a repo file."""
    p = _safe_path(path)
    in_party_quest = p.is_relative_to(REPO_ROOT)
    if in_party_quest:
        _log_turn_event("read", str(p))
    if p.suffix.lower() in BINARY_IMAGE_SUFFIXES:
        size = p.stat().st_size if p.is_file() else 0
        out = f"# {path} (binary image, {size} bytes at {p})"
        return _maybe_prepend_context(out) if in_party_quest else out
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    start = max(1, start_line)
    end = min(len(lines), max(start, end_line))
    numbered = [f"{i}: {lines[i - 1]}" for i in range(start, end + 1)]
    out = f"# {path} (lines {start}-{end} of {len(lines)})\n" + "\n".join(numbered)
    return _maybe_prepend_context(out) if in_party_quest else out


@mcp.tool()
@_with_repo_context
def search_code(pattern: str, pathspec: str = ".") -> str:
    """Regex search across the active party-quest root (excluding game/addons)."""
    active_root = _active_repo_root()
    target = _safe_path(pathspec).relative_to(active_root).as_posix()
    return _run(["git", "grep", "--untracked", "-nIE", pattern, "--", target, ":!game/addons"], cwd=active_root)


@mcp.tool()
def write_file(path: str, content: str) -> str:
    """Write full contents to a file inside the active root or allowed extra root."""
    p = _safe_path(path, for_write=True)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    in_party_quest = p.is_relative_to(REPO_ROOT)
    if in_party_quest:
        _log_turn_event("edit", str(p))
    out = f"Wrote {len(content)} bytes to {path}"
    return _maybe_prepend_context(out) if in_party_quest else out


@mcp.tool()
@_with_repo_context
def apply_patch(unified_diff: str) -> str:
    """Apply a unified diff to the active party-quest root after validating all target paths."""
    active_root = _active_repo_root()
    touched: list[Path] = []
    for line in unified_diff.splitlines():
        if line.startswith(("+++ b/", "--- a/")):
            p = _safe_path(line[6:].strip(), for_write=True)
            if p not in touched:
                touched.append(p)
    proc = subprocess.run(
        ["git", "apply", "--3way", "-"],
        input=unified_diff,
        cwd=active_root,
        capture_output=True,
        text=True,
        shell=False,
    )
    if proc.returncode == 0:
        for p in touched:
            if p.is_relative_to(REPO_ROOT):
                _log_turn_event("edit", str(p))
    return f"exit_code={proc.returncode}\n{proc.stdout}{proc.stderr}".strip()


@mcp.tool()
@_with_repo_context
def git_status() -> str:
    """Show current branch and working tree status for the active party-quest root."""
    return _run(["git", "status", "-sb"])


@mcp.tool()
@_with_repo_context
def git_diff(path: str = "", staged: bool = False) -> str:
    """Show git diff for the active party-quest root (optionally scoped to one file)."""
    active_root = _active_repo_root()
    cmd = ["git", "diff"]
    if staged:
        cmd.append("--cached")
    if path:
        cmd.extend(["--", _safe_path(path).relative_to(active_root).as_posix()])
    return _run(cmd, cwd=active_root)


@mcp.tool()
@_with_repo_context
def git_commit(message: str) -> str:
    """Run UI-shot and before-bash.py hooks, then stage and commit in the active party-quest root."""
    active_root = _active_repo_root()
    ok_ui, ui_reason = _run_ui_shots_hook()
    if not ok_ui:
        return ui_reason
    ok_hook, hook_note = _run_before_bash_hook(f"git commit -m {shlex.quote(message)}", active_root)
    if not ok_hook:
        return hook_note
    _run(["git", "add", "-A"], cwd=active_root)
    out = _run(["git", "commit", "-m", message], cwd=active_root)
    if out.startswith("exit_code=0\n"):
        _reset_turn_id()
    return f"{hook_note}\n{out}".strip() if hook_note else out


@mcp.tool()
@_with_repo_context
def git_push(remote: str = "origin", branch: str = "") -> str:
    """Run before-bash.py hook, then push the current (or specified) branch of the active party-quest root."""
    active_root = _active_repo_root()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", remote):
        raise ValueError("Invalid remote name")
    target_branch = branch.strip()
    if not target_branch:
        target_branch = subprocess.check_output(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=active_root, text=True
        ).strip()
    if target_branch in {"main", "master", "HEAD"}:
        return f"Refused: cannot push '{target_branch}'. Use a feature branch."
    if not re.fullmatch(r"[A-Za-z0-9_./-]+", target_branch):
        raise ValueError(f"Invalid branch name: {target_branch}")
    ok_hook, hook_note = _run_before_bash_hook(
        f"git push -u {shlex.quote(remote)} {shlex.quote(target_branch)}", active_root
    )
    if not ok_hook:
        return hook_note
    # before-bash.py's `gh pr view` check can fail under macOS Keychain TLS in
    # sandboxed MCP subprocesses, so verify open-PR status via REST API and
    # enforce the reviewer gate directly when an open PR exists.
    if _has_open_pr_api(active_root, target_branch) is True:
        ok_pr_gate, pr_note = _run_before_bash_hook(
            f"gh pr create --head {shlex.quote(target_branch)}", active_root
        )
        if not ok_pr_gate:
            return pr_note
        if pr_note:
            hook_note = f"{hook_note}\n{pr_note}".strip() if hook_note else pr_note
    out = _run(["git", "push", "-u", remote, target_branch], cwd=active_root, timeout=60)
    return f"{hook_note}\n{out}".strip() if hook_note else out


@mcp.tool()
@_with_repo_context
def create_pr(title: str, body: str, base: str = "main", draft: bool = False) -> str:
    """Run UI-shot and before-bash.py hooks, then open a GitHub PR for the active party-quest branch."""
    active_root = _active_repo_root()
    branch = subprocess.check_output(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=active_root, text=True
    ).strip()
    if branch in {"main", "master", "HEAD"}:
        return f"Refused: currently on '{branch}'. Switch to a feature branch first."
    if not re.fullmatch(r"[A-Za-z0-9_./-]+", base):
        raise ValueError(f"Invalid base branch: {base}")
    ok_ui, ui_reason = _run_ui_shots_hook()
    if not ok_ui:
        return ui_reason
    cmd = ["gh", "pr", "create", "--base", base, "--title", title, "--body", body]
    if draft:
        cmd.append("--draft")
    ok_hook, hook_note = _run_before_bash_hook(shlex.join(cmd), active_root)
    if not ok_hook:
        return hook_note
    api_out = _create_github_pr_api(active_root, branch, base, title, body, draft)
    out = api_out if api_out is not None else _run(cmd, cwd=active_root, timeout=60)
    return f"{hook_note}\n{out}".strip() if hook_note else out


@mcp.tool()
@_with_repo_context
def stack_link(top_branch: str = "") -> str:
    """Link a stack of open GitHub PRs bottom-to-top via .agents/bin/stack-link.sh."""
    active_root = _active_repo_root()
    branch = top_branch.strip()
    if not branch:
        branch = subprocess.check_output(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=active_root, text=True
        ).strip()
    if not re.fullmatch(r"[A-Za-z0-9_./-]+", branch) or branch in {"main", "master", "HEAD"} or ".." in branch:
        raise ValueError(f"Invalid top branch: {branch}")
    return _run(["./.agents/bin/stack-link.sh", branch], cwd=active_root, timeout=60)


@mcp.tool()
@_with_repo_context
def get_review_context(base: str = "origin/main", previous_sha: str = "") -> str:
    """Gather reviewer.md, always-on rules, and review-context.sh output for an independent Gemini Code Reviewer subagent."""
    active_root = _active_repo_root()
    branch = subprocess.check_output(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=active_root, text=True
    ).strip()
    if branch in {"main", "master", "HEAD"}:
        return f"Refused: currently on '{branch}'. Switch to a feature branch first."
    if not re.fullmatch(r"[A-Za-z0-9_./-]+", base) or ".." in base:
        raise ValueError(f"Invalid base ref: {base}")
    if previous_sha and not re.fullmatch(r"[0-9a-f]{40}", previous_sha):
        raise ValueError(f"Invalid previous_sha: {previous_sha}")
    cfg = _load_hooks_config(active_root)
    tip = subprocess.check_output(
        ["git", "-C", str(active_root), "rev-parse", branch], text=True
    ).strip()
    prev = previous_sha or _latest_ancestor_review(active_root, cfg, branch, base, tip)
    cmd = ["./.agents/bin/review-context.sh", str(active_root), branch, base]
    if prev:
        cmd.extend([prev, os.path.join(cfg.REVIEWED_DIR, prev + cfg.REPORT_SUFFIX)])
    ctx_out = _run(cmd, cwd=active_root, timeout=120, max_chars=120_000)
    reviewer_md_path = active_root / ".agents/agents/reviewer.md"
    reviewer_md = (
        reviewer_md_path.read_text(encoding="utf-8", errors="replace").strip()
        if reviewer_md_path.is_file()
        else ""
    )
    expected_last = (
        cfg.LINE_FORMAT.replace("<branch>", branch)
        .replace("<full sha>", tip)
        .replace("<base>", base)
    )
    header = (
        f"WORKTREE={active_root}\n"
        f"BRANCH={branch}\n"
        f"TIP_SHA={tip}\n"
        f"BASE={base}\n"
        f"PREVIOUS_SHA={prev or 'none'}\n"
        f"REQUIRED_LAST_LINE={expected_last}\n"
        "INSTRUCTIONS: Delegate this review to an independent invoke_subagent (role 'Code Reviewer'). "
        "Do NOT run review.py or agy. "
        "The review-context.sh output is already attached below; the subagent should NOT re-run it. "
        "The subagent must follow reviewer.md and the rules below and end its report with "
        "REQUIRED_LAST_LINE verbatim. "
        "Then pass the subagent's full report to record_review(report=..., base=...)."
    )
    parts = [header]
    if "\n...[truncated]...\n" in ctx_out:
        parts.append(
            "WARNING: review-context.sh output exceeded 120,000 chars and was truncated in the middle. "
            "Have the reviewer inspect omitted files via read_file or git_diff."
        )
    if reviewer_md:
        parts.append(f"== .agents/agents/reviewer.md ==\n{reviewer_md}")
    # review-context.sh omits always_on files that Claude Code/Antigravity inject
    # into the reviewer's system prompt; include them for Gemini subagents.
    for extra_rule in (".agents/AGENTS.md", ".agents/rules/calls.md"):
        p = active_root / extra_rule
        if p.is_file():
            parts.append(f"== {extra_rule} ==\n{p.read_text(encoding='utf-8', errors='replace').strip()}")
    parts.append(f"== review-context.sh ==\n{ctx_out}")
    return "\n\n".join(parts)


@mcp.tool()
@_with_repo_context
def record_review(report: str, base: str = "origin/main") -> str:
    """Validate and record an independent subagent's review report into config.REVIEWED_DIR for before-bash.py."""
    active_root = _active_repo_root()
    branch = subprocess.check_output(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=active_root, text=True
    ).strip()
    if branch in {"main", "master", "HEAD"}:
        return f"Refused: currently on '{branch}'. Switch to a feature branch first."
    if not re.fullmatch(r"[A-Za-z0-9_./-]+", base) or ".." in base:
        raise ValueError(f"Invalid base ref: {base}")
    cfg = _load_hooks_config(active_root)
    tip = subprocess.check_output(
        ["git", "-C", str(active_root), "rev-parse", branch], text=True
    ).strip()
    cleaned = report.strip()
    store = _load_review_store(active_root)
    if store is not None:
        ok, msg = store.record_review_report(str(active_root), branch, base, cleaned, expected_sha=tip)
        if not ok:
            return f"Refused: {msg}"
    else:
        lines = cleaned.splitlines()
        last_line_re = re.compile(
            cfg.LINE_FORMAT
            .replace("<branch>", r"(\S+)")
            .replace("<full sha>", r"([0-9a-f]{40})")
            .replace("<base>", r"(\S+)")
        )
        found = last_line_re.fullmatch(lines[-1].strip()) if lines else None
        if not found or found.group(1) != branch or found.group(2) != tip or found.group(3) != base:
            expected = (
                cfg.LINE_FORMAT.replace("<branch>", branch)
                .replace("<full sha>", tip)
                .replace("<base>", base)
            )
            return f"Refused: report's last line must be '{expected}'; nothing recorded."
        os.makedirs(cfg.REVIEWED_DIR, exist_ok=True)
        Path(os.path.join(cfg.REVIEWED_DIR, tip + cfg.REPORT_SUFFIX)).write_text(
            cleaned + "\n", encoding="utf-8"
        )
        Path(os.path.join(cfg.REVIEWED_DIR, tip + cfg.HASH_SUFFIX)).write_text(
            _diff_hash(active_root, base, tip) + "\n", encoding="utf-8"
        )
        Path(os.path.join(cfg.REVIEWED_DIR, tip)).write_text(
            f"{branch} {base}\n", encoding="utf-8"
        )
    blocking = cfg.BLOCKING_TAG in cleaned
    status = "has blocking findings" if blocking else "clean (no blocking findings)"
    return f"Recorded review for {branch}@{tip} against {base} ({status})."


@mcp.tool()
@_with_repo_context
def run_ui_gallery() -> str:
    """Run game/ui-gallery.sh in the active party-quest root to generate UI contact sheets."""
    active_root = _active_repo_root()
    out = _run(["./ui-gallery.sh"], cwd=active_root / "game", timeout=240)
    if out.startswith("exit_code=0\n"):
        _log_turn_event("shell", "./game/ui-gallery.sh")
    return out


@mcp.tool()
def mcp_git_status() -> str:
    """Show branch and working tree status for the mcp-bridge repo."""
    return _run(["git", "status", "-sb"], cwd=MCP_DIR)


@mcp.tool()
def mcp_git_diff(path: str = "", staged: bool = False) -> str:
    """Show git diff for the mcp-bridge repo (optionally scoped to one file)."""
    cmd = ["git", "diff"]
    if staged:
        cmd.append("--cached")
    if path:
        target = (MCP_DIR / path).resolve()
        if not target.is_relative_to(MCP_DIR):
            raise ValueError("Path escapes MCP_DIR")
        cmd.extend(["--", target.relative_to(MCP_DIR).as_posix()])
    return _run(cmd, cwd=MCP_DIR)


@mcp.tool()
def mcp_git_commit(message: str) -> str:
    """Syntax-check party_quest_mcp.py, stage all changes, and commit in mcp-bridge."""
    check = subprocess.run(
        [sys.executable, "-m", "py_compile", str(Path(__file__).resolve())],
        cwd=MCP_DIR,
        capture_output=True,
        text=True,
        shell=False,
    )
    if check.returncode != 0:
        return f"Refused: py_compile failed:\n{check.stdout}{check.stderr}".strip()
    _run(["git", "add", "-A"], cwd=MCP_DIR)
    return _run(["git", "commit", "-m", message], cwd=MCP_DIR)


@mcp.tool()
def mcp_git_push(remote: str = "origin", branch: str = "") -> str:
    """Push the current (or specified) branch of the mcp-bridge repo to remote."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", remote):
        raise ValueError("Invalid remote name")
    target_branch = branch.strip()
    if not target_branch:
        target_branch = subprocess.check_output(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=MCP_DIR, text=True
        ).strip()
    if not re.fullmatch(r"[A-Za-z0-9_./-]+", target_branch) or target_branch == "HEAD":
        raise ValueError(f"Invalid or detached branch: {target_branch}")
    return _run(["git", "push", remote, target_branch], cwd=MCP_DIR, timeout=60)


@mcp.tool()
@_with_repo_context
def run_check(all_subsystems: bool = False, base: str = "") -> str:
    """Run scripts/check.sh (all linters, rule checks, tests, and pass_record) in the active party-quest root."""
    extra_env: dict[str, str] | None = None
    if base.strip():
        if not re.fullmatch(r"[A-Za-z0-9_./-]+", base.strip()) or ".." in base:
            raise ValueError(f"Invalid base ref: {base}")
        extra_env = {"BASE": base.strip()}
    cmd = ["./scripts/check.sh", "--all"] if all_subsystems else ["./scripts/check.sh"]
    out = _run(cmd, timeout=300, extra_env=extra_env)
    return out


@mcp.tool()
@_with_repo_context
def run_game_tests(target: str = "res://tests") -> str:
    """Run GdUnit4 headless tests via game/run-tests.sh (e.g. res://tests/sim) in the active party-quest root."""
    if ".." in target or not re.fullmatch(r"res://tests(/[A-Za-z0-9_./-]+)?", target):
        raise ValueError("target must match res://tests[/subpath]")
    cmd = ["./run-tests.sh", target]
    out = _run(cmd, cwd=_active_repo_root() / "game", timeout=240)
    return out


@mcp.tool()
@_with_repo_context
def run_go_tests(subsystem: str) -> str:
    """Run go test ./... in 'relay' or 'backend' of the active party-quest root."""
    if subsystem not in {"relay", "backend"}:
        raise ValueError("subsystem must be 'relay' or 'backend'")
    out = _run(["go", "test", "./..."], cwd=_active_repo_root() / subsystem, timeout=180)
    return out


if __name__ == "__main__":
    mcp.run(transport="stdio")
