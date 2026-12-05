"""The `diff_passes` tool: which passes changed the IR, and how."""

from __future__ import annotations

import anyio

from ..app import App, existing_file, refuse_plugins
from ..models import DiffPassesOutput, Signature
from ..errors import IrsmithError
from ..signature.parse import crash_output_start, parse_crash
from ..signature.report import CrashReport
from ..store import MiB
from .diff import CHARS_PER_TOKEN, pass_changes
from .dumps import Dump, parse_llvm, parse_mlir

_MLIR_TOOLS = ("mlir-opt", "circt-opt")
_CRASHES = ("assertion", "unreachable", "fatal_error", "signal")
_OMISSION_NOTE = 500


async def diff_passes(app: App, input: str, pipeline: str, tool: str, toolchain: str | None, function: str | None,
                      extra_args: list[str], max_tokens: int, context: int, timeout_s: float) -> DiffPassesOutput:
    path = existing_file(input)
    chain, exe = app.config.resolve(tool, toolchain, path)
    refuse_plugins(app.config, extra_args)
    is_mlir = tool in _MLIR_TOOLS or (chain is not None and tool.endswith("-opt") and tool != "opt")
    job = app.store.new_job("diff")
    notes: list[str] = []
    crash: CrashReport | None = None
    cut = False

    async def step(name: str, argv: list[str], keep_crash: bool = False) -> str:
        nonlocal crash, cut
        result = await app.run_tool(job, [str(exe), *argv], toolchain=chain, name=name, timeout_s=timeout_s)
        hint = f"pass function or a shorter pipeline. Partial output in {job.handle(name + '.stderr')}"
        if result.timed_out:
            raise IrsmithError("timeout", f"{tool} did not finish the {name} step within {timeout_s:g} s",
                               hint=f"raise timeout_s, or {hint}")
        if result.oom_killed:
            raise IrsmithError("oom", f"{tool} used more than {app.config.limits.memory_mb} MiB in the {name} step",
                               hint=f"raise [limits] memory_mb, or {hint}")
        cut |= result.truncated
        stderr = await anyio.to_thread.run_sync(lambda: result.stderr.read_text(errors="replace"))
        if result.exit_code != 0:
            report = await anyio.to_thread.run_sync(parse_crash, stderr, result.exit_code, result.signal)
            if keep_crash and report.kind in _CRASHES:
                crash = report
                return stderr[:crash_output_start(stderr)]
            last = stderr.strip().splitlines()[-1:] or ["no stderr"]
            raise IrsmithError("invalid_argument", f"{tool} failed in the {name} step: {last[0]}",
                               hint=f"full stderr in {job.handle(name + '.stderr')}")
        return stderr

    if is_mlir:
        normalized = job.file("input.mlir")
        await step("normalize", [str(path), "-o", str(normalized)])
        anchored = pipeline if "(" in pipeline else f"builtin.module({pipeline})"
        output = await step("dumps", [str(normalized), f"--pass-pipeline={anchored}", "--mlir-print-ir-after-all",
                                      "--mlir-print-ir-after-change", "--mlir-print-ir-module-scope",
                                      "--mlir-disable-threading", *extra_args, "-o", "/dev/null"], keep_crash=True)
        notes.append("MLIR prints only passes that changed the IR, so passes_run is unknown")
    else:
        source = path
        if path.suffix == ".ll":
            source = job.file("input.ll")
            await step("instnamer", ["-passes=instnamer", "-S", str(path), "-o", str(source)])
            notes.append("unnamed values were named with instnamer first, so names differ from the input")
        filters = [f"-filter-print-funcs={function}"] if function else []
        output = await step("dumps", [f"-passes={pipeline}", "-print-changed", "-print-module-scope", *filters,
                                      *extra_args, "-disable-output", str(source)], keep_crash=True)

    def parse() -> tuple[str, list[Dump]]:
        job.file("dumps.txt").write_text(output)
        if is_mlir:
            return normalized.read_text(), parse_mlir(output)
        return parse_llvm(output)

    start, dumps = await anyio.to_thread.run_sync(parse)
    passes_run = None if is_mlir or cut else len(dumps)
    if cut:
        dumps = dumps[:-1]
        notes.append(f"{tool} printed more than {app.config.limits.output_cap // MiB} MiB of IR, so the output was cut "
                     f"after {len(dumps)} passes and later passes are missing. Pass function or a shorter pipeline.")
    signature = None
    if crash:
        signature = Signature.from_report(crash)
        app.store.remember_signature(signature, tool=tool, github_repo=chain.github_repo if chain else None,
                                     stderr=job.handle("dumps.stderr"))
        note = f"{tool} crashed ({crash.kind}) before the pipeline finished, so only passes that finished are shown."
        if not is_mlir and dumps:
            note += f" The last one was {dumps[-1].pass_name} on {dumps[-1].scope}."
        notes.append(note)
    out = DiffPassesOutput(passes_run=passes_run, passes_changed=0, changes=[], omitted_hunks=0, omitted_changes=0,
                           truncated=cut, crash=signature, notes=notes, artifacts={"dumps": job.handle("dumps.txt")})
    budget = max_tokens * CHARS_PER_TOKEN - len(out.model_dump_json()) - _OMISSION_NOTE
    fit = await anyio.to_thread.run_sync(
        lambda: pass_changes(start, dumps, context=context, budget=budget, latest_first=crash is not None))
    out.changes, out.passes_changed = fit.changes, len(fit.changes) + fit.omitted_changes
    out.omitted_hunks, out.omitted_changes = fit.omitted_hunks, fit.omitted_changes
    out.omitted_by_pass = fit.omitted_by_pass
    if fit.omitted_hunks:
        out.truncated = True
        out.notes.append(_omission_note(out, max_tokens, crash is not None))
    job.finish()
    return out


def _omission_note(out: DiffPassesOutput, max_tokens: int, crashed: bool) -> str:
    parts = []
    if out.omitted_changes:
        which = "the last ones before the crash" if crashed else "the first ones"
        listed = f"{len(out.changes)} of {out.passes_changed} changed passes are listed, {which}." if out.changes \
            else f"None of the {out.passes_changed} changed passes are listed."
        parts.append(listed + (" omitted_by_pass counts the rest by pass." if out.omitted_by_pass else ""))
    if hunkless := out.omitted_hunks - out.omitted_changes:
        parts.append(f"{hunkless} listed {'pass has' if hunkless == 1 else 'passes have'} no hunk.")
    parts.append(f"This keeps the result within max_tokens={max_tokens}. To see more, pass function or a shorter "
                 f"pipeline, or raise max_tokens. read_artifact on {out.artifacts['dumps']} has every dump.")
    return " ".join(parts)
