"""Shell command parsing and git/review guardrail inspection helpers for mcp-bridge."""

import re
import shlex
from pathlib import Path
from typing import Callable


def _extract_backtick_commands(command: str) -> list[str]:
    """Extract command substrings inside unescaped backticks (outside single quotes)."""
    extracted: list[str] = []
    in_single = False
    in_double = False
    in_backtick = False
    buf: list[str] = []
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            if in_backtick:
                # Inside backticks, \` escapes a nested backtick; otherwise preserve
                nxt = command[i + 1]
                buf.append(nxt if nxt in ("`", "\\", "$") else ch + nxt)
            i += 2
            continue
        if not in_backtick and ch == '"' and not in_single:
            in_double = not in_double
            i += 1
            continue
        if not in_backtick and not in_double and ch == "'":
            in_single = True
            i += 1
            continue
        if ch == "`":
            if in_backtick:
                sub = "".join(buf).strip()
                if sub:
                    extracted.append(sub)
                buf = []
                in_backtick = False
            else:
                in_backtick = True
                buf = []
            i += 1
            continue
        if in_backtick:
            buf.append(ch)
        i += 1
    return extracted


def _extract_shell_c_script(rem: list[str]) -> str | None:
    """Extract the script argument from `sh/bash/zsh/dash ... -c ...` (handling `--` and other flags)."""
    has_c = False
    j = 1
    n = len(rem)
    while j < n:
        arg = rem[j]
        if arg == "--":
            j += 1
            break
        if arg in {"-o", "+o"}:
            j += 2
            continue
        if arg.startswith("-") and not arg.startswith("--") and len(arg) > 1:
            if "c" in arg[1:]:
                has_c = True
            j += 1
            continue
        if arg.startswith("+") and len(arg) > 1:
            j += 1
            continue
        if arg.startswith("--"):
            j += 1
            continue
        break
    if has_c and j < n:
        return rem[j]
    return None


def _parse_shell_commands(command: str, *, _depth: int = 0) -> list[list[str]]:
    """Split a bash command string into argv-like segments across control operators, subshells, backticks, and newlines."""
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

    shell_keywords = {"{", "}", "!", "if", "then", "elif", "else", "do", "while", "until", "nohup", "builtin"}
    sudo_flags_with_arg = {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-T", "-U"}
    cleaned: list[list[str]] = []
    nested_strings: list[str] = []

    if _depth < 4:
        nested_strings.extend(_extract_backtick_commands(command))

    for seg in segments:
        while seg and seg[-1] == "}":
            seg = seg[:-1]
        idx = 0
        while idx < len(seg):
            tok = seg[idx]
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok) or tok in shell_keywords:
                idx += 1
                continue
            if tok == "time":
                idx += 1
                while idx < len(seg) and seg[idx] in {"-p", "--"}:
                    was_end = seg[idx] == "--"
                    idx += 1
                    if was_end:
                        break
                continue
            if tok == "exec":
                idx += 1
                while idx < len(seg) and seg[idx].startswith("-"):
                    flag = seg[idx]
                    if flag == "--":
                        idx += 1
                        break
                    idx += 2 if flag == "-a" else 1
                continue
            if tok == "sudo":
                idx += 1
                while idx < len(seg) and seg[idx].startswith("-"):
                    flag = seg[idx]
                    if flag == "--":
                        idx += 1
                        break
                    idx += 2 if flag in sudo_flags_with_arg else 1
                continue
            if tok == "command":
                idx += 1
                while idx < len(seg) and seg[idx] in {"-p", "-v", "-V", "--"}:
                    was_end = seg[idx] == "--"
                    idx += 1
                    if was_end:
                        break
                continue
            if tok == "env":
                idx += 1
                while idx < len(seg) and seg[idx].startswith("-"):
                    flag = seg[idx]
                    if flag == "--":
                        idx += 1
                        break
                    if flag == "-S":
                        if idx + 1 < len(seg) and _depth < 4:
                            nested_strings.append(seg[idx + 1])
                        idx += 2
                    elif flag.startswith("-S") and len(flag) > 2:
                        if _depth < 4:
                            nested_strings.append(flag[2:])
                        idx += 1
                    elif flag in {"-u", "-C"}:
                        idx += 2
                    else:
                        idx += 1
                continue
            break
        if idx < len(seg):
            rem = seg[idx:]
            cleaned.append(rem)
            if _depth < 4:
                exe = Path(rem[0]).name
                if exe in {"sh", "bash", "zsh", "dash"}:
                    script = _extract_shell_c_script(rem)
                    if script:
                        nested_strings.append(script)
                elif exe == "eval" and len(rem) > 1:
                    nested_strings.append(" ".join(rem[1:]))

    if _depth < 4:
        for sub_cmd in nested_strings:
            cleaned.extend(_parse_shell_commands(sub_cmd, _depth=_depth + 1))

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


