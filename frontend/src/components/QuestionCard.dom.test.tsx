import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, test, vi } from "vitest";
import QuestionCardView, { questionCardKey, QuestionResultList } from "./QuestionCard";
import type { QuestionCard } from "../lib/conversationsApi";

function card(overrides: Partial<QuestionCard> = {}): QuestionCard {
  return {
    question_id: "py-2024-2025-s1-final-choice-1",
    build_id: "iv-0123456789abcdef",
    question_type: "choice",
    number_label: "1",
    statement: "下列 Python 表达式的值是？",
    content_sha256: "a".repeat(64),
    options: [
      { label: "A", text: "1" },
      { label: "B", text: "2" },
    ],
    code_lines: [],
    blank_marks: [],
    formulas: [],
    assets: [],
    pages: { statement: [1], answer: [2] },
    knowledge_points: [],
    answer: { state: "original", available: true },
    review: { status: "approved", approved: true, stale: false },
    source: {
      paper_id: "py-2024-2025-s1-final",
      paper_title: "2024-2025 学年第一学期 Python 期末试卷",
      exam_type: "final",
      academic_year: "2024-2025",
      question_number: "1",
      may_show_answer: true,
    },
    content_issues: [],
    selected: true,
    answer_revealed: false,
    answer_detail: null,
    ...overrides,
  };
}

