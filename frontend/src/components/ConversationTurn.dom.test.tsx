import type { ComponentProps } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, test, vi } from "vitest";
import ConversationTurn from "./ConversationTurn";
import ExerciseAttemptReceipt from "./ExerciseAttemptReceipt";
import type {
  ConversationTurn as StoredTurn,
  ExerciseAttemptView,
  ExerciseEvaluation,
  ExerciseView,
  QuestionCard,
} from "../lib/conversationsApi";

function evaluation(overrides: Partial<ExerciseEvaluation> = {}): ExerciseEvaluation {
  return {
    is_correct: true,
    final_answer_assessment: "答案正确。",
    step_by_step_analysis: "步骤完整。",
    guidance: "继续保持。",
    needs_supplement: false,
    ...overrides,
  };
}

function exercise(overrides: Partial<ExerciseView> = {}): ExerciseView {
  return {
    id: "exercise-1",
    conversation_id: "conversation-1",
    problem_id: "problem-1",
    root_problem_id: "problem-1",
    statement_text: "计算极限 lim x→0 sin(3x)/x",
    knowledge_point: "重要极限",
    status: "pending_answer",
    answered_after_revealed: false,
    attachments: [],
    created_at: "2026-10-25T12:00:00+00:00",
    updated_at: "2026-10-25T12:00:00+00:00",
    ...overrides,
  };
}

function attempt(overrides: Partial<ExerciseAttemptView> = {}): ExerciseAttemptView {
  return {
    id: "attempt-1",
    attempt_no: 1,
    kind: "initial",
    student_answer_text: "3",
    student_solution_text: "使用重要极限。",
    answered_after_revealed: false,
    evaluation: evaluation(),
    request_id: "turn-answer",
    attachments: [],
    created_at: "2026-10-25T12:01:00+00:00",
    updated_at: "2026-10-25T12:01:00+00:00",
    ...overrides,
  };
}

function turn(overrides: Partial<StoredTurn> = {}): StoredTurn {
  return {
    request_id: "turn-1",
    seq: 1,
    kind: "dynamic",
    query: "我要做一道类似题",
    status: "completed",
    result: null,
    tutoring: null,
    exercise: null,
    error: null,
    started_at: "2026-10-25T12:00:00+00:00",
    finished_at: "2026-10-25T12:00:01+00:00",
    ...overrides,
  };
}

const noop = () => undefined;

function renderTurn(props: Partial<ComponentProps<typeof ConversationTurn>> = {}) {
  return render(
    <ConversationTurn
      turn={turn()}
      onDownload={noop}
      onRetry={noop}
      onFeedback={noop}
      onRecord={noop}
      onCorrect={noop}
      onSupplement={noop}
      onNew={noop}
      onIntentChoice={noop}
      onOpenRecord={noop}
      busy={false}
      {...props}
    />,
  );
}

function questionCard(overrides: Partial<QuestionCard> = {}): QuestionCard {
  return {
    question_id: "q-choice-1", build_id: "iv-0123456789abcdef", question_type: "choice",
    number_label: "1", statement: "原卷 Python 特点题", content_sha256: "a".repeat(64),
    options: [{ label: "A", text: "支持中文" }, { label: "B", text: "执行高效" }],
    code_lines: [], blank_marks: [], formulas: [], assets: [], knowledge_points: [],
    pages: { statement: [3], answer: [11] }, answer: { state: "original", available: true },
    review: { status: "approved", approved: true, stale: false },
    source: { paper_id: "paper", question_number: "1", may_show_answer: true }, content_issues: [],
    ...overrides,
  };
}

