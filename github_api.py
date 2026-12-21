"""GitHub REST/GraphQL API helpers and PR operations using Python OpenSSL (bypasses gh CLI Keychain TLS)."""

import concurrent.futures
import functools
import json
import os
import re
import ssl
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Literal

from session import _mcp_env, _scrub, _truncate_text, _validate_ref

GITHUB_API_VERSION = "2022-11-28"
GITHUB_STACKS_API_VERSION = "2026-03-10"
MAX_PR_SECTION_CHARS = 15_000

_PASSING_CHECK_CONCLUSIONS = {"success", "neutral", "skipped"}
_NOISY_DIFF_NAMES = {
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "uv.lock",
    "cargo.lock",
    "poetry.lock",
    "gemfile.lock",
    "go.sum",
    "composer.lock",
    "podfile.lock",
    "flake.lock",
}
_NOISY_DIFF_SUFFIXES = (".min.js", ".min.css", ".svg", ".map")

_LAST_PR_CLOSES_QUERY = """query($owner: String!, $name: String!, $branch: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(headRefName: $branch, first: 100) {
      nodes { timelineItems(itemTypes: [CLOSED_EVENT], last: 1) {
        nodes { ... on ClosedEvent { createdAt } } } }
    }
  }
}"""

_PR_COMMENTS_GRAPHQL_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviews(last: 50) {
        nodes {
          author { login }
          state
          body
          submittedAt
        }
      }
      reviewThreads(first: 100) {
        nodes {
          isResolved
          isOutdated
          path
          line
          originalLine
          comments(first: 20) {
            nodes {
              author { login }
              body
              createdAt
            }
          }
        }
      }
      comments(last: 50) {
        nodes {
          author { login }
          body
          createdAt
        }
      }
    }
  }
}"""

_DEFAULT_MCP_DIR = Path(__file__).resolve().parent


def _github_repo_slug(cwd: Path) -> str | None:
    """Return 'owner/repo' parsed from origin remote URL, or None."""
    proc = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        shell=False,
    )
    if proc.returncode != 0:
        return None
    url = proc.stdout.strip()
    m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$", url)
    return m.group(1) if m else None


@functools.lru_cache(maxsize=1)
def _ssl_context() -> ssl.SSLContext:
    cafile = "/etc/ssl/cert.pem" if os.path.isfile("/etc/ssl/cert.pem") else None
    return ssl.create_default_context(cafile=cafile)


def _github_token(env: dict[str, str]) -> str:
    return (env.get("GH_TOKEN") or env.get("GITHUB_TOKEN") or "").strip()


def _is_noisy_diff_path(path: str) -> bool:
    lower = path.strip().lower()
    name = lower.rsplit("/", 1)[-1]
    return name in _NOISY_DIFF_NAMES or lower.endswith(_NOISY_DIFF_SUFFIXES)


def _filter_noisy_diff(diff: str) -> str:
    """Replace lockfile and generated-asset hunks with compact 1-line summaries."""
    if not diff or "diff --git " not in diff:
        return diff
    chunks = re.split(r"(?m)(?=^diff --git )", diff)
    out: list[str] = []
    for chunk in chunks:
        if not chunk:
            continue
        header_line = chunk.split("\n", 1)[0]
        m = re.match(r"^diff --git a/(.+?) b/(.+)$", header_line)
        if m and (_is_noisy_diff_path(m.group(2)) or _is_noisy_diff_path(m.group(1))):
            adds = 0
            dels = 0
            for ln in chunk.splitlines()[1:]:
                if ln.startswith("+") and not ln.startswith("+++"):
                    adds += 1
                elif ln.startswith("-") and not ln.startswith("---"):
                    dels += 1
            out.append(f"{header_line} [omitted noisy diff: +{adds}/-{dels} lines]\n")
        else:
            out.append(chunk)
    return "".join(out)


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
        updated = (pr.get("updated_at") or "")[:10]
        lines.append(
            f"#{num} ({pr_state}{draft_tag}) {title}\n"
            f"  {head_ref} -> {base_ref} | by @{author} | {updated}"
        )
    return "\n".join(lines)


def _format_pr_detail(
    pr: dict,
    *,
    files: list[dict] | None = None,
    reviews: list[dict] | None = None,
    review_comments: list[dict] | None = None,
    issue_comments: list[dict] | None = None,
    omitted_resolved_threads: int = 0,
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
        if omitted_resolved_threads > 0:
            comment_blocks.append(f"({omitted_resolved_threads} resolved inline thread(s) omitted)")
        rendered_comments = "\n\n".join(comment_blocks) if comment_blocks else "(none)"
        parts.append("== Reviews & Comments ==\n" + _truncate_text(rendered_comments, MAX_PR_SECTION_CHARS))

    if check_runs is not None:
        valid_runs = [cr for cr in check_runs if isinstance(cr, dict)]
        if valid_runs:
            passing: list[dict] = []
            non_passing: list[dict] = []
            for cr in valid_runs:
                c_status = (cr.get("status") or "").lower()
                c_concl = (cr.get("conclusion") or "").lower()
                if c_status == "completed" and c_concl in _PASSING_CHECK_CONCLUSIONS:
                    passing.append(cr)
                else:
                    non_passing.append(cr)
            chk_lines: list[str] = []
            for cr in non_passing:
                c_name = cr.get("name", "?")
                c_status = cr.get("status", "?")
                c_concl = cr.get("conclusion") or ""
                c_state = f"{c_status}/{c_concl}" if c_concl else c_status
                c_title = ((cr.get("output") or {}).get("title") or "").strip()
                suffix = f" — {c_title}" if c_title else ""
                chk_lines.append(f"- {c_name}: {c_state}{suffix}")
            if len(passing) >= 2:
                chk_lines.append(f"- {len(passing)} checks passed")
            else:
                for cr in passing:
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
        filtered_diff = _filter_noisy_diff(diff.strip())
        parts.append(f"== Diff ==\n{_truncate_text(filtered_diff, MAX_PR_SECTION_CHARS)}")

    return "\n\n".join(parts)


def _github_http_json(
    url: str,
    method: str,
    *,
    payload: dict | list | None = None,
    accept: str = "application/vnd.github+json",
    extra_headers: dict[str, str] | None = None,
    timeout: int = 20,
    error_label: str = "GitHub API",
    token: str | None = None,
    secrets: dict[str, str] | None = None,
) -> tuple[bool, object]:
    """Execute a GitHub HTTP request with Python OpenSSL and scrubbed error messages."""
    if token is None or secrets is None:
        env, secrets = _mcp_env(_DEFAULT_MCP_DIR)
        token = _github_token(env)
    if not token:
        return False, "exit_code=1\nGH_TOKEN is not configured in mcp-bridge/.env or environment."
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": accept,
        "User-Agent": "mcp-bridge",
    }
    if extra_headers:
        headers.update(extra_headers)
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, context=_ssl_context(), timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            if accept == "application/vnd.github+json":
                return True, json.loads(raw) if raw.strip() else {}
            return True, raw
    except urllib.error.HTTPError as err:
        detail = _scrub(err.read().decode("utf-8", errors="replace").strip(), secrets)
        return False, f"exit_code=1\n{error_label} HTTP {err.code}: {detail}"
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as err:
        return False, f"exit_code=1\n{error_label} request failed: {_scrub(str(err), secrets)}"


def _github_api_request(
    cwd: Path | None,
    method: str,
    endpoint: str,
    *,
    slug: str | None = None,
    params: dict[str, str | int] | None = None,
    payload: dict | list | None = None,
    accept: str = "application/vnd.github+json",
    api_version: str = GITHUB_API_VERSION,
    timeout: int = 20,
) -> tuple[bool, object]:
    """Perform an HTTP request to the GitHub REST API for cwd's origin repo or an explicit owner/repo slug."""
    env, secrets = _mcp_env(_DEFAULT_MCP_DIR)
    token = _github_token(env)
    if not token:
        return False, "exit_code=1\nGH_TOKEN is not configured in mcp-bridge/.env or environment."
    resolved_slug = slug.strip() if slug else (_github_repo_slug(cwd) if cwd is not None else None)
    if not resolved_slug or "/" not in resolved_slug:
        return False, "exit_code=1\nCould not determine GitHub owner/repo from git origin remote."
    url = f"https://api.github.com/repos/{resolved_slug}/{endpoint.lstrip('/')}"
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    return _github_http_json(
        url,
        method,
        payload=payload,
        accept=accept,
        extra_headers={"X-GitHub-Api-Version": api_version},
        timeout=timeout,
        error_label="GitHub API",
        token=token,
        secrets=secrets,
    )


