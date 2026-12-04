"""The interestingness test that reducers run thousands of times.

The server writes `oracle.json` and a two-line `test.sh` that runs
`python -m irsmith.oracle oracle.json <candidate>`, so the reducer's checks use
the same signature code as the server's baseline.
"""

from __future__ import annotations

import os
import shlex
import sys
import tempfile
from pathlib import Path

from pydantic import BaseModel

from ..proc import Limits, RunResult, run
from ..signature.normalize import signature_key
from ..signature.parse import parse_crash
from ..signature.report import CrashKind, CrashReport, MatchMode

REJECT: list[CrashKind] = ["clean", "parse_error", "verifier_error", "timeout", "oom", "error_exit"]


class Expect(BaseModel):
    kind: CrashKind
    key: str
    match: MatchMode


class OracleSpec(BaseModel):
    """Candidate is passed as the last argument, exit 0 means interesting."""

    version: int = 1
    argv: list[str]
    env: dict[str, str]
    timeout_s: float
    memory_mb: int
    expect: Expect | None = None
    reject: list[CrashKind] = REJECT
    log: str


def classify(result: RunResult) -> CrashReport:
    if result.timed_out or result.oom_killed:
        return CrashReport(kind="timeout" if result.timed_out else "oom")
    return parse_crash(result.stderr.read_text(errors="replace"), result.exit_code, result.signal)


async def run_candidate(spec: OracleSpec, candidate: Path) -> tuple[RunResult, CrashReport]:
    argv = [arg.replace("{input}", str(candidate)) for arg in spec.argv]
    limits = Limits(timeout_s=spec.timeout_s, memory_mb=spec.memory_mb, cpu_s=int(spec.timeout_s) + 2,
                    output_cap=16 * 2**20, poll_s=0.5, grace_s=0.5)
    with tempfile.TemporaryDirectory(dir=spec.env.get("TMPDIR")) as tmp:
        result = await run(argv, cwd=Path(tmp), env=spec.env, limits=limits,
                           stdout=Path(tmp, "stdout"), stderr=Path(tmp, "stderr"))
        return result, classify(result)


def judge(spec: OracleSpec, result: RunResult, report: CrashReport) -> tuple[bool, str]:
    """Return whether the run is interesting, and a one-word outcome for the log."""
    if spec.expect is None:
        ok = result.exit_code == 0 and not result.timed_out
        return ok, "interesting" if ok else "rejected"
    if report.kind in spec.reject:
        return False, f"rejected:{report.kind}"
    if report.kind == spec.expect.kind and signature_key(report, spec.expect.match) == spec.expect.key:
        return True, "interesting"
    return False, "other_signature"


async def evaluate(spec: OracleSpec, candidate: Path) -> tuple[bool, CrashReport]:
    result, report = await run_candidate(spec, candidate)
    interesting, outcome = judge(spec, result, report)
    with open(spec.log, "a") as log:
        log.write(outcome + "\n")
    return interesting, report


def write_test_script(spec: OracleSpec, directory: Path) -> Path:
    spec_path = directory / "oracle.json"
    spec_path.write_text(spec.model_dump_json(indent=1))
    script = directory / "test.sh"
    script.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -I -m irsmith.oracle {shlex.quote(str(spec_path))} "$@"\n')
    script.chmod(0o755)
    return script


def log_counts(spec: OracleSpec) -> tuple[int, int]:
    """Tests run so far, and how many crashed with a different signature."""
    if not os.path.exists(spec.log):
        return 0, 0
    lines = Path(spec.log).read_text().splitlines()
    return len(lines), lines.count("other_signature")