describe("QuestionCardView", () => {
  test("冲刺选择题从已提交选项恢复，只呈现核对操作", () => {
    const question = card();
    const onAction = vi.fn();
    render(<QuestionCardView card={question} onAction={onAction}
      planPosition={{ unit: 1, total: 2, topic: "运算" }}
      continuation={{ requestId: "saved", answer: "B", solution: "旧过程" }} />);
    expect(screen.getByRole<HTMLInputElement>("radio", { name: "B. 2" }).checked).toBe(true);
    expect(screen.queryByLabelText("关键步骤")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "核对答案" }));
    expect(onAction).toHaveBeenCalledWith("answer", question, "B");
  });

  test("真题步骤区支持相机与选图，照片可单独提交且不会串到新题", () => {
    const question = card({ question_type: "solve", options: [] });
    const onAction = vi.fn();
    const controls = { add: vi.fn(), remove: vi.fn(), retry: vi.fn() };
    const { rerender } = render(<QuestionCardView card={question} onAction={onAction}
      processImages={controls}
      planPosition={{ unit: 1, total: 2, topic: "极限计算" }} />);
    expect(screen.getByText("第 1/2 单元 · 极限计算")).toBeTruthy();
    expect(screen.getAllByRole("textbox")).toHaveLength(1);
    expect(screen.queryByRole("textbox", { name: "关键步骤" })).toBeNull();
    const reference = screen.getByRole("button", { name: "查看参考答案" });
    const form = within(reference.closest("form")!);
    expect(form.getByRole("button", { name: "提交作答并评价" })).toBeTruthy();
    expect(form.queryByRole("button", { name: /上传过程图/ })).toBeNull();
    expect(screen.getAllByRole("button", { name: "查看参考答案" })).toHaveLength(1);
    fireEvent.change(screen.getByRole("textbox", { name: "最终答案" }), { target: { value: "1" } });
    fireEvent.click(screen.getByRole("button", { name: "提交作答并评价" }));
    expect(onAction).toHaveBeenCalledWith("answer", question, "1");
    fireEvent.click(screen.getByRole("button", { name: "上传步骤图片" }));
    const camera = screen.getByLabelText<HTMLInputElement>("拍摄过程图");
    expect(camera.getAttribute("capture")).toBe("environment");
    expect(screen.getByLabelText("选择过程图").hasAttribute("capture")).toBe(false);
    const file = new File(["photo"], "step.jpg", { type: "image/jpeg" });
    fireEvent.change(camera, { target: { files: [file] } });
    const key = `question:${questionCardKey(question)}`;
    expect(controls.add).toHaveBeenCalledWith(key, [file], 2);
    const photos = { ...controls, images: { [key]: [{ localId: "local", uploadedId: "uploaded", file,
      previewUrl: "blob:photo", status: "ready" as const }] } };
    rerender(<QuestionCardView card={question} onAction={onAction} processImages={photos} />);
    fireEvent.click(screen.getByRole("button", { name: "收起步骤" }));
    expect(screen.queryByRole("button", { name: "预览待提交过程图 1" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "上传步骤图片" }));
    expect(screen.getByRole("button", { name: "预览待提交过程图 1" })).toBeTruthy();
    fireEvent.change(screen.getByRole("textbox", { name: "最终答案" }), { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: "提交作答并评价" }));
    expect(onAction).toHaveBeenLastCalledWith("answer", question, "", undefined, [{ id: "uploaded", role: "solution" }]);
    rerender(<QuestionCardView card={{ ...question, content_sha256: "b".repeat(64) }} onAction={onAction} processImages={photos} />);
    expect(screen.queryByText(/第 1\/2 单元/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "上传步骤图片" }));
    expect(screen.queryByRole("button", { name: "预览待提交过程图 1" })).toBeNull();
    expect(screen.getByRole<HTMLInputElement>("textbox", { name: "最终答案" }).value).toBe("");
  });

  test("已查看参考答案后仍可在当前冲刺解答题练习", () => {
    render(<QuestionCardView card={card({ question_type: "solve", options: [], answer_revealed: true,
      answer_detail: { state: "original", text: "参考过程" } })} onAction={vi.fn()}
      planPosition={{ unit: 1, total: 2, topic: "极限计算", canPracticeAfterReveal: true }} />);
    expect(screen.getByLabelText("最终答案")).toBeTruthy();
    const form = within(screen.getByRole("textbox", { name: "最终答案" }).closest("form")!);
    const expand = form.getByRole("button", { name: "展开参考答案" });
    expect(expand.getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByRole("button", { name: "查看参考答案" })).toBeNull();
    fireEvent.click(expand);
    expect((screen.getByText("参考过程").closest("details") as HTMLDetailsElement).open).toBe(true);
  });

  test("编程题参考代码保留正文和页码，隐藏 main 与内部列号", () => {
    render(<QuestionCardView card={card({ question_type: "code", answer_revealed: true,
      answer_detail: { state: "original", text: "原卷代码" },
      code_blocks: [{ text: "print(12)", kind: "main", column: 0, page: 2, pages: [2], depends_on: [] }] })} />);
    expect(screen.getByText("print(12)")).toBeTruthy();
    expect(screen.queryByText("类型：main")).toBeNull();
    expect(screen.queryByText("第 0 列")).toBeNull();
  });

  test("已查看的参考答案默认折叠，候选卡不会重复展示答案正文", () => {
    const revealed = card({ answer_revealed: true, answer_detail: { state: "original", text: "ANSWER-BODY-ONCE" } });
    const { rerender } = render(<QuestionCardView card={revealed} />);
    const summary = screen.getByText("参考答案（已查看，点击展开）");
    expect((summary.closest("details") as HTMLDetailsElement).open).toBe(false);
    expect(screen.getByText("ANSWER-BODY-ONCE")).toBeTruthy();
    rerender(<QuestionCardView card={revealed} compact />);
    expect(screen.queryByText("ANSWER-BODY-ONCE")).toBeNull();
    expect(screen.queryByText("参考答案（已查看，点击展开）")).toBeNull();
  });
  test("点击选项后提交绑定该题的答案；忙碌时不能重复提交", () => {
    const onAction = vi.fn();
    const question = card();
    const { rerender } = render(<QuestionCardView card={question} onAction={onAction} />);
    expect((screen.getByRole("button", { name: "提交并讲解" }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByRole("radio", { name: "B. 2" }));
    expect((screen.getByRole("radio", { name: "B. 2" }) as HTMLInputElement).checked).toBe(true);
    expect(screen.queryByText("已选 B")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "提交并讲解" }));
    expect(onAction).toHaveBeenCalledWith("answer", question, "B");
    rerender(<QuestionCardView card={question} busy onAction={onAction} />);
    expect((screen.getByRole("button", { name: "提交并讲解" }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("radio", { name: "A. 1" }) as HTMLInputElement).disabled).toBe(true);
  });

  test("题目版本改变后清空选项草稿，不沿用上个版本的答案", () => {
    const { rerender } = render(<QuestionCardView card={card()} onAction={vi.fn()} />);
    fireEvent.click(screen.getByRole("radio", { name: "A. 1" }));
    rerender(<QuestionCardView card={card({ content_sha256: "b".repeat(64) })} onAction={vi.fn()} />);
    expect((screen.getByRole("radio", { name: "A. 1" }) as HTMLInputElement).checked).toBe(false);
    expect((screen.getByRole("button", { name: "提交并讲解" }) as HTMLButtonElement).disabled).toBe(true);
  });
  test("展示题面、选项与来源，未开放答案时不出现答案正文", () => {
    const { container } = render(<QuestionCardView card={card({ source_url: "/source?build=v1" })} />);
    expect(screen.getByText("下列 Python 表达式的值是？")).toBeTruthy();
    expect(screen.getByText("A.")).toBeTruthy();
    expect(screen.getByText("1")).toBeTruthy();
    const source = screen.getByText("题目出处").closest("details")!;
    expect(source.open).toBe(false);
    expect(container.textContent?.match(/2024-2025/g)).toHaveLength(1);
    expect(source.querySelector("a")?.getAttribute("href")).toBe("/source?build=v1&kind=statement&page=1");
    expect(source.querySelector("a[href*='kind=answer']")).toBeNull();
    expect(screen.queryByText("参考答案（已查看，点击展开）")).toBeNull();
  });

  test("查看答案、讲解、变式与保存按钮会带出对应动作", () => {
    const onAction = vi.fn();
    render(<QuestionCardView card={card()} busy={false} onAction={onAction} />);
    expect(screen.getByText("更多操作").closest("details")?.open).toBe(false);
    expect(screen.getAllByText("讲解这道题")).toHaveLength(1);
    expect(screen.getAllByText("查看参考答案")).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "讲解这道题" }));
    fireEvent.click(screen.getByRole("button", { name: "查看参考答案" }));
    fireEvent.click(screen.getByRole("button", { name: "生成一道变式" }));
    fireEvent.click(screen.getByRole("button", { name: "保存到错题本" }));
    expect(onAction.mock.calls.map((call) => call[0])).toEqual([
      "explain",
      "view",
      "exercise",
      "record",
    ]);
  });

  test("仅展示已开放的参考答案，缺失时隐藏答案入口", () => {
    const { rerender } = render(
      <QuestionCardView
        card={card({
          answer_revealed: true,
          answer_detail: { state: "original", text: "B" },
        })}
      />,
    );
    expect(screen.getByText("参考答案（已查看，点击展开）")).toBeTruthy();
    expect(screen.getByText("B")).toBeTruthy();

    rerender(
      <QuestionCardView
        card={card({ answer: { state: "missing", available: false } })}
      />,
    );
    expect(screen.queryByText("原卷未提供答案")).toBeNull();
    expect(screen.queryByText(/这份原卷没有提供参考答案/)).toBeNull();
  });

  test("编程题答案渲染代码块而不是参考代码占位符", () => {
    render(
      <QuestionCardView
        card={card({
          question_type: "code",
          answer_revealed: true,
          answer_detail: { state: "original", text: "[参考代码]" },
          code_blocks: [
            {
              block_id: "b1",
              method: 1,
              method_label: "方法一：循环",
              kind: "function",
              name: "solve",
              text: "def solve():\n    return 1",
              pages: [3],
              depends_on: [],
            },
            {
              block_id: "b2",
              method: 1,
              method_label: "方法一：循环",
              kind: "statement",
              name: "main",
              text: "print(solve())",
              pages: [3],
              depends_on: ["b1"],
            },
          ],
          code_annotations: [{ role: "说明", text: "保持缩进", page: 3 }],
        })}
      />,
    );
    expect(screen.getByText("方法一：循环")).toBeTruthy();
    const code = screen.getByText(/def solve\(\):/);
    expect(code.textContent).toContain("    return 1");
    expect(screen.getByText("print(solve())")).toBeTruthy();
    expect(screen.queryByText(/依赖：b1/)).toBeNull();
    expect(screen.queryByText("[参考代码]")).toBeNull();
  });

  test("题面图加载失败时给出原卷核对提示", () => {
    render(
      <QuestionCardView
        card={card({
          assets: [
            {
              asset_id: "asset-1",
              page: 1,
              description: "题面图",
              url: "/api/assets/1",
            },
          ],
        })}
      />,
    );
    fireEvent.error(screen.getByAltText("题面图"));
    expect(screen.getByText(/题图加载失败，可打开原卷第 1 页核对/)).toBeTruthy();
  });

  test("展示知识点标签并隐藏冗余底部原卷与页码区块", () => {
    render(
      <QuestionCardView
        card={card({
          knowledge_points: [
            { slug: "loop", name: "循环", status: "candidate" },
          ],
        })}
      />,
    );
    expect(screen.getByText("循环")).toBeTruthy();
    expect(screen.queryByText(/（候选）/)).toBeNull();
    expect(screen.queryByText(/题面第 1 页/)).toBeNull();
    expect(screen.queryByText("原卷与答案页（点击展开）")).toBeNull();
  });
});

