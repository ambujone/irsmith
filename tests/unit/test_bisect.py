import json
import subprocess

import anyio
import pytest

from irsmith.bisect.driver import bisect
from irsmith.bisect.git import Git, RepoLock, recover_sessions
from irsmith.config import make_toolchain
from irsmith.jobs import JobManager
from irsmith.models import BisectOracle

from ..conftest import FAKES, write_wrapper

pytestmark = pytest.mark.anyio
COMMITS = 30

TOOL = '''import os, sys
VERSION = {k}
if 17 <= VERSION <= 25:
    sys.stderr.write('Assertion failed: (Ty && "broken fold"), function fold, file Fold.cpp, line {k}.\\n')
    sys.stderr.flush()
    os.execv("/bin/sh", ["sh", "-c", "kill -ABRT $$"])
sys.stdout.write(open(sys.argv[-1]).read())
'''


def git(repo, *args) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def fast_import_stream() -> bytes:
    """30 commits on main. The bug is in commits 17 to 25 (counting from 1)."""
    out = []

    def data(text: str) -> None:
        raw = text.encode()
        out.append(b"data %d\n%s\n" % (len(raw), raw))

    for k in range(1, COMMITS + 1):
        out.append(b"commit refs/heads/main\n")
        out.append(b"committer Test <test@example.com> %d +0000\n" % (1700000000 + k * 60))
        data(f"commit {k}")
        out.append(b"M 644 inline src/tool.py\n")
        data(TOOL.format(k=k))
        out.append(b"M 644 inline README\n")
        data("a test repository\n")
    return b"".join(out)


@pytest.fixture
def repo(app, fake_bin, tmp_path, monkeypatch):
    """A source repo, a Ninja build of `opt` at HEAD, and a toolchain for it."""
    monkeypatch.setenv("HOME", str(tmp_path))  # keep the user's git config out
    src, build = tmp_path / "src", tmp_path / "build"
    subprocess.run(["git", "init", "-q", "-b", "main", str(src)], check=True)
    subprocess.run(["git", "-C", str(src), "fast-import", "--quiet"], input=fast_import_stream(), check=True)
    git(src, "reset", "-q", "--hard")
    write_wrapper(fake_bin / "ninja", FAKES / "fake_ninja.py")
    build.mkdir()
    (build / "CMakeCache.txt").write_text(f"CMAKE_HOME_DIRECTORY:INTERNAL={src}\nCMAKE_GENERATOR:INTERNAL=Ninja\n"
                                          f"CMAKE_MAKE_PROGRAM:FILEPATH={fake_bin / 'ninja'}\n")
    subprocess.run([str(fake_bin / "ninja"), "-C", str(build), "opt"], check=True, capture_output=True)
    (build / ".fake_ninja_calls").unlink()
    app.config.toolchains.append(make_toolchain("repo", build_dir=build, kind="llvm"))
    shas = git(src, "rev-list", "--reverse", "main").split()
    assert len(shas) == COMMITS
    crash = tmp_path / "crash.ll"
    crash.write_text("define void @f() {\n  ret void\n}\n")
    return {"src": src, "build": build, "shas": shas, "input": str(crash)}


def args(repo, **changes):
    return {"toolchain": "repo", "good": repo["shas"][0], "bad": repo["shas"][24], "command": ["opt", "{input}"],
            "input": repo["input"], "oracle": BisectOracle(), "find": "regression", "targets": None,
            "max_build_s": 60, "max_steps": 20, "restore_build": True} | changes


async def run_bisect(app, **kwargs):
    async with anyio.create_task_group() as tg:
        app.jobs = JobManager(tg, max_heavy=2, disk_quota_mb=512)
        status = await app.jobs.start(app.store.new_job("bisect"), "bisect", lambda job: bisect(app, job, **kwargs),
                                      budget_s=120, wait_s=55)
        tg.cancel_scope.cancel()
    return status


def assert_on_main(repo):
    src = repo["src"]
    assert git(src, "symbolic-ref", "HEAD") == "refs/heads/main"
    assert git(src, "rev-parse", "HEAD") == repo["shas"][-1]
    assert not (src / ".git" / "BISECT_START").exists() and git(src, "status", "--porcelain") == ""


async def test_bisect_finds_the_first_bad_commit(app, repo):
    status = await run_bisect(app, **args(repo))
    assert status.state == "succeeded", status.error
    result = status.result
    assert result["first_bad"]["sha"] == repo["shas"][16] and result["first_bad"]["subject"] == "commit 17"
    assert result["signature"]["kind"] == "assertion" and result["signature"]["where"] == "Fold.cpp"
    assert result["steps"][0] == {"sha": repo["shas"][24][:12], "build_s": result["steps"][0]["build_s"], "outcome": "bad"}
    assert 4 <= len(result["steps"]) <= result["estimated_steps"] + 2 and result["skipped"] == []
    assert result["restored_head"] and result["build_dir_rebuilt"] and result["head"] == "main"
    assert "VERSION = 30" in (repo["build"] / "bin" / "opt.py").read_text()
    assert app.store.read(result["artifacts"]["log"], grep="^git bisect start").lines
    assert len(json.dumps(result)) < 4000
    assert_on_main(repo)


