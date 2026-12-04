import io
import json
import re
import socket
import urllib.parse
from pathlib import Path

import pytest

import irsmith.triage.github as github
from irsmith.errors import IrsmithError
from irsmith.pipeline.run import run_command
from irsmith.signature.parse import parse_crash
from irsmith.triage.search import build_queries, default_repo, find_duplicates

from ..conftest import FAKES, FIXTURES, write_wrapper

pytestmark = pytest.mark.anyio
RECORDED = FIXTURES / "github"
MESSAGE_QUERY = '"isa<To>(Val) && cast<Ty>() argument of incompatible type!"'
QUERIES = [MESSAGE_QUERY, "foldSelectICmp crash", "instcombine isa Val cast incompatible"]


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a test tried to open a network connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


@pytest.fixture
def fake_gh(app, fake_bin, tmp_path) -> Path:
    root = tmp_path / "gh"
    root.mkdir()
    write_wrapper(fake_bin / "gh", FAKES / "fake_gh.py")
    responses = {MESSAGE_QUERY.strip('"'): json.loads((RECORDED / "gh_message.json").read_text()),
                 QUERIES[2]: json.loads((RECORDED / "gh_pass.json").read_text())}
    (root / "responses.json").write_text(json.dumps(responses))
    app.config.gh = fake_bin / "gh"
    app.config.env["FAKE_GH_DIR"] = str(root)
    return root


class RecordedApi:
    """Answers urlopen from recorded search responses and remembers every request."""

    files = {QUERIES[0]: "api_message.json", QUERIES[1]: "api_frame.json", QUERIES[2]: "api_pass.json"}

    def __init__(self):
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)["q"][0]
        query = q.split(" repo:")[0]
        name = self.files.get(query)
        return io.BytesIO((RECORDED / name).read_bytes() if name else b'{"total_count": 0, "items": []}')


async def crash_signature(app, tmp_path, tool="opt", style="glibc"):
    source = tmp_path / "crash.ll"
    source.write_text("define void @trigger() {\n  ; MARK\n  ret void\n}\n")
    app.config.env["FAKE_STYLE"] = style
    return await run_command(app, [tool, "-passes=instcombine", "{input}"], str(source), None, 20)


def fake_crash_text(style: str) -> str:
    import os
    import sys
    sys.path.insert(0, str(FAKES))
    import fake_opt
    out = io.StringIO()
    os.environ["FAKE_STYLE"] = style
    try:
        fake_opt.die, die = (lambda sig: None), fake_opt.die
        fake_opt.crash("x", out)
    finally:
        fake_opt.die = die
        del os.environ["FAKE_STYLE"]
    return out.getvalue()


def test_queries_and_default_repo():
    text = fake_crash_text("glibc")
    report = parse_crash(text, None, 6)
    assert build_queries(report, text) == QUERIES
    assert default_repo("opt", report) == "llvm/llvm-project"
    mlir = parse_crash(fake_crash_text("mlir"), None, 6)
    assert build_queries(mlir, "") == ['"index < getNumSubFields()"', "getSubField crash",
                                       "InferWidthsPass index getNumSubFields"]
    assert default_repo(None, mlir) == "llvm/circt"


async def test_find_duplicates_by_signature_through_gh(app, tmp_path, fake_gh):
    run = await crash_signature(app, tmp_path)
    out = await find_duplicates(app, run.signature.id, None, None, None, 5, True)
    assert (out.repo, out.source, out.cached, out.queries) == ("llvm/llvm-project", "gh", False, QUERIES)
    assert len(out.candidates) == 5
    assert [c.score for c in out.candidates] == sorted((c.score for c in out.candidates), reverse=True)
    top = out.candidates[0]
    assert top.number == 231053 and "InstCombine" in top.title and {"message", "pass"} <= set(top.matched)
    assert top.url == "https://github.com/llvm/llvm-project/issues/231053" and top.closed is None
    assert len(out.model_dump_json()) < 4000

    calls = (fake_gh / "calls.jsonl").read_text().splitlines()
    assert [json.loads(c)[:2] for c in calls] == [["auth", "status"]] + [["search", "issues"]] * 3
    assert json.loads(calls[1])[-1] == MESSAGE_QUERY.strip('"')
    assert json.loads(calls[2])[-2:] == ["foldSelectICmp", "crash"]

    again = await find_duplicates(app, run.signature.id, None, None, None, 5, True)
    assert again.cached and again.candidates == out.candidates
    assert len((fake_gh / "calls.jsonl").read_text().splitlines()) == len(calls)


