"""Shell command parsing and basic git/review guardrail helpers for mcp-bridge."""

import os
import re
import shlex
from pathlib import Path
from typing import Callable


_HEREDOC_START_RE = re.compile(r"<<(-?)\s*\\?(['\"]?)(\w+)\2")


def _heredoc_starts(line: str) -> list[tuple[bool, str]]:
    """Return (strip_tabs, delimiter) for each heredoc opened on a single line."""
    starts: list[tuple[bool, str]] = []
    stack: list[str] = []
    i = 0
    while i < len(line):
        top = stack[-1] if stack else None
        c = line[i]
        if top == "'":
            if c == "'":
                stack.pop()
            i += 1
            continue
        if c == "\\":
            i += 2
            continue
        if line.startswith("$((", i) or (top != '"' and line.startswith("((", i)):
            stack.append("((")
            i += 3 if c == "$" else 2
            continue
        if line.startswith("$(", i):
            stack.append("$(")
            i += 2
            continue
        if top == '"':
            if c == '"':
                stack.pop()
            i += 1
            continue
        if top in ("((", "a("):
            if c == "(":
                stack.append("a(")
            elif top == "a(" and c == ")":
                stack.pop()
            elif top == "((" and line.startswith("))", i):
                stack.pop()
                i += 1
            i += 1
            continue
        if c in "'\"":
            stack.append(c)
        elif c == ")" and top == "$(":
            stack.pop()
        elif line.startswith("<<<", i):
            i += 3
            continue
        elif m := _HEREDOC_START_RE.match(line, i):
            starts.append((m.group(1) == "-", m.group(3)))
            i = m.end()
            continue
        i += 1
    return starts


def _without_heredocs(command: str) -> str:
    """Return command with heredoc bodies removed so body text isn't parsed as shell."""
    out: list[str] = []
    delimiters: list[tuple[bool, str]] = []
    for line in command.split("\n"):
        if delimiters:
            strip_tabs, word = delimiters[0]
            if (line.lstrip("\t") if strip_tabs else line) == word:
                delimiters.pop(0)
            continue
        out.append(line)
        delimiters = _heredoc_starts(line)
    return "\n".join(out)


def _split_unquoted_backticks(command: str) -> str:
    """Replace backticks outside single quotes with ` ; ` so command substitutions lex separately."""
    out: list[str] = []
    in_single = False
    in_double = False
    i = 0
    while i < len(command):
        c = command[i]
        if in_single:
            if c == "'":
                in_single = False
            out.append(c)
            i += 1
            continue
        if c == "\\" and i + 1 < len(command):
            out.append(command[i : i + 2])
            i += 2
            continue
        if in_double:
            if c == '"':
                in_double = False
                out.append(c)
            elif c == "`":
                out.append(" ; ")
            else:
                out.append(c)
            i += 1
            continue
        if c == "'":
            in_single = True
            out.append(c)
        elif c == '"':
            in_double = True
            out.append(c)
        elif c == "`":
            out.append(" ; ")
        else:
            out.append(c)
        i += 1
    return "".join(out)


def _tokenize_shell(command: str) -> list[str]:
    """Tokenize command into words and control operators, stripping heredoc bodies and splitting backticks."""
    prepared = _split_unquoted_backticks(_without_heredocs(command).replace("\\\n", " "))
    try:
        lexer = shlex.shlex(prepared, posix=True, punctuation_chars=";&|()\n")
        lexer.whitespace_split = True
        lexer.whitespace = lexer.whitespace.replace("\n", "")
        return list(lexer)
    except ValueError:
        return [
            t
            for seg in re.split(r"(?:&&|\|\||[;&|()\n])", prepared)
            for t in (seg.split() + [";"])
        ]


def _clean_segment(seg: list[str]) -> list[str]:
    shell_keywords = {"{", "}", "!", "if", "then", "elif", "else", "do", "while", "until", "nohup", "time", "command"}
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
    return seg[idx:] if idx < len(seg) else []


def _parse_shell_commands(command: str) -> list[list[str]]:
    """Split a bash command string into argv-like segments across control operators and newlines."""
    tokens = _tokenize_shell(command)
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

    cleaned: list[list[str]] = []
    for seg in segments:
        c = _clean_segment(seg)
        if c:
            cleaned.append(c)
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


