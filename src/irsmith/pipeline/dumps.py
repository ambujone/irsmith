"""Split pass-by-pass IR dumps into one entry per pass."""

from __future__ import annotations

import re
from dataclasses import dataclass

_LLVM_HEADER = re.compile(r"^\*\*\* IR (?:Dump After (?P<pass>.+?) on (?P<scope>.+?)( omitted because no change| filtered out)?|Dump At Start|Pass .+ ignored) \*\*\*$")
_MLIR_HEADER = re.compile(r"^// -----// IR Dump After (?P<pass>\S+?)(?:: (?P<arg>.*?))?(?: \((?P<scope>.+?)\))? //----- //$")


@dataclass
class Dump:
    pass_name: str | None
    scope: str | None
    text: str | None


def parse_llvm(output: str) -> tuple[str, list[Dump]]:
    """Parse `-print-changed -print-module-scope` output into the start IR and one Dump per pass run.

    Unchanged passes have text None. Pass managers and adaptors are skipped.
    """
    start: list[str] = []
    dumps: list[Dump] = []
    sections: list[tuple[Dump | None, list[str]]] = []
    current: list[str] | None = None
    for line in output.splitlines():
        m = _LLVM_HEADER.match(line)
        if not m:
            if current is not None:
                current.append(line)
            continue
        current = None
        if line == "*** IR Dump At Start ***":
            current = start
        elif m["pass"]:
            dumps.append(Dump(m["pass"], m["scope"], None))
            if not m.group(3):
                current = []
                sections.append((dumps[-1], current))
    for dump, lines in sections:
        dump.text = "\n".join(lines).strip("\n")
    return "\n".join(start).strip("\n"), dumps


def parse_mlir(output: str) -> list[Dump]:
    """Parse MLIR `--mlir-print-ir-after-all --mlir-print-ir-after-change` output. Only changed passes appear."""
    dumps: list[Dump] = []
    lines: list[str] = []
    for line in output.splitlines():
        if m := _MLIR_HEADER.match(line):
            if dumps:
                dumps[-1].text = "\n".join(lines).strip("\n")
            lines = []
            name = m["arg"].split("{", 1)[0] if m["arg"] else m["pass"]
            dumps.append(Dump(name, m["scope"], None))
        elif dumps:
            lines.append(line)
    if dumps:
        dumps[-1].text = "\n".join(lines).strip("\n")
    return dumps
