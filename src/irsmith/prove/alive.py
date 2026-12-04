"""Read alive-tv's output, and the reducer's test for miscompiles.

alive-tv prints one block per pair of functions it compares: a separator, the
two functions, then its verdict, and for a bug the error and a counterexample.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

_SEPARATOR = "-" * 40
_DEFINE = re.compile(r"define .*?@([^(\s]+)\(")
_UNTRANSLATED = re.compile(r"ERROR: Could not translate '(.*)' to Alive IR")
# How a side ends when it has no return value, such as for "Source is more defined than target".
_NO_VALUE = re.compile(r".* = UB triggered!|.* = function did not return!|UB triggered on .*|Function .* triggered UB")


@dataclass
class FunctionResult:
    name: str | None
    verdict: str
    reason: str | None = None
    inputs: list[str] = field(default_factory=list)
    source_value: str | None = None
    target_value: str | None = None


def parse(text: str) -> list[FunctionResult]:
    results: list[FunctionResult] = []
    name: str | None = None
    current: FunctionResult | None = None
    in_example = False
    side: str | None = None
    previous = ""
    for line in text.splitlines():
        if line == _SEPARATOR:
            name, current, in_example, side = None, None, False, None
        elif m := _UNTRANSLATED.match(line):
            # The line before says why, such as an unsupported instruction.
            current = FunctionResult(m[1], "error", (previous if previous.startswith("ERROR: ") else line)[7:])
            results.append(current)
        elif name is None:
            if m := _DEFINE.match(line):
                name = m[1]
        elif current is None and line.startswith("Transformation seems to be correct!"):
            current = FunctionResult(name, "correct")
            results.append(current)
        elif current is None and line == "Transformation doesn't verify!":
            current = FunctionResult(name, "incorrect")
            results.append(current)
        elif line.startswith("ERROR: ") and (current is None or current.verdict in ("incorrect", "unknown")):
            if current is None:
                current = FunctionResult(name, "unknown")
                results.append(current)
            if current.reason is None:
                current.reason = line[7:]
                if current.reason == "program doesn't type check!":
                    current.verdict = "error"
        elif current is None:
            pass
        elif line == "Example:":
            in_example = True
        elif in_example and line.strip():
            current.inputs.append(line.strip())
        elif in_example:
            in_example = False
        elif line in ("Source:", "Target:"):
            side = line[:-1]
        elif side and _NO_VALUE.fullmatch(line):
            if side == "Source" and current.source_value is None:
                current.source_value = line
            elif side == "Target" and current.target_value is None:
                current.target_value = line
        elif line.startswith("Source value: ") and current.source_value is None:
            current.source_value = line.removeprefix("Source value: ")
        elif line.startswith("Target value: ") and current.target_value is None:
            current.target_value = line.removeprefix("Target value: ")
        previous = line
    return results


def miscompile_test(alive_tv: Path, opt: list[str]) -> list[str]:
    """argv for the reducer's oracle: it exits 0 when `opt`, which has {input}, miscompiles the candidate."""
    root = Path(__file__).resolve().parents[2]
    code = f"import sys; sys.path.insert(0, {str(root)!r}); from irsmith.prove.alive import main; main(sys.argv[1:])"
    return [sys.executable, "-I", "-S", "-c", code, str(alive_tv), "{input}", *opt]


def main(args: list[str]) -> None:
    import subprocess

    alive_tv, candidate, *opt = args
    null = subprocess.DEVNULL
    if subprocess.run([*opt, "-S", "-o", "target.ll"], stdin=null, stdout=null, stderr=null, check=False).returncode:
        sys.exit(1)
    out = subprocess.run([alive_tv, candidate, "target.ll"], stdin=null, stdout=subprocess.PIPE, stderr=null,
                         check=False).stdout
    sys.exit(0 if any(r.verdict == "incorrect" for r in parse(out.decode(errors="replace"))) else 1)