def _github_api_get(
    cwd: Path | None,
    endpoint: str,
    *,
    slug: str | None = None,
    params: dict[str, str | int] | None = None,
    accept: str = "application/vnd.github+json",
    api_version: str = GITHUB_API_VERSION,
    timeout: int = 20,
) -> tuple[bool, object]:
    """Perform a GET request to the GitHub REST API for cwd's origin repo or an explicit owner/repo slug."""
    kwargs: dict[str, object] = {"params": params, "accept": accept, "api_version": api_version, "timeout": timeout}
    if slug is not None:
        kwargs["slug"] = slug
    return _github_api_request(cwd, "GET", endpoint, **kwargs)


def _github_graphql_request(
    cwd: Path | None,
    query: str,
    variables: dict | None = None,
    *,
    timeout: int = 30,
) -> tuple[bool, object]:
    """Perform a GitHub GraphQL API request using Python OpenSSL."""
    env, secrets = _mcp_env(_DEFAULT_MCP_DIR)
    token = _github_token(env)
    body: dict[str, object] = {"query": query}
    if variables is not None:
        body["variables"] = variables
    ok, parsed = _github_http_json(
        "https://api.github.com/graphql",
        "POST",
        payload=body,
        timeout=timeout,
        error_label="GitHub GraphQL",
        token=token,
        secrets=secrets,
    )
    if not ok:
        return False, parsed
    if isinstance(parsed, dict) and parsed.get("errors"):
        err_txt = _scrub(json.dumps(parsed["errors"]), secrets)
        return False, f"exit_code=1\nGitHub GraphQL error: {err_txt}"
    return True, parsed