async def test_failed_build_is_skipped(app, repo):
    app.config.env["FAKE_NINJA_FAIL"] = "2"  # the first step after the endpoint
    status = await run_bisect(app, **args(repo))
    assert status.state == "succeeded", status.error
    result = status.result
    assert result["first_bad"]["sha"] == repo["shas"][16]
    assert result["skipped"] == [result["steps"][1]["sha"]] and result["steps"][1]["reason"] == "build_failed"
    assert_on_main(repo)


async def test_bisect_finds_the_fix(app, repo):
    status = await run_bisect(app, **args(repo, find="fix", bad=repo["shas"][16], good=repo["shas"][-1]))
    assert status.state == "succeeded", status.error
    assert status.result["first_good"]["sha"] == repo["shas"][25] and "first_bad" not in status.result
    assert_on_main(repo)


async def test_refusals_change_nothing(app, repo):
    src = repo["src"]
    (src / "README").write_text("local edit\n")
    status = await run_bisect(app, **args(repo))
    assert status.error.code == "dirty_tree"
    git(src, "checkout", "README")

    status = await run_bisect(app, **args(repo, good=repo["shas"][24], bad=repo["shas"][0]))
    assert status.error.code == "invalid_argument" and "ancestor" in status.error.message

    status = await run_bisect(app, **args(repo, command=["opt", "-load", "p.so", "{input}"]))
    assert status.error.code == "invalid_argument" and "plugin" in status.error.message

    status = await run_bisect(app, **args(repo, bad=repo["shas"][10]))
    assert status.error.code == "not_reproducible" and "HEAD restored to main" in status.progress.message
    assert_on_main(repo)

    git(src, "bisect", "start")
    status = await run_bisect(app, **args(repo))
    assert status.error.code == "bisect_in_progress"
    git(src, "bisect", "reset")

    (repo["build"] / "CMakeCache.txt").write_text(f"CMAKE_HOME_DIRECTORY:INTERNAL={src}\n"
                                                  "CMAKE_GENERATOR:INTERNAL=Unix Makefiles\n")
    app.config.toolchains[-1] = make_toolchain("repo", build_dir=repo["build"], kind="llvm")
    status = await run_bisect(app, **args(repo))
    assert status.error.code == "unsupported_input"
    assert (repo["build"] / ".fake_ninja_calls").read_text() == "2"  # the endpoint build and the rebuild
    assert_on_main(repo)


async def test_cancel_mid_bisect_restores_the_branch(app, repo):
    app.config.env["FAKE_NINJA_SLEEP"] = "3"  # the second step's build hangs
    counter = repo["build"] / ".fake_ninja_calls"
    async with anyio.create_task_group() as tg:
        app.jobs = JobManager(tg, max_heavy=2, disk_quota_mb=512)
        status = await app.jobs.start(app.store.new_job("bisect"), "bisect",
                                      lambda job: bisect(app, job, **args(repo)), budget_s=120, wait_s=0)
        with anyio.fail_after(30):
            while not counter.exists() or counter.read_text() != "3":
                await anyio.sleep(0.05)
        assert (repo["src"] / ".git" / "BISECT_START").exists()

        second = await app.jobs.start(app.store.new_job("bisect"), "bisect",
                                      lambda job: bisect(app, job, **args(repo)), budget_s=120, wait_s=10)
        assert second.state == "failed" and second.error.code == "bisect_in_progress"

        with anyio.fail_after(15):
            cancelled = await app.jobs.cancel(status.job_id)
        tg.cancel_scope.cancel()
    assert cancelled.state == "cancelled" and "HEAD restored to main" in cancelled.progress.message
    assert_on_main(repo)
    assert not list((app.config.state_dir / "bisect").glob("*.json"))


async def test_user_edit_mid_run_aborts(app, repo):
    readme = repo["src"] / "README"
    app.config.env |= {"FAKE_NINJA_EDIT": "2", "FAKE_NINJA_EDIT_FILE": str(readme)}
    status = await run_bisect(app, **args(repo))
    assert status.state == "failed" and status.error.code == "dirty_tree", status.error
    assert "git switch main" in status.error.hint
    assert readme.read_text().endswith("an edit made during the build\n")
    assert subprocess.run(["git", "-C", str(repo["src"]), "symbolic-ref", "-q", "HEAD"]).returncode != 0
    assert not (repo["src"] / ".git" / "BISECT_START").exists()
    assert (repo["build"] / ".fake_ninja_calls").read_text() == "2"


async def test_a_later_server_restores_an_interrupted_bisect(app, repo):
    src, shas = repo["src"], repo["shas"]
    lock = RepoLock(app.config.state_dir, src)
    lock.save(await Git(src).head(), "b-000000")
    git(src, "bisect", "start", "--term-old=old", "--term-new=new", "--no-checkout", shas[24], shas[0])
    git(src, "switch", "-q", "--detach", shas[12])
    assert await recover_sessions(app.config.state_dir) == ["restored main after an interrupted irsmith bisect"]
    assert_on_main(repo)
    assert not lock.session.exists()
