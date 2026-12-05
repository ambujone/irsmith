# Demo: a real InstCombine crash

`run_demo.py` starts irsmith over stdio with the MCP Python client and calls its tools in the order an agent would: `doctor`, `run`, `reduce` (followed with `job_status` until it finishes), `diff_passes` on the reduced file and `find_duplicates`. It prints a short transcript. `--json FILE` also saves every call's arguments, time and structured result.

## The input

`pr248279.ll` comes from [llvm/llvm-project#248279](https://github.com/llvm/llvm-project/issues/248279), an issue that a maintainer labeled confirmed and that [#248330](https://github.com/llvm/llvm-project/pull/248330) fixed on 2026-12-05, after this run: at `-O2`, InstCombine hits the assertion `replaceAllUses of value with new value of different type!`. The file is the issue's C test as clang -O2 hands it to the optimizer:

```sh
clang -O2 -Xclang -disable-llvm-passes -target x86_64-unknown-linux-gnu -S -emit-llvm 248279.c
```

It was not enlarged. The four comment lines at the top say where it came from.

## Running it

You need an LLVM build with assertions that still has the bug. For `find_duplicates`, `gh` logged in or network access to the GitHub search API.

```sh
uv run python demo/run_demo.py --build /path/to/llvm-project/build
```

Options: `--passes` (default `default<O2>`), `--jobs` for llvm-reduce workers (default 3), `--state-dir` (default a fresh temporary directory, so the GitHub search is not served from an earlier run's cache), `--server-log` and `--json`.

## Transcript

Recorded on 2026-12-04 on an M4 MacBook with other jobs running, against a Release build with assertions of llvm-project main from 2026-12-03 plus one unrelated SCEVExpander patch. Times depend on load. On the same input and machine, plain llvm-reduce with a grep test reached the same 53 lines in 16.7 s. That run used this test script and command, with `LLVM` set to the build directory:

```sh
cat > test.sh <<'EOF'
#!/bin/sh
"$LLVM/bin/opt" -passes='default<O2>' -disable-output "$1" 2>&1 | grep -q 'replaceAllUses of value with new value of different type'
EOF
chmod +x test.sh
LLVM_DISABLE_SYMBOLIZATION=1 "$LLVM/bin/llvm-reduce" --test=./test.sh -j=3 pr248279.ll -o reduced.ll
```

```
input: pr248279.ll (154 lines)
command: opt -passes=default<O2> -disable-output {input}

[doctor] 0.1s
  llvm: LLVM version 24.0.0git, rev 098e381e6758, assertions on
  path: Apple clang version 21.0.0 (clang-2100.1.1.101), rev None, assertions off
  warning: path: assertions are off, so most assertion crashes will not show up
  warning: llvm, path: no llvm-symbolizer in the bin dir or on PATH, so stack frames are unnamed, or on macOS often name the wrong function. Build it with ninja llvm-symbolizer

[run] 0.1s
  SIGABRT, assertion at Value.cpp:519, pass instcombine
  message: New->getType() == getType() && "replaceAllUses of value with new value of different type!"
  signature: sig:557d7f91

[reduce] 40.0s, job r-1e09ab succeeded
  154 -> 53 lines, 1767 tests, 0 rejected for another crash
  verified 3 times: crashes, same signature
    target datalayout = "e-m:e-p270:32:32-p271:32:32-p272:64:64-i64:64-i128:128-f80:128-n8:16:32:64-S128"
    target triple = "x86_64-unknown-linux-gnu"

    @__const.main.t = constant [2 x [2 x i32]] [[2 x i32] [i32 1, i32 2], [2 x i32] [i32 3, i32 4]], align 16

    define i32 @main() {
      %1 = alloca [2 x [2 x i32]], align 16
      call void @llvm.memcpy.p0.p0.i64(ptr %1, ptr @__const.main.t, i64 16, i1 false)
      %2 = call i32 @sum2(i32 32, ptr %1)
      ret i32 %2
    }

    ; Function Attrs: nocallback nofree nosync nounwind willreturn memory(argmem: readwrite)
    declare void @llvm.memcpy.p0.p0.i64(ptr noalias writeonly captures(none), ptr noalias readonly captures(none), i64, i1 immarg) #0

    define i32 @sum2(i32 %0, ptr %1) {
      br label %3

    3:                                                ; preds = %8, %2
      %.012 = phi i32 [ 0, %2 ], [ %.1, %8 ]
      %.011 = phi i32 [ 0, %2 ], [ %9, %8 ]
      %4 = icmp slt i32 %.011, %0
      br i1 %4, label %6, label %5

    5:                                                ; preds = %3
      ret i32 %.012

    6:                                                ; preds = %10, %3
      %.1 = phi i32 [ %18, %10 ], [ 0, %3 ]
      %.0 = phi i32 [ %19, %10 ], [ 0, %3 ]
      %7 = icmp slt i32 %.0, %0
      br i1 %7, label %10, label %8

    8:                                                ; preds = %6
      %9 = add i32 %.011, 1
      br label %3

    10:                                               ; preds = %6
      %11 = zext i32 %.011 to i64
      %12 = zext i32 %0 to i64
      %13 = mul i64 %11, %12
      %14 = getelementptr [4 x i8], ptr %1, i64 %13
      %15 = zext i32 %.0 to i64
      %16 = getelementptr [4 x i8], ptr %14, i64 %15
      %17 = load i32, ptr %16, align 4
      %.not = icmp eq i32 %17, 0
      %. = zext i1 %.not to i32
      %18 = or i32 %.1, %.
      %19 = add i32 %.0, 1
      br label %6
    }

    attributes #0 = { nocallback nofree nosync nounwind willreturn memory(argmem: readwrite) }

[diff_passes] 0.1s, 192 passes finished, 48 changed the IR
  crash: assertion in instcombine, sig:557d7f91
  note: unnamed values were named with instnamer first, so names differ from the input
  note: opt crashed (assertion) before the pipeline finished, so only passes that finished are shown. The last one was InferAlignmentPass on main.
  last passes that changed the IR:
    InstCombinePass on main: +3 -4
    SimplifyCFGPass on main: +6 -12
    LoopUnrollPass on main: +45 -28

[find_duplicates] 7.3s, llvm/llvm-project via gh
  query: "New->getType() == getType() && replaceAllUses of value with"
  query: doRAUW crash
  query: instcombine New getType getType replaceAllUses
  #173177 0.91 closed [InstCombine] Assertion `New->getType() == getType() && "replaceAllUses of value with new 
      matched: message, pass, frame:doRAUW, frame:replaceInstUsesWith, closed
  #248279 0.87 open   [InstCombine] Assertion `New->getType() == getType() && "replaceAllUses of value with new 
      matched: message, pass, frame:doRAUW, frame:replaceInstUsesWith
  #69059 0.81 closed clang-18: Assertion `New->getType() == getType() && "replaceAllUses of value with new valu
      matched: message, pass, frame:doRAUW, frame:replaceInstUsesWith, closed
  #68745 0.81 closed Clang crash: Assertion `New->getType() == getType() && "replaceAllUses of value with new v
      matched: message, pass, frame:doRAUW, frame:replaceInstUsesWith, closed
  #33975 0.71 closed InstCombine fails when constant folding gep with vector result: Assertion `New->getType() 
      matched: message, pass, frame:doRAUW, closed

total 48.2s
```
