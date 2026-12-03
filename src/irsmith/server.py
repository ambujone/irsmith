"""MCP tool registration. The tools themselves live in their own modules."""

from __future__ import annotations

import signal
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

import anyio
from mcp.server.mcpserver import MCPServer
from pydantic import Field

from . import config as config_module
from .app import App
from .models import DiffPassesOutput, DoctorOutput, ReadArtifactOutput, RunOutput
from .pipeline.passes import diff_passes as diff_passes_impl
from .pipeline.run import run_command
from .proc import GroupRegistry, reap_orphans
from .store import Store

INSTRUCTIONS = """\
Tools for debugging compilers built on LLVM, MLIR and CIRCT, run against the user's local builds.
Start with doctor to see which toolchains and tools are available. Use run to reproduce a crash and get its
signature, and diff_passes to see which pass changed the IR and how. Large outputs come back as handles
(art:<job>/<name>); read them with read_artifact. Commands are argv arrays whose first element is a tool name
such as opt or circt-opt. Placeholders: {input}, {out}, {tmp}."""

_app: App | None = None


def _current() -> App:
    assert _app is not None, "server lifespan has not started"
    return _app


@asynccontextmanager
async def lifespan(_: MCPServer) -> AsyncIterator[None]:
    global _app
    config = config_module.load_config()
    store = Store(config.state_dir)
    procs = config.state_dir / "procs"
    await reap_orphans(procs)
    registry = await GroupRegistry.create(procs)
    _app = App(config=config, store=store, registry=registry, light=anyio.Semaphore(4))
    try:
        yield
    finally:
        registry.kill_all()
        registry.path.unlink(missing_ok=True)


mcp = MCPServer("irsmith", instructions=INSTRUCTIONS, lifespan=lifespan)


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
    max_tokens: Annotated[int, Field(ge=200, le=20000)] = 2000,
    context: Annotated[int, Field(ge=0, le=20)] = 2,
) -> DiffPassesOutput:
    """Run a pipeline and show, pass by pass, which passes changed the IR, as unified diff hunks."""
    return await diff_passes_impl(_current(), input, pipeline, tool, toolchain, function, extra_args or [], max_tokens, context)


def main() -> None:
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        mcp.run("stdio")
    except KeyboardInterrupt:
        pass
    finally:
        if _app and _app.registry:
            _app.registry.kill_all()
