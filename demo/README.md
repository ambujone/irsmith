# Demo: a real LICM crash

`run_demo.py` starts irsmith over stdio with the MCP Python client and calls its tools in the order an agent would: `doctor`, `run`, `reduce` (followed with `job_status` until it finishes), `diff_passes` on the reduced file and `find_duplicates`. It prints a short transcript. `--json FILE` also saves every call's arguments, time and structured result.

## The input

`pr248058.ll` comes from [llvm/llvm-project#248058](https://github.com/llvm/llvm-project/issues/248058), an open issue: LICM breaks LCSSA form when a computed goto reaches labels in two nested loops, and `opt -passes='default<O2>'` hits the assertion `Loops must remain in LCSSA form!`. The file is the issue's C test compiled without optimization:

```sh
clang -O0 -Xclang -disable-O0-optnone -target x86_64-unknown-linux-gnu -S -emit-llvm 248058.c
```

It was not enlarged. The four comment lines at the top say where it came from.

## Running it

You need an LLVM build with assertions that still has the bug. For `find_duplicates`, `gh` logged in or network access to the GitHub search API.

```sh
uv run python demo/run_demo.py --build /path/to/llvm-project/build
```

Options: `--passes` (default `default<O2>`), `--jobs` for llvm-reduce workers (default 3), `--state-dir` (default a fresh temporary directory, so the GitHub search is not served from an earlier run's cache), `--server-log` and `--json`.

## Transcript

Recorded on 2026-12-04 on an M4 MacBook with other jobs running, against a Release build with assertions of llvm-project main from 2026-12-03 plus one unrelated SCEVExpander patch. Times depend on load.

```
input: pr248058.ll (109 lines)
command: opt -passes=default<O2> -disable-output {input}

[doctor] 0.4s
  llvm: LLVM version 24.0.0git, rev 098e381e6758, assertions on
  path: Apple clang version 21.0.0 (clang-2100.1.1.101), rev None, assertions off
  warning: path: assertions are off, so most assertion crashes will not show up
  warning: llvm, path: no llvm-symbolizer in the bin dir or on PATH, so stack frames are unnamed, or on macOS often name the wrong function. Build it with ninja llvm-symbolizer

[run] 0.1s
  SIGABRT, assertion at LoopPassManager.cpp:265, pass loop-mssa
  message: L->isRecursivelyLCSSAForm(LAR.DT, LI) && "Loops must remain in LCSSA form!"
  signature: sig:d48af5be

[reduce] 273.0s, job r-611e9a succeeded
  109 -> 38 lines, 1449 tests, 0 rejected for another crash
  verified 3 times: crashes, same signature
    target datalayout = "e-m:e-p270:32:32-p271:32:32-p272:64:64-i64:64-i128:128-f80:128-n8:16:32:64-S128"
    target triple = "x86_64-unknown-linux-gnu"

    @a = global [1 x i32] zeroinitializer

    define void @d(i32 %0) {
    entry:
      br label %do.body

    do.body:                                          ; preds = %h, %if.else, %do.cond, %entry
      %f.0 = phi i32 [ %0, %entry ], [ 0, %do.cond ], [ %inc, %h ], [ 0, %if.else ]
      %p.01 = phi ptr [ blockaddress(@d, %do.cond), %entry ], [ %p.01, %do.cond ], [ null, %if.else ], [ null, %h ]
      %inc = or i32 %f.0, 1
      indirectbr ptr %p.01, [label %do.cond, label %h]

    do.cond:                                          ; preds = %do.body
      %tobool.not = icmp eq i32 %f.0, 0
      br i1 %tobool.not, label %do.end, label %do.body

    do.end:                                           ; preds = %do.cond
      %and1 = and i32 %0, 1
      %idxprom2 = zext i32 %and1 to i64
      %arrayidx3 = getelementptr nusw [4 x i8], ptr @a, i64 %idxprom2
      %1 = load i32, ptr %arrayidx3, align 4
      %cmp.not = icmp ugt i32 1, %1
      br i1 %cmp.not, label %if.else, label %if.then

    if.then:                                          ; preds = %do.end
      ret void

    if.else:                                          ; preds = %do.end
      %cmp8 = icmp ult i32 %and1, 1
      br i1 %cmp8, label %do.body, label %h

    h:                                                ; preds = %if.else, %do.body
      %p.1 = phi ptr [ null, %do.body ], [ blockaddress(@d, %h), %if.else ]
      br label %do.body
    }

[diff_passes] 0.2s, 45 passes finished, 8 changed the IR
  crash: assertion in loop-mssa, sig:d48af5be
  note: unnamed values were named with instnamer first, so names differ from the input
  note: opt crashed (assertion) before the pipeline finished, so only passes that finished are shown. The last one was LoopSimplifyCFGPass on loop %do.body.outer in function d.
  last passes that changed the IR:
    LoopSimplifyPass on d: +17 -9
    LCSSAPass on d: +3 -1
    LoopSimplifyCFGPass on loop %do.body.outer in function d: +5 -6

[find_duplicates] 7.8s, llvm/llvm-project via gh
  query: "L->isRecursivelyLCSSAForm(LAR.DT, LI) && Loops must remain"
  query: runOnLoop crash
  query: loop-mssa isRecursivelyLCSSAForm LAR Loops must remain
  #248058 0.63 open   [LICM] Crash at -O2 and above: Assertion `L->isRecursivelyLCSSAForm(LAR.DT, LI) && "Loops 
      matched: message, pass
  #156334 0.62 closed Assertion `L->isRecursivelyLCSSAForm(LAR.DT, LI) && "Loops must remain in LCSSA form!"' fa
      matched: message, closed
  #61182 0.62 closed [loop-reduce] Assertion `L->isRecursivelyLCSSAForm(LAR.DT, LI) && "Loops must remain in LC
      matched: message, closed
  #75938 0.61 closed llvm crash: Assertion `L->isRecursivelyLCSSAForm(LAR.DT, LI) && "Loops must remain in LCSS
      matched: message, closed
  #191652 0.56 closed [LSR] Fails to preserve LCSSA
      matched: message, closed

total 282.1s
```
