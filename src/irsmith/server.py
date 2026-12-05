"""MCP tool registration. The tools themselves live in their own modules."""

from __future__ import annotations

import signal
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.metadata import version
from typing import Annotated, Any, Literal

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.types import Tool as MCPTool
from pydantic import Field

from . import config as config_module
from .app import App
from .bisect.driver import bisect as bisect_impl
from .bisect.git import recover_sessions
from .clang.crash import inspect as inspect_clang_crash, reduce_crash
from .jobs import MAX_WAIT_S, JobManager
from .models import (BisectOracle, ClangCrashOutput, DiffPassesOutput, DoctorOutput, FindDuplicatesOutput, JobStatus,
                     OracleRequest, ProveOutput, ReadArtifactOutput, RunOutput)
from .pipeline.passes import diff_passes as diff_passes_impl
from .pipeline.run import run_command
from .prove.driver import prove as prove_impl
from .reduce.driver import reduce as reduce_impl
from .proc import GroupRegistry, reap_orphans
from .store import Store
from .triage.search import find_duplicates as find_duplicates_impl

INSTRUCTIONS = """\
Tools for debugging compilers built on LLVM, MLIR and CIRCT, run against the user's local builds.
Start with doctor to see which toolchains and tools are available. Use run to reproduce a crash and get its
signature, reduce to shrink a crashing input to a small reproducer, and diff_passes to see which pass changed
the IR and how. prove checks with Alive2 that a transformation is correct and returns a counterexample when it
is not. Before filing a bug, find_duplicates searches GitHub issues (read-only) for the same crash.
bisect finds the commit that introduced or fixed a crash by rebuilding the user's
Ninja build at each step. When clang crashes and prints a preprocessed source and run script, from_clang_crash
reruns the script's -cc1 command, says whether the crash is in the frontend or in LLVM, and can reduce it.
reduce and bisect run as jobs: if one returns state "running", poll job_status. Large outputs come back as handles
(art:<job>/<name>); read them with read_artifact. Commands are argv arrays whose first element is a tool name
such as opt or circt-opt. Placeholders: {input}, {out}, {tmp}."""

_app: App | None = None


def _current() -> App:
    assert _app is not None, "server lifespan has not started"
    return _app


def _jobs() -> JobManager:
    jobs = _current().jobs
    assert jobs is not None
    return jobs


@asynccontextmanager
async def lifespan(_: MCPServer) -> AsyncIterator[None]:
    global _app
    config = config_module.load_config()
    for warning in config.warnings:
        print(f"irsmith: {warning}", file=sys.stderr)
    store = Store(config.state_dir)
    procs = config.state_dir / "procs"
    await reap_orphans(procs)
    try:
        for note in await recover_sessions(config.state_dir):
            print(f"irsmith: {note}", file=sys.stderr)
    except Exception as e:  # a broken repo must not stop the server from starting
        print(f"irsmith: could not check for interrupted bisects: {e}", file=sys.stderr)
    registry = await GroupRegistry.create(procs)
    try:
        async with anyio.create_task_group() as tg:
            jobs = JobManager(tg, max_heavy=config.max_heavy_jobs, disk_quota_mb=config.disk_quota_mb)
            _app = App(config=config, store=store, registry=registry, light=anyio.Semaphore(4), jobs=jobs)
            yield
            tg.cancel_scope.cancel()
    finally:
        registry.kill_all()
        registry.path.unlink(missing_ok=True)


def trim_schema(schema: Any, output: bool) -> Any:
    """Drop the title pydantic gives every model and property, which only repeats its name. Output schemas also
    lose their defaults, because every result includes every field."""
    if isinstance(schema, list):
        return [trim_schema(s, output) for s in schema]
    if not isinstance(schema, dict):
        return schema
    trimmed = {}
    for key, value in schema.items():
        if key == "title" or output and key == "default":
            continue
        if key in ("properties", "$defs"):
            trimmed[key] = {name: trim_schema(s, output) for name, s in value.items()}
        else:
            trimmed[key] = value if key in ("default", "const", "enum") else trim_schema(value, output)
    return trimmed


