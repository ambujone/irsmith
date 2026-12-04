"""Read the reproducer that the clang driver writes when the compiler crashes.

The driver writes `<name>.sh` next to the preprocessed source, such as
`<name>.c` (Driver::generateCompilationDiagnostics and Command::Print in
clang/lib/Driver). The script has comment lines, then one line with the -cc1
command, each argument in double quotes with `"`, `\\` and `$` escaped. That
line names the source by its file name alone and has no -o.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from ..errors import IrsmithError

_DIAG_PATH = re.compile(r"diagnostic msg: (/.*?)\s*$", re.M)
_SH_PATH = re.compile(r"(/[^\s'\"]+\.sh)\b")
_VERSION = re.compile(r"^# Crash reproducer for (.*)$", re.M)
# Actions that pick the -cc1 output. The IR route replaces them.
_ACTIONS = {"-emit-obj", "-S", "-emit-llvm", "-emit-llvm-bc", "-emit-llvm-only", "-emit-codegen-only",
            "-emit-assembly", "-fsyntax-only"}


@dataclass
class CrashScript:
    script: Path
    source: Path
    clang: str  # the executable as the script names it
    args: list[str]  # the arguments after it, with {input} where the source goes
    version: str | None


def split_command(line: str) -> list[str]:
    """Split a command line printed by llvm::sys::printArg."""
    words, i = [], 0
    while i < len(line):
        if line[i].isspace():
            i += 1
            continue
        word = []
        while i < len(line) and not line[i].isspace():
            if line[i] != '"':
                word.append(line[i])
                i += 1
                continue
            i += 1
            while i < len(line) and line[i] != '"':
                if line[i] == "\\" and i + 1 < len(line):
                    i += 1
                word.append(line[i])
                i += 1
            if i == len(line):
                raise IrsmithError("invalid_argument", "the run script has an unterminated quote")
            i += 1
        words.append("".join(word))
    return words


def script_from_stderr(text: str) -> Path:
    """The run script path in clang's crash output."""
    paths = [p for p in _DIAG_PATH.findall(text) if p.endswith(".sh")] or _SH_PATH.findall(text)
    if not paths:
        raise IrsmithError("invalid_argument", "found no run script (.sh) path in the text",
                           hint="pass the clang output that lists the preprocessed source and run script")
    return Path(paths[-1])


def read_script(script: Path, source: Path | None = None) -> CrashScript:
    text = script.read_text(errors="replace")
    if "Arguments passed via response file" in text:
        raise IrsmithError("unsupported_input", "the run script passes its arguments in a response file")
    lines = [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    if not lines:
        raise IrsmithError("invalid_argument", f"{script} has no command")
    argv = split_command(lines[-1])
    if len(argv) < 2 or argv[1] != "-cc1":
        raise IrsmithError("unsupported_input", "the run script does not run clang -cc1",
                           hint="only crashes of the compiler itself have a -cc1 reproducer")
    args = argv[1:]

    # The source is named like the script, as <stem>.<ext>, or by the name of the file passed in.
    names = {source.name} if source else set()
    found = [i for i, arg in enumerate(args)
             if args[i - 1] != "-main-file-name" and not arg.startswith("-")
             and (Path(arg).stem == script.stem or arg in names)]
    if not found:
        raise IrsmithError("invalid_argument", f"the -cc1 command in {script.name} does not name a file like {script.stem}.c",
                           hint="pass source, the preprocessed file that clang printed next to the script")
    index = found[-1]
    if source is None:
        source = script.parent / args[index]
        if not source.is_file():
            raise IrsmithError("invalid_argument", f"{source} does not exist",
                               hint="pass source, the preprocessed file that clang printed next to the script")
    args[index] = "{input}"
    _absolute_crash_paths(args, script.parent)
    m = _VERSION.search(text)
    return CrashScript(script=script, source=source, clang=argv[0], args=args, version=m.group(1).strip() if m else None)


def _absolute_crash_paths(args: list[str], directory: Path) -> None:
    """Make the module crash paths absolute. The script names them relative to its own directory."""
    for i, arg in enumerate(args):
        if i and args[i - 1] == "-ivfsoverlay" and not arg.startswith("/"):
            args[i] = str(directory / arg)
        elif arg.startswith("-fmodules-cache-path=") and not arg.split("=", 1)[1].startswith("/"):
            args[i] = "-fmodules-cache-path=" + str(directory / arg.split("=", 1)[1])


def _without_language(args: list[str]) -> list[str]:
    out, skip = [], False
    for arg in args:
        if skip:
            skip = False
        elif arg == "-x":
            skip = True
        elif arg not in _ACTIONS:
            out.append(arg)
    return out


def compile_args(args: list[str]) -> list[str]:
    """The script's command, writing its output nowhere."""
    return [*args, "-o", "/dev/null"]


def emit_ir_args(args: list[str], out: str) -> list[str]:
    """The same flags, stopping after IR generation with no LLVM passes run."""
    return [*(arg for arg in args if arg not in _ACTIONS), "-emit-llvm", "-disable-llvm-passes", "-o", out]


def ir_args(args: list[str]) -> list[str]:
    """The same flags and action, compiling an IR file at {input} instead of the source."""
    action = [arg for arg in args if arg in _ACTIONS and arg != "-fsyntax-only"] or ["-emit-obj"]
    rest = [arg for arg in _without_language(args) if arg != "{input}"]
    return [*rest, *action, "-x", "ir", "{input}", "-o", "/dev/null"]
