"""Retired file/image/UI-hook tools replaced by Gemini Connected Folders (client:*).

Kept in one self-contained module so the default MCP tool surface stays lean (11 tools)
while remaining easy to re-enable via `MCP_ENABLE_RETIRED_TOOLS=1` if connected folders
are unavailable.
"""

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable

from mcp_types import ImageContent, TextContent

import hooks as _hooks
from session import SessionState, _atomic_write_bytes, _mcp_env, _scrub, _shell_env
from shell_parser import _shell_invokes_git_commit
from text_utils import (
    _match_rule_glob,
    _parse_frontmatter,
    _parse_rule_paths,
    _strip_ansi,
    _truncate_text,
)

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
STAGED_IMAGE_TTL_SECONDS = 24 * 60 * 60


def is_enabled() -> bool:
    """Return True when retired file/image/UI-shot tools are opted back in via env."""
    return os.environ.get("MCP_ENABLE_RETIRED_TOOLS", "").strip() == "1"


def _resolve_staged_images_dir() -> Path:
    override = os.environ.get("MCP_IMAGE_STAGE_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path(tempfile.gettempdir()) / "party_quest_mcp_images"


STAGED_IMAGES_DIR = _resolve_staged_images_dir()


def _extra_roots(mcp_dir: Path) -> list[Path]:
    return [
        mcp_dir,
        *(
            Path(p).expanduser().resolve()
            for p in os.environ.get("EXTRA_ROOTS", "").split(":")
            if p.strip()
        ),
    ]


def _cleanup_stale_staged_images(
    images_dir: Path | None = None,
    *,
    ttl_seconds: float = STAGED_IMAGE_TTL_SECONDS,
) -> int:
    """Remove stale staged image files from images_dir."""
    target_dir = images_dir if images_dir is not None else STAGED_IMAGES_DIR
    if not target_dir.is_dir():
        return 0
    now = time.time()
    removed = 0
    try:
        entries = list(target_dir.iterdir())
    except OSError:
        return 0
    for entry in entries:
        try:
            if not entry.is_file() or entry.is_symlink():
                continue
            if (now - entry.stat().st_mtime) >= ttl_seconds:
                entry.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed


def _safe_path(
    rel_path: str,
    *,
    for_write: bool = False,
    root: Path,
    repo_root: Path,
    extra_roots: list[Path],
    check_blocked_path_fn: Callable[[Path, str], str | None],
    owning_party_quest_root_fn: Callable[[Path], Path | None],
) -> Path:
    allowed_roots = list(dict.fromkeys([root, repo_root, *extra_roots]))
    raw = Path(rel_path).expanduser()
    p = (raw if raw.is_absolute() else root / raw).resolve()
    matched_root = next((r for r in allowed_roots if p.is_relative_to(r)), None)
    if matched_root is None:
        raise ValueError("Path escapes ALLOWED_ROOTS")
    owning_pq = owning_party_quest_root_fn(p)
    rel = p.relative_to(owning_pq) if owning_pq is not None else p.relative_to(matched_root)
    reason = check_blocked_path_fn(rel, p.suffix)
    if reason:
        raise ValueError(reason)
    if for_write and (p in allowed_roots or (owning_pq is not None and p == owning_pq)):
        raise ValueError("Cannot overwrite a root directory")
    return p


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


def _run_edit_diagnostics(path: Path, root: Path, mcp_dir: Path) -> str:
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
    env, secrets = _shell_env(mcp_dir)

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
                    stdin=subprocess.DEVNULL,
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
    load_hooks_config_fn: Callable[[Path], object] = _hooks._load_hooks_config,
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
    load_hooks_config_fn: Callable[[Path], object] = _hooks._load_hooks_config,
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
    load_hooks_config_fn: Callable[[Path], object] = _hooks._load_hooks_config,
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
    ok, msg = _hooks._run_json_hook(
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


def _snapshot_ui_files(root: Path) -> dict[str, tuple[int, int]]:
    """Snapshot (mtime_ns, size) for files under game/client/ui/ to detect shell-based UI edits."""
    ui_dir = root / "game/client/ui"
    if not ui_dir.is_dir():
        return {}
    snap: dict[str, tuple[int, int]] = {}
    try:
        for dirpath, _, filenames in os.walk(ui_dir):
            for fn in filenames:
                fpath = Path(dirpath) / fn
                try:
                    st = fpath.stat()
                    snap[str(fpath)] = (st.st_mtime_ns, st.st_size)
                except OSError:
                    continue
    except OSError:
        return {}
    return snap


def _dirty_ui_files(root: Path) -> set[str] | None:
    """Return paths under game/client/ui/ that are dirty in git status, or None if git fails."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "-z", "-uall", "--", "game/client/ui"],
            capture_output=True,
            text=True,
            timeout=10,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    dirty: set[str] = set()
    entries = proc.stdout.split("\0")
    i = 0
    while i < len(entries):
        rec = entries[i]
        i += 1
        if len(rec) < 4:
            continue
        status = rec[:2]
        rel = rec[3:]
        dirty.add(str(root / rel))
        if status[0] in ("R", "C") or status[1] in ("R", "C"):
            if i < len(entries):
                old_rel = entries[i]
                i += 1
                if old_rel:
                    dirty.add(str(root / old_rel))
    return dirty


def _make_shell_ui_finish_hook(
    command: str,
    root: Path,
    *,
    ui_snapshot_before: dict[str, tuple[int, int]] | None,
    log_turn_event_fn: Callable[..., None],
    reset_turn_id_fn: Callable[..., None],
) -> Callable[[int], None]:
    """Build a post-shell callback that tracks UI edits/gallery runs and resets turn IDs on commit."""
    ui_logged = False

    def _on_finish(rc: int) -> None:
        nonlocal ui_logged
        changed_ui: list[str] = []
        if ui_snapshot_before is not None:
            after = _snapshot_ui_files(root)
            changed_ui = sorted(
                {p for p, meta in after.items() if ui_snapshot_before.get(p) != meta}
                | {p for p in ui_snapshot_before if p not in after}
            )
            if changed_ui:
                dirty_ui = _dirty_ui_files(root)
                if dirty_ui is not None:
                    changed_ui = [p for p in changed_ui if p in dirty_ui]
            for ui_path in changed_ui:
                log_turn_event_fn("edit", ui_path, root=root)
        if rc == 0 and not ui_logged and _is_ui_turn_event("shell", command):
            ui_logged = True
            log_turn_event_fn("shell", command, root=root)
        if rc == 0 and _shell_invokes_git_commit(command) and not changed_ui:
            reset_turn_id_fn(root=root)

    return _on_finish


def create_file_tools(pqm) -> tuple[Callable, Callable, Callable]:
    """Create the retired read_file, write_file, and edit_file callables bound to party_quest_mcp."""

    def _resolve_path(rel_path: str, *, for_write: bool = False, root: Path | None = None) -> Path:
        active_root = root if root is not None else pqm._active_repo_root()
        return _safe_path(
            rel_path,
            for_write=for_write,
            root=active_root,
            repo_root=pqm.REPO_ROOT,
            extra_roots=_extra_roots(pqm.MCP_DIR),
            check_blocked_path_fn=pqm._check_blocked_path,
            owning_party_quest_root_fn=pqm._owning_party_quest_root,
        )

    def _prepend_with_conditional(result: str, root: Path, worktree: str, touched_path: Path) -> str:
        out = result
        cond = _load_matching_conditional_rules(touched_path, root, pqm._STATE)
        if cond:
            out = cond + out
        return pqm._prepend_context_for(out, root, worktree)

    def _log_event(kind: str, value: str, root: Path) -> None:
        _log_turn_event(
            kind,
            value,
            root,
            pqm._STATE,
            load_hooks_config_fn=pqm._load_hooks_config,
        )

    def read_file(
        path: str, start_line: int = 1, end_line: int = 300, worktree: str = ""
    ) -> str | list[TextContent | ImageContent]:
        """Read lines [start_line, end_line] (1-indexed) from a repo file, or return image content for images."""
        active_root = pqm._resolve_party_quest_root(worktree)
        p = _resolve_path(path, root=active_root)
        if not p.is_file():
            raise ValueError(f"File not found: {path}")
        owning_root = pqm._owning_party_quest_root(p)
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
                _log_event("read", str(p), root=effective_root)
            header = f"# {path} (image, {size} bytes, {mime}){staged_note}"
            if in_party_quest:
                header = _prepend_with_conditional(header, effective_root, worktree, p)
            return [
                TextContent(type="text", text=header),
                ImageContent(type="image", data=encoded, mime_type=mime),
            ]
        size = p.stat().st_size
        if size > MAX_READ_BYTES:
            raise ValueError(f"File exceeds {MAX_READ_BYTES} byte limit ({size} bytes): {path}")
        if in_party_quest:
            _log_event("read", str(p), root=effective_root)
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
        return _prepend_with_conditional(out, effective_root, worktree, p) if in_party_quest else out

    def write_file(path: str, content: str, worktree: str = "") -> str:
        """Write full contents to a file inside the active (or specified) root or allowed extra root, running fast inline diagnostics."""
        active_root = pqm._resolve_party_quest_root(worktree)
        p = _resolve_path(path, for_write=True, root=active_root)
        if p.is_dir():
            raise ValueError(f"Path is a directory: {path}")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        owning_root = pqm._owning_party_quest_root(p)
        in_party_quest = owning_root is not None
        effective_root = owning_root if owning_root is not None else active_root
        if in_party_quest:
            _log_event("edit", str(p), root=effective_root)
        byte_count = len(content.encode("utf-8"))
        diag_root = (
            effective_root
            if in_party_quest
            else (pqm.MCP_DIR if p.is_relative_to(pqm.MCP_DIR) else p.parent)
        )
        diag = _run_edit_diagnostics(p, diag_root, pqm.MCP_DIR)
        out = f"Wrote {byte_count} bytes to {path}{diag}"
        return _prepend_with_conditional(out, effective_root, worktree, p) if in_party_quest else out

    def edit_file(
        path: str, old_string: str, new_string: str, replace_all: bool = False, worktree: str = ""
    ) -> str:
        """Replace an exact substring in an existing file inside the active (or specified) root or allowed extra root, running fast inline diagnostics."""
        if not old_string:
            raise ValueError("old_string must be non-empty")
        active_root = pqm._resolve_party_quest_root(worktree)
        p = _resolve_path(path, for_write=True, root=active_root)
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
        owning_root = pqm._owning_party_quest_root(p)
        in_party_quest = owning_root is not None
        effective_root = owning_root if owning_root is not None else active_root
        if in_party_quest:
            _log_event("edit", str(p), root=effective_root)
        replaced = count if replace_all else 1
        diag_root = (
            effective_root
            if in_party_quest
            else (pqm.MCP_DIR if p.is_relative_to(pqm.MCP_DIR) else p.parent)
        )
        diag = _run_edit_diagnostics(p, diag_root, pqm.MCP_DIR)
        out = f"Updated {path} ({replaced} replacement(s)){diag}"
        return _prepend_with_conditional(out, effective_root, worktree, p) if in_party_quest else out

    return read_file, write_file, edit_file


def register_tools(mcp_server, pqm) -> tuple[Callable, Callable, Callable]:
    """Register the retired read_file, write_file, and edit_file tools on mcp_server."""
    read_file, write_file, edit_file = create_file_tools(pqm)
    mcp_server.tool()(read_file)
    mcp_server.tool()(write_file)
    mcp_server.tool()(edit_file)
    return read_file, write_file, edit_file
