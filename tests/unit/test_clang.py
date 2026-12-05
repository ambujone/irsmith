import json
import os
import shutil
from pathlib import Path

import anyio
import pytest

from irsmith.clang.crash import inspect, reduce_crash, resolve_clang, stage_from_stack
from irsmith.clang.script import compile_args, emit_ir_args, ir_args, read_script, script_from_stderr, split_command
from irsmith.errors import IrsmithError
from irsmith.jobs import JobManager
from irsmith.signature.parse import parse_crash
from irsmith.triage.search import find_duplicates

from ..conftest import FAKES, FIXTURES, write_wrapper

pytestmark = pytest.mark.anyio
CLANG = FIXTURES / "clang"


def test_split_command_undoes_print_arg_quoting():
    line = r' "/opt/llvm/bin/clang" "-cc1" "-DMSG=\"a \$b\"" "C:\\dir" plain "" "x y"'
    assert split_command(line) == ["/opt/llvm/bin/clang", "-cc1", '-DMSG="a $b"', "C:\\dir", "plain", "", "x y"]
    with pytest.raises(IrsmithError):
        split_command('"-cc1" "open')


def test_read_upstream_script():
    crash = read_script(CLANG / "bug-3f9a1c.sh")
    assert crash.clang == "/home/me/llvm-project/build/bin/clang-23"
    assert crash.version.startswith("clang version 23.0.0git")
    assert crash.source == CLANG / "bug-3f9a1c.cpp"
    assert crash.args[0] == "-cc1" and crash.args[-3:] == ["-x", "c++", "{input}"]
    assert crash.args[crash.args.index("-main-file-name") + 1] == "bug.cpp"
    assert 'MSG="a $b"' in crash.args and "-o" not in crash.args


def test_read_apple_script_with_source_given():
    renamed = CLANG / "fatal-9c0e2d.c"
    crash = read_script(CLANG / "fatal-9c0e2d.sh", renamed)
    assert crash.clang.endswith("/XcodeDefault.xctoolchain/usr/bin/clang")
    assert crash.version == "Apple clang version 21.0.0 (clang-2100.1.1.101)"
    assert crash.args.count("{input}") == 1 and crash.args[-3:] == ["-x", "c", "{input}"]


def test_script_without_cc1_or_source(tmp_path):
    linker = tmp_path / "a-1.sh"
    linker.write_text('# Crash reproducer for clang\n "/usr/bin/ld" "-o" "a.out" "a-1.o"\n')
    with pytest.raises(IrsmithError, match="does not run clang -cc1"):
        read_script(linker)
    lonely = tmp_path / "b-2.sh"
    lonely.write_text(' "/usr/bin/clang" "-cc1" "-x" "c" "b-2.c"\n')
    with pytest.raises(IrsmithError, match="does not exist"):
        read_script(lonely)


def test_script_path_from_stderr():
    assert script_from_stderr((CLANG / "apple.stderr").read_text()) == Path("/var/folders/xy/T/fatal-9c0e2d.sh")
    assert script_from_stderr((CLANG / "upstream.stderr").read_text()) == Path("/tmp/bug-3f9a1c.sh")
    assert script_from_stderr("located at: /tmp/foo-abc123.c and /tmp/foo-abc123.sh") == Path("/tmp/foo-abc123.sh")
    with pytest.raises(IrsmithError, match="no run script"):
        script_from_stderr("Segmentation fault")


def test_ir_route_flags():
    args = read_script(CLANG / "bug-3f9a1c.sh").args
    assert compile_args(args)[-2:] == ["-o", "/dev/null"]
    emit = emit_ir_args(args, "/w/crash.ll")
    assert "-emit-obj" not in emit and emit[-4:] == ["-emit-llvm", "-disable-llvm-passes", "-o", "/w/crash.ll"]
    assert emit[emit.index("-x"):emit.index("-x") + 3] == ["-x", "c++", "{input}"]
    ir = ir_args(args)
    assert ir[-6:] == ["-emit-obj", "-x", "ir", "{input}", "-o", "/dev/null"] and "c++" not in ir
    assert ir.count("-emit-obj") == 1 and "-O2" in ir


def test_stage_from_the_stack():
    text = (CLANG / "upstream.stderr").read_text()
    assert stage_from_stack(text, parse_crash(text, None, 6)) == ("backend", "the crash is in pass instcombine")
    frontend = "Stack dump:\n0.\tProgram arguments: clang -cc1 x.c\n1.\tx.c:2:1: parsing function body 'f'\n"
    assert stage_from_stack(frontend, parse_crash(frontend, None, 6)) == (
        "frontend", "stack entry \"x.c:2:1: parsing function body 'f'\"")
    codegen = "Stack dump:\n0.\tProgram arguments: clang -cc1 x.c\n1.\t<eof> parser at end of file\n2.\tCode generation\n"
    assert stage_from_stack(codegen, parse_crash(codegen, None, 11))[0] == "backend"
    assert stage_from_stack("", parse_crash("", None, 5)) == ("unknown", None)


@pytest.fixture
def fake_clang(app, fake_bin) -> Path:
    write_wrapper(fake_bin / "clang", FAKES / "fake_clang.py")
    app.config.toolchains[0].tools["clang"] = fake_bin / "clang"
    return fake_bin / "clang"


def test_resolve_clang(app, fake_clang):
    assert resolve_clang(app, str(fake_clang), None)[0].name == "fake"
    with pytest.raises(IrsmithError, match="not an executable clang"):
        resolve_clang(app, "/bin/sh", None)
    with pytest.raises(IrsmithError, match="not an executable clang"):
        resolve_clang(app, "clang", None)


