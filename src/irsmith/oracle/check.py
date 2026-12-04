"""The interestingness test that reducers run thousands of times.

`test.sh` runs `main` in a Python without site packages (`-I -S`), with the
spec written into the script, so a test costs one interpreter start. Most
candidates exit cleanly, so this module loads only builtin modules, and the
crash parser is imported only when the tool fails. The server judges its own
baseline and verification runs with `classify` and `verdict` from here too.
"""

from __future__ import annotations

import os
import select
import sys
import time

# The signal module would import enum, which costs more than a short tool run.
from _signal import SIGKILL, SIGPIPE, SIGXFSZ

from irsmith.limits_exec import limit
from irsmith.signature import exited_cleanly

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from irsmith.signature.report import CrashKind, CrashReport, MatchMode

REJECT: tuple[CrashKind, ...] = ("clean", "parse_error", "verifier_error", "timeout", "oom", "error_exit")
OUTPUT_CAP = 16 * 2**20
POLL_S = 0.5
_PS_ENV = {"LC_ALL": "C", "PATH": "/bin:/usr/bin"}


class Expect:
    def __init__(self, kind: CrashKind, key: str, match: MatchMode):
        self.kind, self.key, self.match = kind, key, match


class Spec:
    """How to run one candidate. It is passed as the last argument, and exit 0 means interesting."""

    def __init__(self, argv: list[str], env: dict[str, str], timeout_s: float, memory_mb: int, log: str,
                 expect: Expect | None = None, reject: tuple[CrashKind, ...] = REJECT):
        self.argv, self.env, self.timeout_s, self.memory_mb, self.log = argv, env, timeout_s, memory_mb, log
        self.expect, self.reject = expect, reject

    @property
    def cpu_s(self) -> int:
        return int(self.timeout_s) + 2

    def fields(self) -> dict:
        return {**vars(self), "expect": vars(self.expect) if self.expect else None, "reject": list(self.reject)}

    @classmethod
    def from_fields(cls, fields: dict) -> Spec:
        expect = fields["expect"]
        return cls(**{**fields, "expect": Expect(**expect) if expect else None, "reject": tuple(fields["reject"])})

    def write_test(self, directory: Path) -> Path:
        """Write `test.sh` with this spec in it, and the same spec to `oracle.json` for people to read."""
        import json
        import shlex

        import irsmith

        (directory / "oracle.json").write_text(json.dumps(self.fields(), indent=1))
        # -I -S leaves site packages off sys.path, so the package's parent directory goes on it by hand.
        root = os.path.dirname(os.path.dirname(os.path.realpath(irsmith.__file__)))
        code = (f"import sys; sys.path.insert(0, {root!r}); from irsmith.oracle.check import main; "
                f"main({self.fields()!r}, sys.argv[1:])")
        script = directory / "test.sh"
        script.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -I -S -c {shlex.quote(code)} "$@"\n')
        script.chmod(0o755)
        return script


def ended_as(exit_code: int | None, signal: int | None, timed_out: bool, oom: bool) -> CrashKind | None:
    """The kind of a run when its exit status alone decides it."""
    if timed_out:
        return "timeout"
    if oom:
        return "oom"
    if exited_cleanly(exit_code, signal):
        return "clean"
    return None


def classify(exit_code: int | None, signal: int | None, timed_out: bool, oom: bool,
             stderr: Callable[[], str]) -> CrashReport:
    from irsmith.signature.parse import parse_crash
    from irsmith.signature.report import CrashReport

    kind = ended_as(exit_code, signal, timed_out, oom)
    if kind in ("timeout", "oom"):
        return CrashReport(kind=kind)
    return parse_crash(stderr(), exit_code, signal)


def verdict(spec: Spec, exit_code: int | None, signal: int | None, timed_out: bool, oom: bool,
            report: Callable[[], CrashReport]) -> str:
    """The outcome the log records. Only "interesting" keeps the candidate.

    `report` gives the run's `classify` result. It is called only when the exit
    status does not decide the outcome, because loading the parser costs more
    than a clean run.
    """
    if spec.expect is None:
        return "interesting" if exit_code == 0 and not timed_out else "rejected"
    if (kind := ended_as(exit_code, signal, timed_out, oom)) in spec.reject:
        return f"rejected:{kind}"
    from irsmith.signature.normalize import signature_key

    r = report()
    if r.kind in spec.reject:
        return f"rejected:{r.kind}"
    if r.kind == spec.expect.kind and signature_key(r, spec.expect.match) == spec.expect.key:
        return "interesting"
    return "other_signature"