_SAFE_WITH_COMMIT_GIT_SUBCOMMANDS = frozenset({"add", "commit", "status", "diff", "rev-parse", "log"})


def _shell_git_commit_guard_error(command: str) -> str | None:
    """Refuse repo-retargeting flags or combining `git commit` with non-git commands in shell.

    Prevents editing UI files (e.g. `sed ... game/client/ui/... && git commit`)
    or committing in another worktree (`git -C ... commit`) after ui-shots-on-stop.py ran.
    Allows standard git staging flows such as `git add ... && git commit ...`.
    """
    segs = _parse_shell_commands(command)
    commit_segs = [
        (seg, sub)
        for seg in segs
        if (sub := _git_subcommand_index(seg)) is not None and sub[0] == "commit"
    ]
    if not commit_segs:
        return None
    for seg, sub in commit_segs:
        pre_sub = seg[1 : sub[1] - 1]
        for tok in pre_sub:
            if (
                tok in {"-C", "--git-dir", "--work-tree"}
                or tok.startswith("-C")
                or tok.startswith("--git-dir=")
                or tok.startswith("--work-tree=")
            ):
                return (
                    "Refused: git commit with -C/--git-dir/--work-tree is blocked in shell. "
                    "Use the worktree parameter or git_commit."
                )
    if len(segs) <= 1:
        return None
    for seg in segs:
        sub = _git_subcommand_index(seg)
        if sub is None or sub[0] not in _SAFE_WITH_COMMIT_GIT_SUBCOMMANDS:
            return (
                "Refused: git commit cannot be combined with non-git commands in shell "
                "(prevents bypassing ui-shots-on-stop.py). Run edits separately, then commit "
                "as a standalone command or use git_commit."
            )
    return None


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


def _shell_git_push_guard_error(command: str) -> str | None:
    """Block compound commands, repo-retargeting flags, and --no-verify on `git push` in shell."""
    segs = _parse_shell_commands(command)
    push_segs = [(seg, sub) for seg in segs if (sub := _git_subcommand_index(seg)) is not None and sub[0] == "push"]
    if not push_segs:
        return None
    if len(segs) > 1:
        return (
            "Refused: git push cannot be combined with other commands in shell. "
            "Run git push as a standalone command or use git_push."
        )
    for seg, sub in push_segs:
        pre_sub = seg[1 : sub[1] - 1]
        for tok in pre_sub:
            if (
                tok in {"-C", "--git-dir", "--work-tree"}
                or tok.startswith("-C")
                or tok.startswith("--git-dir=")
                or tok.startswith("--work-tree=")
            ):
                return (
                    "Refused: git push with -C/--git-dir/--work-tree is blocked in shell. "
                    "Use the worktree parameter or git_push."
                )
        for arg in seg[sub[1] :]:
            if arg == "--":
                break
            if arg == "--no-verify":
                return "Refused: git push --no-verify is blocked in shell."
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
