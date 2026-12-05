"""The `reduce` tool: shrink an input while it keeps crashing the same way."""

from __future__ import annotations

import os
import shlex
import shutil
from pathlib import Path

import anyio

from ..app import App, child_env, existing_file, refuse_plugins
from ..config import INSTALL_HINTS, Toolchain
from ..jobs import Job
from ..models import FileSize, OracleRequest, ReduceResult, Signature, Verification
from ..errors import IrsmithError
from ..oracle.check import Expect, Spec
from ..oracle.spec import evaluate, log_counts, run_candidate
from ..prove.alive import miscompile_test
from ..signature.normalize import signature_key
from ..signature.report import CrashReport

BASELINE_RUNS = 3
MAX_INLINE_LINES = 60
_REDUCERS = {".ll": "llvm-reduce", ".bc": "llvm-reduce", ".mir": "llvm-reduce", ".mlir": "circt-reduce"}


def _size(path: Path) -> FileSize:
    data = path.read_bytes()
    return FileSize(lines=data.count(b"\n"), bytes=len(data))


def _pick_reducer(app: App, path: Path, reducer: str, chain: Toolchain | None) -> tuple[str, Path]:
    name = _REDUCERS.get(path.suffix) if reducer == "auto" else reducer
    if name is None:
        if path.suffix in (".c", ".cc", ".cpp", ".i", ".ii"):
            raise IrsmithError("unsupported_input", "reduce does not take C or C++ files",
                               hint="for a clang crash, call from_clang_crash with reduce = true, which uses cvise")
        raise IrsmithError("unsupported_input", f"no reducer for {path.suffix or 'this'} files yet",
                           hint="llvm-reduce handles .ll/.bc/.mir and circt-reduce handles .mlir")
    preferred = chain.name if chain and name in chain.tools else None
    _, exe = app.config.resolve(name, preferred, path)
    return name, exe


def _reducer_argv(name: str, exe: Path, test: Path, source: Path, out: Path, jobs: int) -> list[str]:
    if name == "llvm-reduce":
        return [str(exe), f"--test={test}", f"-j={jobs}", str(source), "-o", str(out)]
    if name == "cvise":
        # cvise reduces `out` in place. It runs the test with no arguments, in a directory that holds the
        # candidate under the same file name.
        shutil.copyfile(source, out)
        wrapper = test.with_name("cvise-test.sh")
        wrapper.write_text(f"#!/bin/sh\nexec {shlex.quote(str(test))} {shlex.quote(out.name)}\n")
        wrapper.chmod(0o755)
        return [str(exe), f"--n={jobs}", str(wrapper), str(out)]
    return [str(exe), str(source), f"--test={test}", "-o", str(out)]


async def _baseline(spec: Spec, source: Path, oracle: OracleRequest) -> tuple[list[CrashReport], float]:
    reports, slowest = [], 0.0
    for _ in range(BASELINE_RUNS):
        result, report = await run_candidate(spec, source)
        reports.append(report)
        slowest = max(slowest, result.duration_s)
        if oracle.kind == "custom" and result.exit_code != 0:
            raise IrsmithError("not_reproducible", "the custom test does not pass (exit 0) on the original input")
        if oracle.kind == "alive2" and result.exit_code != 0:
            raise IrsmithError("not_reproducible", "alive-tv finds no miscompile when the command optimizes the input",
                               hint="check the input and command with prove first")
    if oracle.kind == "crash":
        keys = {signature_key(r, oracle.match) for r in reports}
        if reports[0].kind in spec.reject:
            raise IrsmithError("not_reproducible", f"the command does not crash on the input (it ended as {reports[0].kind})")
        if len(keys) > 1:
            raise IrsmithError("not_reproducible", f"the crash signature changed across {BASELINE_RUNS} runs",
                               hint="try oracle.match = loose, or check for nondeterminism such as threads")
    return reports, slowest


