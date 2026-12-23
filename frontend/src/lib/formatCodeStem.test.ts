import test from "node:test";
import assert from "node:assert/strict";
import { formatCodeStem } from "./formatCodeStem.ts";

test("将无 main 的单行 do-while 程序段整理成带缩进的 C 代码块", () => {
  const stem = '执行以下程序段后，输出结果是（ ）。  int x=5; do{ printf("%d", x-=2); }while(!(--x));';
  const res = formatCodeStem(stem);
  assert.equal(res.markdown, true);
  assert.ok(res.text.includes("```c\n"));
  assert.ok(res.text.includes("int x=5;\ndo {\n"));
  assert.ok(res.text.includes('  printf("%d", x-=2);\n'));
  assert.ok(res.text.includes("} while(!(--x));\n```"));
});

test("将带 #include 与 switch-case 的单行程序拆分为多行缩进代码块", () => {
  const stem =
    '以下程序运行后输出的结果是（ ）。 #include <stdio.h> int main() { int x=1,a=2,b=3; switch(x) { case 0: b+a; case 1: ++a; case 2: a--; b--; } printf("a=%d,b=%d\\n",a,b); return 0; }';
  const res = formatCodeStem(stem);
  assert.equal(res.markdown, true);
  assert.ok(res.text.includes("#include <stdio.h>\nint main() {"));
  assert.ok(res.text.includes("  case 0:\n    b+a;"));
  assert.ok(res.text.includes('  printf("a=%d,b=%d\\n",a,b);'));
});

test("保留单行数组定义加中文问句不误拆，保护纯数学题干", () => {
  const arrayStem =
    "设有定义：int a[4][4]={{1,2,3,4},{5,6,7,8}}; 若需要引用值为 12 的数组元素，则下列选项中错误的是（ ）。";
  assert.equal(formatCodeStem(arrayStem).markdown, false);

  const mathStem = "设 $f(x) = x^2 + 2x$，求 $f'(1)$ 的值。";
  assert.equal(formatCodeStem(mathStem).markdown, false);
});

test("保留后缀中文问题在代码块之后", () => {
  const stem = "阅读代码：int s=0; for(int i=1;i<=3;i++){ s+=i; } 请问变量 s 的最终值是？";
  const res = formatCodeStem(stem);
  assert.equal(res.markdown, true);
  assert.ok(res.text.includes("for(int i=1;i<=3;i++) {\n  s+=i;\n}\n```\n\n请问变量 s 的最终值是？"));
});