async def test_find_duplicates_falls_back_to_the_api(app, tmp_path, fake_gh, monkeypatch):
    (fake_gh / "logged_out").touch()
    api = RecordedApi()
    monkeypatch.setattr(github, "urlopen", api)
    out = await find_duplicates(app, None, None, fake_crash_text("glibc"), None, 3, False)
    assert out.source == "api" and len(out.candidates) == 3 and out.candidates[0].number == 231053
    assert len(api.requests) == 3
    for request in api.requests:
        assert request.get_method() == "GET" and request.data is None
        assert request.full_url.startswith("https://api.github.com/search/issues?")
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)["q"][0]
        assert q.endswith(" repo:llvm/llvm-project is:issue is:open")


async def test_circt_crash_from_a_stderr_handle_searches_circt(app, tmp_path, monkeypatch):
    api = RecordedApi()
    monkeypatch.setattr(github, "urlopen", api)
    run = await crash_signature(app, tmp_path, tool="circt-opt", style="mlir")
    out = await find_duplicates(app, None, run.artifacts["stderr"], None, None, 5, True)
    assert out.repo == "llvm/circt" and out.candidates == [] and out.queries[0] == '"index < getNumSubFields()"'
    assert all("repo:llvm/circt" in r.full_url.replace("%3A", ":").replace("%2F", "/") for r in api.requests)


async def test_github_access_is_read_only(app, fake_gh, monkeypatch):
    for argv in (["issue", "create", "--title", "x"], ["issue", "comment", "1", "--body", "x"],
                 ["api", "-X", "POST", "repos/llvm/llvm-project/issues"], ["api", "-X", "GET", "user"],
                 ["api", "repos/llvm/llvm-project/issues", "-f", "title=x"], ["search", "issues", "crash"],
                 ["search", "issues", "--web", "--", "crash"], ["auth", "status", "--show-token"],
                 ["auth", "login"], ["search", "issues", "--repo=x/y", "--"]):
        with pytest.raises(IrsmithError):
            github.check_gh_argv(argv)
        with pytest.raises(IrsmithError):
            await github.run_gh(app.config.gh, argv, {})
    assert not (fake_gh / "calls.jsonl").exists()

    for url in ("https://api.github.com/repos/llvm/llvm-project/issues", "https://example.com/search/issues?q=x",
                "https://api.github.com/search/issues"):
        with pytest.raises(IrsmithError):
            github.http_get(url, None)
    source = Path(github.__file__).read_text()
    assert set(re.findall(r"method=\"?(\w+)", source)) == {"GET"}
    assert "data=" not in source and "urlopen(request," in source


async def test_errors(app, tmp_path, fake_gh):
    with pytest.raises(IrsmithError) as e:
        await find_duplicates(app, None, None, None, None, 5, True)
    assert e.value.info.code == "invalid_argument"
    with pytest.raises(IrsmithError) as e:
        await find_duplicates(app, "sig:00000000", None, None, None, 5, True)
    assert e.value.info.code == "not_found"
    with pytest.raises(IrsmithError) as e:
        await find_duplicates(app, None, None, "x", "not a repo", 5, True)
    assert e.value.info.code == "invalid_argument"
    (fake_gh / "rate_limited").touch()
    with pytest.raises(IrsmithError) as e:
        await find_duplicates(app, None, None, fake_crash_text("darwin"), None, 5, True)
    assert e.value.info.code == "rate_limited"
