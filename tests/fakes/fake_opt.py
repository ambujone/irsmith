"""A deterministic stand-in for opt and friends.

It crashes only when the input contains both "@trigger" and "MARK". FAKE_STYLE
(glibc, darwin, mlir) picks the crash text. Other markers in the input:
SEGV, UNREACHABLE, FATAL, HANG, ALLOC, FLOOD, SPAWN_GRANDCHILD, SPAWN_ESCAPEE.
Children write their pid to $FAKE_PID_FILE.
"""

import os
import subprocess
import sys
import time

GLIBC_FRAMES = """\
 #0 0x000055d4{a}c0b1c3f8 llvm::sys::PrintStackTrace(llvm::raw_ostream&, int) (/build/bin/opt+0x2a3f3f8)
 #1 0x000055d4{a}c0b19d64 llvm::sys::RunSignalHandlers() (/build/bin/opt+0x2a3cd64)
 #2 0x000055d4{a}c0b1cab9 SignalHandler(int) Signals.cpp:0:0
 #3 0x00007f3b{a}1a242520 (/lib/x86_64-linux-gnu/libc.so.6+0x42520)
 #4 0x00007f3b{a}1a2969fc pthread_kill (/lib/x86_64-linux-gnu/libc.so.6+0x969fc)
 #5 0x00007f3b{a}1a242476 gsignal (/lib/x86_64-linux-gnu/libc.so.6+0x42476)
 #6 0x00007f3b{a}1a2287f3 abort (/lib/x86_64-linux-gnu/libc.so.6+0x287f3)
 #7 0x00007f3b{a}1a22871b (/lib/x86_64-linux-gnu/libc.so.6+0x2871b)
 #8 0x00007f3b{a}1a239e96 (/lib/x86_64-linux-gnu/libc.so.6+0x39e96)
 #9 0x000055d4{a}bf3d3a1e llvm::InstCombinerImpl::foldSelectICmp(llvm::ICmpInst::Predicate, llvm::Value*, llvm::Value*, llvm::Value*, llvm::Value*, llvm::SelectInst&) (/build/bin/opt+0x12f6a1e)
#10 0x000055d4{a}bf3d7c11 llvm::InstCombinerImpl::visitSelectInst(llvm::SelectInst&) (/build/bin/opt+0x12fac11)
#11 0x000055d4{a}bf35a0d2 llvm::InstCombinerImpl::run() (/build/bin/opt+0x127d0d2)
#12 0x000055d4{a}bf35bcb9 combineInstructionsOverFunction(llvm::Function&, llvm::InstructionWorklist&) InstructionCombining.cpp:0:0
#13 0x00007f3b{a}1a229d90 (/lib/x86_64-linux-gnu/libc.so.6+0x29d90)
#14 0x00007f3b{a}1a229e40 __libc_start_main (/lib/x86_64-linux-gnu/libc.so.6+0x29e40)
#15 0x000055d4{a}bea53b25 _start (/build/bin/opt+0x976b25)
"""

DARWIN_FRAMES = """\
0  opt                      0x0000000105{a}954a18 llvm::sys::PrintStackTrace(llvm::raw_ostream&, int) + 56
1  opt                      0x0000000105{a}951e18 llvm::sys::RunSignalHandlers() + 204
2  opt                      0x0000000105{a}955348 SignalHandler(int, __siginfo*, void*) + 328
3  libsystem_platform.dylib 0x000000018a{a}4f6144 _sigtramp + 56
4  libsystem_pthread.dylib  0x0000000185{a}52c960 pthread_kill + 296
5  libsystem_c.dylib        0x0000000185{a}5c0480 abort + 148
6  libsystem_c.dylib        0x0000000185{a}5bf6c4 __assert_rtn + 284
7  opt                      0x0000000106{a}75717c llvm::InstCombinerImpl::foldSelectICmp(llvm::ICmpInst::Predicate, llvm::Value*, llvm::Value*, llvm::Value*, llvm::Value*, llvm::SelectInst&) + 1212
8  opt                      0x0000000106{a}75dc04 llvm::InstCombinerImpl::visitSelectInst(llvm::SelectInst&) + 564
9  opt                      0x0000000106{a}7516c0 llvm::InstCombinerImpl::run() + 648
10 opt                      0x0000000104{a}1b1dac main + 84
11 dyld                     0x0000000185{a}458d7c start + 6652
"""