def _spawn(argv: list[str], env: dict[str, str], stdout: int, stderr: int) -> int:
    """Start argv in a new process group with stdin from /dev/null. posix_spawn
    avoids the subprocess module, whose import and fork cost more than most tool
    runs. setpgroup works everywhere, while setsid needs a libc that Python's
    Linux builds often lack."""
    actions = [(os.POSIX_SPAWN_OPEN, 0, os.devnull, os.O_RDONLY, 0),
               (os.POSIX_SPAWN_DUP2, stdout, 1), (os.POSIX_SPAWN_DUP2, stderr, 2)]
    return os.posix_spawnp(argv[0], argv, env, file_actions=actions, setpgroup=0, setsigdef=(SIGPIPE, SIGXFSZ))


def _reap(pid: int, block: bool) -> int | None:
    """The exit code, negative for a signal, or None if it is still running."""
    done, status = os.waitpid(pid, 0 if block else os.WNOHANG)
    return os.waitstatus_to_exitcode(status) if done else None


def _kill_group(pgid: int) -> None:
    try:
        os.killpg(pgid, SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _group_rss_kb(pgid: int) -> int:
    ps = "/bin/ps" if os.path.exists("/bin/ps") else "/usr/bin/ps"
    r, w = os.pipe()
    with open(os.devnull, "wb") as null:
        pid = _spawn([ps, "-A", "-o", "pgid=,rss="], _PS_ENV, w, null.fileno())
    os.close(w)
    with open(r, "rb") as f:
        out = f.read()
    _reap(pid, block=True)
    group = str(pgid).encode()
    total = 0
    for line in out.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0] == group:
            total += int(fields[1])
    return total


def run(spec: Spec, candidate: str) -> tuple[int | None, int | None, bool, bool, str]:
    """Run the tool on `candidate` with a wall clock, CPU, memory and stderr cap.

    Returns the exit code, the signal that killed it, whether it timed out or ran
    out of memory, and its stderr. The CPU and core limits are set on this
    process, and the tool inherits them.
    """
    argv = [arg.replace("{input}", candidate) for arg in spec.argv]
    cwd = os.path.join(spec.env["TMPDIR"], f"oracle-{os.getpid()}")
    os.makedirs(cwd, exist_ok=True)
    os.chdir(cwd)
    limit(spec.cpu_s)
    r, w = os.pipe()
    with open(os.devnull, "wb") as null:
        pid = _spawn(argv, spec.env, null.fileno(), w)
    os.close(w)
    chunks: list[bytes] = []
    kept = dropped = 0
    code = None
    timed_out = oom = False
    deadline = time.monotonic() + spec.timeout_s
    next_poll = time.monotonic() + POLL_S
    while True:
        now = time.monotonic()
        if now >= deadline:
            timed_out = True
            break
        if now >= next_poll:
            next_poll = now + POLL_S
            if code is None:
                code = _reap(pid, block=False)
            if code is not None:
                _kill_group(pid)  # it exited, but something it started still holds stderr open
            elif _group_rss_kb(pid) > spec.memory_mb * 1024:
                oom = True
                break
        if not select.select([r], [], [], min(deadline, next_poll) - now)[0]:
            continue
        chunk = os.read(r, 1 << 16)
        if not chunk:
            break
        keep = chunk[: max(OUTPUT_CAP - kept, 0)]
        chunks.append(keep)
        kept += len(keep)
        dropped += len(chunk) - len(keep)
    os.close(r)
    delay = 0.0005
    while code is None and not (timed_out or oom):
        code = _reap(pid, block=False)
        if code is None and time.monotonic() >= deadline:
            timed_out = True
        elif code is None:
            time.sleep(delay)
            delay = min(delay * 2, 0.05)
    _kill_group(pid)
    if code is None:
        code = _reap(pid, block=True)
    try:
        os.rmdir(cwd)
    except OSError:
        import shutil

        shutil.rmtree(cwd, ignore_errors=True)
    stderr = b"".join(chunks).decode(errors="replace")
    if dropped:
        stderr += f"\n[irsmith: output truncated, {dropped} bytes dropped]\n"
    assert code is not None
    return (code if code >= 0 else None), (-code if code < 0 else None), timed_out, oom, stderr


def main(fields: dict, args: list[str]) -> None:
    if not args:
        sys.exit("usage: test.sh [test args...] candidate")
    spec = Spec.from_fields(fields)
    exit_code, signal, timed_out, oom, stderr = run(spec, os.path.realpath(args[-1]))
    outcome = verdict(spec, exit_code, signal, timed_out, oom,
                      lambda: classify(exit_code, signal, timed_out, oom, lambda: stderr))
    with open(spec.log, "a") as log:
        log.write(outcome + "\n")
    sys.exit(0 if outcome == "interesting" else 1)
