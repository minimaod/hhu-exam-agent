import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, test, vi } from "vitest";
import ConversationWorkspace from "../components/ConversationWorkspace";
import type {
  ConversationDetail,
  ConversationSummary,
  ConversationTurn,
  ExerciseView,
  ProblemView,
  QuestionCard,
  TurnResultEvent,
  TutoringResult,
} from "../lib/conversationsApi";
import type { StudyPlanItemView, StudyPlanView } from "../lib/studyPlansApi";

const { listStudyPlans, startStudyPlanItem, requestNextVerificationQuestion } = vi.hoisted(() => ({
  listStudyPlans: vi.fn().mockResolvedValue([]),
  startStudyPlanItem: vi.fn(),
  requestNextVerificationQuestion: vi.fn(),
}));
const { uploadAttachment } = vi.hoisted(() => ({ uploadAttachment: vi.fn() }));
vi.mock("../lib/attachmentsApi", async (importOriginal) => ({
  ...await importOriginal<typeof import("../lib/attachmentsApi")>(), uploadAttachment,
}));
vi.mock("../lib/studyPlansApi", async (importOriginal) => ({
  ...await importOriginal<typeof import("../lib/studyPlansApi")>(),
  listStudyPlans, startStudyPlanItem, requestNextVerificationQuestion,
}));

const { listConversations, getConversation, createConversation, streamTurn, revealExerciseSolution } = vi.hoisted(() => ({
  listConversations: vi.fn(),
  getConversation: vi.fn(),
  createConversation: vi.fn(),
  streamTurn: vi.fn(),
  revealExerciseSolution: vi.fn(),
}));

vi.mock("../lib/conversationsApi", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../lib/conversationsApi")>();
  return {
    ...actual,
    listConversations,
    getConversation,
    createConversation,
    streamTurn,
    revealExerciseSolution,
    createRequestId: () => "11111111-1111-4111-8111-111111111111",
  };
});

const A: ConversationSummary = {
  id: "conversation-a",
  title: "会话 A",
  created_at: "2026-10-24T12:00:00+00:00",
  updated_at: "2026-10-24T12:00:00+00:00",
};

const B: ConversationSummary = {
  id: "conversation-b",
  title: "会话 B",
  created_at: "2026-10-24T12:00:00+00:00",
  updated_at: "2026-10-24T12:00:00+00:00",
};

function detail(conversation: ConversationSummary): ConversationDetail {
  return {
    conversation,
    turns: [],
    active_problem: null,
    record: null,
  };
}

function problem(id: string, statement: string): ProblemView {
  return {
    id,
    root_problem_id: id,
    version: 1,
    statement_text: statement,
    status: "explained",
    clarity: "clear",
    source: { type: "none", text: null, paper_id: null, paper_title: null },
    attachments: [],
    student_answer_text: null,
    solution_text: null,
    self_reported_understood: false,
    created_at: "2026-10-24T12:00:00+00:00",
    updated_at: "2026-10-24T12:00:00+00:00",
  };
}