def _fetch_pr_comments_graphql(
    root: Path | None,
    slug: str | None,
    number: int,
) -> tuple[bool, list[dict], list[dict], list[dict], int]:
    """Fetch PR reviews, unresolved inline review threads, and issue comments in 1 GraphQL call."""
    resolved_slug = slug.strip() if slug else (_github_repo_slug(root) if root is not None else None)
    if not resolved_slug or "/" not in resolved_slug:
        return False, [], [], [], 0
    owner, name = resolved_slug.split("/", 1)
    ok, data = _github_graphql_request(
        root,
        _PR_COMMENTS_GRAPHQL_QUERY,
        variables={"owner": owner, "name": name, "number": number},
        timeout=20,
    )
    if not ok or not isinstance(data, dict):
        return False, [], [], [], 0
    pr_node = ((data.get("data") or {}).get("repository") or {}).get("pullRequest")
    if not isinstance(pr_node, dict):
        return False, [], [], [], 0

    reviews: list[dict] = []
    for rev in ((pr_node.get("reviews") or {}).get("nodes") or []):
        if not isinstance(rev, dict):
            continue
        reviews.append(
            {
                "user": {"login": ((rev.get("author") or {}).get("login") or "?")},
                "state": rev.get("state") or "?",
                "body": rev.get("body") or "",
                "submitted_at": rev.get("submittedAt") or "",
            }
        )

    review_comments: list[dict] = []
    omitted_resolved = 0
    for thread in ((pr_node.get("reviewThreads") or {}).get("nodes") or []):
        if not isinstance(thread, dict):
            continue
        if thread.get("isResolved"):
            omitted_resolved += 1
            continue
        path = thread.get("path") or "?"
        line = thread.get("line") or thread.get("originalLine") or "?"
        for c in ((thread.get("comments") or {}).get("nodes") or []):
            if not isinstance(c, dict):
                continue
            review_comments.append(
                {
                    "user": {"login": ((c.get("author") or {}).get("login") or "?")},
                    "path": path,
                    "line": line,
                    "body": c.get("body") or "",
                    "created_at": c.get("createdAt") or "",
                }
            )

    issue_comments: list[dict] = []
    for ic in ((pr_node.get("comments") or {}).get("nodes") or []):
        if not isinstance(ic, dict):
            continue
        issue_comments.append(
            {
                "user": {"login": ((ic.get("author") or {}).get("login") or "?")},
                "body": ic.get("body") or "",
                "created_at": ic.get("createdAt") or "",
            }
        )

    return True, reviews, review_comments, issue_comments, omitted_resolved


