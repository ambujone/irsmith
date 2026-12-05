"""Tool inputs, outputs and error codes shared by every module."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .signature.normalize import signature_key
from .signature.report import CrashKind, CrashReport, MatchMode

ErrorCode = Literal[
    "invalid_argument",
    "not_found",
    "tool_not_found",
    "optional_tool_missing",
    "not_reproducible",
    "unsupported_input",
    "dirty_tree",
    "bisect_in_progress",
    "timeout",
    "oom",
    "disk_quota",
    "ir_parse_mismatch",
    "rate_limited",
    "network_error",
    "internal",
]


class ErrorInfo(BaseModel):
    code: ErrorCode
    message: str
    hint: str | None = None


class Model(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)


# Crash signatures

class Signature(Model):
    id: str = Field(description="Stable key of the crash in default match mode, as sig:<8 hex>.")
    kind: CrashKind
    message: str | None = None
    where: str | None = None
    line: int | None = None
    pass_name: str | None = Field(None, alias="pass")
    function: str | None = None
    top_frames: list[str] = []
    signal: str | None = None

    @classmethod
    def from_report(cls, r: CrashReport) -> Signature:
        return cls(id=f"sig:{signature_key(r)}", kind=r.kind, message=r.message, where=r.where, line=r.line,
                   pass_name=r.pass_name, function=r.function, top_frames=list(r.frames[:3]), signal=r.signal)


# doctor


class ToolchainInfo(Model):
    name: str
    kind: Literal["llvm", "circt", "mlir"]
    bin: str
    source_dir: str | None = None
    version: str | None = None
    git_rev: str | None = None
    assertions: bool | None = None
    generator: str | None = None
    tools: list[str]


class OptionalTool(Model):
    found: bool
    path: str | None = None
    install_hint: str | None = None


class StateDirInfo(Model):
    path: str
    bytes: int
    jobs: int


class DoctorOutput(Model):
    config_file: str | None
    toolchains: list[ToolchainInfo]
    optional: dict[str, OptionalTool]
    state_dir: StateDirInfo
    warnings: list[str]


# run


class RunOutput(Model):
    exit_code: int | None
    signal: str | None
    timed_out: bool
    oom_killed: bool
    duration_s: float
    peak_rss_mb: float | None = Field(description="Sampled about once a second; null when the run ended first.")
    signature: Signature | None = None
    stderr_excerpt: list[str]
    output_truncated: bool
    artifacts: dict[str, str]


# read_artifact


class ReadArtifactOutput(Model):
    lines: list[str]
    next_offset: int | None = None
    total_lines: int
    truncated: bool


# jobs

JobState = Literal["running", "succeeded", "failed", "cancelled", "timed_out"]


class Progress(Model):
    phase: str
    fraction: float | None = None
    message: str | None = None


class JobStatus(Model):
    job_id: str
    kind: str
    state: JobState
    progress: Progress
    elapsed_s: float
    result: dict | None = None
    error: ErrorInfo | None = None
    next: list[str] = []


# reduce

OracleKind = Literal["crash", "alive2", "custom"]


class OracleRequest(Model):
    kind: OracleKind = "crash"
    match: MatchMode = "default"
    custom_command: list[str] | None = Field(
        None, description="For kind=custom: argv whose exit 0 means interesting. Use {input} for the candidate."
    )


class FileSize(Model):
    lines: int
    bytes: int


class Verification(Model):
    reproduces: bool
    signal: str | None
    runs: int


class ReduceResult(Model):
    reducer: str
    toolchain: str | None
    signature: Signature | None
    original: FileSize
    reduced: FileSize
    tests_run: int
    rejected_other_signature: int
    reproducer: str | None = Field(description="The reduced file, inline when it has 60 lines or fewer.")
    verify: Verification
    artifacts: dict[str, str]
    paths: dict[str, str]


# diff_passes


class PassChange(Model):
    idx: int = Field(description="Position of the pass in the order passes ran.")
    pass_name: str = Field(alias="pass")
    scope: str | None
    added: int
    removed: int
    hunk: str | None = None


class DiffPassesOutput(Model):
    passes_run: int | None = Field(description="Null when unknown: MLIR does not report unchanged passes, and output "
                                               "past the output cap is lost.")
    passes_changed: int
    changes: list[PassChange]
    omitted_hunks: int = Field(description="Changed passes whose hunk is not shown, listed or not.")
    omitted_changes: int = Field(description="Changed passes left out of changes to fit max_tokens.")
    omitted_by_pass: dict[str, int] = Field({}, description="How often each pass in omitted_changes changed the IR, "
                                                            "most often first. Rare passes may be missing.")
    truncated: bool = Field(description="True when anything was left out. notes say what and how to see it.")
    crash: Signature | None = Field(
        None, description="Set when the tool crashed partway. changes then cover the passes that finished before it."
    )
    notes: list[str] = []
    artifacts: dict[str, str]
    paths: dict[str, str] = {}


# prove

ProveVerdict = Literal["correct", "incorrect", "unknown", "error"]


class Counterexample(Model):
    inputs: list[str] = Field(description="Input values that show the bug, as alive-tv prints them.")
    source_value: str | None = Field(None, description="What the source returns, or the line where it triggered UB "
                                                       "or a call did not return.")
    target_value: str | None = Field(None, description="The same for the target.")


class ProveCounts(Model):
    correct: int
    incorrect: int
    unknown: int
    error: int


class ProveOutput(Model):
    verdict: ProveVerdict = Field(
        description="correct: every function that was compared verified. incorrect: alive-tv found a counterexample. "
                    "unknown: it could not decide, for example on an SMT timeout. error: it could not check, for "
                    "example on IR that Alive2 does not support.")
    function: str | None = Field(None, description="The first function that did not verify.")
    reason: str | None = Field(None, description="alive-tv's error, such as Value mismatch, or why nothing was checked.")
    counterexample: Counterexample | None = None
    functions: ProveCounts = Field(description="How many functions got each verdict.")
    crash: Signature | None = Field(None, description="Set when opt failed to make the target. Nothing was checked.")
    duration_s: float
    output_tail: list[str] = Field(description="The last lines of alive-tv's output, unless the verdict is correct.")
    artifacts: dict[str, str]


# find_duplicates


class DuplicateCandidate(Model):
    number: int
    title: str
    state: Literal["open", "closed"]
    url: str
    score: float = Field(description="0 to 1. Higher means more likely the same crash.")
    matched: list[str] = Field(description="What matched: message, pass, frame:<name>, title, closed.")
    created: str | None = None
    closed: str | None = None


class FindDuplicatesOutput(Model):
    repo: str
    candidates: list[DuplicateCandidate]
    queries: list[str]
    source: Literal["gh", "api"]
    cached: bool = Field(description="True when every query was answered from the 24 h cache.")


# bisect

BisectOracleKind = Literal["crash", "custom", "exit_nonzero"]


class BisectOracle(Model):
    kind: BisectOracleKind = "crash"
    match: MatchMode = "default"
    custom_command: list[str] | None = Field(
        None, description="For kind=custom: argv whose exit 0 means the bug is present. Use {input} for the input."
    )


class CommitInfo(Model):
    sha: str
    subject: str
    author: str
    date: str


class BisectStep(Model):
    sha: str
    build_s: float | None
    outcome: Literal["bad", "good", "skip"] = Field(description="bad: the bug is present. good: it is not.")
    reason: str | None = Field(None, description="Why a step was skipped, such as build_failed or timeout.")


class BisectResult(Model):
    find: Literal["regression", "fix"]
    first_bad: CommitInfo | None = Field(None, description="find=regression: the first commit with the bug.")
    first_good: CommitInfo | None = Field(None, description="find=fix: the first commit without the bug.")
    candidates: list[str] = Field([], description="When skipped commits hide the answer, the commits it could be.")
    signature: Signature | None = None
    estimated_steps: int
    steps: list[BisectStep]
    skipped: list[str]
    head: str = Field(description="The branch, or the commit when HEAD was detached, that the bisect started from.")
    restored_head: bool
    build_dir_rebuilt: bool
    notes: list[str] = []
    artifacts: dict[str, str]
    paths: dict[str, str] = {}


# from_clang_crash

ClangStage = Literal["frontend", "backend", "unknown"]


class ClangCrashOutput(Model):
    clang: str = Field(description="The clang that ran the -cc1 command.")
    toolchain: str | None
    clang_version: str | None = Field(None, description="From the run script's header.")
    source: str
    crashed: bool = Field(description="False when the -cc1 command did not crash with this clang.")
    run: RunOutput
    stage: ClangStage | None = Field(
        None, description="frontend: before LLVM passes run (parsing, Sema, IR generation). backend: in the "
                          "optimizer or code generator.")
    stage_evidence: str | None = None
    ir_reproduces: bool | None = Field(
        None, description="Whether IR emitted with -emit-llvm -disable-llvm-passes crashes the same way when compiled "
                          "with the same flags and -x ir. Null when not tried.")
    reducer: Literal["llvm-reduce", "cvise"] | None = Field(
        None, description="The reducer that fits: llvm-reduce on the IR, or cvise on the source.")
    job: JobStatus | None = Field(None, description="The reduce job, when reduce = true.")
    notes: list[str] = []
    artifacts: dict[str, str]
    paths: dict[str, str] = {}