function storedTurn(
  requestId: string,
  seq: number,
  item: ProblemView,
): ConversationTurn {
  const tutoring: TutoringResult = {
    kind: "explanation",
    problem: item,
    knowledge_points: [{ name: "知识点", explanation: "说明" }],
    steps: [{ index: 1, title: "步骤", content: "内容" }],
    final_answer: "1",
    error_analysis: null,
    uncertainties: [],
    self_reported_understood: false,
    record_id: null,
  };
  return {
    request_id: requestId,
    seq,
    kind: "problem",
    query: item.statement_text,
    status: "completed",
    result: null,
    tutoring,
    error: null,
    started_at: "2026-10-24T12:00:00+00:00",
    finished_at: "2026-10-24T12:00:01+00:00",
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe("R009 评价旁继续", () => {
  const created = A.created_at;
  const openedQuestion = (id: string, requestId: string): QuestionCard => ({
    question_id: id, build_id: "v1", content_sha256: id.repeat(16),
    selected: true, source_request_id: requestId, number_label: id,
    question_type: "solve", statement: `隔离题面 ${id}`,
    options: [], code_lines: [], blank_marks: [], formulas: [], assets: [],
    pages: { statement: [1], answer: [] }, knowledge_points: [],
    answer: { state: "missing", available: false },
    review: { status: "published", approved: true, stale: false },
    source: { paper_id: "paper", question_number: id, may_show_answer: false },
    content_issues: [],
  });
  const q1 = openedQuestion("q1", "q1-open");
  const q2 = openedQuestion("q2", "q2-open");
  const q3 = openedQuestion("q3", "q3-open");
  const opened = (question: QuestionCard, seq: number): ConversationTurn => ({
    ...storedTurn(question.source_request_id!, seq, problem("open", "")),
    kind: "dynamic", query: "开始冲刺单元：极限", question, tutoring: null,
    question_results: [question],
    assistant_message: `已从《高数》冲刺计划开始单元「极限」，为你打开第 ${question.number_label} 题（可在下方真题卡直接作答或请求讲解）。`,
    composite_results: [{ action: "search_questions", status: "success", message: "已打开",
      details: { plan_id: "plan", plan_item_id: "limits", question_id: question.question_id } }],
  });
  const assessed = (question: QuestionCard, seq: number): ConversationTurn => ({
    ...storedTurn(`${question.question_id}-assessed`, seq, {
      ...problem(`${question.question_id}-problem`, question.statement),
      student_answer_text: "原作答", solution_text: "原过程",
    }),
    kind: "explain_question",
    query: "请核对原作答",
    question: { ...question, answer_revealed: true, answer_detail: { state: "original", text: "已允许的答案" } },
  });
  const item = (id: string, status: StudyPlanItemView["status"], question?: QuestionCard): StudyPlanItemView => ({
    id, plan_id: "plan", sort_order: id === "limits" ? 0 : 1,
    knowledge_point: id === "limits" ? "极限" : "导数", estimated_minutes: 30,
    status, priority_reason: "", evidence: {},
    active_question_id: question?.question_id, active_build_id: question?.build_id,
    active_content_sha256: question?.content_sha256, active_conversation_id: question ? A.id : null,
    created_at: created, updated_at: created,
  });
  const plan = (...items: StudyPlanItemView[]): StudyPlanView => ({
    id: "plan", course: "高数", target_date: "2026-12-10", daily_minutes: 90,
    version: 1, status: "active", items, profile_snapshot: {}, deferred_items: [],
    counts: { total: 2, passed: items.filter(({ status }) => status === "passed").length,
      pending: 0, in_progress: 0, needs_review: 0, skipped: 0 },
    created_at: created, updated_at: created,
  });
  const anchor = (question: QuestionCard) => `question-${question.question_id}:${question.build_id}:${question.content_sha256}`;
  const history = (conversation: ConversationSummary, question: QuestionCard | null, ...turns: ConversationTurn[]) =>
    ({ ...detail(conversation), active_question: question, turns });
  const renderWorkspace = () => render(<ConversationWorkspace downloads={{}} onDownload={vi.fn()} onOpenRecord={vi.fn()} />);

  afterEach(() => {
    listStudyPlans.mockReset().mockResolvedValue([]);
    startStudyPlanItem.mockReset();
    requestNextVerificationQuestion.mockReset();
    uploadAttachment.mockReset();
  });

  test("首次在首页发送复习需求时只创建一个会话，沿用刚输入的内容", async () => {
    listConversations.mockResolvedValue({ items: [], total: 0 });
    const created = deferred<ConversationSummary>();
    createConversation.mockReturnValue(created.promise);
    streamTurn.mockClear().mockReturnValue(new Promise<TurnResultEvent>(() => undefined));
    render(<ConversationWorkspace storageKey="r009-starter-test" downloads={{}} onDownload={vi.fn()} onOpenRecord={vi.fn()} />);
    fireEvent.change(screen.getByRole("textbox", { name: "学习指令" }), { target: { value: "高数 7 天，每天 2 小时" } });
    const send = screen.getByRole("button", { name: "发送" });
    fireEvent.click(send);
    fireEvent.click(send);
    expect(createConversation).toHaveBeenCalledTimes(1);
    await act(async () => created.resolve(A));
    await waitFor(() => expect(streamTurn).toHaveBeenCalledTimes(1));
    expect(streamTurn.mock.calls[0][0]).toMatchObject({ conversationId: A.id, query: "高数 7 天，每天 2 小时" });
    localStorage.removeItem("r009-starter-test");
  });

  test("定位原题关键步骤，新题只在对应作答区落位，反馈只突出一个主操作", async () => {
    const flags: string[] = [];
    const previousScroll = HTMLElement.prototype.scrollIntoView;
    HTMLElement.prototype.scrollIntoView = function () {
      flags.push(this.closest("article")?.id ?? this.id);
    };
    try {
      listConversations.mockResolvedValue({ items: [A, B] });
      const q1Feedback = assessed(q1, 2);
      const q2Feedback = assessed(q2, 4);
      const derivative = item("derivatives", "pending");
      let limits: StudyPlanItemView = {
        ...item("limits", "in_progress", q1), active_attempt_id: "q1-problem", recent_diagnosis: "insufficient_steps",
      };
      let currentPlan = plan(limits, derivative);
      let currentDetail = history(A, q1, opened(q1, 1), q1Feedback);
      listStudyPlans.mockImplementation(async () => [currentPlan]);
      getConversation.mockImplementation(async (id: string) => id === A.id ? currentDetail : history(B, null));
      const { container } = renderWorkspace();
      fireEvent.click(await screen.findByRole("button", { name: /会话 A/ }));
      const supplement = await screen.findByRole("button", { name: "补充步骤" });
      expect(supplement.closest("[data-turn-request-id]")?.getAttribute("data-turn-request-id")).toBe(q1Feedback.request_id);
      expect(supplement.classList.contains("quiet-button")).toBe(true);
      expect(screen.getByRole("button", { name: "继续练习" }).classList.contains("primary-button")).toBe(true);
      expect(container.querySelectorAll(".question-sheet")).toHaveLength(1);
      expect(screen.queryByRole("button", { name: "选照片" })).toBeNull();
      expect(flags).toEqual([]);
      fireEvent.click(supplement);
      const steps = await screen.findByRole("button", { name: "选照片" });
      expect(screen.getByText("已保留原有文字步骤。")).toBeTruthy();
      expect(screen.getByRole<HTMLInputElement>("textbox", { name: "最终答案" }).value).toBe("原作答");
      await waitFor(() => expect(document.activeElement).toBe(steps));
      expect(flags).toEqual([anchor(q1)]);
      fireEvent.click(screen.getByRole("button", { name: "收起步骤" }));
      fireEvent.click(supplement);
      expect(screen.getByRole("button", { name: "选照片" })).toBeTruthy();
      await waitFor(() => expect(flags).toEqual([anchor(q1), anchor(q1)]));

      limits = { ...limits, status: "needs_review", recent_diagnosis: "concept_confusion",
        attempt_feedback: { action: "verify_with_new_question", message: "本题订正已完成，请换一道同类题独立验证。" } };
      currentPlan = plan(limits, derivative);
      fireEvent.click(screen.getByRole("button", { name: /会话 B/ }));
      await screen.findByRole("button", { name: "换题验证 极限" });
      fireEvent.click(screen.getByRole("button", { name: /会话 A/ }));
      const verify = await screen.findByRole("button", { name: "换题验证" });
      expect(screen.getByText("本题订正已完成，请换一道同类题独立验证。")).toBeTruthy();
      expect(within(screen.getByTestId("study-plan-panel")).queryByRole("button", { name: /换题验证/ })).toBeNull();
      expect(flags).toEqual([anchor(q1), anchor(q1)]);
      requestNextVerificationQuestion.mockImplementation(async () => {
        limits = item("limits", "in_progress", q2);
        currentPlan = plan(limits, derivative);
        currentDetail = history(A, q2, ...currentDetail.turns, opened(q2, 3));
        return { plan: currentPlan, item: limits, status: "opened_real_question", turn_request_id: q2.source_request_id };
      });
      fireEvent.click(verify);
      await waitFor(() => expect(flags).toEqual([anchor(q1), anchor(q1), anchor(q2)]));
      expect(requestNextVerificationQuestion).toHaveBeenCalledWith("plan", "limits", A.id);
      expect(screen.queryByRole("button", { name: "换题验证" })).toBeNull();

      limits = { ...limits, status: "passed", active_attempt_id: "q2-problem", recent_diagnosis: "independent_pass" };
      currentPlan = plan(limits, derivative);
      currentDetail = history(A, q2, ...currentDetail.turns, q2Feedback);
      fireEvent.click(screen.getByRole("button", { name: /会话 B/ }));
      await waitFor(() => expect(container.querySelector(".question-sheet")).toBeNull());
      fireEvent.click(screen.getByRole("button", { name: /会话 A/ }));
      const next = await screen.findByRole("button", { name: "下一单元" });
      expect(next.closest("[data-turn-request-id]")?.getAttribute("data-turn-request-id")).toBe(q2Feedback.request_id);
      startStudyPlanItem.mockImplementation(async () => {
        const nextItem = item("derivatives", "in_progress", q3);
        currentPlan = plan(limits, nextItem);
        // 跨会话响应可以先提供已持久化的开题轮，详情的 active_question 随后才更新。
        currentDetail = history(A, null, ...currentDetail.turns, opened(q3, 5));
        return { plan: currentPlan, item: nextItem, status: "opened_new", turn_request_id: q3.source_request_id };
      });
      fireEvent.click(next);
      await waitFor(() => expect(flags).toEqual([anchor(q1), anchor(q1), anchor(q2), anchor(q3)]));
      expect(startStudyPlanItem).toHaveBeenCalledWith("plan", "derivatives", A.id);
      expect(container.querySelectorAll(".question-sheet")).toHaveLength(3);
    } finally {
      HTMLElement.prototype.scrollIntoView = previousScroll;
    }
  });

  test("刷新恢复当前反馈，换会话后忽略前一会话迟到的定位与提示", async () => {
    const storageKey = "r009-resume-test";
    localStorage.setItem(storageKey, A.id);
    const response = deferred<unknown>();
    const limits = { ...item("limits", "needs_review", q1),
      active_attempt_id: "q1-problem", recent_diagnosis: "concept_confusion" } as const;
    const currentPlan = plan(limits, item("derivatives", "pending"));
    listConversations.mockResolvedValue({ items: [A, B] });
    listStudyPlans.mockResolvedValue([currentPlan]);
    getConversation.mockImplementation(async (id: string) =>
      id === A.id ? history(A, q1, opened(q1, 1), assessed(q1, 2)) : history(B, null));
    requestNextVerificationQuestion.mockReturnValue(response.promise);
    render(<ConversationWorkspace storageKey={storageKey} downloads={{}} onDownload={vi.fn()} onOpenRecord={vi.fn()} />);
    fireEvent.click(await screen.findByRole("button", { name: "换题验证" }));
    fireEvent.click(screen.getByRole("button", { name: /会话 B/ }));
    await act(async () => response.resolve({ plan: currentPlan, item: limits, status: "no_question_available", message: "旧会话提示" }));
    expect(await screen.findByRole("button", { name: "换题验证 极限" })).toBeTruthy();
    expect(screen.queryByText("旧会话提示")).toBeNull();
    expect(startStudyPlanItem).not.toHaveBeenCalled();
    expect(screen.queryByText(q1.statement)).toBeNull();
    localStorage.removeItem(storageKey);
  });

  test("真题过程图失败可重传，照片单独提交和评价失败重试仍绑定原题", async () => {
    const makeUrl = URL.createObjectURL;
    const releaseUrl = URL.revokeObjectURL;
    URL.createObjectURL = vi.fn(() => "blob:question-photo");
    URL.revokeObjectURL = vi.fn();
    listConversations.mockResolvedValue({ items: [A, B] });
    getConversation.mockImplementation(async (id: string) => id === A.id
      ? history(A, q1, opened(q1, 1)) : history(B, q1, opened(q1, 1)));
    uploadAttachment.mockRejectedValueOnce(new Error("图片上传中断")).mockResolvedValue({ id: "photo-1" });
    streamTurn.mockReset().mockRejectedValue(new Error("评价连接中断"));
    const { unmount } = renderWorkspace();
    try {
      fireEvent.click(await screen.findByRole("button", { name: /会话 A/ }));
      const photo = new File(["photo"], "step.jpg", { type: "image/jpeg" });
      fireEvent.click(await screen.findByRole("button", { name: "上传步骤图片" }));
      const card = within(document.getElementById(anchor(q1))!);
      fireEvent.change(card.getByLabelText("选择过程图"), { target: { files: [photo] } });
      const submit = card.getByRole<HTMLButtonElement>("button", { name: /提交作答并评价|正在上传过程图/ });
      expect(submit.disabled).toBe(true);
      fireEvent.click(await card.findByRole("button", { name: "重试" }));
      await waitFor(() => expect(submit.disabled).toBe(false));
      expect(uploadAttachment.mock.calls).toEqual([[A.id, photo], [A.id, photo]]);
      const attached = [{ id: "photo-1", role: "solution" }];
      fireEvent.click(submit);
      await waitFor(() => expect(streamTurn.mock.calls[0]?.[0]).toMatchObject({
        conversationId: A.id, kind: "explain_question", questionId: q1.question_id,
        questionSourceTurn: q1.source_request_id, attachments: attached, studentAnswer: "",
      }));
      await waitFor(() => expect(submit.disabled).toBe(false));
      expect(card.getByRole("button", { name: "预览待提交过程图 1" })).toBeTruthy();
      fireEvent.click(submit);
      await waitFor(() => expect(streamTurn.mock.calls[1]?.[0]).toMatchObject({ attachments: attached }));
      fireEvent.click(screen.getByRole("button", { name: /会话 B/ }));
      const add = await screen.findByRole("button", { name: "上传步骤图片" });
      fireEvent.click(add);
      expect(screen.queryByRole("button", { name: "预览待提交过程图 1" })).toBeNull();
    } finally {
      unmount();
      streamTurn.mockReset();
      URL.createObjectURL = makeUrl;
      URL.revokeObjectURL = releaseUrl;
    }
  });

  test("找题期间手动读取历史时，新题落盘但不移动原视口", async () => {
    const response = deferred<unknown>();
    const limits = { ...item("limits", "in_progress", q1), active_attempt_id: "q1-problem",
      recent_diagnosis: "insufficient_steps" } as const;
    const derivative = item("derivatives", "pending");
    const original = history(A, q1, opened(q1, 1), assessed(q1, 2));
    listConversations.mockResolvedValue({ items: [A] });
    listStudyPlans.mockResolvedValue([plan(limits, derivative)]);
    getConversation.mockResolvedValue(original);
    requestNextVerificationQuestion.mockReturnValue(response.promise);
    const previousScroll = HTMLElement.prototype.scrollIntoView;
    const move = vi.fn();
    HTMLElement.prototype.scrollIntoView = move;
    try {
      renderWorkspace();
      fireEvent.click(await screen.findByRole("button", { name: /会话 A/ }));
      fireEvent.click(await screen.findByRole("button", { name: "继续练习" }));
      expect((screen.getByRole("button", { name: "正在找题…" }) as HTMLButtonElement).disabled).toBe(true);
      fireEvent.wheel(screen.getByTestId("message-scroll"), { deltaY: -240 });
      const openedItem = item("limits", "in_progress", q2);
      getConversation.mockResolvedValue(history(A, q2, ...original.turns, opened(q2, 3)));
      await act(async () => response.resolve({ plan: plan(openedItem, derivative), item: openedItem,
        status: "opened_real_question", turn_request_id: q2.source_request_id }));
      expect(await screen.findByText(q2.statement)).toBeTruthy();
      await act(async () => { await new Promise(requestAnimationFrame); });
      expect(move).not.toHaveBeenCalled();
      expect(requestNextVerificationQuestion).toHaveBeenCalledTimes(1);
    } finally {
      HTMLElement.prototype.scrollIntoView = previousScroll;
    }
  });

  test("步骤不足时同类题无题就自动接其他单元，返回时恢复同一题和原作答", async () => {
    listConversations.mockResolvedValue({ items: [A] });
    const limits = { ...item("limits", "in_progress", q1), active_attempt_id: "q1-problem",
      recent_diagnosis: "insufficient_steps" } as const;
    const derivative = item("derivatives", "pending");
    const feedback = assessed(q1, 2);
    const initialHistory = history(A, q1, opened(q1, 1), feedback);
    listStudyPlans.mockResolvedValue([plan(limits, derivative)]);
    getConversation.mockResolvedValue(initialHistory);
    const previousScroll = HTMLElement.prototype.scrollIntoView;
    const moved: string[] = [];
    HTMLElement.prototype.scrollIntoView = function () { moved.push(this.closest("article")?.id ?? this.id); };
    try {
      const { container } = renderWorkspace();
      fireEvent.click(await screen.findByRole("button", { name: /会话 A/ }));
      const turn = (await screen.findByRole("button", { name: "补充步骤" })).closest<HTMLElement>("[data-turn-request-id]")!;
      expect(within(turn).getByRole("button", { name: "看讲解" }).closest("details")).toBeNull();
      const derivativeOpened = item("derivatives", "in_progress", q3);
      const both = plan(limits, derivativeOpened);
      const secondHistory = history(A, q3, ...initialHistory.turns, opened(q3, 3));
      startStudyPlanItem.mockImplementation(async (_planId: string, itemId: string) => {
        const useOriginal = itemId === limits.id;
        getConversation.mockResolvedValue(useOriginal ? { ...secondHistory, active_question: q1 } : secondHistory);
        return { plan: both, item: useOriginal ? limits : derivativeOpened,
          status: useOriginal ? "resumed_existing" : "opened_real_question",
          turn_request_id: useOriginal ? q1.source_request_id : q3.source_request_id };
      });
      requestNextVerificationQuestion.mockResolvedValue({ plan: plan(limits, derivative), item: limits,
        status: "no_question_available", message: "没有同类题" });
      fireEvent.click(within(turn).getByRole("button", { name: "继续练习" }));
      await waitFor(() => expect(moved).toEqual([anchor(q3)]));
      expect(requestNextVerificationQuestion).toHaveBeenCalledWith("plan", "limits", A.id);
      expect(startStudyPlanItem).toHaveBeenCalledWith("plan", "derivatives", A.id);
      expect(screen.getByText("原单元暂无可用新题，先练「导数」。")).toBeTruthy();
      const panel = within(screen.getByTestId("study-plan-panel"));
      fireEvent.click(panel.getByRole("button", { name: "查看计划" }));
      expect(panel.getByTestId("study-plan-item-limits").dataset.status).toBe("in_progress");
      fireEvent.click(panel.getByRole("button", { name: "继续 极限" }));
      await waitFor(() => expect(moved).toEqual([anchor(q3), anchor(q1)]));
      fireEvent.click(within(turn).getByRole("button", { name: "补充步骤" }));
      const original = document.getElementById(anchor(q1))!;
      expect(within(original).getByText("已保留原有文字步骤。")).toBeTruthy();
      expect(container.querySelectorAll(".question-sheet")).toHaveLength(2);
    } finally {
      HTMLElement.prototype.scrollIntoView = previousScroll;
    }
  });

  test("连续两次步骤不足只在新评价推荐继续，过程仍可选补，同类新题就地打开", async () => {
    const first = assessed(q1, 2);
    const retry = storedTurn("q1-second-assessment", 3, {
      ...problem("q1-latest-problem", q1.statement), student_answer_text: "1", solution_text: "11111",
    }).tutoring as Extract<TutoringResult, { kind: "explanation" }>;
    const second = { ...first, seq: 3, request_id: "q1-second-assessment",
      tutoring: { ...retry, final_answer: "待补充步骤后核对" } };
    const limits = { ...item("limits", "in_progress", q1), active_attempt_id: "q1-latest-problem",
      recent_diagnosis: "insufficient_steps", attempt_feedback: { action: "supplement_steps" } } as const;
    const current = history(A, q1, opened(q1, 1), first, second);
    listConversations.mockResolvedValue({ items: [A] });
    listStudyPlans.mockResolvedValue([plan(limits, item("derivatives", "pending"))]);
    getConversation.mockResolvedValue(current);
    const { container } = renderWorkspace();
    fireEvent.click(await screen.findByRole("button", { name: /会话 A/ }));
    const next = await screen.findByRole("button", { name: "继续练习" });
    expect(next.closest("[data-turn-request-id]")?.getAttribute("data-turn-request-id")).toBe(second.request_id);
    expect(screen.getAllByRole("button", { name: "继续练习" })).toHaveLength(1);
    expect(screen.getByText("作答已保存，本题暂未过关。")).toBeTruthy();
    expect(screen.queryByText("补充关键步骤")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "补充步骤" }));
    expect(within(document.getElementById(anchor(q1))!).getByRole("button", { name: "选照片" })).toBeTruthy();

    requestNextVerificationQuestion.mockImplementation(async () => {
      const newItem = item("limits", "in_progress", q2);
      getConversation.mockResolvedValue(history(A, q2, ...current.turns, opened(q2, 4)));
      return { plan: plan(newItem, item("derivatives", "pending")), item: newItem,
        status: "opened_real_question", turn_request_id: q2.source_request_id };
    });
    fireEvent.click(next);
    expect(await screen.findByText(q2.statement)).toBeTruthy();
    expect(container.querySelectorAll(".question-sheet")).toHaveLength(2);
    expect(startStudyPlanItem).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "继续练习" })).toBeNull();
  });

  test("所有未完成单元都无题时停止找题并留下看讲解和补步骤", async () => {
    const limits = { ...item("limits", "in_progress", q1), active_attempt_id: "q1-problem",
      recent_diagnosis: "insufficient_steps" } as const;
    const derivative = item("derivatives", "pending");
    const current = plan(limits, derivative);
    listConversations.mockResolvedValue({ items: [A] });
    listStudyPlans.mockResolvedValue([current]);
    getConversation.mockResolvedValue(history(A, q1, opened(q1, 1), assessed(q1, 2)));
    requestNextVerificationQuestion.mockResolvedValue({ plan: current, item: limits,
      status: "no_question_available", message: "没有同类题" });
    startStudyPlanItem.mockResolvedValue({ plan: current, item: derivative,
      status: "no_question_available", message: "另一单元也无题" });
    renderWorkspace();
    fireEvent.click(await screen.findByRole("button", { name: /会话 A/ }));
    fireEvent.click(await screen.findByRole("button", { name: "继续练习" }));
    expect(await screen.findByText("暂时没有新的题可以练。")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "继续练习" })).toBeNull();
    expect(screen.getByRole("button", { name: "看讲解" }).classList.contains("primary-button")).toBe(true);
    expect(screen.getByRole("button", { name: "补充步骤" })).toBeTruthy();
    expect(screen.queryByText("其他复习方式")).toBeNull();
    expect(requestNextVerificationQuestion).toHaveBeenCalledTimes(1);
    expect(startStudyPlanItem).toHaveBeenCalledTimes(1);
  });

  test("步骤不足后主动查看解答，仍可练原题并说明过关需要另一题", async () => {
    const revealed: QuestionCard = { ...q1, answer_revealed: true };
    const limits = { ...item("limits", "in_progress", q1), active_attempt_id: "q1-problem",
      recent_diagnosis: "insufficient_steps" } as const;
    const lecture = { ...storedTurn("q1-lecture", 3, problem("q1-lecture-problem", q1.statement)),
      kind: "explain_question" as const, question: revealed };
    listConversations.mockResolvedValue({ items: [A] });
    listStudyPlans.mockResolvedValue([plan(limits, item("derivatives", "pending"))]);
    getConversation.mockResolvedValue(history(A, revealed, opened(q1, 1), { ...assessed(q1, 2), question: q1 }, lecture));
    renderWorkspace();
    fireEvent.click(await screen.findByRole("button", { name: /会话 A/ }));
    const edit = await screen.findByRole("button", { name: "补充步骤" });
    const assessedTurn = edit.closest<HTMLElement>("[data-turn-request-id]")!;
    expect(within(assessedTurn).getByText("已查看解答，可以继续练这题。过关需另做一道题。")).toBeTruthy();
    expect(within(assessedTurn).getByRole("button", { name: "继续练习" })).toBeTruthy();
  });

  test.each([
    ["generated_variant", true], ["material_question", false],
  ] as const)("%s 评价步骤不足或首次评价失败都能直接继续", async (sourceKind, evaluated) => {
    const exercise: ExerciseView = {
      id: "r009-current-exercise", conversation_id: A.id, problem_id: "prob-ex", root_problem_id: "prob-ex",
      statement_text: "隔离练习题：计算极限", student_answer_text: "1", student_solution_text: "11111",
      status: evaluated ? "submitted" : "pending_answer", answered_after_revealed: false, attachments: [],
      evaluation: evaluated ? { is_correct: null, final_answer_assessment: "过程不足", step_by_step_analysis: "证据不足",
        guidance: "可以补过程", needs_supplement: true } : null, created_at: created, updated_at: created,
    };
    const attempt = { id: "attempt-ex", request_id: "assessment-ex", attempt_no: 1, kind: "initial" as const,
      answered_after_revealed: false, student_answer_text: "1", student_solution_text: "11111",
      evaluation: exercise.evaluation, attachments: [], created_at: created, updated_at: created };
    const openedEx = { ...storedTurn("opened-ex", 1, problem("open", "")), kind: "dynamic" as const,
      tutoring: null, exercise: { ...exercise, status: "pending_answer" as const, student_answer_text: null,
        student_solution_text: null, evaluation: null } };
    const feedbackEx = { ...openedEx, kind: "exercise" as const, request_id: "assessment-ex", seq: 2,
      exercise: { ...exercise, attempts: [attempt] } };
    const currentItem = { ...item("limits", "in_progress"), active_conversation_id: A.id,
      active_exercise_id: exercise.id, active_source_kind: sourceKind, active_attempt_id: evaluated ? attempt.id : null };
    const currentPlan = plan(currentItem, item("derivatives", "pending"));
    listConversations.mockResolvedValue({ items: [A] });
    listStudyPlans.mockResolvedValue([currentPlan]);
    getConversation.mockResolvedValue({ ...history(A, null, openedEx, feedbackEx), active_exercise: feedbackEx.exercise });
    requestNextVerificationQuestion.mockRejectedValue(new Error("暂时无法连接"));
    const { container } = renderWorkspace();
    fireEvent.click(await screen.findByRole("button", { name: /会话 A/ }));
    const next = await screen.findByRole("button", { name: "继续练习" });
    expect(next.closest("[data-turn-request-id]")?.getAttribute("data-turn-request-id")).toBe(feedbackEx.request_id);
    expect(container.querySelectorAll(`#exercise-card-${exercise.id}`)).toHaveLength(1);
    fireEvent.click(next);
    expect(await screen.findByText("暂时无法连接")).toBeTruthy();
    expect(requestNextVerificationQuestion).toHaveBeenCalledWith("plan", "limits", A.id);
    expect(startStudyPlanItem).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "继续练习" })).toBeTruthy();
  });

  test("历史选择题可重新核对已选项，即使最近评价失败也可继续其他单元", async () => {
    const choice: QuestionCard = { ...q1, question_type: "choice", options: [{ label: "A", text: "甲" }] };
    const previous = storedTurn("previous", 2, {
      ...problem("q1-problem", choice.statement), student_answer_text: "A",
    });
    const tutoring = previous.tutoring as Extract<TutoringResult, { kind: "explanation" }>;
    const old = { ...assessed(choice, 2), question: choice,
      tutoring: { ...tutoring, final_answer: "待补充步骤后核对" } };
    const failed: ConversationTurn = { ...old, request_id: "failed", seq: 3, tutoring: null, question: null,
      status: "failed", error: { code: "TUTORING_FAILED", message: "这次辅导没有完成，请重试。" } };
    const legacy = { ...item("limits", "in_progress", choice), active_attempt_id: "q1-problem",
      recent_diagnosis: "evaluation_failed", attempt_feedback: { action: "supplement_steps" } } as const;
    listConversations.mockResolvedValue({ items: [A] });
    listStudyPlans.mockResolvedValue([plan(legacy, item("derivatives", "pending"))]);
    getConversation.mockResolvedValue(history(A, choice, opened(choice, 1), old, failed));
    streamTurn.mockClear().mockReturnValue(new Promise<TurnResultEvent>(() => undefined));
    const { container } = renderWorkspace();
    fireEvent.click(await screen.findByRole("button", { name: /会话 A/ }));
    const retry = await screen.findByRole("button", { name: "重新核对" });
    const failureTurn = container.querySelector<HTMLElement>('[data-turn-request-id="failed"]')!;
    expect(within(failureTurn).getByRole("button", { name: "继续练习" }).classList.contains("primary-button")).toBe(true);
    expect(within(failureTurn).getByText("其他复习方式")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "补充步骤" })).toBeNull();
    expect(screen.queryByText("补充关键步骤")).toBeNull();
    fireEvent.click(retry);
    await waitFor(() => expect(streamTurn.mock.calls[0]?.[0]).toMatchObject({
      conversationId: A.id, kind: "explain_question", questionId: choice.question_id,
      questionSourceTurn: choice.source_request_id, studentAnswer: "A",
    }));
  });
});

