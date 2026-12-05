"""The `from_clang_crash` tool: start from the run script that a crashing clang leaves behind."""

from __future__ import annotations

import os
import re
import shlex
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ..app import App, existing_file, refuse_plugins, substitute
from ..config import INSTALL_HINTS, Toolchain
from ..errors import IrsmithError
from ..jobs import Job
from ..models import ClangCrashOutput, ClangStage, OracleRequest, ReduceResult
from ..oracle.check import REJECT
from ..pipeline.run import run_in_job
from ..reduce.driver import reduce_file
from ..signature.normalize import signature_key
from ..signature.report import CrashReport
from ..store import JobDir
from .script import CrashScript, compile_args, emit_ir_args, ir_args, read_script, script_from_stderr

_CLANG_NAME = re.compile(r"clang(\+\+)?(-\d+(\.\d+)*)?")
_ENTRY = re.compile(r"^\d+\.\s+(?P<entry>.*?)\s*$", re.M)
_BACKEND_ENTRIES = ("Optimizer", "Code generation")


@dataclass
class Plan:
    """What a reduce job needs, worked out by inspect()."""

    exe: Path
    chain: Toolchain | None
    reducer: Literal["llvm-reduce", "cvise"]
    reducer_exe: Path
    input: Path
    argv: list[str]
    expected: str


def stack_entries(stderr: str) -> list[str]:
    """The pretty stack trace entries after "Stack dump:", without the program arguments."""
    _, found, rest = stderr.partition("Stack dump:\n")
    if not found:
        return []
    return [e for e in _ENTRY.findall(rest) if not e.startswith("Program arguments:")]


def stage_from_stack(stderr: str, report: CrashReport) -> tuple[ClangStage, str | None]:
    """Where clang crashed, judged by the pass and the pretty stack trace."""
    if report.pass_name:
        return "backend", f"the crash is in pass {report.pass_name}"
    entries = stack_entries(stderr)
    for entry in entries:
        if entry in _BACKEND_ENTRIES or entry.startswith("Running pass"):
            return "backend", f'stack entry "{entry[:120]}"'
    if entries:
        return "frontend", f'stack entry "{entries[-1][:120]}"'
    return "unknown", None


def resolve_clang(app: App, named: str, toolchain: str | None) -> tuple[Toolchain | None, Path]:
    """The clang to run: the toolchain's when one is named, else the one the script names."""
    if toolchain:
        return app.config.resolve("clang", toolchain)
    path = Path(named)
    real = path.resolve()
    for chain in app.config.toolchains:
        for tool, exe in chain.tools.items():
            if tool.startswith("clang") and exe.resolve() == real:
                return chain, exe
    if path.is_absolute() and _CLANG_NAME.fullmatch(path.name) and path.is_file() and os.access(path, os.X_OK):
        return None, path
    raise IrsmithError("tool_not_found", f"the run script runs {named!r}, which is not an executable clang",
                       hint="pass toolchain to run the command with a clang that doctor lists")


def _argv(exe: Path, args: list[str], input: Path) -> list[str]:
    return [str(exe), *substitute(args, {"input": str(input)})]


def _same(a: CrashReport, b: CrashReport) -> bool:
    return a.kind == b.kind and signature_key(a) == signature_key(b)


async def inspect(app: App, script: str | None, source: str | None, stderr: str | None, toolchain: str | None,
                  reducer: str, timeout_s: float) -> tuple[ClangCrashOutput, Plan | None, IrsmithError | None]:
    """Run the crash script's -cc1 command, find the stage and pick a reducer.

    Returns the output, the plan for a reduce job, and why there is no plan when there is none."""
    if (script is None) == (stderr is None):
        raise IrsmithError("invalid_argument", "pass one of script or stderr")
    script_path = existing_file(script) if script else existing_file(str(script_from_stderr(stderr or "")))
    crash = read_script(script_path, existing_file(source) if source else None)
    refuse_plugins(app.config, crash.args)
    chain, exe = resolve_clang(app, crash.clang, toolchain)
    job = app.store.new_job("run")
    try:
        return await _inspect(app, job, crash, chain, exe, reducer, timeout_s)
    finally:
        job.finish()


