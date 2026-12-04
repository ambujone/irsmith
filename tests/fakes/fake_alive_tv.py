"""A stand-in for alive-tv that prints saved output from the real one.

A line "; FAKE_ALIVE=<name>" in the first input picks tests/fixtures/alive/<name>.txt
for stdout, and <name>.err for stderr if it exists. The default is correct.
HANG makes it sleep. It writes its argv to $FAKE_ALIVE_ARGS when that is set.
"""

import os
import sys
import time
from pathlib import Path

FIXTURES = Path(__file__).parent.parent / "fixtures" / "alive"
EXIT_CODES = {"unsupported": 1, "broken": 255}


def main(args: list[str]) -> int:
    if path := os.environ.get("FAKE_ALIVE_ARGS"):
        Path(path).write_text("\n".join(args))
    text = Path(next(a for a in args if not a.startswith("-"))).read_text()
    if "HANG" in text:
        time.sleep(300)
    name = text.split("FAKE_ALIVE=", 1)[1].split()[0] if "FAKE_ALIVE=" in text else "correct"
    sys.stdout.write((FIXTURES / f"{name}.txt").read_text())
    if (err := FIXTURES / f"{name}.err").exists():
        sys.stderr.write(err.read_text())
    return EXIT_CODES.get(name, 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
