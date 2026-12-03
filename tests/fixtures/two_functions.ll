define i32 @f(i32 %x) {
  %a = add i32 %x, 0
  %b = mul i32 %a, 2
  ret i32 %b
}

define i32 @g(i32 %x) {
  %y = sub i32 %x, 0
  ret i32 %y
}
