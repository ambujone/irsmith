"""The server's runs of the reducer oracle: the baseline before reducing and the final checks.

The reducer itself runs `test.sh`, which judges each candidate with `check.py`.
The server's runs go through `proc.run` and are judged by the same `classify`
and `verdict`.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from ..proc import Limits, RunResult, run
from ..signature.report import CrashReport
from . import check
from .check import Spec


def classify(result: RunResult) -> CrashReport:
    return check.classify(result.exit_code, result.signal, result.timed_out, result.oom_killed,
                          lambda: result.stderr.read_text(errors="replace"))


async def run_candidate(spec: Spec, candidate: Path) -> tuple[RunResult, CrashReport]:
    argv = [arg.replace("{input}", str(candidate)) for arg in spec.argv]
    limits = Limits(timeout_s=spec.timeout_s, memory_mb=spec.memory_mb, cpu_s=spec.cpu_s,
                    output_cap=check.OUTPUT_CAP, poll_s=check.POLL_S, grace_s=0.5)
    with tempfile.TemporaryDirectory(dir=spec.env.get("TMPDIR")) as tmp:
        result = await run(argv, cwd=Path(tmp), env=spec.env, limits=limits,
                           stdout=Path(tmp, "stdout"), stderr=Path(tmp, "stderr"))
        return result, classify(result)


async def evaluate(spec: Spec, candidate: Path) -> tuple[bool, CrashReport]:
    result, report = await run_candidate(spec, candidate)
    outcome = check.verdict(spec, result.exit_code, result.signal, result.timed_out, result.oom_killed,
                            lambda: report)
    with open(spec.log, "a") as log:
        log.write(outcome + "\n")
    return outcome == "interesting", report


def log_counts(spec: Spec) -> tuple[int, int]:
    """Tests run so far, and how many crashed with a different signature."""
    if not os.path.exists(spec.log):
        return 0, 0
    lines = Path(spec.log).read_text().splitlines()
    return len(lines), lines.count("other_signature")
