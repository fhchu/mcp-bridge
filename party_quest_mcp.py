#!/usr/bin/env python3
"""Locked-down local stdio MCP server for party-quest."""

import functools
import hashlib
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from mcp.server.mcpserver import MCPServer

REPO_ROOT = Path(os.environ.get("REPO_ROOT", Path.home() / "Documents/party-quest")).resolve()
MCP_DIR = Path(__file__).resolve().parent
EXTRA_ROOTS = [
    MCP_DIR,
    *(Path(p).expanduser().resolve() for p in os.environ.get("EXTRA_ROOTS", "").split(":") if p.strip()),
]
ALLOWED_ROOTS = list(dict.fromkeys([REPO_ROOT, *EXTRA_ROOTS]))

BLOCKED_PREFIXES = (".git", ".agents/hooks")
BLOCKED_NAMES = {".env", "build.env"}
BLOCKED_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".secret")

CONTEXT_TTL_SECS = int(os.environ.get("CONTEXT_TTL_SECS", "900"))
CONTEXT_MARKER = Path("/tmp/party_quest_mcp_ctx_sent")


def _parse_trigger(text: str) -> str:
    m = re.match(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", text, flags=re.DOTALL)
    if not m:
        return ""
    for line in m.group(1).splitlines():
        km = re.match(r"^\s*trigger\s*:\s*(\S+)\s*$", line)
        if km:
            return km.group(1).strip().strip("\"'")
    return ""


def _load_always_on_context() -> str:
    sections: list[str] = []
    agents_md = REPO_ROOT / ".agents/AGENTS.md"
    if agents_md.is_file():
        sections.append(
            f"## .agents/AGENTS.md\n{agents_md.read_text(encoding='utf-8', errors='replace').strip()}"
        )

    rules_dir = REPO_ROOT / ".agents/rules"
    other_rules: list[str] = []
    if rules_dir.is_dir():
        for rule_file in sorted(rules_dir.glob("*.md")):
            text = rule_file.read_text(encoding="utf-8", errors="replace").strip()
            rel = rule_file.relative_to(REPO_ROOT).as_posix()
            if _parse_trigger(text) == "always_on":
                sections.append(f"## {rel}\n{text}")
            else:
                other_rules.append(rel)

    if not sections:
        return ""

    if other_rules:
        sections.append(
            "## Other conditional rules (read via read_file when relevant)\n"
            + ", ".join(other_rules)
        )

    return "<party_quest_repo_rules>\n" + "\n\n".join(sections) + "\n</party_quest_repo_rules>\n\n"


def _maybe_prepend_context(result: str) -> str:
    ctx = _load_always_on_context()
    if not ctx:
        return result
    digest = hashlib.sha256(ctx.encode("utf-8")).hexdigest()
    now = time.time()
    try:
        if CONTEXT_TTL_SECS > 0 and CONTEXT_MARKER.is_file():
            age = now - CONTEXT_MARKER.stat().st_mtime
            saved = CONTEXT_MARKER.read_text(encoding="utf-8").strip()
            if age < CONTEXT_TTL_SECS and saved == digest:
                return result
        CONTEXT_MARKER.write_text(digest, encoding="utf-8")
    except OSError:
        pass
    return ctx + result


def _with_repo_context(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return _maybe_prepend_context(fn(*args, **kwargs))
    return wrapper


def _safe_path(rel_path: str, for_write: bool = False) -> Path:
    raw = Path(rel_path).expanduser()
    p = (raw if raw.is_absolute() else REPO_ROOT / raw).resolve()
    matched_root = next((r for r in ALLOWED_ROOTS if p.is_relative_to(r)), None)
    if matched_root is None:
        raise ValueError("Path escapes ALLOWED_ROOTS")
    rel = p.relative_to(matched_root)
    parts = rel.parts
    rel_str = rel.as_posix()
    for prefix in BLOCKED_PREFIXES:
        if rel_str == prefix or rel_str.startswith(prefix + "/"):
            raise ValueError(f"Access blocked for {prefix}")
    if any(part.startswith(".env") or part in BLOCKED_NAMES for part in parts):
        raise ValueError("Access blocked for env/secret file")
    if p.suffix.lower() in BLOCKED_SUFFIXES:
        raise ValueError("Access blocked for key/cert file")
    if for_write and p in ALLOWED_ROOTS:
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


def _run(cmd: list[str], cwd: Path = REPO_ROOT, timeout: int = 180) -> str:
    env = os.environ.copy()
    path_parts = [p for p in env.get("PATH", "").split(":") if p]
    for b in ("/usr/local/bin", "/opt/homebrew/bin"):
        if b not in path_parts:
            path_parts.insert(0, b)
    env["PATH"] = ":".join(path_parts)
    secrets = _load_mcp_env()
    env.update(secrets)
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        shell=False,
    )
    out = (proc.stdout + ("\n" + proc.stderr if proc.stderr else "")).strip()
    for secret in secrets.values():
        if secret:
            out = out.replace(secret, "[REDACTED]")
    if len(out) > 20_000:
        out = out[:8_000] + "\n...[truncated]...\n" + out[-10_000:]
    return f"exit_code={proc.returncode}\n{out}"


mcp = MCPServer("party-quest-local")


@mcp.tool()
def list_roots() -> str:
    """Show REPO_ROOT, MCP server file path, and extra allowed roots."""
    lines = [f"REPO_ROOT={REPO_ROOT}", f"MCP_FILE={Path(__file__).resolve()}"]
    lines.extend(f"EXTRA_ROOT={r}" for r in EXTRA_ROOTS)
    return "\n".join(lines)


@mcp.tool()
def list_files(subdir: str = ".", max_results: int = 200) -> str:
    """List files under subdir (git-tracked/untracked inside REPO_ROOT, or directory walk in extra roots)."""
    target = _safe_path(subdir)
    if target.is_relative_to(REPO_ROOT):
        rel = target.relative_to(REPO_ROOT).as_posix()
        cmd = ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", rel]
        proc = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, shell=False)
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
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    start = max(1, start_line)
    end = min(len(lines), max(start, end_line))
    numbered = [f"{i}: {lines[i - 1]}" for i in range(start, end + 1)]
    out = f"# {path} (lines {start}-{end} of {len(lines)})\n" + "\n".join(numbered)
    return _maybe_prepend_context(out) if p.is_relative_to(REPO_ROOT) else out