describe("QuestionResultList", () => {
  test("按顺序编号并允许直接选第几道或直接讲解", () => {
    const onAction = vi.fn();
    render(
      <QuestionResultList
        cards={[
          card(),
          card({
            question_id: "py-2024-2025-s1-final-choice-2",
            number_label: "2",
            statement: "第二道题",
            selected: false,
          }),
        ]}
        status="ok"
        onAction={onAction}
      />,
    );
    expect(screen.getByText(/相关真题（共 2 道）/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "选第 2 道题" }));
    expect(onAction).toHaveBeenCalledWith(
      "select",
      expect.objectContaining({
        question_id: "py-2024-2025-s1-final-choice-2",
      }),
    );
  });
});

test("非选择题作答区与变式统一，隐藏底部原卷与答案页冗余折叠块", () => {
  const onAction = vi.fn();
  render(
    <QuestionCardView
      card={card({
        question_type: "fill",
        options: [],
        source_url: "/api/conversations/c/questions/q/source?build=iv-old",
        source_views: [{ kind: "answer", page: 2, viewed_at: "2026-10-27T10:00:00+08:00", may_show_answer: true }],
      })}
      onAction={onAction}
    />,
  );
  expect(screen.queryByText("原卷与答案页（点击展开）")).toBeNull();
  expect(screen.queryByText(/已查看原卷来源/)).toBeNull();
  fireEvent.change(screen.getByLabelText("最终答案"), { target: { value: "42" } });
  fireEvent.click(screen.getByRole("button", { name: "提交作答并评价" }));
  expect(onAction).toHaveBeenCalledWith("answer", expect.objectContaining({ question_type: "fill" }), "42");
});