def _create_github_pr_api(
    cwd: Path | None,
    head: str,
    base: str,
    title: str,
    body: str,
    draft: bool,
    *,
    slug: str | None = None,
) -> str:
    """Create a GitHub PR via REST API using Python OpenSSL."""
    req_kwargs: dict[str, object] = {
        "payload": {"title": title, "body": body, "head": head, "base": base, "draft": draft},
        "timeout": 30,
    }
    if slug is not None:
        req_kwargs["slug"] = slug
    ok, data = _github_api_request(cwd, "POST", "pulls", **req_kwargs)
    if not ok:
        return str(data)
    url = data.get("html_url", "") if isinstance(data, dict) else ""
    return f"exit_code=0\n{url}"


def _link_pr_stack_api(
    cwd: Path | None,
    top_branch: str,
    *,
    slug: str | None = None,
) -> str:
    """Walk open PRs from top_branch down to main and link them into a GitHub stack via REST."""
    resolved_slug = slug.strip() if slug else (_github_repo_slug(cwd) if cwd is not None else None)
    if not resolved_slug or "/" not in resolved_slug:
        return "exit_code=1\nCould not determine GitHub owner/repo from git origin remote."
    owner = resolved_slug.split("/", 1)[0]
    slug_kw: dict[str, object] = {"slug": resolved_slug} if slug is not None else {}

    pr_numbers: list[int] = []
    seen_branches: set[str] = set()
    branch = top_branch
    while branch != "main":
        if branch in seen_branches:
            return f"exit_code=1\nCycle detected in PR base branches at '{branch}'."
        seen_branches.add(branch)
        ok, data = _github_api_get(
            cwd,
            "pulls",
            params={"head": f"{owner}:{branch}", "state": "open", "per_page": 10},
            **slug_kw,
        )
        if not ok:
            return str(data)
        prs = data if isinstance(data, list) else []
        if not prs:
            return f"exit_code=1\n{branch} has no open PR; open it before linking the stack."
        pr = prs[0]
        num = pr.get("number") if isinstance(pr, dict) else None
        base_ref = (pr.get("base") or {}).get("ref", "") if isinstance(pr, dict) else ""
        if not isinstance(num, int) or not base_ref:
            return f"exit_code=1\nUnexpected PR response for branch '{branch}'."
        pr_numbers.insert(0, num)
        branch = base_ref

    if len(pr_numbers) < 2:
        return f"exit_code=1\n{top_branch}'s PR is based on main: there's no stack to link."

    nums_str = " ".join(f"#{n}" for n in pr_numbers)
    ok_list, stacks_data = _github_api_get(
        cwd,
        "stacks",
        params={"pull_request": pr_numbers[0]},
        api_version=GITHUB_STACKS_API_VERSION,
        **slug_kw,
    )
    existing_stack: dict | None = None
    if ok_list and isinstance(stacks_data, list) and stacks_data:
        first = stacks_data[0]
        if isinstance(first, dict) and first.get("number") is not None:
            existing_stack = first

    unstacked_from: int | None = None
    if existing_stack is not None:
        stack_num = existing_stack["number"]
        existing_nums = [
            p.get("number")
            for p in (existing_stack.get("pull_requests") or [])
            if isinstance(p, dict) and isinstance(p.get("number"), int)
        ]
        if existing_nums[: len(pr_numbers)] == pr_numbers:
            existing_str = " ".join(f"#{n}" for n in existing_nums)
            return f"exit_code=0\nStack #{stack_num} already links PRs {existing_str} (bottom to top)."
        if pr_numbers[: len(existing_nums)] == existing_nums:
            to_add = pr_numbers[len(existing_nums) :]
            ok_add, add_data = _github_api_request(
                cwd,
                "POST",
                f"stacks/{stack_num}/add",
                payload={"pull_requests": to_add},
                api_version=GITHUB_STACKS_API_VERSION,
                timeout=30,
                **slug_kw,
            )
            if not ok_add:
                return str(add_data)
            added_str = " ".join(f"#{n}" for n in to_add)
            return (
                f"exit_code=0\n"
                f"Appended PRs {added_str} to stack #{stack_num} (full stack: {nums_str}, bottom to top)."
            )

        ok_unstack, unstack_data = _github_api_request(
            cwd,
            "POST",
            f"stacks/{stack_num}/unstack",
            api_version=GITHUB_STACKS_API_VERSION,
            timeout=30,
            **slug_kw,
        )
        if not ok_unstack:
            return str(unstack_data)
        remaining_nums = [
            p.get("number")
            for p in (
                (unstack_data.get("pull_requests") or []) if isinstance(unstack_data, dict) else []
            )
            if isinstance(p, dict) and isinstance(p.get("number"), int)
        ]
        if remaining_nums:
            to_add = [n for n in pr_numbers if n not in remaining_nums]
            if not to_add:
                return f"exit_code=0\nStack #{stack_num} already links PRs {nums_str} (bottom to top)."
            ok_add, add_data = _github_api_request(
                cwd,
                "POST",
                f"stacks/{stack_num}/add",
                payload={"pull_requests": to_add},
                api_version=GITHUB_STACKS_API_VERSION,
                timeout=30,
                **slug_kw,
            )
            if not ok_add:
                return str(add_data)
            added_str = " ".join(f"#{n}" for n in to_add)
            return (
                f"exit_code=0\n"
                f"Unstacked stale PRs from stack #{stack_num} and appended PRs {added_str} "
                f"(full stack: {nums_str}, bottom to top)."
            )
        unstacked_from = stack_num

    ok_create, create_data = _github_api_request(
        cwd,
        "POST",
        "stacks",
        payload={"pull_requests": pr_numbers},
        api_version=GITHUB_STACKS_API_VERSION,
        timeout=30,
        **slug_kw,
    )
    if not ok_create:
        return str(create_data)
    stack_num = create_data.get("number") if isinstance(create_data, dict) else None
    label = f"stack #{stack_num}" if stack_num is not None else "stack"
    if unstacked_from is not None:
        return (
            f"exit_code=0\n"
            f"Unstacked stale stack #{unstacked_from} and linked {label} with PRs {nums_str} (bottom to top)."
        )
    return f"exit_code=0\nLinked {label} with PRs {nums_str} (bottom to top)."


