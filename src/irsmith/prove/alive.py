"""Read alive-tv's output.

alive-tv prints one block per pair of functions it compares: a separator, the
two functions, then its verdict, and for a bug the error and a counterexample.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_SEPARATOR = "-" * 40
_DEFINE = re.compile(r"define .*?@([^(\s]+)\(")
_UNTRANSLATED = re.compile(r"ERROR: Could not translate '(.*)' to Alive IR")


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
    previous = ""
    for line in text.splitlines():
        if line == _SEPARATOR:
            name, current, in_example = None, None, False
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
        elif line.startswith("Source value: ") and current.source_value is None:
            current.source_value = line.removeprefix("Source value: ")
        elif line.startswith("Target value: ") and current.target_value is None:
            current.target_value = line.removeprefix("Target value: ")
        previous = line
    return results
