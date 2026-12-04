"""A stand-in for ninja that "builds" a tool by copying src/tool.py from the source dir.

ninja -C BUILD [-l N] [-j N] TARGET...
The source dir comes from BUILD/CMakeCache.txt. Calls are counted in
BUILD/.fake_ninja_calls. Test hooks, each a call number:
FAKE_NINJA_FAIL (fail that build), FAKE_NINJA_SLEEP (sleep 60 s) and
FAKE_NINJA_EDIT (append a line to FAKE_NINJA_EDIT_FILE, like a user editing
a file during the build).
"""

import os
import shutil
import sys
import time
from pathlib import Path


def main(args: list[str]) -> int:
    build, targets = None, []
    it = iter(args)
    for arg in it:
        if arg == "-C":
            build = Path(next(it))
        elif arg in ("-l", "-j"):
            next(it)
        else:
            targets.append(arg)
    assert build is not None
    cache = dict(line.split("=", 1) for line in (build / "CMakeCache.txt").read_text().splitlines() if "=" in line)
    source = Path(cache["CMAKE_HOME_DIRECTORY:INTERNAL"])
    counter = build / ".fake_ninja_calls"
    call = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(call))

    if os.environ.get("FAKE_NINJA_EDIT") == str(call):
        with open(os.environ["FAKE_NINJA_EDIT_FILE"], "a") as f:
            f.write("an edit made during the build\n")
    if os.environ.get("FAKE_NINJA_SLEEP") == str(call):
        time.sleep(60)
    tool = (source / "src" / "tool.py").read_text()
    if os.environ.get("FAKE_NINJA_FAIL") == str(call) or "BUILD_FAIL" in tool:
        print("FAILED: src/tool.py\nerror: expected ';'")
        return 1
    (build / "bin").mkdir(exist_ok=True)
    for target in targets:
        shutil.copyfile(source / "src" / "tool.py", build / "bin" / f"{target}.py")
        wrapper = build / "bin" / target
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{build / "bin" / target}.py" "$@"\n')
        wrapper.chmod(0o755)
        print(f"[1/1] Linking {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