async def _inspect(app: App, job: JobDir, crash: CrashScript, chain: Toolchain | None, exe: Path, reducer: str,
                   timeout_s: float) -> tuple[ClangCrashOutput, Plan | None, IrsmithError | None]:
    argv = _argv(exe, compile_args(crash.args), crash.source)
    job.file("command.sh").write_text(shlex.join(argv) + "\n")
    run, report = await run_in_job(app, job, argv, chain, "clang", timeout_s)
    out = ClangCrashOutput(clang=str(exe), toolchain=chain.name if chain else None, clang_version=crash.version,
                           source=str(crash.source), crashed=report.kind not in REJECT, run=run,
                           artifacts={"command": job.handle("command.sh")})
    if not out.crashed:
        out.notes.append(f"the -cc1 command ended as {report.kind}, not a crash")
        return out, None, IrsmithError("not_reproducible", "the -cc1 command does not crash with this clang")

    stderr = app.store.resolve(run.artifacts["stderr"]).read_text(errors="replace")
    out.stage, out.stage_evidence = stage_from_stack(stderr, report)
    ir = job.file("crash.ll")
    if out.stage != "frontend":
        emit_args = emit_ir_args(crash.args, str(ir))
        _, emitted = await run_in_job(app, job, _argv(exe, emit_args, crash.source), chain, "clang", timeout_s,
                                      name="emit_ir", remember=False)
        if emitted.kind == "clean" and ir.is_file():
            _, compiled = await run_in_job(app, job, _argv(exe, ir_args(crash.args), ir), chain, "clang", timeout_s,
                                           name="ir_run", remember=False)
            out.ir_reproduces = _same(compiled, report)
            if out.ir_reproduces and out.stage == "unknown":
                out.stage, out.stage_evidence = "backend", "IR from -emit-llvm -disable-llvm-passes crashes the same way"
            elif not out.ir_reproduces:
                out.notes.append(f"the IR from -emit-llvm -disable-llvm-passes ended as {compiled.kind}, "
                                 "not the same crash, when compiled with -x ir")
            job.pin(ir.name)
            out.artifacts["ir"] = job.handle(ir.name)
            out.paths["ir"] = str(ir)
        elif _same(emitted, report):
            out.ir_reproduces = False
            out.stage, out.stage_evidence = "frontend", "emitting IR with -disable-llvm-passes crashes the same way"
        else:
            out.notes.append(f"emitting IR with -disable-llvm-passes ended as {emitted.kind}")

    plan, problem = _plan(app, crash, chain, exe, reducer, out, ir, signature_key(report))
    if plan:
        out.reducer = plan.reducer
    elif problem:
        out.notes.append(problem.info.message + (f" ({problem.info.hint})" if problem.info.hint else ""))
    return out, plan, problem


def _plan(app: App, crash: CrashScript, chain: Toolchain | None, exe: Path, reducer: str, out: ClangCrashOutput,
          ir: Path, expected: str) -> tuple[Plan | None, IrsmithError | None]:
    if reducer == "llvm-reduce" or reducer == "auto" and out.ir_reproduces:
        if not out.ir_reproduces:
            return None, IrsmithError("not_reproducible", "llvm-reduce needs IR that crashes the same way, "
                                      "and this crash has none", hint="use reducer = cvise")
        own = chain is not None and "llvm-reduce" in chain.tools
        try:
            reducer_chain, reducer_exe = app.config.resolve("llvm-reduce", chain.name if own else None)
        except IrsmithError as e:
            return None, e
        if not own:
            out.notes.append(f"llvm-reduce is from toolchain {reducer_chain.name if reducer_chain else '?'}, not this "
                             "clang's own LLVM. If it cannot read the IR, use reducer = cvise")
        return Plan(exe, chain, "llvm-reduce", reducer_exe, ir, [str(exe), *ir_args(crash.args)], expected), None
    found = shutil.which("cvise")
    if not found:
        return None, IrsmithError("optional_tool_missing", "reducing the source needs cvise, which is not installed",
                                  hint=INSTALL_HINTS["cvise"])
    return Plan(exe, chain, "cvise", Path(found), crash.source, [str(exe), *compile_args(crash.args)], expected), None


async def reduce_crash(app: App, job: Job, plan: Plan, jobs: int | None) -> ReduceResult:
    return await reduce_file(app, job, plan.input, plan.argv, plan.chain, OracleRequest(), plan.reducer,
                             plan.reducer_exe, jobs, tool="clang", expected=plan.expected)