class Server(MCPServer):
    async def list_tools(self) -> list[MCPTool]:
        return [t.model_copy(update={"input_schema": trim_schema(t.input_schema, False),
                                     "output_schema": trim_schema(t.output_schema, True)})
                for t in await super().list_tools()]


mcp = Server("irsmith", version=version("irsmith"), instructions=INSTRUCTIONS, lifespan=lifespan)


@mcp.tool()
async def doctor() -> DoctorOutput:
    """List toolchains, optional tools (alive-tv, cvise, gh) and state dir usage, with warnings."""
    app = _current()
    used, jobs = app.store.usage()
    return await config_module.doctor(app.config, used, jobs)


@mcp.tool()
async def run(
    command: Annotated[list[str], Field(description="argv; argv[0] is a tool name like opt. Placeholders {input}, {out}, {tmp}.")],
    input: Annotated[str | None, Field(description="Path substituted for {input}.")] = None,
    toolchain: Annotated[str | None, Field(description="Toolchain name from doctor, when a tool is in several.")] = None,
    timeout_s: Annotated[float, Field(gt=0, le=3600)] = 120,
) -> RunOutput:
    """Run one compiler command under time and memory limits and classify how it ended."""
    return await run_command(_current(), command, input, toolchain, timeout_s)


@mcp.tool()
async def read_artifact(
    handle: Annotated[str, Field(description="An art:<job>/<name> handle from another tool's result.")],
    offset: Annotated[int, Field(ge=0, description="First line, counted from 0.")] = 0,
    limit: Annotated[int, Field(ge=1, le=2000)] = 200,
    grep: Annotated[str | None, Field(description="Regex. Only matching lines are returned, prefixed by line number.")] = None,
    max_bytes: Annotated[int, Field(ge=256, le=64000)] = 8000,
) -> ReadArtifactOutput:
    """Read part of a stored artifact (stderr, IR dumps, reduced files)."""
    return _current().store.read(handle, offset=offset, limit=limit, grep=grep, max_bytes=max_bytes)


@mcp.tool()
async def diff_passes(
    input: Annotated[str, Field(description="Path to a .ll/.bc file, or .mlir for MLIR tools.")],
    pipeline: Annotated[str, Field(description="For opt, the -passes= value, e.g. instcombine or default<O2>. For MLIR tools, a pass pipeline.")],
    tool: str = "opt",
    toolchain: str | None = None,
    function: Annotated[str | None, Field(description="LLVM only: only show passes run on this function.")] = None,
    extra_args: list[str] | None = None,
    max_tokens: Annotated[int, Field(ge=200, le=20000, description="Size limit for the whole result.")] = 2000,
    context: Annotated[int, Field(ge=0, le=20)] = 2,
    timeout_s: Annotated[float, Field(gt=0, le=3600)] = 120,
) -> DiffPassesOutput:
    """Run a pipeline and show, pass by pass, which passes changed the IR, as unified diff hunks."""
    return await diff_passes_impl(_current(), input, pipeline, tool, toolchain, function, extra_args or [], max_tokens,
                                  context, timeout_s)


@mcp.tool()
async def prove(
    source: Annotated[str, Field(description="Path to the .ll/.bc file before the transformation.")],
    target: Annotated[str | None, Field(description="Path to the IR after it. Functions are matched by name.")] = None,
    pipeline: Annotated[str | None, Field(description="Instead of target: the opt -passes= value. irsmith runs your opt on source to get the target.")] = None,
    toolchain: Annotated[str | None, Field(description="Toolchain whose opt runs the pipeline.")] = None,
    functions: Annotated[list[str] | None, Field(description="Only check these functions.")] = None,
    timeout_s: Annotated[float, Field(gt=0, le=3600)] = 120,
    smt_timeout_ms: Annotated[int, Field(ge=100, le=3_600_000, description="alive-tv's limit per SMT query.")] = 10000,
    smt_memory_mb: Annotated[int, Field(ge=64, le=65536, description="alive-tv's approximate SMT memory limit.")] = 1024,
) -> ProveOutput:
    """Check with Alive2's alive-tv that target refines source, so the transformation is correct. Give target, or
    pipeline, or neither when source holds functions named src and tgt. For a miscompile, returns the function and
    a counterexample."""
    return await prove_impl(_current(), source, target, pipeline, toolchain, functions or [], timeout_s,
                            smt_timeout_ms, smt_memory_mb)