describe("会话轮次的展示修正", () => {
  test("冲刺完成先显示总进度，再显示本题评价", () => {
    const { container } = renderTurn({
      turn: turn({ assistant_message: "答案正确，步骤完整。" }),
      planCompletion: "冲刺完成 · 过关 2/2",
    });
    const completion = screen.getByText("冲刺完成 · 过关 2/2");
    const feedback = container.querySelector(".assistant-prose");
    expect(completion.getAttribute("role")).toBe("status");
    expect(feedback && completion.compareDocumentPosition(feedback) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  test("冲刺提案由确认卡承载，即使历史轮次仍标记待补充", () => {
    renderTurn({
      turn: turn({
        business_status: "needs_input",
        retry_hint: "请补充信息后继续。",
        assistant_message: "已为你整理提案，每日 120 分钟。",
        composite_results: [{ action: "propose_study_plan", status: "clarification", message: "待补充" }],
      }),
      pendingActions: [{
        id: "plan-action", conversation_id: "conversation", turn_request_id: "turn-1",
        action_type: "study_plan_create", status: "confirmed", title: "确认高数冲刺计划",
        consequence: "", options: [], defaults: {}, editable_fields: [], created_at: "2026-10-25",
        result: { course: "高等数学", target_date: "2026-12-12", daily_minutes: 90 },
      }],
      onConfirmPendingAction: noop,
      onCancelPendingAction: noop,
    });
    expect(screen.getByText("目标 2026-12-12 · 每日 90 分钟")).toBeTruthy();
    expect(screen.queryByText("待补充")).toBeNull();
    expect(screen.queryByText("请补充信息后继续。")).toBeNull();
    expect(screen.queryByText(/120 分钟/)).toBeNull();
  });

  test("只收起服务端生成的开题回执，保留换会话带回的作答和真实输入", () => {
    const question = questionCard({ selected: true, source_request_id: "opening" });
    const opening = "已从《高数》冲刺计划继续单元「极限」，为你打开第 1 题（可在下方真题卡直接作答或请求讲解）。";
    const history = "已同步你此前在本题提交的作答记录：「上次选 A」。";
    const query = "继续冲刺单元：极限";
    const opened = turn({
      request_id: "opening", query, assistant_message: `${opening}\n\n${history}`, question,
      question_results: [question],
      composite_results: [{ action: "search_questions", status: "success", message: opening,
        details: { plan_id: "plan", plan_item_id: "unit", question_id: question.question_id } }],
    });
    const synthetic = renderTurn({ turn: opened });
    expect(screen.queryByText(query)).toBeNull();
    expect(screen.queryByText(opening)).toBeNull();
    expect(screen.getAllByText(question.statement)).toHaveLength(1);
    expect(screen.getByText(history)).toBeTruthy();
    synthetic.unmount();

    const input = renderTurn({ turn: { ...opened, composite_results: [] } });
    expect(screen.getByText(query)).toBeTruthy();
    input.unmount();
    renderTurn({ turn: { ...opened, status: "failed", error: { code: "FAILED", message: "题库暂时不可用" } } });
    expect(screen.getByText("题库暂时不可用")).toBeTruthy();
  });

  test("同轮成功锁定目标题后收起中间候选", () => {
    const selected = questionCard({ selected: true });
    const other = questionCard({ question_id: "q-choice-2", number_label: "2", statement: "中间候选不铺开" });
    renderTurn({ turn: turn({ question_results: [selected, other], question: selected,
      composite_results: [{ action: "search_questions", status: "success", message: "查到候选", details: {} },
        { action: "select_question", status: "success", message: "已选中", details: {} }] }) });
    expect(screen.getByText(selected.statement)).toBeTruthy();
    expect(screen.queryByText(other.statement)).toBeNull();
  });

  test("后续轮次只显示同版本题目引用和回到题目动作，不暴露内部状态词", () => {
    const question = questionCard({ selected: true, answer_revealed: true,
      answer_detail: { state: "original", text: "ANSWER-ONCE" } });
    const key = `${question.question_id}:${question.build_id}:${question.content_sha256}`;
    const jump = vi.fn();
    renderTurn({ turn: turn({ request_id: "followup", kind: "explain_question", question }),
      questionOwners: new Map([[key, "owner"]]), questionSnapshots: new Map([[key, question]]),
      onJumpToQuestion: jump });
    expect(screen.queryByText(question.statement)).toBeNull();
    expect(screen.queryByText("ANSWER-ONCE")).toBeNull();
    expect(screen.queryByText("答案已查看")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "回到题目" }));
    expect(jump).toHaveBeenCalledWith(key);
  });

  test("跨轮主卡合并最新答案状态时仍保留原卡动作来源", () => {
    const original = questionCard({ selected: true, source_request_id: "original-search" });
    const key = `${original.question_id}:${original.build_id}:${original.content_sha256}`;
    const onQuestionAction = vi.fn();
    renderTurn({ turn: turn({ request_id: "owner", question: original }),
      questionOwners: new Map([[key, "owner"]]),
      questionSnapshots: new Map([[key, { ...original, source_request_id: "later-search",
        answer_revealed: true, answer_detail: { state: "original", text: "A" } }]]), onQuestionAction });
    fireEvent.click(screen.getByRole("button", { name: "保存到错题本" }));
    expect(onQuestionAction.mock.calls[0][1].source_request_id).toBe("original-search");
    expect(screen.getByText("参考答案（已查看，点击展开）")).toBeTruthy();
  });
  test("检索结果和自动选中同一版本时只显示一张，并可在这张卡提交答案", () => {
    const candidate = questionCard();
    const selected = questionCard({ selected: true });
    const onQuestionAction = vi.fn();
    renderTurn({ turn: turn({ question_results: [candidate], question: selected,
      question_result_status: "ok" }), onQuestionAction });
    expect(screen.getAllByText("原卷 Python 特点题")).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "选第 1 道题" })).toBeNull();
    fireEvent.click(screen.getByRole("radio", { name: "B. 执行高效" }));
    fireEvent.click(screen.getByRole("button", { name: "提交并讲解" }));
    expect(onQuestionAction).toHaveBeenCalledWith("answer", selected, "B");
  });

  test("同号不同版本不会被误合并", () => {
    renderTurn({ turn: turn({ question_results: [questionCard()],
      question: questionCard({ build_id: "iv-fedcba9876543210", statement: "另一版本题面" }) }) });
    expect(screen.getByText("原卷 Python 特点题")).toBeTruthy();
    expect(screen.getByText("另一版本题面")).toBeTruthy();
  });
  test("内部动作名转成中文，重复的动作消息只出现一次", () => {
    const { container } = renderTurn({
      turn: turn({
        assistant_message: "已生成针对性练习题（待作答）",
        composite_results: [
          {
            action: "generate_exercise",
            status: "success",
            message: "已生成针对性练习题（待作答）",
          },
          {
            action: "record_mistake",
            status: "success",
            message: "已保存到错题本。",
          },
        ],
      }),
    });

    expect(screen.getAllByText("已生成针对性练习题（待作答）")).toHaveLength(1);
    expect(screen.queryByText("生成练习")).toBeNull();
    expect(screen.queryByText("已保存到错题本。")).toBeNull();
    expect(screen.queryByText("保存到错题本")).toBeNull();
    expect(container.textContent).not.toContain("generate_exercise");
    expect(container.textContent).not.toContain("record_mistake");
  });

  test("查询结果与自然语言回复完全相同时不重复渲染，且不暴露试卷 ID", () => {
    const { container } = renderTurn({
      turn: turn({
        kind: "query",
        query: "找高数期末试卷",
        assistant_message: "找到 1 份匹配的高数试卷。",
        result: {
          type: "result",
          kind: "found",
          message: "找到 1 份匹配的高数试卷。",
          filters: null,
          total: 1,
          items: [
            {
              id: "paper-internal-id",
              title: "高等数学（上）期末试卷",
              course: "高等数学",
              academic_year: "2024-2025",
              exam_type: "final",
              exam_date: null,
              download_url: "/api/papers/paper-internal-id/download",
            },
          ],
        },
      }),
    });

    expect(screen.getAllByText("找到 1 份匹配的高数试卷。")).toHaveLength(1);
    expect(screen.getByText("查询结果")).toBeTruthy();
    expect(screen.getByText("高等数学（上）期末试卷")).toBeTruthy();
    // 目录没有登记日期时如实说明
    expect(screen.getByText("时间待补充")).toBeTruthy();
    expect(container.textContent).not.toContain("paper-internal-id");
  });

  test("失败原因直接可见，不暴露内部错误码", () => {
    renderTurn({
      turn: turn({
        status: "failed",
        assistant_message: null,
        error: { code: "MODEL_TIMEOUT", message: "模型响应超时，请重试。" },
      }),
    });

    expect(screen.getByText("模型响应超时，请重试。")).toBeTruthy();
    expect(screen.queryByText(/MODEL_TIMEOUT/)).toBeNull();
  });

  test("动作结果整段被叙事包含时只保留叙事，仍标明未完成", () => {
    renderTurn({
      turn: turn({
        assistant_message:
          "抱歉，以下操作没有完成：这道练习题已经完成评价；如需继续练习，请生成新的类似题。。依赖未成功步骤的后续动作已跳过。",
        composite_results: [
          {
            action: "evaluate_exercise",
            status: "failed",
            message: "这道练习题已经完成评价；如需继续练习，请生成新的类似题。",
          },
        ],
      }),
    });

    expect(
      screen.getAllByText(/这道练习题已经完成评价/).length,
    ).toBe(1);
    expect(screen.getAllByText("未完成").length).toBeGreaterThanOrEqual(1);
    expect(screen.queryByText("评价作答")).toBeNull();
  });

  test("只带练习上下文的追问轮次不重复展示题目卡片提示", () => {
    renderTurn({
      turn: turn({
        kind: "followup",
        exercise: exercise({ status: "submitted", evaluation: evaluation() }),
      }),
      exerciseRole: "reference",
    });

    expect(screen.queryByText(/都在上方题目卡片中/)).toBeNull();
    expect(screen.queryByText("AI 生成类似题")).toBeNull();
  });

  test("已评价的练习不再展示提交答案/看答案建议，旧轮次也没有建议", () => {
    const submitted = exercise({
      status: "submitted",
      evaluation: evaluation(),
      attempts: [attempt()],
    });
    const suggestions = [
      { label: "提交我的答案", action: "提交我的答案", target_id: "exercise-1" },
      { label: "直接看答案", action: "直接看答案", target_id: "exercise-1" },
      { label: "保存到错题本", action: "保存到错题本", target_id: "problem-1" },
    ];

    const { rerender } = renderTurn({
      turn: turn({ exercise: submitted, suggestions }),
    });
    expect(screen.queryByRole("button", { name: "提交我的答案" })).toBeNull();
    expect(screen.queryByRole("button", { name: "直接看答案" })).toBeNull();

    rerender(
      <ConversationTurn
        turn={turn({ exercise: exercise(), suggestions })}
        onDownload={noop}
        onRetry={noop}
        onFeedback={noop}
        onRecord={noop}
        onCorrect={noop}
        onSupplement={noop}
        onNew={noop}
        onIntentChoice={noop}
        onOpenRecord={noop}
        isLatestTurn={false}
        busy={false}
      />,
    );
    expect(screen.queryByRole("button", { name: "提交我的答案" })).toBeNull();

    rerender(
      <ConversationTurn
        turn={turn({ exercise: exercise(), suggestions })}
        onDownload={noop}
        onRetry={noop}
        onFeedback={noop}
        onRecord={noop}
        onCorrect={noop}
        onSupplement={noop}
        onNew={noop}
        onIntentChoice={noop}
        onOpenRecord={noop}
        isLatestTurn
        busy={false}
      />,
    );
    expect(screen.getByRole("button", { name: "提交我的答案" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "直接看答案" })).toBeTruthy();
  });

  test("建议按钮绑定到本轮对象：看解答和提交答案不再按文字重发", () => {
    const onSuggestionClick = vi.fn();
    renderTurn({
      turn: turn({
        exercise: exercise(),
        suggestions: [{ label: "提交我的答案", action: "提交我的答案", target_id: null }],
      }),
      onSuggestionClick,
    });

    fireEvent.click(screen.getByRole("button", { name: "提交我的答案" }));
    expect(onSuggestionClick).toHaveBeenCalledWith(
      expect.objectContaining({ request_id: "turn-1" }),
      expect.objectContaining({ label: "提交我的答案" }),
    );
  });

  test("作答回执只展示本次提交和评价，并能回到题目订正", () => {
    const onJump = vi.fn();
    const onCorrect = vi.fn();
    render(
      <ExerciseAttemptReceipt
        exercise={exercise({ status: "submitted" })}
        attempt={attempt()}
        onJump={onJump}
        onCorrect={onCorrect}
      />,
    );

    expect(screen.getByText("第 1 次作答 · 首次作答")).toBeTruthy();
    expect(screen.getByText("3")).toBeTruthy();
    expect(screen.getByText("答案正确。")).toBeTruthy();
    // 回执不放作答表单，避免和题目主卡重复
    expect(screen.queryByLabelText("最终答案")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "回到题目" }));
    expect(onJump).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "回到题目并订正" }));
    expect(onCorrect).toHaveBeenCalledTimes(1);
  });

  test("讲解轮次不再在卡片外重复展示来源标签，并过滤重复建议按钮", () => {
    renderTurn({
      turn: turn({
        assistant_message: "已讲解。",
        tutoring: {
          kind: "explanation",
          problem: {
            id: "problem-1",
            root_problem_id: "root-1",
            version: 1,
            status: "explained",
            clarity: "clear",
            statement_text: "求极限 lim x->0 sin(x)/x",
            student_answer_text: null,
            solution_text: null,
            attachments: [],
            source: {
              type: "registered_paper",
              paper_id: "paper-1",
              paper_title: "2024-2025 高等数学期末",
            },
            self_reported_understood: false,
            created_at: "2026-10-25T12:00:00+00:00",
            updated_at: "2026-10-25T12:00:00+00:00",
          },
          knowledge_points: [{ name: "重要极限", explanation: "基本极限公式" }],
          steps: [{ index: 1, title: "套用公式", content: "直接得 1" }],
          final_answer: "1",
          error_analysis: null,
          uncertainties: [],
          self_reported_understood: false,
          record_id: null,
        },
        suggestions: [
          { label: "讲解这道题", action: "讲解这道题", target_id: null },
          { label: "保存到错题本", action: "保存到错题本", target_id: null },
          { label: "生成一道变式", action: "生成一道变式", target_id: null },
        ],
      }),
    });

    expect(screen.getAllByText(/来源：2024-2025 高等数学期末/)).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "讲解这道题" })).toBeNull();
    expect(screen.queryByRole("button", { name: "保存到错题本" })).toBeNull();
    expect(screen.getByRole("button", { name: "生成一道变式" })).toBeTruthy();
    // 正常成功轮次不再渲染绿色“成功”状态胶囊
    expect(screen.queryByText("成功")).toBeNull();
  });
});