def _pr_view(
    root: Path | None,
    slug: str | None,
    *,
    number: int,
    state: Literal["open", "closed", "all"],
    base: str,
    head: str,
    limit: int,
    include_files: bool,
    include_comments: bool,
    include_diff: bool,
    current_branch_fn: Callable[[Path], str] | None = None,
) -> str:
    if number < 0:
        raise ValueError("number must be >= 0")
    if limit < 1 or limit > 100:
        raise ValueError("limit must be between 1 and 100")
    slug_kw: dict[str, object] = {"slug": slug} if slug is not None else {}

    wants_detail = include_files or include_comments or include_diff
    resolved_head = head.strip()
    auto_detail_on_single = False
    if number == 0 and (resolved_head.lower() == "current" or (not resolved_head and wants_detail)):
        if root is None or current_branch_fn is None:
            raise ValueError("head='current' requires a local git repo")
        resolved_head = current_branch_fn(root)
        auto_detail_on_single = True
    elif number == 0 and resolved_head and wants_detail:
        auto_detail_on_single = True

    if number == 0:
        params: dict[str, str | int] = {"state": state, "per_page": limit}
        if base.strip():
            params["base"] = _validate_ref(base, "base branch")
        if resolved_head:
            if ":" in resolved_head:
                owner_part, branch_part = resolved_head.split(":", 1)
                if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner_part):
                    raise ValueError(f"Invalid head owner: {owner_part}")
                params["head"] = f"{owner_part}:{_validate_ref(branch_part, 'head branch')}"
            else:
                branch_part = _validate_ref(resolved_head, "head branch")
                resolved_slug = slug or (_github_repo_slug(root) if root is not None else None)
                owner_part = resolved_slug.split("/", 1)[0] if resolved_slug and "/" in resolved_slug else ""
                params["head"] = f"{owner_part}:{branch_part}" if owner_part else branch_part
        ok, data = _github_api_get(root, "pulls", params=params, **slug_kw)
        if not ok:
            return str(data)
        prs = data if isinstance(data, list) else []
        if auto_detail_on_single and len(prs) == 1 and isinstance(prs[0], dict) and isinstance(prs[0].get("number"), int):
            number = prs[0]["number"]
        else:
            return _format_pr_list(prs, state)

    ok, pr_data = _github_api_get(root, f"pulls/{number}", **slug_kw)
    if not ok:
        return str(pr_data)
    pr_dict = pr_data if isinstance(pr_data, dict) else {}

    full_head_sha = ((pr_dict.get("head") or {}).get("sha") or "").strip()
    fetch_tasks: dict[str, Callable[[], object]] = {}
    if include_files:
        fetch_tasks["files"] = lambda: _github_api_get(root, f"pulls/{number}/files", params={"per_page": 100}, **slug_kw)
    if include_comments:
        fetch_tasks["comments_gql"] = lambda: _fetch_pr_comments_graphql(root, slug, number)
    if full_head_sha:
        fetch_tasks["check_runs"] = lambda: _github_api_get(
            root, f"commits/{full_head_sha}/check-runs", params={"per_page": 100}, **slug_kw
        )
    if include_diff:
        fetch_tasks["diff"] = lambda: _github_api_get(
            root, f"pulls/{number}", accept="application/vnd.github.v3.diff", timeout=30, **slug_kw
        )

    fetched: dict[str, object] = {}
    if len(fetch_tasks) == 1:
        key, fn = next(iter(fetch_tasks.items()))
        fetched[key] = fn()
    elif fetch_tasks:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(fetch_tasks)) as pool:
            futs = {key: pool.submit(fn) for key, fn in fetch_tasks.items()}
            for key, fut in futs.items():
                fetched[key] = fut.result()

    files: list[dict] | None = None
    if include_files:
        ok_f, f_data = fetched["files"]  # type: ignore[misc]
        if not ok_f:
            return str(f_data)
        files = f_data if isinstance(f_data, list) else []

    reviews: list[dict] | None = None
    review_comments: list[dict] | None = None
    issue_comments: list[dict] | None = None
    omitted_resolved_threads = 0
    if include_comments:
        gql_ok, gql_reviews, gql_rc, gql_ic, gql_omitted = fetched["comments_gql"]  # type: ignore[misc]
        if gql_ok:
            reviews = gql_reviews
            review_comments = gql_rc
            issue_comments = gql_ic
            omitted_resolved_threads = gql_omitted
        else:
            # Fallback to REST endpoints if GraphQL is unavailable
            rest_specs = [
                ("reviews", f"pulls/{number}/reviews"),
                ("review_comments", f"pulls/{number}/comments"),
                ("issue_comments", f"issues/{number}/comments"),
            ]
            rest_fetched: dict[str, tuple[bool, object]] = {}
            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                futs = {
                    k: pool.submit(_github_api_get, root, ep, params={"per_page": 100}, **slug_kw)
                    for k, ep in rest_specs
                }
                for k, fut in futs.items():
                    rest_fetched[k] = fut.result()
            for req_key in ("reviews", "review_comments", "issue_comments"):
                ok_c, c_data = rest_fetched[req_key]
                if not ok_c:
                    return str(c_data)
            reviews = rest_fetched["reviews"][1] if isinstance(rest_fetched["reviews"][1], list) else []
            review_comments = (
                rest_fetched["review_comments"][1] if isinstance(rest_fetched["review_comments"][1], list) else []
            )
            issue_comments = (
                rest_fetched["issue_comments"][1] if isinstance(rest_fetched["issue_comments"][1], list) else []
            )

    check_runs: list[dict] | None = None
    if full_head_sha:
        ok_chk, chk_data = fetched["check_runs"]  # type: ignore[misc]
        if ok_chk and isinstance(chk_data, dict) and isinstance(chk_data.get("check_runs"), list):
            check_runs = chk_data["check_runs"]

    diff: str | None = None
    if include_diff:
        ok_d, d_data = fetched["diff"]  # type: ignore[misc]
        if not ok_d:
            return str(d_data)
        diff = str(d_data)

    return _format_pr_detail(
        pr_dict,
        files=files,
        reviews=reviews,
        review_comments=review_comments,
        issue_comments=issue_comments,
        omitted_resolved_threads=omitted_resolved_threads,
        check_runs=check_runs,
        diff=diff,
    )


