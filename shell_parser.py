"""Shell command parsing and basic git/review guardrail helpers for mcp-bridge."""

import re
import shlex
from pathlib import Path
from typing import Callable


def _parse_shell_commands(command: str) -> list[list[str]]:
    """Split a bash command string into argv-like segments across control operators and newlines."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()\n")
        lexer.whitespace_split = True
        lexer.whitespace = lexer.whitespace.replace("\n", "")
        tokens = list(lexer)
    except ValueError:
        tokens = [
            t
            for seg in re.split(r"(?:&&|\|\||[;&|()\n])", command)
            for t in (seg.split() + [";"])
        ]

    segments: list[list[str]] = []
    cur: list[str] = []
    for tok in tokens:
        if tok and set(tok) <= set(";&|()\n"):
            if cur:
                segments.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        segments.append(cur)

    shell_keywords = {"{", "}", "!", "if", "then", "elif", "else", "do", "while", "until", "nohup", "time", "command"}
    cleaned: list[list[str]] = []
    for seg in segments:
        while seg and seg[-1] == "}":
            seg = seg[:-1]
        idx = 0
        while idx < len(seg):
            tok = seg[idx]
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok) or tok in shell_keywords:
                idx += 1
                continue
            if tok == "env":
                idx += 1
                while idx < len(seg) and seg[idx].startswith("-"):
                    flag = seg[idx]
                    if flag == "--":
                        idx += 1
                        break
                    idx += 2 if flag in {"-u", "-C"} else 1
                continue
            break
        if idx < len(seg):
            cleaned.append(seg[idx:])
    return cleaned


def _shell_invokes_blocked_review(command: str) -> str | None:
    """Return a block message if the shell command invokes review.py or agy."""
    for seg in _parse_shell_commands(command):
        exe = Path(seg[0]).name
        is_runner = exe.startswith("python") or exe in {"uv", "pypy", "pypy3"}
        invokes_review_script = exe == "review.py" or (
            is_runner
            and any(tok == "review.py" or tok.replace("\\", "/").endswith("/review.py") for tok in seg[1:])
        )
        if exe == "agy" or invokes_review_script:
            return (
                "Blocked: Do not invoke .agents/bin/review.py or agy in shell. "
                "Use the MCP review workflow instead: call review(action='context', base=...), "
                "delegate to an independent invoke_subagent (role 'Code Reviewer') with the full "
                "context inlined, and record its report via review(action='record', report=..., base=...)."
            )
    return None


def _git_subcommand_index(seg: list[str]) -> tuple[str, int] | None:
    """If seg invokes git, return (subcommand, index_after_subcommand); otherwise None."""
    if not seg or Path(seg[0]).name != "git":
        return None
    flags_with_arg = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix"}
    i = 1
    while i < len(seg):
        tok = seg[i]
        if tok in flags_with_arg:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return tok, i + 1
    return None


def _shell_invokes_git_commit(command: str) -> bool:
    """Return True if any command segment runs `git ... commit`."""
    for seg in _parse_shell_commands(command):
        sub = _git_subcommand_index(seg)
        if sub is not None and sub[0] == "commit":
            return True
    return False


def _shell_invokes_gh_pr_create(command: str) -> bool:
    """Return True if any command segment runs `gh pr create`."""
    for seg in _parse_shell_commands(command):
        if Path(seg[0]).name != "gh":
            continue
        non_flags = [tok for tok in seg[1:] if not tok.startswith("-")]
        if len(non_flags) >= 2 and non_flags[0] == "pr" and non_flags[1] == "create":
            return True
    return False


def _shell_git_push_has_bulk_flag(command: str) -> str | None:
    """Return the offending flag if any `git push` segment uses --all, --branches, or --mirror."""
    for seg in _parse_shell_commands(command):
        sub = _git_subcommand_index(seg)
        if sub is None or sub[0] != "push":
            continue
        for arg in seg[sub[1] :]:
            if arg == "--":
                break
            if arg in {"--all", "--branches", "--mirror"}:
                return arg
    return None


def _shell_git_push_targets(
    command: str,
    root: Path,
    current_branch_fn: Callable[[Path], str],
) -> list[str] | None:
    """If any command segment runs `git ... push`, return target branch names (or None)."""
    push_flags_with_arg = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}
    targets: list[str] = []
    found_push = False
    for seg in _parse_shell_commands(command):
        sub = _git_subcommand_index(seg)
        if sub is None or sub[0] != "push":
            continue
        found_push = True
        i = sub[1]
        pos_args: list[str] = []
        after_dd = False
        has_repo_flag = False
        while i < len(seg):
            arg = seg[i]
            if not after_dd and arg == "--":
                after_dd = True
                i += 1
                continue
            if not after_dd and arg == "--repo":
                has_repo_flag = True
                i += 2
                continue
            if not after_dd and arg.startswith("--repo="):
                has_repo_flag = True
                i += 1
                continue
            if not after_dd and arg in push_flags_with_arg:
                i += 2
                continue
            if not after_dd and arg.startswith("-"):
                i += 1
                continue
            pos_args.append(arg)
            i += 1
        refspecs = pos_args if has_repo_flag else (pos_args[1:] if len(pos_args) >= 2 else [])
        if not refspecs:
            try:
                targets.append(current_branch_fn(root))
            except ValueError:
                targets.append("HEAD")
        else:
            for spec in refspecs:
                dst = spec.split(":", 1)[1] if ":" in spec else spec
                dst = dst.lstrip("+")
                if dst.startswith("refs/heads/"):
                    dst = dst[len("refs/heads/") :]
                if dst == "HEAD":
                    try:
                        dst = current_branch_fn(root)
                    except ValueError:
                        dst = "HEAD"
                if dst:
                    targets.append(dst)
    return targets if found_push else None
