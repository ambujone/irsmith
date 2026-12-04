"""The `diff_passes` tool: which passes changed the IR, and how."""

from __future__ import annotations

from ..app import App, existing_file
from ..models import DiffPassesOutput, Signature
from ..errors import IrsmithError
from ..signature.parse import crash_output_start, parse_crash
from ..signature.report import CrashReport
from .diff import pass_changes
from .dumps import parse_llvm, parse_mlir

_MLIR_TOOLS = ("mlir-opt", "circt-opt")
_CRASHES = ("assertion", "unreachable", "fatal_error", "signal")


async def diff_passes(app: App, input: str, pipeline: str, tool: str, toolchain: str | None, function: str | None,
                      extra_args: list[str], max_tokens: int, context: int) -> DiffPassesOutput:
    path = existing_file(input)
    chain, exe = app.config.resolve(tool, toolchain, path)
    is_mlir = tool in _MLIR_TOOLS or (chain is not None and tool.endswith("-opt") and tool != "opt")
    job = app.store.new_job("diff")
    notes: list[str] = []
    crash: CrashReport | None = None

    async def step(name: str, argv: list[str], keep_crash: bool = False) -> str:
        nonlocal crash
        result = await app.run_tool(job, [str(exe), *argv], toolchain=chain, name=name)
        stderr = result.stderr.read_text(errors="replace")
        if result.exit_code != 0:
            report = parse_crash(stderr, result.exit_code, result.signal)
            if keep_crash and report.kind in _CRASHES and not (result.timed_out or result.oom_killed):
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
        start = normalized.read_text()
        dumps = parse_mlir(output)
        passes_run = None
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
        start, dumps = parse_llvm(output)
        passes_run = len(dumps)
    job.file("dumps.txt").write_text(output)
    changes, omitted, truncated = pass_changes(start, dumps, context=context, max_tokens=max_tokens)
    signature = None
    if crash:
        signature = Signature.from_report(crash)
        app.store.remember_signature(signature, tool=tool, github_repo=chain.github_repo if chain else None,
                                     stderr=job.handle("dumps.stderr"))
        note = f"{tool} crashed ({crash.kind}) before the pipeline finished, so only passes that finished are shown."
        if not is_mlir and dumps:
            note += f" The last one was {dumps[-1].pass_name} on {dumps[-1].scope}."
        notes.append(note)
    job.finish()
    return DiffPassesOutput(
        passes_run=passes_run,
        passes_changed=len(changes),
        changes=changes,
        omitted_hunks=omitted,
        truncated=truncated,
        crash=signature,
        notes=notes,
        artifacts={"dumps": job.handle("dumps.txt")},
    )
