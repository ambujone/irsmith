"""The `prove` tool: check with Alive2 that a transformation is correct."""

from __future__ import annotations

from collections import Counter

from ..app import App, existing_file
from ..config import INSTALL_HINTS
from ..errors import IrsmithError
from ..models import Counterexample, ProveCounts, ProveOutput, ProveVerdict
from ..pipeline.run import run_in_job
from ..store import strip_ansi
from .alive import parse

MAX_TAIL = 12


def _tail(*texts: str) -> list[str]:
    lines = [line for text in texts for line in strip_ansi(text).splitlines() if line.strip()]
    return lines[-MAX_TAIL:]


async def prove(app: App, source: str, target: str | None, pipeline: str | None, toolchain: str | None,
                functions: list[str], timeout_s: float, smt_timeout_ms: int, smt_memory_mb: int) -> ProveOutput:
    if app.config.alive_tv is None:
        raise IrsmithError("optional_tool_missing", "alive-tv is not configured", hint=INSTALL_HINTS["alive_tv"])
    if target and pipeline:
        raise IrsmithError("invalid_argument", "pass target or pipeline, not both")
    src = existing_file(source)
    files = [str(src)]
    if target:
        files.append(str(existing_file(target)))
    elif not pipeline and "@tgt" not in src.read_text(errors="replace"):
        raise IrsmithError("invalid_argument", "pass target or pipeline, or a source with src and tgt functions")
    job = app.store.new_job("prove")
    artifacts = {}
    if pipeline:
        chain, opt = app.config.resolve("opt", toolchain, src)
        transformed = job.file("target.ll")
        out, _ = await run_in_job(app, job, [str(opt), f"-passes={pipeline}", "-S", str(src), "-o", str(transformed)],
                                  chain, "opt", timeout_s, name="opt")
        if out.exit_code != 0:
            job.finish()
            return ProveOutput(verdict="error", reason="opt failed, so there is no target to check",
                               functions=ProveCounts(correct=0, incorrect=0, unknown=0, error=0), crash=out.signature,
                               duration_s=out.duration_s, output_tail=out.stderr_excerpt, artifacts=out.artifacts)
        files.append(str(transformed))
        artifacts["target"] = job.handle(transformed.name)

    argv = [str(app.config.alive_tv), *files, f"--smt-to={smt_timeout_ms}", f"--smt-max-mem={smt_memory_mb}",
            *(f"--func={name}" for name in functions)]
    async with app.light:
        result = await app.run_tool(job, argv, toolchain=None, name="alive-tv", timeout_s=timeout_s)
    stdout = result.stdout.read_text(errors="replace")
    stderr = result.stderr.read_text(errors="replace")
    job.finish()

    results = parse(stdout)
    counts = Counter(r.verdict for r in results)
    first = next((r for r in results if r.verdict == "incorrect"), None) or \
        next((r for r in results if r.verdict != "correct"), None)
    reason = first.reason if first else None
    verdict: ProveVerdict
    if counts["incorrect"]:
        verdict = "incorrect"
    elif result.timed_out or result.oom_killed or counts["unknown"]:
        verdict = "unknown"
        if result.timed_out:
            reason = f"alive-tv did not finish within {timeout_s:g} s"
        elif result.oom_killed:
            reason = f"alive-tv went over the {app.config.limits.memory_mb} MB memory limit"
    elif counts["error"] or result.exit_code != 0 or not results:
        verdict = "error"
        if not first:
            lines = _tail(stderr) if result.signal else _tail(stdout) or _tail(stderr)
            reason = "no functions were compared" if result.exit_code == 0 else lines[-1] if lines else \
                f"alive-tv ended with exit {result.exit_code}, signal {result.signal}"
    else:
        verdict = "correct"
    example = None
    if first and first.verdict == "incorrect":
        example = Counterexample(inputs=first.inputs, source_value=first.source_value,
                                 target_value=first.target_value)
    return ProveOutput(
        verdict=verdict,
        function=first.name if first else None,
        reason=reason,
        counterexample=example,
        functions=ProveCounts(**{v: counts[v] for v in ("correct", "incorrect", "unknown", "error")}),
        duration_s=result.duration_s,
        output_tail=[] if verdict == "correct" else _tail(stdout, stderr),
        artifacts=artifacts | {"output": job.handle("alive-tv.stdout"), "stderr": job.handle("alive-tv.stderr")},
    )