@mcp.tool()
async def reduce(
    input: Annotated[str, Field(description="Path to the crashing .ll/.bc/.mir (llvm-reduce) or .mlir (circt-reduce) file.")],
    command: Annotated[list[str], Field(description="argv that crashes on the input, with {input} for the file. For "
                                                    "oracle alive2: the opt command that miscompiles it, without -o.")],
    oracle: OracleRequest | None = None,
    reducer: Annotated[str, Field(description="auto, llvm-reduce or circt-reduce.")] = "auto",
    budget_s: Annotated[float, Field(gt=0, le=24 * 3600)] = 1800,
    jobs: Annotated[int | None, Field(ge=1, le=64, description="Reducer worker count.")] = None,
    wait_s: Annotated[float, Field(ge=0, le=MAX_WAIT_S)] = 50,
) -> JobStatus:
    """Shrink a crashing input while it keeps crashing with the same signature. With oracle alive2, shrink a
    miscompile instead: alive-tv must still find a counterexample for each candidate. Runs as a job."""
    app = _current()
    request = oracle or OracleRequest()
    job_dir = app.store.new_job("reduce")
    return await _jobs().start(
        job_dir, "reduce", lambda job: reduce_impl(app, job, input, command, request, reducer, jobs),
        budget_s=budget_s, wait_s=wait_s,
    )


@mcp.tool()
async def from_clang_crash(
    script: Annotated[str | None, Field(description="The run script (.sh) that clang printed after it crashed.")] = None,
    stderr: Annotated[str | None, Field(description="Instead of script: clang's crash output, which names the script.")] = None,
    source: Annotated[str | None, Field(description="The preprocessed source clang printed. Default: the file the script names, next to it.")] = None,
    toolchain: Annotated[str | None, Field(description="Run the command with this toolchain's clang instead of the one the script names.")] = None,
    reduce: Annotated[bool, Field(description="Also start a job that reduces the crash, as reported in reducer.")] = False,
    reducer: Literal["auto", "llvm-reduce", "cvise"] = "auto",
    timeout_s: Annotated[float, Field(gt=0, le=3600)] = 120,
    budget_s: Annotated[float, Field(gt=0, le=24 * 3600)] = 1800,
    jobs: Annotated[int | None, Field(ge=1, le=64, description="Reducer worker count.")] = None,
    wait_s: Annotated[float, Field(ge=0, le=MAX_WAIT_S)] = 30,
) -> ClangCrashOutput:
    """Rerun the -cc1 command from a clang crash report and return its signature, and whether the crash is in the
    frontend or in LLVM. With reduce, starts a job: llvm-reduce on IR emitted with -disable-llvm-passes when that IR
    crashes the same way, else cvise on the source."""
    app = _current()
    started = anyio.current_time()
    out, plan, problem = await inspect_clang_crash(app, script, source, stderr, toolchain, reducer, timeout_s)
    if reduce:
        if plan is None:
            assert problem is not None
            raise problem
        job_dir = app.store.new_job("reduce")
        wait = max(0.0, min(wait_s, MAX_WAIT_S - (anyio.current_time() - started)))
        out.job = await _jobs().start(job_dir, "reduce", lambda job: reduce_crash(app, job, plan, jobs),
                                      budget_s=budget_s, wait_s=wait)
    return out


