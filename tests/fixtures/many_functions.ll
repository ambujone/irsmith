define i32 @f0(i32 %x, i32 %y) {
entry:
  %a = add i32 %x, 0
  %b = mul i32 %a, %y
  %c = icmp sgt i32 %b, 100
  br i1 %c, label %t, label %e
t:
  %d = sub i32 %b, %x
  ret i32 %d
e:
  ret i32 %a
}

define i32 @f1(i32 %x, i32 %y) {
entry:
  %a = add i32 %x, 1
  %b = mul i32 %a, %y
  %c = icmp sgt i32 %b, 100
  br i1 %c, label %t, label %e
t:
  %d = sub i32 %b, %x
  ret i32 %d
e:
  ret i32 %a
}

define i32 @f2(i32 %x, i32 %y) {
entry:
  %a = add i32 %x, 2
  %b = mul i32 %a, %y
  %c = icmp sgt i32 %b, 100
  br i1 %c, label %t, label %e
t:
  %d = sub i32 %b, %x
  ret i32 %d
e:
  ret i32 %a
}

define i32 @f3(i32 %x, i32 %y) {
entry:
  %a = add i32 %x, 3
  %b = mul i32 %a, %y
  %c = icmp sgt i32 %b, 100
  br i1 %c, label %t, label %e
t:
  %d = sub i32 %b, %x
  ret i32 %d
e:
  ret i32 %a
}

define i32 @f4(i32 %x, i32 %y) {
entry:
  %a = add i32 %x, 4
  %b = mul i32 %a, %y
  %c = icmp sgt i32 %b, 100
  br i1 %c, label %t, label %e
t:
  %d = sub i32 %b, %x
  ret i32 %d
e:
  ret i32 %a
}

define i32 @f5(i32 %x, i32 %y) {
entry:
  %a = add i32 %x, 5
  %b = mul i32 %a, %y
  %c = icmp sgt i32 %b, 100
  br i1 %c, label %t, label %e
t:
  %d = sub i32 %b, %x
  ret i32 %d
e:
  ret i32 %a
}

define i32 @f6(i32 %x, i32 %y) {
entry:
  %a = add i32 %x, 6
  %b = mul i32 %a, %y
  %c = icmp sgt i32 %b, 100
  br i1 %c, label %t, label %e
t:
  %d = sub i32 %b, %x
  ret i32 %d
e:
  ret i32 %a
}

define i32 @f7(i32 %x, i32 %y) {
entry:
  %a = add i32 %x, 7
  %b = mul i32 %a, %y
  %c = icmp sgt i32 %b, 100
  br i1 %c, label %t, label %e
t:
  %d = sub i32 %b, %x
  ret i32 %d
e:
  ret i32 %a
}

define i32 @f8(i32 %x, i32 %y) {
entry:
  %a = add i32 %x, 8
  %b = mul i32 %a, %y
  %c = icmp sgt i32 %b, 100
  br i1 %c, label %t, label %e
t:
  %d = sub i32 %b, %x
  ret i32 %d
e:
  ret i32 %a
}

define i32 @f9(i32 %x, i32 %y) {
entry:
  %a = add i32 %x, 9
  %b = mul i32 %a, %y
  %c = icmp sgt i32 %b, 100
  br i1 %c, label %t, label %e
t:
  %d = sub i32 %b, %x
  ret i32 %d
e:
  ret i32 %a
}

define i32 @f10(i32 %x, i32 %y) {
entry:
  %a = add i32 %x, 10
  %b = mul i32 %a, %y
  %c = icmp sgt i32 %b, 100
  br i1 %c, label %t, label %e
t:
  %d = sub i32 %b, %x
  ret i32 %d
e:
  ret i32 %a
}

define i32 @f11(i32 %x, i32 %y) {
entry:
  %a = add i32 %x, 11
  %b = mul i32 %a, %y
  %c = icmp sgt i32 %b, 100
  br i1 %c, label %t, label %e
t:
  %d = sub i32 %b, %x
  ret i32 %d
e:
  ret i32 %a
}