@mcp.tool()
@_with_repo_context
def search_code(pattern: str, pathspec: str = ".") -> str:
    """Regex search across the repo (excluding game/addons)."""
    target = _safe_path(pathspec).relative_to(REPO_ROOT).as_posix()
    return _run(["git", "grep", "--untracked", "-nIE", pattern, "--", target, ":!game/addons"])


@mcp.tool()
def write_file(path: str, content: str) -> str:
    """Write full contents to a file inside the repo."""
    p = _safe_path(path, for_write=True)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    out = f"Wrote {len(content)} bytes to {path}"
    return _maybe_prepend_context(out) if p.is_relative_to(REPO_ROOT) else out


@mcp.tool()
@_with_repo_context
def apply_patch(unified_diff: str) -> str:
    """Apply a unified diff to the repo after validating all target paths."""
    for line in unified_diff.splitlines():
        if line.startswith(("+++ b/", "--- a/")):
            _safe_path(line[6:].strip(), for_write=True)
    proc = subprocess.run(
        ["git", "apply", "--3way", "-"],
        input=unified_diff,
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        shell=False,
    )
    return f"exit_code={proc.returncode}\n{proc.stdout}{proc.stderr}".strip()


@mcp.tool()
@_with_repo_context
def git_status() -> str:
    """Show current branch and working tree status."""
    return _run(["git", "status", "-sb"])


@mcp.tool()
@_with_repo_context
def git_diff(path: str = "", staged: bool = False) -> str:
    """Show git diff (optionally scoped to one file)."""
    cmd = ["git", "diff"]
    if staged:
        cmd.append("--cached")
    if path:
        cmd.extend(["--", _safe_path(path).relative_to(REPO_ROOT).as_posix()])
    return _run(cmd)


@mcp.tool()
@_with_repo_context
def git_commit(message: str) -> str:
    """Stage all changes and commit. Refuses to commit on main/master."""
    branch = subprocess.check_output(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=REPO_ROOT, text=True
    ).strip()
    if branch in {"main", "master", "HEAD"}:
        return f"Refused: currently on '{branch}'. Switch to a WIP branch locally first."
    _run(["git", "add", "-A"])
    return _run(["git", "commit", "-m", message])


@mcp.tool()
@_with_repo_context
def git_push(remote: str = "origin", branch: str = "") -> str:
    """Push the current (or specified) branch of party-quest to remote. Refuses main/master."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", remote):
        raise ValueError("Invalid remote name")
    target_branch = branch.strip()
    if not target_branch:
        target_branch = subprocess.check_output(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=REPO_ROOT, text=True
        ).strip()
    if target_branch in {"main", "master", "HEAD"}:
        return f"Refused: cannot push '{target_branch}'. Use a feature branch."
    if not re.fullmatch(r"[A-Za-z0-9_./-]+", target_branch):
        raise ValueError(f"Invalid branch name: {target_branch}")
    return _run(["git", "push", "-u", remote, target_branch], cwd=REPO_ROOT, timeout=60)


@mcp.tool()
@_with_repo_context
def create_pr(title: str, body: str, base: str = "main", draft: bool = False) -> str:
    """Open a GitHub pull request for the current party-quest branch via gh."""
    branch = subprocess.check_output(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=REPO_ROOT, text=True
    ).strip()
    if branch in {"main", "master", "HEAD"}:
        return f"Refused: currently on '{branch}'. Switch to a feature branch first."
    if not re.fullmatch(r"[A-Za-z0-9_./-]+", base):
        raise ValueError(f"Invalid base branch: {base}")
    cmd = ["gh", "pr", "create", "--base", base, "--title", title, "--body", body]
    if draft:
        cmd.append("--draft")
    return _run(cmd, cwd=REPO_ROOT, timeout=60)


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
def run_check(all_subsystems: bool = False) -> str:
    """Run scripts/check.sh (all linters, rule checks, tests, and pass_record)."""
    cmd = ["./scripts/check.sh", "--all"] if all_subsystems else ["./scripts/check.sh"]
    return _run(cmd, timeout=300)


@mcp.tool()
@_with_repo_context
def run_game_tests(target: str = "res://tests") -> str:
    """Run GdUnit4 headless tests via game/run-tests.sh (e.g. res://tests/sim)."""
    if ".." in target or not re.fullmatch(r"res://tests(/[A-Za-z0-9_./-]+)?", target):
        raise ValueError("target must match res://tests[/subpath]")
    return _run(["./run-tests.sh", target], cwd=REPO_ROOT / "game", timeout=240)


@mcp.tool()
@_with_repo_context
def run_go_tests(subsystem: str) -> str:
    """Run go test ./... in 'relay' or 'backend'."""
    if subsystem not in {"relay", "backend"}:
        raise ValueError("subsystem must be 'relay' or 'backend'")
    return _run(["go", "test", "./..."], cwd=REPO_ROOT / subsystem, timeout=180)


if __name__ == "__main__":
    mcp.run(transport="stdio")
