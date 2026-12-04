"""A line-level delta debugger that speaks cvise's command line: cvise [--n=N] TEST FILE.

Like cvise, it runs TEST with no arguments in a new directory that holds the
candidate under FILE's name, and writes the result back to FILE.
"""

import subprocess
import sys
import tempfile
from pathlib import Path


def interesting(test: str, name: str, lines: list[str]) -> bool:
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / name).write_text("".join(lines))
        return subprocess.run([test], cwd=tmp).returncode == 0


def main(args: list[str]) -> int:
    test, file = [a for a in args if not a.startswith("--")]
    path = Path(file)
    lines = path.read_text().splitlines(keepends=True)
    if not interesting(test, path.name, lines):
        print("C-Vise cannot run because the interestingness test does not return zero", file=sys.stderr)
        return 1
    i = 0
    while i < len(lines):
        rest = lines[:i] + lines[i + 1 :]
        if interesting(test, path.name, rest):
            lines = rest
        else:
            i += 1
    path.write_text("".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