async def reduce(app: App, job: Job, input: str, command: list[str], oracle: OracleRequest, reducer: str,
                 jobs: int | None) -> ReduceResult:
    path = existing_file(input)
    if oracle.kind == "alive2" and app.config.alive_tv is None:
        raise IrsmithError("optional_tool_missing", "the alive2 oracle needs alive-tv", hint=INSTALL_HINTS["alive_tv"])
    template = oracle.custom_command if oracle.kind == "custom" else command
    if not template or not any("{input}" in arg for arg in template):
        raise IrsmithError("invalid_argument", "the command must contain {input} where the candidate file goes")
    chain, exe = app.config.resolve(template[0], None, path)
    refuse_plugins(app.config, [*command[1:], *template[1:]])
    name, reducer_exe = _pick_reducer(app, path, reducer, chain)
    argv = [str(exe), *template[1:]]
    if oracle.kind == "alive2":
        assert app.config.alive_tv is not None
        argv = miscompile_test(app.config.alive_tv, argv)
    return await reduce_file(app, job, path, argv, chain, oracle, name, reducer_exe, jobs, tool=template[0])


async def reduce_file(app: App, job: Job, path: Path, argv: list[str], chain: Toolchain | None, oracle: OracleRequest,
                      name: str, reducer_exe: Path, jobs: int | None, *, tool: str,
                      expected: str | None = None) -> ReduceResult:
    """Reduce `path` with the reducer `name`. argv[0] is resolved and argv has {input} for the candidate.

    With `expected`, the input must crash with that signature key, as computed in oracle.match mode."""
    work = job.dir
    source = work.file(f"input{path.suffix}")
    shutil.copyfile(path, source)
    env = child_env(app.config, work, chain, {"LLVM_DISABLE_SYMBOLIZATION": "1"})
    spec = Spec(argv=argv, env=env, timeout_s=app.config.limits.timeout_s, memory_mb=app.config.limits.memory_mb,
                log=str(work.file("oracle.log")))

    job.report("baseline")
    if oracle.kind == "crash":
        _, probe = await run_candidate(spec, source)
        if probe.message is None:
            spec.env = child_env(app.config, work, chain)  # frames carry the key, so symbolize them
    reports, slowest = await _baseline(spec, source, oracle)
    report = reports[0]
    spec.timeout_s = max(10.0, 3 * slowest)
    if oracle.kind == "crash":
        spec.expect = Expect(kind=report.kind, key=signature_key(report, oracle.match), match=oracle.match)
        if expected is not None and spec.expect.key != expected:
            raise IrsmithError("not_reproducible", f"the input crashes, but with a different signature "
                               f"(sig:{signature_key(report)}) than the original crash")
    test = spec.write_test(work.path)

    reduced = work.file(f"reduced{path.suffix}")
    workers = jobs or max(1, min((os.cpu_count() or 2) // 2, 8))
    job.report("reducing", message=f"{name} with {workers} workers")

    async def progress() -> None:
        while True:
            await anyio.sleep(2)
            tests, _ = log_counts(spec)
            job.report("reducing", message=f"{name}: {tests} tests run")

    async with anyio.create_task_group() as tg:
        tg.start_soon(progress)
        result = await app.run_tool(work, _reducer_argv(name, reducer_exe, test, source, reduced, workers),
                                    toolchain=chain, name="reducer", timeout_s=24 * 3600)
        tg.cancel_scope.cancel()
    if result.exit_code != 0 or not reduced.exists():
        raise IrsmithError("internal", f"{name} failed with exit {result.exit_code}",
                           hint=f"see {work.handle('reducer.stderr')}")
    tests, rejected = log_counts(spec)

    job.report("verifying")
    checks = [await evaluate(spec, reduced) for _ in range(BASELINE_RUNS)]
    work.pin(reduced.name)
    signature = Signature.from_report(report) if oracle.kind == "crash" else None
    if signature:
        app.store.remember_signature(signature, tool=tool, github_repo=chain.github_repo if chain else None)
    text = reduced.read_text(errors="replace")
    size = _size(reduced)
    return ReduceResult(
        reducer=name,
        toolchain=chain.name if chain else None,
        signature=signature,
        original=_size(path),
        reduced=size,
        tests_run=tests,
        rejected_other_signature=rejected,
        reproducer=text if size.lines <= MAX_INLINE_LINES else None,
        verify=Verification(reproduces=all(ok for ok, _ in checks), signal=checks[0][1].signal, runs=len(checks)),
        artifacts={"reduced": work.handle(reduced.name), "test_script": work.handle("test.sh"),
                   "oracle": work.handle("oracle.json"), "log": work.handle("reducer.stderr")},
        paths={"reduced": str(reduced)},
    )