test("理工科解答题、证明题与判断题标签及 LaTeX 公式正常渲染", () => {
  const { container, rerender } = render(
    <QuestionCardView
      card={card({
        question_id: "math-bi-20250116-final-solve-01",
        question_type: "solve",
        number_label: "1",
        statement: String.raw`求极限 $\lim_{x \to 0} \frac{\sin x}{x}$。`,
        options: [],
        source: {
          paper_id: "math-bi-20250116-final",
          paper_title: "2024-2025学年第一学期《高等数学BⅠ》期末试题及答案",
          exam_type: "final",
          academic_year: "2024-2025",
          question_number: "1",
          may_show_answer: true,
        },
      })}
    />,
  );
  expect(screen.getByText(/第 1 题 · 解答题/)).toBeTruthy();
  expect(container.querySelector(".katex")).toBeTruthy();

  rerender(
    <QuestionCardView
      card={card({
        question_id: "geo-2022-2023-s2-final-proof-02",
        question_type: "proof",
        number_label: "2",
        statement: "证明矩阵 $A$ 与 $B$ 有相同特征向量。",
        options: [],
      })}
    />,
  );
  expect(screen.getByText(/第 2 题 · 证明题/)).toBeTruthy();

  rerender(
    <QuestionCardView
      card={card({
        question_id: "phys-judge-01",
        question_type: "judge",
        number_label: "3",
        statement: "保守力做功与路径无关。",
        options: [],
      })}
    />,
  );
  expect(screen.getByText(/第 3 题 · 判断题/)).toBeTruthy();
});