describe("ConversationWorkspace 异步隔离", () => {
  test("历史题卡片操作携带被点击题目的 ID", async () => {
    const problemA = problem("problem-a", "历史题 A");
    const problemB = problem("problem-b", "当前题 B");
    const detailWithTurns: ConversationDetail = {
      conversation: A,
      turns: [
        storedTurn("request-a", 1, problemA),
        storedTurn("request-b", 2, problemB),
      ],
      active_problem: problemB,
      record: null,
    };
    listConversations.mockResolvedValue({ items: [A], total: 1 });
    getConversation.mockResolvedValue(detailWithTurns);
    streamTurn.mockReturnValue(new Promise<TurnResultEvent>(() => undefined));

    render(
      <ConversationWorkspace
        downloads={{}}
        onDownload={() => undefined}
        onOpenRecord={() => undefined}
      />,
    );

    fireEvent.click(await screen.findByRole("button", { name: /会话 A/ }));
    const recordButtons = await screen.findAllByRole("button", { name: "加入错题本" });
    expect(recordButtons.length).toBe(2);
    fireEvent.click(recordButtons[0]);

    await waitFor(() => expect(streamTurn).toHaveBeenCalledTimes(1));
    expect(streamTurn.mock.calls[0][0].problemId).toBe("problem-a");
  });

  test("纠正历史题时携带被点击题目的 ID", async () => {
    const problemA = problem("problem-a", "历史题 A");
    const problemB = problem("problem-b", "当前题 B");
    const detailWithTurns: ConversationDetail = {
      conversation: A,
      turns: [
        storedTurn("request-a", 1, problemA),
        storedTurn("request-b", 2, problemB),
      ],
      active_problem: problemB,
      record: null,
    };
    listConversations.mockResolvedValue({ items: [A], total: 1 });
    getConversation.mockResolvedValue(detailWithTurns);
    streamTurn.mockReturnValue(new Promise<TurnResultEvent>(() => undefined));

    render(
      <ConversationWorkspace
        downloads={{}}
        onDownload={() => undefined}
        onOpenRecord={() => undefined}
      />,
    );

    fireEvent.click(await screen.findByRole("button", { name: /会话 A/ }));
    const correctButtons = await screen.findAllByRole("button", {
      name: "纠正题干",
    });
    expect(correctButtons.length).toBe(2);
    expect(screen.queryByRole("button", { name: "开始新题" })).toBeNull();
    fireEvent.click(correctButtons[0]);
    fireEvent.click(screen.getByRole("button", { name: "发送" }));

    await waitFor(() => expect(streamTurn).toHaveBeenCalledTimes(1));
    const call = streamTurn.mock.calls[0][0];
    expect(call.kind).toBe("correction");
    expect(call.problemId).toBe("problem-a");
  });

  test("意图不明确时仍能明确开始新题，并保留原输入", async () => {
    const item = problem("problem-current", "当前题");
    const clarification = {
      ...storedTurn("clarify", 2, item),
      query: "求另一个极限",
      tutoring: {
        kind: "intent_clarification" as const,
        message: "要开始新题吗？",
        options: ["new_problem" as const],
      },
    };
    listConversations.mockResolvedValue({ items: [A], total: 1 });
    getConversation.mockResolvedValue({
      ...detail(A), active_problem: item, turns: [clarification],
    });
    streamTurn.mockReturnValue(new Promise<TurnResultEvent>(() => undefined));
    render(<ConversationWorkspace downloads={{}} onDownload={() => undefined} onOpenRecord={() => undefined} />);
    fireEvent.click(await screen.findByRole("button", { name: /会话 A/ }));
    fireEvent.click(await screen.findByRole("button", { name: "开始新题" }));
    expect(screen.getByText("正在输入新题")).toBeTruthy();
    expect((screen.getByRole("textbox") as HTMLTextAreaElement).value).toBe("求另一个极限");
    fireEvent.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() => expect(streamTurn).toHaveBeenCalledTimes(1));
    expect(streamTurn.mock.calls[0][0]).toMatchObject({ kind: "problem", startNew: true, query: "求另一个极限" });
  });

  test("切换会话后，A 的迟到结果不会写入 B", async () => {
    listConversations.mockResolvedValue({ items: [A, B], total: 2 });
    getConversation.mockImplementation((id: string) =>
      Promise.resolve(detail(id === A.id ? A : B)),
    );
    const pending = deferred<TurnResultEvent>();
    streamTurn.mockReturnValue(pending.promise);

    render(
      <ConversationWorkspace
        downloads={{}}
        onDownload={() => undefined}
        onOpenRecord={() => undefined}
      />,
    );

    const aButton = await screen.findByRole("button", { name: /会话 A/ });
    fireEvent.click(aButton);
    const textarea = await screen.findByPlaceholderText(
      /输入完整题干|围绕当前题目/,
    );
    const messageScroll = screen.getByTestId("message-scroll");
    const composer = screen.getByTestId("composer");
    expect(messageScroll.contains(composer)).toBe(false);
    fireEvent.change(textarea, { target: { value: "求极限" } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));

    await waitFor(() => expect(streamTurn).toHaveBeenCalledTimes(1));

    const bButton = screen.getByRole("button", { name: /会话 B/ });
    fireEvent.click(bButton);
    await screen.findByRole("heading", { name: "会话 B" });
    const bTextarea = screen.getByPlaceholderText(
      /输入完整题干|围绕当前题目/,
    ) as HTMLTextAreaElement;
    fireEvent.change(bTextarea, { target: { value: "C 的草稿" } });

    await act(async () => {
      pending.resolve({
        type: "result",
        conversation_id: A.id,
        request_id: "11111111-1111-4111-8111-111111111111",
        kind: "problem",
        result: null,
        tutoring: {
          kind: "intent_clarification",
          message: "A 的迟到结果",
          options: ["query"],
        },
      });
      await Promise.resolve();
    });

    expect(screen.queryByText("A 的迟到结果")).toBeNull();
    expect(screen.getByRole("heading", { name: "会话 B" })).toBeTruthy();
    expect(
      (screen.getByPlaceholderText(/输入完整题干|围绕当前题目/) as HTMLTextAreaElement)
        .value,
    ).toBe("C 的草稿");
  });

  test("切换后揭晓解答的迟到错误不会污染另一会话", async () => {
    const exercise = {
      id: "ex-late-reveal", conversation_id: A.id, problem_id: "p", root_problem_id: "p",
      statement_text: "待揭晓练习", knowledge_point: "极限", status: "pending_answer" as const,
      answered_after_revealed: false, attachments: [], created_at: A.created_at, updated_at: A.updated_at,
    };
    listConversations.mockResolvedValue({ items: [A, B], total: 2 });
    getConversation.mockImplementation((id: string) => Promise.resolve(id === A.id ? {
      ...detail(A), turns: [{ request_id: "reveal-origin", seq: 1, kind: "dynamic", query: "练习", status: "completed",
        result: null, tutoring: null, exercise, error: null, started_at: A.created_at, finished_at: A.updated_at }],
    } : detail(B)));
    let rejectReveal!: (reason: Error) => void;
    revealExerciseSolution.mockReturnValue(new Promise((_, reject) => { rejectReveal = reject; }));
    render(<ConversationWorkspace downloads={{}} onDownload={vi.fn()} onOpenRecord={vi.fn()} />);
    fireEvent.click(await screen.findByRole("button", { name: /会话 A/ }));
    fireEvent.click(await screen.findByRole("button", { name: "不会做？查看参考解答" }));
    fireEvent.click(screen.getByRole("button", { name: /会话 B/ }));
    await screen.findByRole("heading", { name: "会话 B" });
    fireEvent.change(screen.getByPlaceholderText(/输入完整题干|围绕当前题目/), { target: { value: "B 的新草稿" } });
    await act(async () => { rejectReveal(new Error("A 的迟到揭晓错误")); });
    expect(screen.queryByText("A 的迟到揭晓错误")).toBeNull();
    expect((screen.getByPlaceholderText(/输入完整题干|围绕当前题目/) as HTMLTextAreaElement).value).toBe("B 的新草稿");
  });

  test("动态轮次渲染 AI 类似题卡片并支持建议操作点击", async () => {
    const dynamicTurn: ConversationTurn = {
      request_id: "dyn-turn-1",
      seq: 1,
      kind: "dynamic",
      query: "我要做一道类似题",
      status: "completed",
      result: null,
      tutoring: null,
      assistant_message: "已为您生成针对性练习：",
      exercise: {
        id: "ex-dom-1",
        conversation_id: A.id,
        problem_id: "prob-1",
        root_problem_id: "prob-1",
        statement_text: "计算极限 lim x->0 sin(3x)/x",
        knowledge_point: "重要极限",
        status: "pending_answer",
        answered_after_revealed: false,
        attachments: [],
        created_at: "2026-10-25T12:00:00+00:00",
        updated_at: "2026-10-25T12:00:00+00:00",
      },
      suggestions: [
        { label: "查看解答", action: "查看解答", target_id: "ex-dom-1" },
        { label: "换一道题", action: "换一道题", target_id: "prob-1" },
      ],
      error: null,
      started_at: "2026-10-25T12:00:00+00:00",
      finished_at: "2026-10-25T12:00:01+00:00",
    };

    const conversationWithExercise: ConversationDetail = {
      conversation: A,
      turns: [dynamicTurn],
      active_problem: null,
      record: null,
    };

    listConversations.mockResolvedValue({ items: [A], total: 1 });
    getConversation.mockResolvedValue(conversationWithExercise);
    streamTurn.mockResolvedValue({
      type: "result",
      conversation_id: A.id,
      request_id: "11111111-1111-4111-8111-111111111111",
      kind: "dynamic",
      result: null,
      tutoring: null,
    });

    render(
      <ConversationWorkspace
        onOpenRecord={vi.fn()}
        onDownload={vi.fn()}
        downloads={{}}
      />,
    );

    const aButton = await screen.findByRole("button", { name: /会话 A/ });
    fireEvent.click(aButton);

    // 验证练习题及建议正确渲染
    await screen.findByText("AI 生成类似题");
    expect(screen.getByText("计算极限 lim x->0 sin(3x)/x")).toBeTruthy();
    expect(screen.getByText("考点：重要极限")).toBeTruthy();

    const sugButton = screen.getByRole("button", { name: "查看解答" });
    expect(sugButton).toBeTruthy();

    // “查看解答”直接绑定到本轮这道练习，不再把内部动作名当自然语言重发
    revealExerciseSolution.mockResolvedValue({
      ...dynamicTurn.exercise!,
      status: "revealed",
      revealed_solution_at: "2026-10-25T12:00:02+00:00",
      reference_solution_text: "用重要极限，结果为 3",
    });
    fireEvent.click(sugButton);
    await waitFor(() => {
      expect(revealExerciseSolution).toHaveBeenCalledWith(A.id, "ex-dom-1");
    });

    // 非练习类建议仍按自然语言发送
    fireEvent.click(screen.getByRole("button", { name: "换一道题" }));
    await waitFor(() => {
      expect(streamTurn).toHaveBeenCalledWith(
        expect.objectContaining({
          conversationId: A.id,
          query: "换一道题",
        }),
      );
    });
  });

  test("练习卡片在揭晓解答后依然展示作答表单并可提交", async () => {
    const dynamicTurn: ConversationTurn = {
      request_id: "dyn-turn-reveal",
      seq: 1,
      kind: "dynamic",
      query: "我要做一道类似题",
      status: "completed",
      result: null,
      tutoring: null,
      assistant_message: "已为您生成针对性练习：",
      exercise: {
        id: "ex-dom-reveal",
        conversation_id: A.id,
        problem_id: "prob-1",
        root_problem_id: "prob-1",
        statement_text: "计算极限 lim x->0 sin(4x)/x",
        knowledge_point: "重要极限",
        status: "pending_answer",
        answered_after_revealed: false,
        attachments: [],
        created_at: "2026-10-25T12:00:00+00:00",
        updated_at: "2026-10-25T12:00:00+00:00",
      },
      suggestions: [],
      error: null,
      started_at: "2026-10-25T12:00:00+00:00",
      finished_at: "2026-10-25T12:00:01+00:00",
    };

    const conversationWithExercise: ConversationDetail = {
      conversation: A,
      turns: [dynamicTurn],
      active_problem: null,
      record: null,
    };

    const revealedExercise = {
      id: "ex-dom-reveal",
      conversation_id: A.id,
      problem_id: "prob-1",
      root_problem_id: "prob-1",
      statement_text: "计算极限 lim x->0 sin(4x)/x",
      knowledge_point: "重要极限",
      reference_solution_text: "令 t=4x，结果为 4",
      status: "revealed" as const,
      revealed_solution_at: "2026-10-25T12:01:00+00:00",
      answered_after_revealed: false,
      attachments: [],
      created_at: "2026-10-25T12:00:00+00:00",
      updated_at: "2026-10-25T12:01:00+00:00",
    };

    const conversationWithExerciseRevealed: ConversationDetail = {
      conversation: A,
      turns: [{ ...dynamicTurn, exercise: revealedExercise }],
      active_problem: null,
      record: null,
    };

    listConversations.mockResolvedValue({ items: [A], total: 1 });
    getConversation.mockResolvedValue(conversationWithExercise);
    revealExerciseSolution.mockImplementation(async () => {
      getConversation.mockResolvedValue(conversationWithExerciseRevealed);
      return revealedExercise;
    });
    streamTurn.mockResolvedValue({
      type: "result",
      conversation_id: A.id,
      request_id: "11111111-1111-4111-8111-111111111111",
      kind: "dynamic",
      result: null,
      tutoring: null,
    });

    render(
      <ConversationWorkspace
        onOpenRecord={vi.fn()}
        onDownload={vi.fn()}
        downloads={{}}
      />,
    );

    const aButton = await screen.findByRole("button", { name: /会话 A/ });
    fireEvent.click(aButton);

    // 点击卡片上的“查看参考解答”
    const revealButton = await screen.findByRole("button", { name: /查看参考解答/ });
    fireEvent.click(revealButton);

    // 验证查看解答接口被调用
    await waitFor(() => {
      expect(revealExerciseSolution).toHaveBeenCalledWith(A.id, "ex-dom-reveal");
    });

    // 验证参考解答已展示，并且提示已看解答后作答
    await screen.findByText("参考解答与推导");
    expect(screen.getByText("令 t=4x，结果为 4")).toBeTruthy();
    expect(screen.getByText(/你已查看参考解答/)).toBeTruthy();

    // 验证作答输入框依然存在，并能输入提交
    const answerInput = screen.getByPlaceholderText(/请输入最终答案/);
    fireEvent.change(answerInput, { target: { value: "4" } });

    const submitAnswerBtn = screen.getByRole("button", { name: /提交作答/ });
    fireEvent.click(submitAnswerBtn);

    await waitFor(() => {
      expect(streamTurn).toHaveBeenCalledWith(
        expect.objectContaining({
          conversationId: A.id,
          exerciseId: "ex-dom-reveal",
          query: "4",
        }),
      );
    });
  });

  test("评价未完成时展示已保存作答和重试提示", async () => {
    const pendingTurn: ConversationTurn = {
      request_id: "dyn-turn-pending-eval",
      seq: 1,
      kind: "exercise",
      query: "1",
      status: "completed",
      result: null,
      tutoring: null,
      assistant_message: "作答已保存，但评价没有完成，请重试。",
      exercise: {
        id: "ex-dom-pending",
        conversation_id: A.id,
        problem_id: "prob-1",
        root_problem_id: "prob-1",
        statement_text: "计算极限 lim x->0 sin(5x)/x",
        knowledge_point: "重要极限",
        status: "pending_answer",
        student_answer_text: "5",
        student_solution_text: null,
        evaluation: null,
        answered_after_revealed: false,
        attachments: [],
        created_at: "2026-10-25T12:00:00+00:00",
        updated_at: "2026-10-25T12:01:00+00:00",
      },
      suggestions: [],
      error: null,
      started_at: "2026-10-25T12:00:00+00:00",
      finished_at: "2026-10-25T12:00:01+00:00",
    };

    listConversations.mockResolvedValue({ items: [A], total: 1 });
    getConversation.mockResolvedValue({
      conversation: A,
      turns: [pendingTurn],
      active_problem: null,
      record: null,
    });

    render(
      <ConversationWorkspace
        onOpenRecord={vi.fn()}
        onDownload={vi.fn()}
        downloads={{}}
      />,
    );

    const aButton = await screen.findByRole("button", { name: /会话 A/ });
    fireEvent.click(aButton);

    await screen.findByText("评价未完成");
    expect(screen.getByText(/作答已经保存，但评价尚未完成/)).toBeTruthy();
    expect(screen.getByText("5")).toBeTruthy();
    expect(screen.getByRole("button", { name: /提交作答/ })).toBeTruthy();
  });

  test("要求补充过程时保留作答表单并允许重新提交", async () => {
    const supplementTurn: ConversationTurn = {
      request_id: "dyn-turn-needs-supplement",
      seq: 1,
      kind: "exercise",
      query: "5",
      status: "completed",
      result: null,
      tutoring: null,
      assistant_message: "已完成作答评价。",
      exercise: {
        id: "ex-dom-supplement",
        conversation_id: A.id,
        problem_id: "prob-1",
        root_problem_id: "prob-1",
        statement_text: "求 y=x^2 的导数",
        knowledge_point: "导数",
        status: "submitted",
        student_answer_text: "5",
        student_solution_text: null,
        evaluation: {
          is_correct: null,
          final_answer_assessment: "只写了答案，过程不足。",
          step_by_step_analysis: "无法判断推导是否掌握。",
          guidance: "请补充求导步骤。",
          needs_supplement: true,
        },
        answered_after_revealed: false,
        attachments: [],
        created_at: "2026-10-25T12:00:00+00:00",
        updated_at: "2026-10-25T12:01:00+00:00",
      },
      suggestions: [],
      error: null,
      started_at: "2026-10-25T12:00:00+00:00",
      finished_at: "2026-10-25T12:00:01+00:00",
    };

    listConversations.mockResolvedValue({ items: [A], total: 1 });
    getConversation.mockResolvedValue({
      conversation: A,
      turns: [supplementTurn],
      active_problem: null,
      record: null,
    });

    render(
      <ConversationWorkspace
        onOpenRecord={vi.fn()}
        onDownload={vi.fn()}
        downloads={{}}
      />,
    );

    const aButton = await screen.findByRole("button", { name: /会话 A/ });
    fireEvent.click(aButton);

    await screen.findByText("待补充过程");
    expect(screen.getByText(/评价认为解题过程还需要补充/)).toBeTruthy();
    const answerInput = screen.getByLabelText("最终答案") as HTMLInputElement;
    fireEvent.change(answerInput, {
      target: { value: "2x" },
    });
    expect(
      screen.getByRole("button", { name: "补充并重新评价" }),
    ).toBeTruthy();
  });
});

