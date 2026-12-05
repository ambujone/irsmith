"""The `run` tool: one supervised compiler invocation with a crash signature."""

from __future__ import annotations

import signal as signals

from ..app import App, existing_file, refuse_plugins, substitute
from ..config import Toolchain
from ..models import RunOutput, Signature
from ..signature.parse import parse_crash
from ..signature.report import CrashReport
from ..store import JobDir, strip_ansi

MAX_EXCERPT = 8
_NOISE = ("PLEASE submit a bug report", "Stack dump without symbol names")


def stderr_excerpt(stderr: str) -> list[str]:
    """The lines before the stack dump, which carry the message, or the last lines otherwise."""
    lines = [line for line in strip_ansi(stderr).splitlines() if line.strip()]
    if "Stack dump:" in lines:
        head = [line for line in lines[: lines.index("Stack dump:")] if not line.startswith(_NOISE)]
        lines = head or lines
    return lines[-MAX_EXCERPT:]


async def run_command(app: App, command: list[str], input: str | None, toolchain: str | None, timeout_s: float) -> RunOutput:
    input_path = existing_file(input) if input else None
    chain, exe = app.config.resolve(command[0], toolchain, input_path)
    refuse_plugins(app.config, command[1:])
    job = app.store.new_job("run")
    values = {"out": str(job.file("out")), "tmp": str(job.tmp)}
    if input_path:
        values["input"] = str(input_path)
    argv = [str(exe), *substitute(command[1:], values)]
    out, _ = await run_in_job(app, job, argv, chain, command[0], timeout_s)
    job.finish()
    return out


async def run_in_job(app: App, job: JobDir, argv: list[str], chain: Toolchain | None, tool: str, timeout_s: float,
                     name: str = "run", remember: bool = True) -> tuple[RunOutput, CrashReport]:
    """Run argv in `job` and classify how it ended. With `remember`, find_duplicates can look the signature up."""
    async with app.light:
        result = await app.run_tool(job, argv, toolchain=chain, name=name, timeout_s=timeout_s)
    stderr = result.stderr.read_text(errors="replace")
    report = parse_crash(stderr, result.exit_code, result.signal)
    if result.timed_out or result.oom_killed:
        report = report._replace(kind="timeout" if result.timed_out else "oom")
    artifacts = {"stdout": job.handle(f"{name}.stdout"), "stderr": job.handle(f"{name}.stderr")}
    if job.file("out").exists():
        artifacts["out"] = job.handle("out")
    signature = None if report.kind == "clean" else Signature.from_report(report)
    if signature and remember:
        app.store.remember_signature(signature, tool=tool, github_repo=chain.github_repo if chain else None,
                                     stderr=artifacts["stderr"])
    out = RunOutput(
        exit_code=result.exit_code,
        signal=signals.Signals(result.signal).name if result.signal else None,
        timed_out=result.timed_out,
        oom_killed=result.oom_killed,
        duration_s=result.duration_s,
        peak_rss_mb=result.peak_rss_mb,
        signature=signature,
        stderr_excerpt=stderr_excerpt(stderr),
        output_truncated=result.truncated,
        artifacts=artifacts,
    )
    return out, report
