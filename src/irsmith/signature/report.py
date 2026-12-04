"""The crash report type, free of pydantic so the reducer's oracle can load it cheaply."""

from __future__ import annotations

from typing import Literal, NamedTuple

CrashKind = Literal[
    "assertion",
    "unreachable",
    "fatal_error",
    "signal",
    "verifier_error",
    "mlir_diagnostic",
    "parse_error",
    "error_exit",
    "timeout",
    "oom",
    "clean",
]
MatchMode = Literal["strict", "default", "loose"]


class CrashReport(NamedTuple):
    """What a tool's stderr and exit status say about how it failed."""

    kind: CrashKind
    message: str | None = None
    where: str | None = None  # source file basename of the assertion or unreachable
    line: int | None = None
    pass_name: str | None = None
    function: str | None = None
    frames: tuple[str, ...] = ()
    exit_code: int | None = None
    signal: str | None = None