MLIR_FRAMES = """\
 #0 0x0000000102{a}a1b2c4 llvm::sys::PrintStackTrace(llvm::raw_ostream&, int) + 56
 #1 0x0000000102{a}a1a0d4 llvm::sys::RunSignalHandlers() + 112
 #2 0x0000000102{a}a1b8f0 SignalHandler(int, __siginfo*, void*) + 360
 #3 0x000000018a{a}4f6144 _sigtramp + 56
 #4 0x0000000185{a}52c960 pthread_kill + 296
 #5 0x0000000185{a}5c0480 abort + 148
 #6 0x0000000185{a}5bf6c4 __assert_rtn + 284
 #7 0x0000000103{a}c4d210 circt::firrtl::FieldRef::getSubField(unsigned int) const + 96
 #8 0x0000000103{a}c51e88 (anonymous namespace)::InferWidthsPass::runOnOperation() + 2216
 #9 0x0000000104{a}e0a4f8 mlir::detail::OpToOpPassAdaptor::run(mlir::Pass*, mlir::Operation*, mlir::AnalysisManager, bool, unsigned int) + 600
"""


def crash(text: str, out) -> None:
    style = os.environ.get("FAKE_STYLE", "glibc")
    salt = format(len(text) % 251, "02x")
    line = 100 + len(text) % 50
    head = "PLEASE submit a bug report to https://github.com/llvm/llvm-project/issues/ and include the crash backtrace.\n"
    stack = 'Stack dump:\n0.\tProgram arguments: opt -passes=instcombine x.ll\n1.\tRunning pass "function(instcombine)" on module "x.ll"\n2.\tRunning pass "instcombine" on function "trigger"\n'
    cond = 'isa<To>(Val) && "cast<Ty>() argument of incompatible type!"'
    if style == "glibc":
        msg = f"opt: /src/llvm/include/llvm/Support/Casting.h:{line}: decltype(auto) llvm::cast(From*): Assertion `{cond}' failed.\n"
        frames = GLIBC_FRAMES
    elif style == "darwin":
        msg = f"Assertion failed: ({cond}), function cast, file Casting.h, line {line}.\n"
        frames = DARWIN_FRAMES
    else:
        msg = f"Assertion failed: (index < getNumSubFields()), function getSubField, file FieldRef.h, line {line}.\n"
        stack = "Stack dump:\n0.\tProgram arguments: circt-opt --firrtl-infer-widths x.mlir\n"
        frames = MLIR_FRAMES
    out.write(msg + head + stack + frames.format(a=salt))
    out.flush()
    die("ABRT")


def die(sig: str) -> None:
    """Die from `sig` without crashing Python itself.

    A crash inside Python.app makes macOS show a "Python quit unexpectedly"
    dialog. Exec /bin/sh in this same process and signal that instead, so the
    parent still sees this pid killed by the signal.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv("/bin/sh", ["sh", "-c", f"kill -{sig} $$"])


def spawn(escape: bool) -> None:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"], start_new_session=escape)
    with open(os.environ["FAKE_PID_FILE"], "w") as f:
        f.write(str(child.pid))
    time.sleep(300)


def main(args: list[str]) -> None:
    output = None
    inputs = []
    it = iter(args)
    for arg in it:
        if arg == "-o":
            output = next(it)
        elif not arg.startswith("-"):
            inputs.append(arg)
    text = open(inputs[0]).read() if inputs else ""
    if "-print-changed" in args:
        with open(os.environ["FAKE_PRINT_CHANGED"]) as f:
            sys.stderr.write(f.read())
        if "@trigger" in text and "MARK" in text:
            crash(text, sys.stderr)
        if "HANG" in text:
            sys.stderr.flush()
            time.sleep(300)
        return
    err = sys.stderr
    if "HANG" in text:
        time.sleep(300)
    if "SPAWN_GRANDCHILD" in text:
        spawn(escape=False)
    if "SPAWN_ESCAPEE" in text:
        spawn(escape=True)
    if "ALLOC" in text:
        chunks = [b"x" * (64 << 20) for _ in range(32)]
        time.sleep(300 + len(chunks))
    if "FLOOD" in text:
        block = b"y" * (1 << 20)
        for _ in range(20):
            sys.stdout.buffer.write(block)
        return
    if "@trigger" in text and "MARK" in text:
        crash(text, err)
    if "SEGV" in text:
        err.write("Stack dump:\n0.\tProgram arguments: opt x.ll\n" + GLIBC_FRAMES.format(a="00").replace("abort", "foo"))
        err.flush()
        die("SEGV")
    if "UNREACHABLE" in text:
        err.write("Unknown opcode in fold!\nUNREACHABLE executed at /src/llvm/lib/Analysis/ConstantFolding.cpp:1234!\n")
        err.flush()
        die("ABRT")
    if "FATAL" in text:
        err.write("LLVM ERROR: Cannot select: 0x7f8a1c0: i64 = fancy_op 0x7f8a2d0\n")
        sys.exit(1)
    if output:
        with open(output, "w") as f:
            f.write(text)
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main(sys.argv[1:])
