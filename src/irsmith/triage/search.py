"""The `find_duplicates` tool: look for existing issues about the same crash."""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, datetime

from ..app import App
from ..config import CIRCT_TOOLS
from ..errors import IrsmithError
from ..models import DuplicateCandidate, FindDuplicatesOutput
from ..signature.parse import parse_crash
from ..signature.report import CrashReport
from .github import Issue, Searcher

CACHE_TTL_S = 24 * 3600
PER_QUERY = 10
MAX_QUOTED = 60
MAX_TEXT = 1 << 20
_PROGRAM = re.compile(r"Program arguments: (\S+)")
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
_STOP = {"the", "and", "for", "with", "not", "this", "that", "from", "are", "was", "has", "have", "llvm", "error",
         "assertion", "failed", "crash", "function", "file", "line", "type", "argument", "value", "op"}
_NOISE = re.compile(r"loc\([^)]*\)|\S+:\d+:\d+|%[\w.#]+|0x[0-9a-fA-F]+|[\"'`\\]")


def tokens(text: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(text)} - _STOP


def searchable(message: str) -> str:
    """The message without quotes and the parts that differ between reports, cut to a word boundary."""
    text = " ".join(_NOISE.sub(" ", message).split())
    if len(text) > MAX_QUOTED:
        text = text[:MAX_QUOTED].rsplit(" ", 1)[0]
    return text


def frame_symbols(frames: Sequence[str]) -> list[str]:
    """Method names of the top frames, the part a person would type into a search box."""
    names = []
    for frame in frames[:3]:
        parts = [p for p in frame.split("::") if p]
        name = parts[-1] if parts else ""
        if name.startswith("operator") and len(parts) > 1:
            name = parts[-2]
        if len(name) >= 4 and name not in names:
            names.append(name)
    return names


def build_queries(report: CrashReport, text: str) -> list[str]:
    queries = []
    message = searchable(report.message) if report.message else ""
    if len(message) >= 8:
        queries.append(f'"{message}"')
    if symbols := frame_symbols(report.frames):
        queries.append(f"{symbols[0]} crash")
    if report.pass_name:
        words = [w for w in _WORD.findall(message) if w.lower() not in _STOP][:6] or ["crash"]
        queries.append(" ".join([report.pass_name, *words]))
    if not queries:
        words = [w for w in _WORD.findall(_NOISE.sub(" ", text)) if w.lower() not in _STOP][:8]
        if words:
            queries.append(" ".join(words))
    return list(dict.fromkeys(queries))[:3]


def default_repo(tool: str | None, report: CrashReport) -> str:
    if tool in CIRCT_TOOLS or any(f.startswith("circt::") for f in report.frames):
        return "llvm/circt"
    return "llvm/llvm-project"


def _age_years(issue: Issue, now: datetime) -> float:
    if not issue.created:
        return 10.0
    created = datetime.fromisoformat(issue.created.replace("Z", "+00:00"))
    return max(0.0, (now - created).days / 365.25)


def rank(issue: Issue, report: CrashReport, now: datetime) -> DuplicateCandidate:
    """Score an issue against the crash.

    Weights: overlap of the crash's words with the issue (0.35), title Jaccard
    similarity (0.15), the exact message (0.25), top frame names (0.15), closed
    as fixed (0.05) and recency (0.05).
    """
    message = searchable(report.message) if report.message else ""
    symbols = frame_symbols(report.frames)
    wanted = tokens(message) | tokens(report.pass_name or "") | {s.lower() for s in symbols}
    raw = f"{issue.title}\n{issue.body[:20000]}"
    doc, title = tokens(raw), tokens(issue.title)
    flat = " ".join(_NOISE.sub(" ", raw).split()).lower()

    matched = []
    containment = len(wanted & doc) / len(wanted) if wanted else 0.0
    jaccard = len(wanted & title) / len(wanted | title) if wanted and title else 0.0
    message_hit = bool(message) and message.lower() in flat
    if message_hit:
        matched.append("message")
    if report.pass_name and report.pass_name.lower() in flat:
        matched.append("pass")
    frame_hits = [s for s in symbols if s in raw]
    matched += [f"frame:{s}" for s in frame_hits]
    fixed = issue.state == "closed" and issue.state_reason != "not_planned" and "duplicate" not in issue.labels
    if fixed:
        matched.append("closed")
    score = (0.35 * containment + 0.15 * jaccard + 0.25 * message_hit
             + 0.15 * (len(frame_hits) / len(symbols) if symbols else 0.0)
             + 0.05 * fixed + 0.05 / (1 + _age_years(issue, now)))
    return DuplicateCandidate(
        number=issue.number, title=issue.title, state="closed" if issue.state == "closed" else "open", url=issue.url,
        score=round(score, 2), matched=matched, created=(issue.created or "")[:10] or None,
        closed=(issue.closed or "")[:10] or None,
    )