def _pr_create(
    root: Path | None,
    slug: str | None,
    *,
    title: str,
    body: str | None,
    base: str,
    head: str,
    draft: bool | None,
    stack_link: bool = False,
    current_branch_fn: Callable[[Path], str],
    pre_push_hook_fn: Callable[[str, Path], tuple[bool, str]] | None = None,
    repo_hint: str = "",
) -> str:
    if not title.strip():
        raise ValueError("title is required when action='create'")
    if head.strip():
        raw_head = head.strip()
        if raw_head.startswith("refs/heads/"):
            raw_head = raw_head[len("refs/heads/") :]
        branch = _validate_ref(raw_head, "head branch")
    elif root is not None:
        branch = current_branch_fn(root)
    else:
        raise ValueError("head branch is required when creating a PR with a remote 'owner/repo' slug")

    if branch in {"main", "master", "HEAD"}:
        return f"Refused: currently on '{branch}'. Switch to a feature branch first."
    base_ref = _validate_ref(base.strip() or "main", "base branch")
    is_draft = bool(draft) if draft is not None else False
    body_text = "" if body is None else body

    hook_note = ""
    if root is not None and not is_draft and pre_push_hook_fn is not None:
        ok_hook, hook_note = pre_push_hook_fn(branch, root)
        if not ok_hook:
            return hook_note

    out = (
        _create_github_pr_api(root, branch, base_ref, title, body_text, is_draft, slug=slug)
        if slug is not None
        else _create_github_pr_api(root, branch, base_ref, title, body_text, is_draft)
    )
    if out.startswith("exit_code=0\n") and stack_link and base_ref not in {"main", "master"}:
        link_out = (
            _link_pr_stack_api(root, branch, slug=slug)
            if slug is not None
            else _link_pr_stack_api(root, branch)
        )
        link_body = link_out[len("exit_code=0\n") :] if link_out.startswith("exit_code=0\n") else link_out
        out = f"{out}\n{link_body}"
    if root is not None and out.startswith("exit_code=0\n"):
        out += f"\nReminder: close the worktree when done with worktree(action='done', {repo_hint}branch='{branch}')."
    return f"{hook_note}\n{out}".strip() if hook_note else out