@mcp.tool()
async def bisect(
    toolchain: Annotated[str, Field(description="Toolchain name from doctor. It needs a Ninja build dir inside a git checkout.")],
    good: Annotated[str, Field(description="A commit without the bug.")],
    bad: Annotated[str, Field(description="A commit with the bug.")],
    command: Annotated[list[str], Field(description="argv with {input}. argv[0] is a tool name like opt, run from the build's bin dir.")],
    input: Annotated[str, Field(description="Path substituted for {input}. It is copied first, so checkouts do not change it.")],
    oracle: Annotated[BisectOracle | None, Field(description="How to tell bad from good. Default: the same crash signature as at bad.")] = None,
    find: Annotated[Literal["regression", "fix"], Field(description="regression: good is older than bad. fix: bad is older than good.")] = "regression",
    targets: Annotated[list[str] | None, Field(description="ninja targets. Default: argv[0].")] = None,
    max_build_s: Annotated[float, Field(gt=0, le=24 * 3600)] = 1800,
    max_steps: Annotated[int, Field(ge=1, le=100)] = 20,
    budget_s: Annotated[float, Field(gt=0, le=72 * 3600)] = 10800,
    restore_build: Annotated[bool, Field(description="Rebuild the targets at the original HEAD at the end.")] = True,
    wait_s: Annotated[float, Field(ge=0, le=MAX_WAIT_S)] = 50,
) -> JobStatus:
    """Find the first bad (or, with find=fix, first good) commit by building and testing each step. Runs as a job.

    Refuses a dirty tree or a bisect, rebase or merge in progress. HEAD and the branch are restored at the end,
    also on cancel."""
    app = _current()
    job_dir = app.store.new_job("bisect")
    return await _jobs().start(
        job_dir, "bisect",
        lambda job: bisect_impl(app, job, toolchain=toolchain, good=good, bad=bad, command=command, input=input,
                                oracle=oracle or BisectOracle(), find=find, targets=targets, max_build_s=max_build_s,
                                max_steps=max_steps, restore_build=restore_build),
        budget_s=budget_s, wait_s=wait_s,
    )


@mcp.tool()
async def find_duplicates(
    signature_id: Annotated[str | None, Field(description="A sig:<8 hex> id from a run or reduce result.")] = None,
    stderr_handle: Annotated[str | None, Field(description="An art:<job>/<name> handle of a crash's stderr.")] = None,
    text: Annotated[str | None, Field(description="Crash output or an error message, pasted as text.")] = None,
    repo: Annotated[str | None, Field(description="owner/name. Default: llvm/circt for CIRCT tools, else llvm/llvm-project.")] = None,
    limit: Annotated[int, Field(ge=1, le=20)] = 5,
    include_closed: bool = True,
) -> FindDuplicatesOutput:
    """Search GitHub issues (read-only) for reports of the same crash and rank them. Pass one of signature_id, stderr_handle or text."""
    return await find_duplicates_impl(_current(), signature_id, stderr_handle, text, repo, limit, include_closed)


@mcp.tool()
async def job_status(job_id: str, wait_s: Annotated[float, Field(ge=0, le=MAX_WAIT_S)] = 0) -> JobStatus:
    """Return a job's state, waiting up to wait_s for it to finish."""
    return await _jobs().wait(job_id, wait_s)


@mcp.tool()
async def job_cancel(job_id: str) -> JobStatus:
    """Cancel a job. Returns after its processes are gone."""
    return await _jobs().cancel(job_id)


def serve() -> None:
    """Serve MCP over stdin and stdout until the client closes them."""
    if sys.stdin.isatty():
        print("irsmith: serving MCP on stdin and stdout. MCP clients start it this way. "
              "Run irsmith --help for the commands.", file=sys.stderr)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        mcp.run("stdio")
    except KeyboardInterrupt:
        pass
    finally:
        if _app and _app.registry:
            _app.registry.kill_all()