describe("真题讲解正文与讲解卡片不重复展开", () => {
  function explanationTurn(message: string) {
    const problem = {
      id: "problem-1",
      root_problem_id: "root-1",
      version: 1,
      status: "explained",
      clarity: "clear",
      statement_text: "原卷 Python 特点题",
      student_answer_text: null,
      solution_text: null,
      attachments: [],
      source: { type: "none" as const },
      self_reported_understood: false,
      created_at: "2026-10-25T12:00:00+00:00",
      updated_at: "2026-10-25T12:00:00+00:00",
    };
    return turn({
      kind: "explain_question",
      assistant_message: message,
      tutoring: {
        kind: "explanation" as const,
        problem,
        knowledge_points: [{ name: "列表推导", explanation: "先循环再收集" }],
        steps: [{ index: 1, title: "识别形式", content: "这是列表推导式的固定写法" }],
        final_answer: "B",
        error_analysis: null,
        uncertainties: [],
        self_reported_understood: false,
        record_id: null,
      },
    } as Partial<StoredTurn>);
  }

  test.each(["complete", "truncated", "failed"] as const)(
    "旧轮次正文改写了推导，仍只展示一次结构化讲解（%s）",
    (reply_status) => {
      const paraphrase = "先观察公式再检查选项。由于循环范围不同，本题选 B。";
      const { container } = renderTurn({ turn: { ...explanationTurn(paraphrase), reply_status } });
      expect(screen.queryByText(paraphrase)).toBeNull();
      expect(screen.queryByText(/查看完整解析与答案/)).toBeNull();
      expect(screen.getAllByText("解题步骤")).toHaveLength(1);
      expect(screen.getAllByText("最终答案")).toHaveLength(1);
      expect(container.querySelector(".lesson-sheet")?.textContent).not.toContain("解题步骤");
      expect(screen.getByText("我懂了")).toBeTruthy();
    },
  );

  test("已绑定题库原题的讲解卡只保留学习反馈和收藏动作", () => {
    const question = questionCard({ selected: true });
    renderTurn({ turn: { ...explanationTurn("已讲解。"), question } });
    const lesson = screen.getByRole("button", { name: "我懂了" }).closest(".lesson-sheet");
    expect(lesson?.textContent).toContain("加入错题本");
    expect(lesson?.textContent).not.toContain("开始新题");
    expect(lesson?.textContent).not.toContain("纠正题干");
  });

  test("讲解组合轮保留另一个问题的独立回答", () => {
    renderTurn({
      turn: {
        ...explanationTurn("另一道题可用直接代入。"),
        composite_results: [
          { action: "explain_question", status: "success", message: "已讲解" },
          { action: "followup_problem", status: "success", message: "已回答另一道题" },
        ],
      },
    });
    expect(screen.getByText("另一道题可用直接代入。")).toBeTruthy();
    expect(screen.getAllByText("解题步骤")).toHaveLength(1);
  });

  test("查卷结果卡存在时，清洗历史或流式正文中的重复试卷表格与清单", () => {
    const duplicatedBody = [
      "已找到 1 份高等数学期末试卷：",
      "| 试卷名称 | 学年 |",
      "| --- | --- |",
      "| 2024-2025高数AII期末考试试题 | 2024-2025 |",
      "- 2024-2025高数AII期末考试试题（[下载](/api/papers/math-1/download)）",
    ].join("\n");
    renderTurn({
      turn: turn({
        assistant_message: duplicatedBody,
        result: {
          type: "result",
          kind: "found",
          message: "找到 1 份【高等数学】试卷（期末）。",
          filters: { course: "高等数学", exam_type: "final" },
          total: 1,
          items: [
            {
              id: "math-1",
              title: "2024-2025高数AII期末考试试题",
              course: "高等数学",
              academic_year: "2024-2025",
              exam_type: "final",
              exam_date: null,
              download_url: "/api/papers/math-1/download",
            },
          ],
        },
      }),
    });
    expect(screen.getAllByText("2024-2025高数AII期末考试试题")).toHaveLength(1);
    expect(screen.getByText("已找到 1 份高等数学期末试卷：")).toBeTruthy();
  });

  test("正文非空且 introduce 成功时不展示底部重复条，缺正文时也不泄露内部动作名", () => {
    const { rerender } = renderTurn({
      turn: turn({
        assistant_message: "高等数学馆藏 14 份真题试卷，可以直接查看或下载原卷来复习。",
        composite_results: [
          {
            action: "introduce",
            status: "success",
            message: "已确认复习科目为【高等数学】；馆藏真题试卷 14 份",
          },
        ],
      }),
    });

    expect(screen.queryByText("介绍可用能力")).toBeNull();
    expect(
      screen.queryByText("已确认复习科目为【高等数学】；馆藏真题试卷 14 份"),
    ).toBeNull();

    rerender(
      <ConversationTurn
        turn={turn({
          assistant_message: "",
          composite_results: [
            {
              action: "introduce",
              status: "success",
              message: "已确认复习科目为【高等数学】；馆藏真题试卷 14 份",
            },
          ],
        })}
        onDownload={noop}
        onRetry={noop}
        onFeedback={noop}
        onRecord={noop}
        onCorrect={noop}
        onSupplement={noop}
        onNew={noop}
        onIntentChoice={noop}
        onOpenRecord={noop}
        isLatestTurn
        busy={false}
      />,
    );

    expect(screen.queryByText("介绍可用能力")).toBeNull();
    expect(screen.getByText(/已确认复习科目为【高等数学】/)).toBeTruthy();
  });

  test("R008 B：双源引用渲染可打开的讲义原页链接、真题跳转及删源不可用态", () => {
    const onJumpToQuestion = vi.fn();
    renderTurn({
      onJumpToQuestion,
      turn: turn({
        assistant_message: "结合讲义 [M1] 与往年真题 [Q1] 分析如下。",
        rag_citations: [
          {
            id: "M1",
            source_type: "material_page",
            label: "《高数第三章.pdf》第 12 页",
            available: true,
            material_id: "mat-123",
            material_title: "高数第三章.pdf",
            page_no: 12,
            text_source: "ocr",
            formula_warning: true,
          },
          {
            id: "Q1",
            source_type: "question",
            label: "《2023-2024 高数期末》 第 3 题",
            available: true,
            question_id: "q-mvt-3",
            build_id: "build-v1",
            content_sha256: "b".repeat(64),
          },
          {
            id: "M2",
            source_type: "material_page",
            label: "《旧讲义.pdf》第 5 页",
            available: false,
            unavailable_reason: "原资料已删除或当前会话无访问权限",
            material_id: "mat-deleted",
            page_no: 5,
          },
        ],
      }),
    });

    const m1Link = screen.getByRole("link", { name: /\[M1\].*高数第三章\.pdf.*第 12 页/ });
    expect(m1Link.getAttribute("href")).toBe("/api/materials/pdfs/mat-123/file#page=12");
    expect(m1Link.textContent).toContain("OCR");
    expect(m1Link.textContent).toContain("核对公式");

    const q1Btn = screen.getByRole("button", { name: /\[Q1\].*2023-2024 高数期末.*第 3 题/ });
    fireEvent.click(q1Btn);
    expect(onJumpToQuestion).toHaveBeenCalledWith(`q-mvt-3:build-v1:${"b".repeat(64)}`);

    const unavailable = screen.getByText(/\[M2\].*原资料已删除或当前会话无访问权限/);
    expect(unavailable.tagName).toBe("SPAN");
    expect(unavailable.getAttribute("data-citation-available")).toBe("false");
  });
});
