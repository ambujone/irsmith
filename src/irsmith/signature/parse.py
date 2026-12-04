"""Read a crash out of a compiler's stderr and exit status."""

from __future__ import annotations

import re
import signal as signals

from . import exited_cleanly
from .normalize import clean_frame, is_runtime_frame
from .report import CrashReport

_GLIBC_ASSERT = re.compile(r"^(?:\S+: )?(?P<file>[^:\s][^:]*):(?P<line>\d+): .*?: Assertion `(?P<msg>.*)' failed\.$", re.M)
_DARWIN_ASSERT = re.compile(
    r"^Assertion failed: \((?P<msg>.*)\), function .*?, file (?P<file>.*?), line (?P<line>\d+)\.$", re.M
)
_UNREACHABLE = re.compile(r"^(?:(?P<msg>.*)\n)?UNREACHABLE executed(?: at (?P<file>.*?):(?P<line>\d+))?!$", re.M)
# clang -cc1 reports LLVM fatal errors as a diagnostic and exits with 70.
_FATAL = re.compile(r"^(?:LLVM ERROR|(?:\S+: )?fatal error: error in backend): (?P<msg>.*)$", re.M)
_BROKEN = re.compile(r"input module is broken!|Broken module found|Broken function found")
_DIAG = re.compile(r"^(?:\S+: )?(?P<loc>\S+?:\d+:\d+): error: (?P<msg>.*)$", re.M)
_MLIR_OP = re.compile(r"'[\w.$]+' op ")

_CRASH_BANNER = re.compile(r"^(?:PLEASE submit a bug report|Stack dump:)", re.M)

_NPM_PASS = re.compile(r'^\s*\d+\.\s+Running pass "(?P<pass>[^"]+)" on (?P<unit>[a-z ]+?) "(?P<name>[^"]*)"', re.M)
_LEGACY_PASS = re.compile(r"^\s*\d+\.\s+Running pass '(?P<pass>[^']+)' on (?P<unit>[a-z ]+?) '(?P<name>[^']*)'", re.M)

# Linux: "#3 0x000055d4c0b1c3f8 llvm::foo(int) (/usr/bin/opt+0x2a3f3f8)"
_LINUX_FRAME = re.compile(r"^\s*#\d+ 0x[0-9a-fA-F]+ ?(?P<sym>.*)$")
# macOS: "6  opt   0x000000010675717c llvm::foo(int) + 0"
_DARWIN_FRAME = re.compile(r"^\s*\d+\s+(?P<module>\S+)\s+0x[0-9a-fA-F]+ (?P<sym>.*)$")
# dladdr names the nearest exported symbol, so a frame inside libc can show up as "err".
_DARWIN_SYSTEM = re.compile(r"^(libsystem_\w+|libc\+\+(abi)?|libdyld)\.dylib$|^dyld$")


def _first_verifier_line(stderr: str) -> str | None:
    for line in stderr.splitlines():
        line = line.strip()
        if line and not _BROKEN.search(line) and not line.startswith(("PLEASE", "Stack dump", "0.", "LLVM ERROR")):
            return line
    return None


def _frames(stderr: str) -> tuple[str, ...]:
    frames = []
    for line in stderr.splitlines():
        if m := _LINUX_FRAME.match(line):
            sym = clean_frame(m["sym"])
        elif (m := _DARWIN_FRAME.match(line)) and not _DARWIN_SYSTEM.match(m["module"]):
            sym = clean_frame(m["sym"])
        else:
            continue
        if sym and not is_runtime_frame(sym):
            frames.append(sym)
    return tuple(frames)


def _pass(stderr: str, frames: tuple[str, ...]) -> tuple[str | None, str | None]:
    found = _NPM_PASS.findall(stderr) or _LEGACY_PASS.findall(stderr)
    if found:
        name, unit, target = found[-1]
        function = target.lstrip("@") if unit in ("function", "machine function") else None
        return re.split(r"[<(]", name, maxsplit=1)[0], function
    for frame in frames:
        if m := re.search(r"(\w+)::runOnOperation$", frame):
            return m.group(1), None
    return None, None


def _signal_name(sig: int | None) -> str | None:
    if sig is None:
        return None
    try:
        return signals.Signals(sig).name
    except ValueError:
        return str(sig)


def parse_crash(stderr: str, exit_code: int | None, signal: int | None) -> CrashReport:
    """Classify a finished run. `signal` is set when the process was killed by one."""
    sig = _signal_name(signal)
    if exited_cleanly(exit_code, signal):
        return CrashReport(kind="clean", exit_code=0)

    frames = _frames(stderr)
    pass_name, function = _pass(stderr, frames)
    fields = dict(exit_code=exit_code, signal=sig, frames=frames, pass_name=pass_name, function=function)

    if m := _GLIBC_ASSERT.search(stderr) or _DARWIN_ASSERT.search(stderr):
        return CrashReport(kind="assertion", message=m["msg"], where=m["file"].rsplit("/", 1)[-1], line=int(m["line"]), **fields)
    if m := _UNREACHABLE.search(stderr):
        where = m["file"].rsplit("/", 1)[-1] if m["file"] else None
        return CrashReport(kind="unreachable", message=m["msg"], where=where, line=int(m["line"]) if m["line"] else None, **fields)
    if _BROKEN.search(stderr):
        return CrashReport(kind="verifier_error", message=_first_verifier_line(stderr), **fields)
    if m := _FATAL.search(stderr):
        return CrashReport(kind="fatal_error", message=m["msg"].strip(), **fields)
    if sig is None and (m := _DIAG.search(stderr)):
        kind = "mlir_diagnostic" if _MLIR_OP.search(m["msg"]) else "parse_error"
        return CrashReport(kind=kind, message=m["msg"].strip(), **fields)
    if sig is not None or "Stack dump:" in stderr:
        return CrashReport(kind="signal", **fields)
    return CrashReport(kind="error_exit", message=_last_line(stderr), **fields)


def crash_output_start(stderr: str) -> int:
    """Offset of the first line of crash output in `stderr`, or its length when there is none."""
    found = (r.search(stderr) for r in (_GLIBC_ASSERT, _DARWIN_ASSERT, _UNREACHABLE, _FATAL, _CRASH_BANNER))
    return min((m.start() for m in found if m), default=len(stderr))


def _last_line(stderr: str) -> str | None:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    return lines[-1] if lines else None