def _shell_bypasses_git_hooks(command: str) -> str | None:
    """Return a block message if any `git commit` or `git push` segment bypasses git hooks."""
    for seg in _parse_shell_commands(command):
        sub = _git_subcommand_index(seg)
        if sub is None or sub[0] not in {"commit", "push"}:
            continue
        subcmd, after_sub = sub
        # Check global git flags before the subcommand for -c core.hooksPath=...
        i = 1
        while i < after_sub - 1:
            tok = seg[i]
            if tok == "-c" and i + 1 < after_sub - 1:
                if seg[i + 1].lower().startswith("core.hookspath="):
                    return f"Refused: overriding core.hooksPath on `git {subcmd}` is blocked."
                i += 2
                continue
            if tok.startswith("-c") and tok[2:].lower().startswith("core.hookspath="):
                return f"Refused: overriding core.hooksPath on `git {subcmd}` is blocked."
            if tok.lower().startswith("--config-env=core.hookspath="):
                return f"Refused: overriding core.hooksPath on `git {subcmd}` is blocked."
            i += 1
        # Check subcommand flags for --no-verify (and -n on commit; -n on push is --dry-run)
        flags_with_arg = (
            {"-m", "-F", "-C", "-c", "-t", "--message", "--file", "--reuse-message", "--reedit-message", "--template", "--author", "--date", "--cleanup", "--fixup", "--squash"}
            if subcmd == "commit"
            else {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}
        )
        j = after_sub
        while j < len(seg):
            arg = seg[j]
            if arg == "--":
                break
            if arg in flags_with_arg:
                j += 2
                continue
            if arg == "--no-verify" or (subcmd == "commit" and arg == "-n"):
                return f"Refused: `git {subcmd} {arg}` is blocked so repo git hooks cannot be bypassed."
            if subcmd == "commit" and arg.startswith("-") and not arg.startswith("--") and "n" in arg[1:]:
                return f"Refused: `git commit {arg}` (-n / --no-verify) is blocked so repo git hooks cannot be bypassed."
            j += 1
    return None


def _iter_segments_with_dirs(command: str, root: Path) -> list[tuple[Path, list[str]]]:
    """Return (effective_cwd, argv_segment) for each command segment, tracking cd and subshells."""
    tokens = _tokenize_shell(command)
    results: list[tuple[Path, list[str]]] = []
    dir_stack: list[Path] = []
    here = root
    prev_dir = root
    cur: list[str] = []

    def _flush() -> None:
        nonlocal cur, here, prev_dir
        if not cur:
            return
        seg = _clean_segment(cur)
        cur = []
        if not seg:
            return
        if seg[0] == "cd":
            if len(seg) == 1:
                prev_dir, here = here, Path.home()
            elif seg[1] == "-":
                prev_dir, here = here, prev_dir
            else:
                prev_dir, here = here, Path(os.path.join(here, os.path.expanduser(seg[1]))).resolve()
        results.append((here, seg))

    for tok in tokens:
        if tok == "(":
            _flush()
            dir_stack.append(here)
        elif tok == ")":
            _flush()
            if dir_stack:
                here = dir_stack.pop()
        elif tok and set(tok) <= set(";&|()\n"):
            _flush()
        else:
            cur.append(tok)
    _flush()
    return results


def _git_dir_override(seg: list[str], base_dir: Path) -> Path:
    """Return the effective directory for a git invocation, accounting for -C flags."""
    target = base_dir
    flags_with_arg = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix"}
    i = 1
    while i < len(seg):
        tok = seg[i]
        if tok == "-C" and i + 1 < len(seg):
            target = Path(os.path.join(target, os.path.expanduser(seg[i + 1]))).resolve()
            i += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            target = Path(os.path.join(target, os.path.expanduser(tok[2:]))).resolve()
            i += 1
            continue
        if tok in flags_with_arg:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        break
    return target


def _shell_git_push_targets(
    command: str,
    root: Path,
    current_branch_fn: Callable[[Path], str],
) -> list[str] | None:
    """If any command segment runs `git ... push`, return target branch names (or None)."""
    push_flags_with_arg = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}
    targets: list[str] = []
    found_push = False
    for seg_dir, seg in _iter_segments_with_dirs(command, root):
        sub = _git_subcommand_index(seg)
        if sub is None or sub[0] != "push":
            continue
        found_push = True
        git_dir = _git_dir_override(seg, seg_dir)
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

        def _resolve_current() -> str:
            for candidate in (git_dir, root):
                if candidate.is_dir():
                    try:
                        return current_branch_fn(candidate)
                    except ValueError:
                        continue
            return "HEAD"

        refspecs = pos_args if has_repo_flag else (pos_args[1:] if len(pos_args) >= 2 else [])
        if not refspecs:
            targets.append(_resolve_current())
        else:
            for spec in refspecs:
                dst = spec.split(":", 1)[1] if ":" in spec else spec
                dst = dst.lstrip("+")
                if dst.startswith("refs/heads/"):
                    dst = dst[len("refs/heads/") :]
                if dst == "HEAD":
                    dst = _resolve_current()
                if dst:
                    targets.append(dst)
    return targets if found_push else None
