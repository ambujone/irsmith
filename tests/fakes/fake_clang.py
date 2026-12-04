"""A stand-in for clang -cc1.

It crashes only when the source has "MARK" and one of these:
FRONTEND_CRASH: an assertion in Sema, so emitting IR crashes too.
BACKEND_CRASH: an assertion in instcombine. -emit-llvm -disable-llvm-passes
copies the source as the "IR", and compiling that with -x ir crashes the same way.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fake_opt import DARWIN_FRAMES, die  # noqa: E402

HEAD = "PLEASE submit a bug report to https://github.com/llvm/llvm-project/issues/ and include the crash backtrace.\n"


def crash(message: str, entries: list[str]) -> None:
    stack = "".join(f"{i}.\t{entry}\n" for i, entry in enumerate(["Program arguments: clang -cc1 x.c", *entries]))
    frames = DARWIN_FRAMES.format(a="00").replace("opt ", "clang")
    sys.stderr.write(f"Assertion failed: ({message}), function run, file x.cpp, line 120.\n{HEAD}Stack dump:\n{stack}{frames}")
    die("ABRT")


def main(args: list[str]) -> None:
    assert args[0] == "-cc1"
    language = args[args.index("-x") + 1]
    text = open(args[args.index("-x") + 2]).read()
    out = args[args.index("-o") + 1] if "-o" in args else None
    marked = "MARK" in text
    if marked and "FRONTEND_CRASH" in text and language != "ir":
        crash('D && "no declaration"', ["x.c:3:1: current parser token 'int'", "x.c:2:1: parsing function body 'f'"])
    if "-emit-llvm" in args and "-disable-llvm-passes" in args:
        with open(out, "w") as f:
            f.write(text)
        return
    if marked and "BACKEND_CRASH" in text:
        parsed = [] if language == "ir" else ["<eof> parser at end of file"]
        crash('isa<To>(Val) && "cast<Ty>() argument of incompatible type!"',
              [*parsed, "Optimizer", 'Running pass "function(instcombine)" on module "x.c"',
               'Running pass "instcombine" on function "f"'])


if __name__ == "__main__":
    main(sys.argv[1:])
