"""A line-level delta debugger that speaks llvm-reduce's command line.

llvm-reduce --test=SCRIPT [--test-arg=A]... [-j=N] INPUT -o OUTPUT
The candidate is the last argument to SCRIPT, and exit 0 means interesting.
"""

import subprocess
import sys
import tempfile
from pathlib import Path


def interesting(test: list[str], lines: list[str], tmp: Path) -> bool:
    candidate = tmp / "candidate.ll"
    candidate.write_text("".join(lines))
    return subprocess.run([*test, str(candidate)]).returncode == 0


def ddmin(lines: list[str], test: list[str], tmp: Path) -> list[str]:
    chunks = 2
    while len(lines) >= 2:
        size = -(-len(lines) // chunks)
        for start in range(0, len(lines), size):
            rest = lines[:start] + lines[start + size :]
            if interesting(test, rest, tmp):
                lines, chunks = rest, max(chunks - 1, 2)
                break
        else:
            if size == 1:
                break
            chunks = min(chunks * 2, len(lines))
    return lines


def main(args: list[str]) -> int:
    script, test_args, positional, output = None, [], [], None
    it = iter(args)
    for arg in it:
        if arg.startswith("--test="):
            script = arg.split("=", 1)[1]
        elif arg.startswith("--test-arg="):
            test_args.append(arg.split("=", 1)[1])
        elif arg == "-o":
            output = next(it)
        elif arg.startswith("-j"):
            continue
        else:
            positional.append(arg)
    lines = Path(positional[0]).read_text().splitlines(keepends=True)
    test = [script, *test_args]
    with tempfile.TemporaryDirectory() as tmp:
        if not interesting(test, lines, Path(tmp)):
            print("Error: input isn't interesting! Verify interesting-ness test", file=sys.stderr)
            return 1
        reduced = ddmin(lines, test, Path(tmp))
    Path(output or "reduced.ll").write_text("".join(reduced))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
