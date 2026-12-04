"""Crash a real clang and start from the report it prints.

`#pragma clang __debug llvm_fatal_error` makes clang stop with an LLVM fatal
error, as clang's own test/Driver/crash-report.cpp does. It works in release and
assertion builds alike, and it ends with exit 70, not a signal, so no OS crash
reporter runs.
"""

import os
import shutil
import subprocess
from pathlib import Path

import anyio
import pytest

from irsmith.app import App
from irsmith.clang.crash import inspect, reduce_crash
from irsmith.clang.script import emit_ir_args, ir_args, read_script
from irsmith.config import Config, make_toolchain
from irsmith.jobs import JobManager
from irsmith.proc import Limits
from irsmith.store import Store

from ..conftest import FAKES, LLVM_BUILD, has_tool, write_wrapper

pytestmark = [pytest.mark.anyio, pytest.mark.clang]
BUILD_CLANG = has_tool(LLVM_BUILD, "clang")
CLANG = str(LLVM_BUILD / "bin" / "clang") if BUILD_CLANG else shutil.which("clang")
needs_clang = pytest.mark.skipif(CLANG is None, reason="no clang in IRSMITH_LLVM_BUILD or on PATH")
SOURCE = "".join(f"int filler{i}(int x) {{ return x + {i}; }}\n" for i in range(20))


@pytest.fixture
def clang_app(tmp_path) -> App:
    chains = [make_toolchain("llvm", build_dir=LLVM_BUILD, kind="llvm")] if BUILD_CLANG else []
    config = Config(state_dir=tmp_path / "state", limits=Limits(timeout_s=60, memory_mb=4096), toolchains=chains)
    return App(config=config, store=Store(config.state_dir, min_free_mb=1), registry=None, light=anyio.Semaphore(2))


def crash_clang(tmp_path: Path) -> str:
    """Compile a file that stops clang, and return what the driver printed."""
    source = tmp_path / "fatal.c"
    source.write_text(SOURCE + "#pragma clang __debug llvm_fatal_error\n" + SOURCE.replace("filler", "more"))
    reports = tmp_path / "reports"
    reports.mkdir()
    env = {**os.environ, "TMPDIR": str(reports), "TEMP": str(reports), "TMP": str(reports)}
    result = subprocess.run([CLANG, "-O2", "-c", str(source), "-o", os.devnull], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode != 0 and ".sh" in result.stderr, result.stderr
    return result.stderr


@needs_clang
async def test_real_clang_crash_report(clang_app, tmp_path):
    out, plan, problem = await inspect(clang_app, None, None, crash_clang(tmp_path), None, "auto", 60)
    print(out.model_dump_json(indent=1, exclude_none=True))
    assert out.crashed and out.run.exit_code == 70
    sig = out.run.signature
    assert (sig.kind, sig.message) == ("fatal_error", "#pragma clang __debug llvm_fatal_error")
    assert (out.stage, out.ir_reproduces) == ("frontend", False)
    assert out.stage_evidence == "emitting IR with -disable-llvm-passes crashes the same way"
    assert (plan is None) == (shutil.which("cvise") is None)


@needs_clang
async def test_real_clang_crash_reduced_by_a_cvise_stand_in(clang_app, tmp_path, monkeypatch):
    tools = tmp_path / "tools"
    tools.mkdir()
    write_wrapper(tools / "cvise", FAKES / "fake_cvise.py")
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    out, plan, _ = await inspect(clang_app, None, None, crash_clang(tmp_path), None, "auto", 60)
    assert out.reducer == "cvise"
    async with anyio.create_task_group() as tg:
        clang_app.jobs = JobManager(tg, max_heavy=1, disk_quota_mb=512)
        status = await clang_app.jobs.start(clang_app.store.new_job("reduce"), "reduce",
                                            lambda job: reduce_crash(clang_app, job, plan, 2), budget_s=300, wait_s=55)
        if status.state == "running":
            status = await clang_app.jobs.wait(status.job_id, 300)
        tg.cancel_scope.cancel()
    assert status.state == "succeeded", status.error
    result = status.result
    assert result["reproducer"] == "#pragma clang __debug llvm_fatal_error\n"
    assert result["verify"]["reproduces"] and result["signature"]["id"] == out.run.signature.id


@needs_clang
def test_real_clang_compiles_the_emitted_ir_with_the_same_flags(tmp_path):
    """The IR route: the script's flags emit IR, and the same flags with -x ir compile it."""
    stderr = crash_clang(tmp_path)
    script = next((tmp_path / "reports").glob("*.sh"))
    crash = read_script(script)
    assert crash.version and crash.source.parent == script.parent and ".sh" in stderr
    clean = tmp_path / "clean.c"
    clean.write_text(SOURCE)
    ir = tmp_path / "clean.ll"

    def run(args: list[str], input: Path) -> subprocess.CompletedProcess:
        argv = [crash.clang, *(arg.replace("{input}", str(input)) for arg in args)]
        return subprocess.run(argv, cwd=tmp_path, capture_output=True, text=True, timeout=120)

    emitted = run(emit_ir_args(crash.args, str(ir)), clean)
    assert emitted.returncode == 0, emitted.stderr
    assert "define" in ir.read_text() and "optnone" not in ir.read_text()
    compiled = run(ir_args(crash.args), ir)
    assert compiled.returncode == 0, compiled.stderr