def _pr_update(
    root: Path | None,
    slug: str | None,
    *,
    number: int,
    title: str,
    body: str | None,
    base: str,
    draft: bool | None,
    pre_push_hook_fn: Callable[[str, Path], tuple[bool, str]] | None = None,
    repo_hint: str = "",
) -> str:
    if number <= 0:
        raise ValueError("number must be > 0 when action='update'")
    slug_kw: dict[str, object] = {"slug": slug} if slug is not None else {}

    patch_payload: dict[str, object] = {}
    if title.strip():
        patch_payload["title"] = title
    if body is not None:
        patch_payload["body"] = body
    if base.strip():
        patch_payload["base"] = _validate_ref(base, "base branch")
    if not patch_payload and draft is None:
        raise ValueError("Provide at least one of title, body, base, or draft to update")

    pr_dict: dict = {}
    pre_notes: list[str] = []
    needs_pr_gate_check = (
        root is not None and pre_push_hook_fn is not None and (draft is False or "base" in patch_payload)
    )
    if needs_pr_gate_check:
        ok_get, get_data = _github_api_get(root, f"pulls/{number}", **slug_kw)
        if not ok_get:
            return str(get_data)
        if isinstance(get_data, dict):
            pr_dict = get_data
        current_draft = bool(pr_dict.get("draft"))
        head_ref = ((pr_dict.get("head") or {}).get("ref") or "").strip()
        current_base = ((pr_dict.get("base") or {}).get("ref") or "").strip()
        effective_base = str(patch_payload.get("base") or current_base)
        transitioning_ready = draft is False and current_draft
        effective_draft = current_draft if draft is None else draft
        retargeting_non_draft = (
            "base" in patch_payload
            and str(patch_payload["base"]) != current_base
            and not effective_draft
        )
        if transitioning_ready or retargeting_non_draft:
            if not head_ref or not effective_base:
                return f"Refused: PR #{number} response missing head/base ref for review gate."
            assert root is not None and pre_push_hook_fn is not None
            ok_hook, hook_note = pre_push_hook_fn(head_ref, root)
            if not ok_hook:
                return hook_note
            if hook_note:
                pre_notes.append(hook_note)

    rest_patched = False
    if patch_payload:
        ok, data = _github_api_request(
            root, "PATCH", f"pulls/{number}", payload=patch_payload, timeout=30, **slug_kw
        )
        if not ok:
            return str(data)
        rest_patched = True
        if isinstance(data, dict):
            pr_dict = data

    if draft is not None:
        if not pr_dict:
            ok_get, get_data = _github_api_get(root, f"pulls/{number}", **slug_kw)
            if not ok_get:
                return str(get_data)
            if isinstance(get_data, dict):
                pr_dict = get_data
        current_draft = pr_dict.get("draft")
        node_id = (pr_dict.get("node_id") or "").strip()
        if current_draft is not draft:
            prefix = (
                "Note: PR metadata (title/body/base) was updated via REST PATCH, "
                "but the draft status toggle failed.\n"
                if rest_patched
                else ""
            )
            if not node_id:
                return f"{prefix}exit_code=1\nPR #{number} response missing node_id for draft status update."
            mutation = (
                "mutation($id: ID!) { convertPullRequestToDraft(input: {pullRequestId: $id}) "
                "{ pullRequest { isDraft url } } }"
                if draft
                else "mutation($id: ID!) { markPullRequestReadyForReview(input: {pullRequestId: $id}) "
                "{ pullRequest { isDraft url } } }"
            )
            ok_gql, gql_data = _github_graphql_request(root, mutation, variables={"id": node_id}, timeout=30)
            if not ok_gql:
                return f"{prefix}{gql_data}"

    url = (pr_dict.get("html_url") or "").strip()
    out = f"exit_code=0\nUpdated PR #{number}" + (f"\n{url}" if url else "")
    head_ref = ((pr_dict.get("head") or {}).get("ref") or "").strip()
    if root is not None and draft is False and head_ref:
        out += f"\nReminder: close the worktree when done with worktree(action='done', {repo_hint}branch='{head_ref}')."
    if pre_notes:
        out = "\n".join(pre_notes + [out]).strip()
    return out


def _pr_stack_link(
    root: Path | None,
    slug: str | None,
    *,
    top_branch: str,
    head: str,
    current_branch_fn: Callable[[Path], str],
    repo_hint: str = "",
) -> str:
    raw_branch = top_branch.strip() or head.strip()
    if not raw_branch:
        if root is not None:
            raw_branch = current_branch_fn(root)
        else:
            raise ValueError("top_branch is required when linking a stack with a remote 'owner/repo' slug")
    if raw_branch.startswith("refs/heads/"):
        raw_branch = raw_branch[len("refs/heads/") :]
    branch = _validate_ref(raw_branch, "top branch", disallow_main=True)
    out = (
        _link_pr_stack_api(root, branch, slug=slug)
        if slug is not None
        else _link_pr_stack_api(root, branch)
    )
    if root is not None and out.startswith("exit_code=0\n"):
        out += f"\nReminder: close any finished worktrees in this stack with worktree(action='done', {repo_hint}branch='<branch>')."
    return out