def crash_report(tmp_path: Path, clang: Path, body: str) -> Path:
    """A run script and preprocessed source in the layout the clang driver writes."""
    filler = "".join(f"int filler{i};\n" for i in range(30))
    (tmp_path / "t-1a2b3c.c").write_text(f'# 1 "t.c"\n{filler}{body}\n{filler}')
    script = tmp_path / "t-1a2b3c.sh"
    script.write_text(f'# Crash reproducer for clang version 23.0.0git\n# Original command: "{clang}" "-cc1"\n'
                      f' "{clang}" "-cc1" "-triple" "arm64-apple-macosx15.0.0" "-O2" "-emit-obj" "-main-file-name" '
                      f'"t.c" "-x" "c" "t-1a2b3c.c"\n')
    return script


async def start_reduce(app, plan):
    async with anyio.create_task_group() as tg:
        app.jobs = JobManager(tg, max_heavy=1, disk_quota_mb=512)
        status = await app.jobs.start(app.store.new_job("reduce"), "reduce",
                                      lambda job: reduce_crash(app, job, plan, 2), budget_s=120, wait_s=55)
        tg.cancel_scope.cancel()
    return status


async def test_backend_crash_reduces_the_ir(app, tmp_path, fake_clang):
    script = crash_report(tmp_path, fake_clang, "BACKEND_CRASH\nMARK")
    out, plan, problem = await inspect(app, str(script), None, None, None, "auto", 30)
    assert out.crashed and out.run.signature.kind == "assertion" and out.run.signature.pass_name == "instcombine"
    assert (out.stage, out.ir_reproduces, out.reducer, problem) == ("backend", True, "llvm-reduce", None)
    assert app.store.resolve(out.artifacts["ir"]).read_text().count("filler") == 60
    assert "-cc1" in app.store.resolve(out.artifacts["command"]).read_text()

    status = await start_reduce(app, plan)
    assert status.state == "succeeded", status.error
    assert status.result["reducer"] == "llvm-reduce" and status.result["reproducer"] == "BACKEND_CRASH\nMARK\n"
    assert status.result["signature"]["id"] == out.run.signature.id


async def test_frontend_crash_needs_cvise(app, tmp_path, fake_clang, monkeypatch):
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *args, **kw: None if name == "cvise" else which(name, *args, **kw))
    script = crash_report(tmp_path, fake_clang, "FRONTEND_CRASH\nMARK")
    out, plan, problem = await inspect(app, None, None, f"clang: note: diagnostic msg: {script}\n", None, "auto", 30)
    assert out.crashed and (out.stage, out.ir_reproduces, out.reducer, plan) == ("frontend", None, None, None)
    assert out.stage_evidence == "stack entry \"x.c:2:1: parsing function body 'f'\""
    assert problem.info.code == "optional_tool_missing" and "brew install cvise" in out.notes[-1]

    forced, _, problem = await inspect(app, str(script), None, None, None, "llvm-reduce", 30)
    assert problem.info.code == "not_reproducible" and forced.reducer is None


async def test_frontend_crash_reduces_the_source_with_cvise(app, tmp_path, fake_clang, monkeypatch):
    tools = tmp_path / "tools"
    tools.mkdir()
    write_wrapper(tools / "cvise", FAKES / "fake_cvise.py")
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    script = crash_report(tmp_path, fake_clang, "FRONTEND_CRASH\nMARK")
    out, plan, _ = await inspect(app, str(script), None, None, None, "auto", 30)
    assert out.reducer == "cvise"
    status = await start_reduce(app, plan)
    assert status.state == "succeeded", status.error
    result = status.result
    assert result["reducer"] == "cvise" and result["reproducer"] == "FRONTEND_CRASH\nMARK\n"
    assert result["original"]["lines"] == 63 and result["verify"]["reproduces"]
    assert (tmp_path / "t-1a2b3c.c").read_text().count("filler") == 60


async def test_plugin_in_the_run_script_is_refused(app, tmp_path, fake_clang):
    script = crash_report(tmp_path, fake_clang, "BACKEND_CRASH\nMARK")
    script.write_text(script.read_text().replace(' "-O2"', ' "-O2" "-load" "/tmp/plugin.so"'))
    with pytest.raises(IrsmithError, match="-load makes the tool load a plugin"):
        await inspect(app, str(script), None, None, None, "auto", 30)


async def test_command_that_does_not_crash(app, tmp_path, fake_clang):
    script = crash_report(tmp_path, fake_clang, "int fine;")
    out, plan, problem = await inspect(app, str(script), None, None, None, "auto", 30)
    assert not out.crashed and out.stage is None and plan is None and problem.info.code == "not_reproducible"
    with pytest.raises(IrsmithError, match="pass one of"):
        await inspect(app, None, None, None, None, "auto", 30)


async def test_find_duplicates_takes_the_clang_signature(app, tmp_path, fake_clang, fake_bin):
    script = crash_report(tmp_path, fake_clang, "BACKEND_CRASH\nMARK")
    out, _, _ = await inspect(app, str(script), None, None, None, "auto", 30)
    root = tmp_path / "gh"
    root.mkdir()
    (root / "responses.json").write_text("{}")
    write_wrapper(fake_bin / "gh", FAKES / "fake_gh.py")
    app.config.gh = fake_bin / "gh"
    app.config.env["FAKE_GH_DIR"] = str(root)
    found = await find_duplicates(app, out.run.signature.id, None, None, None, 5, True)
    assert found.repo == "llvm/llvm-project" and found.candidates == []
    assert found.queries[0] == '"isa<To>(Val) && cast<Ty>() argument of incompatible type!"'
    searched = [json.loads(line) for line in (root / "calls.jsonl").read_text().splitlines()]
    assert len(searched) == 1 + len(found.queries)

