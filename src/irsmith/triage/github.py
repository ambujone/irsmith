"""Read-only GitHub issue search, through gh when it is logged in, else the REST API.

Nothing here can write to GitHub. HTTP requests are made only by `http_get`,
which always sends GET to the search endpoint, and gh runs only with argv that
`check_gh_argv` allows: `auth status` and `search issues`.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import anyio

from ..errors import IrsmithError

API_SEARCH = "https://api.github.com/search/issues"
GH_FIELDS = "number,title,state,url,body,createdAt,closedAt,labels"
_GH_SEARCH_FLAGS = ("--repo=", "--json=", "--limit=", "--state=")
_GH_ENV = ("PATH", "HOME", "LANG", "GH_TOKEN", "GITHUB_TOKEN", "GH_CONFIG_DIR", "XDG_CONFIG_HOME")
TIMEOUT_S = 30
urlopen = urllib.request.urlopen  # replaced in tests


@dataclass
class Issue:
    number: int
    title: str
    state: str
    url: str
    body: str
    created: str | None
    closed: str | None
    state_reason: str | None
    labels: list[str]


def check_gh_argv(args: list[str]) -> list[str]:
    """Return `args` if gh may run them, else raise. Only read commands pass."""
    if args == ["auth", "status"]:
        return args
    if args[:2] == ["search", "issues"] and "--" in args:
        split = args.index("--")
        flags, terms = args[2:split], args[split + 1:]
        if terms and all(f.startswith(_GH_SEARCH_FLAGS) for f in flags):
            return args
    raise IrsmithError("internal", f"refusing to run gh {' '.join(args[:3])}: only auth status and search issues are allowed")


def gh_terms(query: str) -> list[str]:
    """gh quotes every argument that holds a space, so a phrase is one argument and other words are one each."""
    if len(query) > 1 and query[0] == query[-1] == '"':
        return [query[1:-1]]
    return query.split()


def gh_env(extra: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in _GH_ENV}
    return env | {"LC_ALL": "C", "NO_COLOR": "1", "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"} | extra


async def run_gh(gh: Path, args: list[str], env: dict[str, str]) -> tuple[int, str, str]:
    argv = [str(gh), *check_gh_argv(args)]
    with anyio.fail_after(TIMEOUT_S):
        result = await anyio.run_process(argv, env=env, check=False)
    return result.returncode, result.stdout.decode(errors="replace"), result.stderr.decode(errors="replace")


def http_get(url: str, token: str | None) -> bytes:
    if not url.startswith(API_SEARCH + "?"):
        raise IrsmithError("internal", f"refusing to fetch {url}: only the issue search endpoint is allowed")
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "irsmith", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urlopen(request, timeout=TIMEOUT_S) as response:
            return response.read()
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        if e.code in (403, 429) and "rate limit" in body.lower():
            raise IrsmithError("rate_limited", "GitHub search rate limit reached",
                               hint="wait a minute, or log in with gh auth login or set GITHUB_TOKEN") from None
        if e.code == 422:
            raise IrsmithError("invalid_argument", f"GitHub rejected the search query: {body[:200]}") from None
        raise IrsmithError("network_error", f"GitHub search returned HTTP {e.code}") from None
    except (urllib.error.URLError, TimeoutError) as e:
        raise IrsmithError("network_error", f"cannot reach api.github.com: {e}") from None


def _from_gh(item: dict) -> Issue:
    closed = item.get("closedAt") or ""
    return Issue(
        number=item["number"], title=item["title"], state=item["state"].lower(), url=item["url"],
        body=item.get("body") or "", created=item.get("createdAt"),
        closed=None if closed.startswith("0001-") else closed or None,  # gh's zero time for open issues
        state_reason=None, labels=[label["name"] for label in item.get("labels", [])],
    )


def _from_api(item: dict) -> Issue:
    return Issue(
        number=item["number"], title=item["title"], state=item["state"].lower(), url=item["html_url"],
        body=item.get("body") or "", created=item.get("created_at"), closed=item.get("closed_at"),
        state_reason=item.get("state_reason"), labels=[label["name"] for label in item.get("labels", [])],
    )


class Searcher:
    """Runs issue searches through gh if it is logged in, else through the REST API."""

    def __init__(self, gh: Path | None, env: dict[str, str]):
        self.gh = gh
        self.env = gh_env(env)
        self._gh_ready: bool | None = None

    async def source(self) -> str:
        if self._gh_ready is None:
            self._gh_ready = False
            if self.gh is not None:
                code, _, _ = await run_gh(self.gh, ["auth", "status"], self.env)
                self._gh_ready = code == 0
        return "gh" if self._gh_ready else "api"

    async def search(self, query: str, *, repo: str, limit: int, include_closed: bool) -> list[Issue]:
        if await self.source() == "gh":
            assert self.gh is not None
            args = ["search", "issues", f"--repo={repo}", f"--json={GH_FIELDS}", f"--limit={limit}"]
            if not include_closed:
                args.append("--state=open")
            code, out, err = await run_gh(self.gh, [*args, "--", *gh_terms(query)], self.env)
            if code != 0:
                if "rate limit" in err.lower():
                    raise IrsmithError("rate_limited", "GitHub search rate limit reached", hint="wait a minute and retry")
                last = (err.strip().splitlines() or ["no output"])[-1]
                raise IrsmithError("network_error", f"gh search failed: {last}")
            return [_from_gh(item) for item in json.loads(out)]
        q = f"{query} repo:{repo} is:issue" + ("" if include_closed else " is:open")
        url = API_SEARCH + "?" + urllib.parse.urlencode({"q": q, "per_page": limit})
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        data = await anyio.to_thread.run_sync(http_get, url, token, abandon_on_cancel=True)
        return [_from_api(item) for item in json.loads(data)["items"] if "pull_request" not in item]
