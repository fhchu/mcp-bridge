"""GitHub REST and GraphQL API helpers using Python OpenSSL (bypasses gh CLI macOS Keychain TLS)."""

import json
import re
import ssl
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

from session import _mcp_env, _scrub

GITHUB_API_VERSION = "2022-11-28"
GITHUB_STACKS_API_VERSION = "2026-03-10"

_LAST_PR_CLOSES_QUERY = """query($owner: String!, $name: String!, $branch: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(headRefName: $branch, first: 100) {
      nodes { timelineItems(itemTypes: [CLOSED_EVENT], last: 1) {
        nodes { ... on ClosedEvent { createdAt } } } }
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


def _ssl_context() -> ssl.SSLContext:
    import os

    cafile = "/etc/ssl/cert.pem" if os.path.isfile("/etc/ssl/cert.pem") else None
    return ssl.create_default_context(cafile=cafile)


def _github_token(env: dict[str, str]) -> str:
    return (env.get("GH_TOKEN") or env.get("GITHUB_TOKEN") or "").strip()


def _github_http_json(
    url: str,
    method: str,
    *,
    payload: dict | list | None = None,
    accept: str = "application/vnd.github+json",
    extra_headers: dict[str, str] | None = None,
    timeout: int = 20,
    error_label: str = "GitHub API",
    env_fn: Callable[[], tuple[dict[str, str], dict[str, str]]] | None = None,
) -> tuple[bool, object]:
    """Execute a GitHub HTTP request with Python OpenSSL and scrubbed error messages."""
    env, secrets = env_fn() if env_fn is not None else _mcp_env(_DEFAULT_MCP_DIR)
    token = _github_token(env)
    if not token:
        return False, "exit_code=1\nGH_TOKEN is not configured in mcp-bridge/.env or environment."
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": accept,
        "User-Agent": "party-quest-mcp",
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
    env_fn: Callable[[], tuple[dict[str, str], dict[str, str]]] | None = None,
) -> tuple[bool, object]:
    """Perform an HTTP request to the GitHub REST API for cwd's origin repo or an explicit owner/repo slug."""
    env, _ = env_fn() if env_fn is not None else _mcp_env(_DEFAULT_MCP_DIR)
    if not _github_token(env):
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
        env_fn=env_fn,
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
    env_fn: Callable[[], tuple[dict[str, str], dict[str, str]]] | None = None,
) -> tuple[bool, object]:
    """Perform a GET request to the GitHub REST API for cwd's origin repo or an explicit owner/repo slug."""
    kwargs: dict[str, object] = {
        "params": params,
        "accept": accept,
        "api_version": api_version,
        "timeout": timeout,
        "env_fn": env_fn,
    }
    if slug is not None:
        kwargs["slug"] = slug
    return _github_api_request(cwd, "GET", endpoint, **kwargs)


def _github_graphql_request(
    cwd: Path | None,
    query: str,
    variables: dict | None = None,
    *,
    timeout: int = 30,
    env_fn: Callable[[], tuple[dict[str, str], dict[str, str]]] | None = None,
) -> tuple[bool, object]:
    """Perform a GitHub GraphQL API request using Python OpenSSL."""
    body: dict[str, object] = {"query": query}
    if variables is not None:
        body["variables"] = variables
    ok, parsed = _github_http_json(
        "https://api.github.com/graphql",
        "POST",
        payload=body,
        timeout=timeout,
        error_label="GitHub GraphQL",
        env_fn=env_fn,
    )
    if not ok:
        return False, parsed
    if isinstance(parsed, dict) and parsed.get("errors"):
        _, secrets = env_fn() if env_fn is not None else _mcp_env(_DEFAULT_MCP_DIR)
        err_txt = _scrub(json.dumps(parsed["errors"]), secrets)
        return False, f"exit_code=1\nGitHub GraphQL error: {err_txt}"
    return True, parsed


def _create_github_pr_api(
    cwd: Path | None,
    head: str,
    base: str,
    title: str,
    body: str,
    draft: bool,
    *,
    slug: str | None = None,
    api_request_fn: Callable[..., tuple[bool, object]] | None = None,
) -> str:
    """Create a GitHub PR via REST API using Python OpenSSL."""
    req_fn = api_request_fn if api_request_fn is not None else _github_api_request
    req_kwargs: dict[str, object] = {
        "payload": {"title": title, "body": body, "head": head, "base": base, "draft": draft},
        "timeout": 30,
    }
    if slug is not None:
        req_kwargs["slug"] = slug
    ok, data = req_fn(cwd, "POST", "pulls", **req_kwargs)
    if not ok:
        return str(data)
    url = data.get("html_url", "") if isinstance(data, dict) else ""
    return f"exit_code=0\n{url}"


def _link_pr_stack_api(
    cwd: Path | None,
    top_branch: str,
    *,
    slug: str | None = None,
    api_get_fn: Callable[..., tuple[bool, object]] | None = None,
    api_request_fn: Callable[..., tuple[bool, object]] | None = None,
) -> str:
    """Walk open PRs from top_branch down to main and link them into a GitHub stack via REST."""
    resolved_slug = slug.strip() if slug else (_github_repo_slug(cwd) if cwd is not None else None)
    if not resolved_slug or "/" not in resolved_slug:
        return "exit_code=1\nCould not determine GitHub owner/repo from git origin remote."
    owner = resolved_slug.split("/", 1)[0]
    get_fn = api_get_fn if api_get_fn is not None else _github_api_get
    req_fn = api_request_fn if api_request_fn is not None else _github_api_request
    slug_kw: dict[str, object] = {"slug": resolved_slug} if slug is not None else {}

    pr_numbers: list[int] = []
    seen_branches: set[str] = set()
    branch = top_branch
    while branch != "main":
        if branch in seen_branches:
            return f"exit_code=1\nCycle detected in PR base branches at '{branch}'."
        seen_branches.add(branch)
        ok, data = get_fn(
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
    ok_list, stacks_data = get_fn(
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
            return f"exit_code=0\nStack #{stack_num} already links PRs {nums_str} (bottom to top)."
        if pr_numbers[: len(existing_nums)] == existing_nums:
            to_add = pr_numbers[len(existing_nums) :]
            ok_add, add_data = req_fn(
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

        # Existing stack diverges from the current branch chain (e.g. a closed/dropped PR
        # is still in the stack). Unstack unmerged PRs, then recreate or re-append cleanly.
        ok_unstack, unstack_data = req_fn(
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
            ok_add, add_data = req_fn(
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

    ok_create, create_data = req_fn(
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
