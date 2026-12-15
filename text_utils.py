"""Pure text, frontmatter, glob, ref validation, and PR formatting helpers for mcp-bridge."""

import re

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

MAX_PR_SECTION_CHARS = 25_000


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _truncate_text(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    marker = "\n...[truncated]...\n"
    if max_chars <= len(marker):
        return text[:max_chars]
    budget = max_chars - len(marker)
    # Keep slightly more tail than head when max_chars is large (matching historical behavior),
    # while staying strictly bounded for small max_chars.
    if budget > 2_000:
        head = budget // 2 - 1_000
    else:
        head = budget // 2
    tail = budget - head
    if tail <= 0:
        return text[:head] + marker
    return text[:head] + marker + text[-tail:]


def _sbpl_escape(path_str: str) -> str:
    return path_str.replace("\\", "\\\\").replace('"', '\\"')


def _validate_ref(value: str, label: str = "ref", *, disallow_main: bool = False) -> str:
    cleaned = value.strip()
    if (
        not cleaned
        or cleaned.startswith("-")
        or cleaned.startswith("/")
        or cleaned.endswith("/")
        or cleaned.startswith(".")
        or cleaned.endswith(".lock")
        or "//" in cleaned
        or not re.fullmatch(r"[A-Za-z0-9_./-]+", cleaned)
        or ".." in cleaned
    ):
        raise ValueError(f"Invalid {label}: {value}")
    normalized = cleaned[len("refs/heads/") :] if cleaned.startswith("refs/heads/") else cleaned
    if disallow_main and normalized in {"main", "master", "HEAD"}:
        raise ValueError(f"Invalid {label}: {value}")
    return cleaned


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


def _parse_rule_paths(text: str) -> list[str]:
    """Extract YAML `paths:` glob patterns from rule frontmatter."""
    m = re.match(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", text, flags=re.DOTALL)
    if not m:
        return []
    paths: list[str] = []
    in_paths = False
    for line in m.group(1).splitlines():
        if not in_paths:
            pm = re.match(r"^\s*paths\s*:\s*(.*)\s*$", line)
            if not pm:
                continue
            inline = pm.group(1).strip()
            if inline.startswith("[") and inline.endswith("]"):
                for item in inline[1:-1].split(","):
                    cleaned = item.strip().strip("\"'")
                    if cleaned:
                        paths.append(cleaned)
                break
            in_paths = True
            continue
        item_match = re.match(r"^\s*-\s+(.+?)\s*$", line)
        if item_match:
            cleaned = item_match.group(1).strip().strip("\"'")
            if cleaned:
                paths.append(cleaned)
        elif line.strip() and not line.lstrip().startswith("#"):
            break
    return paths


def _match_rule_glob(rel_posix: str, pattern: str) -> bool:
    """Match a repo-relative POSIX path against a rule glob supporting `**`, `*`, `?`."""
    norm_path = re.sub(r"^(?:\./)+", "", rel_posix).lstrip("/")
    norm_pat = re.sub(r"^(?:\./)+", "", pattern).lstrip("/")
    regex_parts = ["^"]
    i = 0
    n = len(norm_pat)
    while i < n:
        if norm_pat[i : i + 3] == "**/":
            regex_parts.append("(?:.*/)?")
            i += 3
        elif norm_pat[i : i + 2] == "**":
            regex_parts.append(".*")
            i += 2
        elif norm_pat[i] == "*":
            regex_parts.append("[^/]*")
            i += 1
        elif norm_pat[i] == "?":
            regex_parts.append("[^/]")
            i += 1
        else:
            regex_parts.append(re.escape(norm_pat[i]))
            i += 1
    regex_parts.append("$")
    return re.match("".join(regex_parts), norm_path) is not None


def _rewrite_workflow_for_mcp(text: str) -> str:
    """Replace Antigravity-specific review.py bullet in workflow.md with MCP review guidance."""
    replacement = (
        "- For non-trivial PRs (over 120 non-test lines, over 300 total lines, or touching "
        "`.agents/`, `.claude/`, `.github/`, `.githooks/`, or `scripts/`), call "
        "`review(action='context', base=...)`, delegate the review to an independent "
        "`invoke_subagent` (role `Code Reviewer`) with the full context inlined, fix "
        "blocking findings, and record its report via "
        "`review(action='record', report=..., base=...)` before pushing. "
        "Do NOT run `.agents/bin/review.py` or `agy`."
    )

    def _replace_bullet(match: re.Match[str]) -> str:
        block = match.group(0)
        return replacement if ".agents/bin/review.py" in block else block

    return re.sub(
        r"^- [^\n]*(?:\n  [^\n]*)*$",
        _replace_bullet,
        text,
        flags=re.MULTILINE,
    )


def _strip_frontmatter_tools(text: str) -> str:
    """Remove the `tools:` line from leading YAML frontmatter (subagents have no MCP/filesystem tools)."""
    match = re.match(r"^(---\s*\n)(.*?)(\n---(?:\s*\n|$))", text, flags=re.DOTALL)
    if not match:
        return text
    fm_lines = [
        line for line in match.group(2).splitlines() if not re.match(r"^\s*tools\s*:", line)
    ]
    return match.group(1) + "\n".join(fm_lines) + match.group(3) + text[match.end() :]


def _format_pr_list(prs: list[dict], state: str) -> str:
    if not prs:
        return f"exit_code=0\nNo {state} pull requests found."
    lines = ["exit_code=0"]
    for pr in prs:
        num = pr.get("number", "?")
        pr_state = "merged" if pr.get("merged_at") else pr.get("state", "unknown")
        draft_tag = " [draft]" if pr.get("draft") else ""
        title = pr.get("title", "")
        head_ref = (pr.get("head") or {}).get("ref", "?")
        base_ref = (pr.get("base") or {}).get("ref", "?")
        author = (pr.get("user") or {}).get("login", "?")
        updated = pr.get("updated_at", "")
        url = pr.get("html_url", "")
        lines.append(
            f"#{num} ({pr_state}{draft_tag}) {title}\n"
            f"  {head_ref} -> {base_ref} | by @{author} | updated {updated}\n"
            f"  {url}"
        )
    return "\n".join(lines)


def _format_pr_detail(
    pr: dict,
    *,
    files: list[dict] | None = None,
    reviews: list[dict] | None = None,
    review_comments: list[dict] | None = None,
    issue_comments: list[dict] | None = None,
    check_runs: list[dict] | None = None,
    diff: str | None = None,
) -> str:
    num = pr.get("number", "?")
    pr_state = "merged" if pr.get("merged_at") else pr.get("state", "unknown")
    draft_tag = " [draft]" if pr.get("draft") else ""
    head_ref = (pr.get("head") or {}).get("ref", "?")
    head_sha = ((pr.get("head") or {}).get("sha") or "")[:12]
    base_ref = (pr.get("base") or {}).get("ref", "?")
    author = (pr.get("user") or {}).get("login", "?")
    labels = ", ".join(lbl.get("name", "") for lbl in (pr.get("labels") or []) if lbl.get("name"))
    parts = [
        f"exit_code=0\n"
        f"PR #{num}: {pr.get('title', '')}\n"
        f"State: {pr_state}{draft_tag}\n"
        f"Branches: {head_ref} ({head_sha}) -> {base_ref}\n"
        f"Author: @{author}\n"
        f"URL: {pr.get('html_url', '')}\n"
        f"Created: {pr.get('created_at', '')} | Updated: {pr.get('updated_at', '')}\n"
        f"Stats: +{pr.get('additions', 0)} / -{pr.get('deletions', 0)} across {pr.get('changed_files', 0)} file(s)"
    ]
    if labels:
        parts[0] += f"\nLabels: {labels}"
    if pr.get("mergeable_state"):
        parts[0] += f"\nMergeable state: {pr.get('mergeable_state')}"
    body = (pr.get("body") or "").strip()
    parts.append(f"== Description ==\n{_truncate_text(body, MAX_PR_SECTION_CHARS) or '(empty)'}")

    if files is not None:
        if files:
            file_lines = [
                f"- {f.get('filename', '?')} ({f.get('status', '?')}, +{f.get('additions', 0)}/-{f.get('deletions', 0)})"
                for f in files
            ]
            parts.append("== Changed Files ==\n" + _truncate_text("\n".join(file_lines), MAX_PR_SECTION_CHARS))
        else:
            parts.append("== Changed Files ==\n(none)")

    if reviews is not None or review_comments is not None or issue_comments is not None:
        comment_blocks: list[str] = []
        for rev in reviews or []:
            r_user = (rev.get("user") or {}).get("login", "?")
            r_state = rev.get("state", "?")
            r_body = (rev.get("body") or "").strip()
            r_time = rev.get("submitted_at", "")
            if r_body or r_state != "COMMENTED":
                line = f"[Review: {r_state}] @{r_user} ({r_time})"
                if r_body:
                    line += f"\n{r_body}"
                comment_blocks.append(line)
        for rc in review_comments or []:
            c_user = (rc.get("user") or {}).get("login", "?")
            c_path = rc.get("path", "?")
            c_line = rc.get("line") or rc.get("original_line") or "?"
            c_time = rc.get("created_at", "")
            c_body = (rc.get("body") or "").strip()
            comment_blocks.append(f"[Inline {c_path}:{c_line}] @{c_user} ({c_time})\n{c_body}")
        for ic in issue_comments or []:
            c_user = (ic.get("user") or {}).get("login", "?")
            c_time = ic.get("created_at", "")
            c_body = (ic.get("body") or "").strip()
            comment_blocks.append(f"[Comment] @{c_user} ({c_time})\n{c_body}")
        rendered_comments = "\n\n".join(comment_blocks) if comment_blocks else "(none)"
        parts.append("== Reviews & Comments ==\n" + _truncate_text(rendered_comments, MAX_PR_SECTION_CHARS))

    if check_runs is not None:
        if check_runs:
            chk_lines: list[str] = []
            for cr in check_runs:
                if not isinstance(cr, dict):
                    continue
                c_name = cr.get("name", "?")
                c_status = cr.get("status", "?")
                c_concl = cr.get("conclusion") or ""
                c_state = f"{c_status}/{c_concl}" if c_concl else c_status
                c_title = ((cr.get("output") or {}).get("title") or "").strip()
                suffix = f" — {c_title}" if c_title else ""
                chk_lines.append(f"- {c_name}: {c_state}{suffix}")
            parts.append("== CI Checks ==\n" + ("\n".join(chk_lines) if chk_lines else "(none)"))
        else:
            parts.append("== CI Checks ==\n(none)")

    if diff is not None:
        parts.append(f"== Diff ==\n{_truncate_text(diff.strip(), MAX_PR_SECTION_CHARS)}")

    return "\n\n".join(parts)