class _Cache:
    def __init__(self, app: App):
        self.dir = app.config.state_dir / "cache" / "github"

    def _path(self, *key: object):
        return self.dir / (hashlib.sha1(json.dumps(key).encode()).hexdigest()[:16] + ".json")

    def get(self, *key: object) -> tuple[str, list[Issue]] | None:
        path = self._path(*key)
        try:
            entry = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
        if time.time() - entry["time"] > CACHE_TTL_S:
            return None
        return entry["source"], [Issue(**item) for item in entry["items"]]

    def put(self, source: str, items: list[Issue], *key: object) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        entry = {"time": time.time(), "source": source, "items": [asdict(i) for i in items]}
        tmp = self._path(*key).with_suffix(".tmp")
        tmp.write_text(json.dumps(entry))
        tmp.replace(self._path(*key))


def _subject(app: App, signature_id: str | None, stderr_handle: str | None,
             text: str | None) -> tuple[CrashReport, str, str | None, str | None]:
    """The crash to search for, its raw text, the tool that crashed and its toolchain's repo."""
    if sum(x is not None for x in (signature_id, stderr_handle, text)) != 1:
        raise IrsmithError("invalid_argument", "pass exactly one of signature_id, stderr_handle or text")
    if signature_id is not None:
        entry = app.store.recall_signature(signature_id)
        sig = entry["signature"]
        report = CrashReport(kind=sig["kind"], message=sig.get("message"), where=sig.get("where"),
                             pass_name=sig.get("pass"), frames=tuple(sig.get("top_frames", [])))
        return report, sig.get("message") or "", entry["tool"], entry.get("github_repo")
    if stderr_handle is not None:
        with app.store.resolve(stderr_handle).open(errors="replace") as f:
            text = f.read(MAX_TEXT)
    assert text is not None
    m = _PROGRAM.search(text)
    tool = m.group(1).rsplit("/", 1)[-1] if m else None
    return parse_crash(text, None, None), text, tool, None


async def find_duplicates(app: App, signature_id: str | None, stderr_handle: str | None, text: str | None,
                          repo: str | None, limit: int, include_closed: bool) -> FindDuplicatesOutput:
    report, raw, tool, toolchain_repo = _subject(app, signature_id, stderr_handle, text)
    repo = repo or toolchain_repo or default_repo(tool, report)
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise IrsmithError("invalid_argument", f"repo must look like owner/name, not {repo!r}")
    queries = build_queries(report, raw)
    if not queries:
        raise IrsmithError("invalid_argument", "found nothing to search for in the input",
                           hint="pass the stderr of a crash, or text with the error message")

    cache = _Cache(app)
    searcher = Searcher(app.config.gh, app.config.env)
    sources, found, all_cached = set(), {}, True
    for query in queries:
        key = (repo, query, include_closed, PER_QUERY)
        hit = cache.get(*key)
        if hit is None:
            all_cached = False
            source = await searcher.source()
            items = await searcher.search(query, repo=repo, limit=PER_QUERY, include_closed=include_closed)
            cache.put(source, items, *key)
        else:
            source, items = hit
        sources.add(source)
        for issue in items:
            found.setdefault(issue.number, issue)

    now = datetime.now(UTC)
    ranked = sorted((rank(issue, report, now) for issue in found.values()), key=lambda c: (-c.score, -c.number))
    return FindDuplicatesOutput(
        repo=repo, candidates=ranked[:limit], queries=queries, source="gh" if "gh" in sources else "api",
        cached=all_cached,
    )
