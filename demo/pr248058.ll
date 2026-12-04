; From llvm/llvm-project#248058 (LICM: "Loops must remain in LCSSA form!").
; The issue's C test compiled with
;   clang -O0 -Xclang -disable-O0-optnone -target x86_64-unknown-linux-gnu -S -emit-llvm
; Crashes with: opt -passes='default<O2>' -disable-output
; ModuleID = '248058.c'
source_filename = "248058.c"
target datalayout = "e-m:e-p270:32:32-p271:32:32-p272:64:64-i64:64-i128:128-f80:128-n8:16:32:64-S128"
target triple = "x86_64-unknown-linux-gnu"

@b = dso_local global i32 0, align 4
@a = dso_local global [1 x i32] zeroinitializer, align 4
@c = dso_local global i32 0, align 4

; Function Attrs: noinline nounwind uwtable
define dso_local void @d() #0 {
entry:
  %e = alloca i32, align 4
  %f = alloca i32, align 4
  %p = alloca ptr, align 8
  %0 = load i32, ptr @b, align 4
  store i32 %0, ptr %e, align 4
  store i32 0, ptr %f, align 4
  store ptr blockaddress(@d, %g), ptr %p, align 8
  br label %while.body

while.body:                                       ; preds = %entry, %if.end11
  br label %do.body

do.body:                                          ; preds = %do.cond, %while.body
  %1 = load i32, ptr %f, align 4
  %inc = add i32 %1, 1
  store i32 %inc, ptr %f, align 4
  %2 = load ptr, ptr %p, align 8
  br label %indirectgoto

g:                                                ; preds = %indirectgoto
  br label %do.cond

do.cond:                                          ; preds = %g
  %3 = load i32, ptr %f, align 4
  %tobool = icmp ne i32 %3, 0
  br i1 %tobool, label %do.body, label %do.end, !llvm.loop !6

do.end:                                           ; preds = %do.cond
  %4 = load i32, ptr @c, align 4
  %and = and i32 %4, 15
  %idxprom = sext i32 %and to i64
  %arrayidx = getelementptr inbounds [1 x i32], ptr @a, i64 0, i64 %idxprom
  %5 = load i32, ptr %arrayidx, align 4
  %6 = load i32, ptr @b, align 4
  %and1 = and i32 %6, 15
  %idxprom2 = sext i32 %and1 to i64
  %arrayidx3 = getelementptr inbounds [1 x i32], ptr @a, i64 0, i64 %idxprom2
  %7 = load i32, ptr %arrayidx3, align 4
  %cmp = icmp ule i32 %5, %7
  br i1 %cmp, label %if.then, label %if.else

if.then:                                          ; preds = %do.end
  br label %if.end11

if.else:                                          ; preds = %do.end
  %8 = load i32, ptr @b, align 4
  %and4 = and i32 %8, 15
  %9 = load i32, ptr @c, align 4
  %and5 = and i32 %9, 15
  %idxprom6 = sext i32 %and5 to i64
  %arrayidx7 = getelementptr inbounds [1 x i32], ptr @a, i64 0, i64 %idxprom6
  %10 = load i32, ptr %arrayidx7, align 4
  %cmp8 = icmp ult i32 %and4, %10
  br i1 %cmp8, label %if.then9, label %if.else10

if.then9:                                         ; preds = %if.else
  br label %if.end

if.else10:                                        ; preds = %if.else
  store ptr blockaddress(@d, %h), ptr %p, align 8
  br label %h

h:                                                ; preds = %if.else10, %indirectgoto
  %11 = load i32, ptr @c, align 4
  %12 = load i32, ptr %e, align 4
  %or = or i32 %12, %11
  store i32 %or, ptr %e, align 4
  br label %if.end

if.end:                                           ; preds = %h, %if.then9
  br label %if.end11

if.end11:                                         ; preds = %if.end, %if.then
  br label %while.body

indirectgoto:                                     ; preds = %do.body
  %indirect.goto.dest = phi ptr [ %2, %do.body ]
  indirectbr ptr %indirect.goto.dest, [label %g, label %h]
}

attributes #0 = { noinline nounwind uwtable "frame-pointer"="all" "min-legal-vector-width"="0" "no-trapping-math"="true" "stack-protector-buffer-size"="8" "target-cpu"="x86-64" "target-features"="+cmov,+cx8,+fxsr,+mmx,+sse,+sse2,+x87" "tune-cpu"="generic" }

!llvm.module.flags = !{!0, !1, !2, !3, !4}
!llvm.ident = !{!5}

!0 = !{i32 1, !"wchar_size", i32 4}
!1 = !{i32 8, !"PIC Level", i32 2}
!2 = !{i32 7, !"PIE Level", i32 2}
!3 = !{i32 7, !"uwtable", i32 2}
!4 = !{i32 7, !"frame-pointer", i32 2}
!5 = !{!"Apple clang version 21.0.0 (clang-2100.1.1.101)"}
!6 = distinct !{!6, !7}
!7 = !{!"llvm.loop.mustprogress"}
