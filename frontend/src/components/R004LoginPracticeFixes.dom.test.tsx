import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import AuthPage from "../auth/AuthPage";
import { AuthProvider } from "../auth/AuthContext";
import ConversationMaterialPanel from "./ConversationMaterialPanel";
import ExerciseCard from "./ExerciseCard";
import MaterialPageModal from "./MaterialPageModal";
import MaterialWorkspace from "./MaterialWorkspace";
import MistakeBook from "./MistakeBook";
import QuestionCardView from "./QuestionCard";
import ReviewWorkbench from "./ReviewWorkbench";
import ReviewWorkbenchAsk from "./ReviewWorkbenchAsk";
import TurnComposer from "./TurnComposer";
import type { ConversationTurn, ExerciseView, QuestionCard } from "../lib/conversationsApi";
import type { ArtifactDetailView, ConversationMaterialItem, MaterialPageView } from "../lib/materialsApi";

vi.mock("../lib/mistakesApi", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../lib/mistakesApi")>();
  return {
    ...actual,
    listMistakeRecords: vi.fn().mockResolvedValue({ items: [], total: 0 }),
  };
});

vi.mock("../lib/materialsApi", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../lib/materialsApi")>();
  return {
    ...actual,
    listMaterials: vi.fn(),
    getMaterialDetail: vi.fn(),
    getArtifact: vi.fn(),
    generateOrGetArtifact: vi.fn(),
    getMaterialPage: vi.fn(),
    getMaterialProgress: vi.fn(),
    submitQuizAttempt: vi.fn(),
    revealQuizSolution: vi.fn(),
    evaluateQuizQuestion: vi.fn(),
    updateKnowledgePointNote: vi.fn(),
  };
});

import {
  generateOrGetArtifact,
  getArtifact,
  getMaterialDetail,
  getMaterialPage,
  getMaterialProgress,
  listMaterials,
  submitQuizAttempt,
} from "../lib/materialsApi";

function makeQuestionCard(overrides: Partial<QuestionCard> = {}): QuestionCard {
  return {
    question_id: "q-math-1",
    build_id: "build-1",
    content_sha256: "sha-1",
    number_label: "3",
    question_type: "solve",
    statement: "设 $f(x)$ 在 $[a, b]$ 上连续，在 $(a, b)$ 内可导，证明存在 $\\xi \\in (a, b)$ 使得 $f'(\\xi) = \\frac{f(b)-f(a)}{b-a}$。",
    formulas: [{ text: "\\frac{f(b)-f(a)}{b-a} = f'(\\xi)" }],
    blank_marks: [],
    content_issues: [],
    code_lines: [],
    options: [],
    assets: [],
    pages: { statement: [2], answer: [5] },
    source: {
      paper_id: "paper-math-2024",
      paper_title: "2024-2025 高等数学期末试卷",
      academic_year: "2024-2025",
      question_number: "3",
      may_show_answer: false,
      download_url: "/api/papers/paper-math-2024/download",
    },
    source_url: "/api/questions/source?q=1",
    answer: { state: "original", available: true },
    review: { status: "approved", approved: true, stale: false },
    knowledge_points: [{ slug: "mvt", name: "微分中值定理" }],
    selected: true,
    source_request_id: "req-src-1",
    ...overrides,
  };
}

function makeExercise(overrides: Partial<ExerciseView> = {}): ExerciseView {
  return {
    id: "ex-1",
    conversation_id: "conv-1",
    problem_id: "prob-1",
    root_problem_id: "prob-1",
    statement_text: "求点电荷 $q$ 在距离 $r$ 处的电场强度 $\\vec{E}$。",
    knowledge_point: "静电场强度",
    status: "pending_answer",
    answered_after_revealed: false,
    attachments: [],
    attempts: [],
    created_at: "2026-11-26T10:00:00Z",
    updated_at: "2026-11-26T10:00:00Z",
    ...overrides,
  };
}

describe("R004 登录与做题体验返修", () => {
  it("1. 首访封面页脚在深绿海报底部，展开登录后页脚移到表单一侧底部且链接可用", () => {
    const footer = (
      <div className="flex flex-wrap justify-center gap-x-3 gap-y-1">
        <a className="site-filing-link" href="https://beian.miit.gov.cn/" target="_blank" rel="noreferrer">
          湘ICP备2026055716号-1
        </a>
        <a className="site-filing-link" href="/service-info.html">隐私说明</a>
      </div>
    );
    const { container } = render(
      <AuthProvider>
        <AuthPage mode="login" startWithCover onSwitch={vi.fn()} onGuest={vi.fn()} footer={footer} />
      </AuthProvider>,
    );

    const poster = container.querySelector(".auth-poster");
    const formStage = container.querySelector(".auth-form-stage");
    expect(poster?.querySelector(".auth-cover-filing")).not.toBeNull();
    expect(formStage?.querySelector(".auth-form-filing")).toBeNull();
    expect(screen.getByRole("link", { name: "湘ICP备2026055716号-1" }).getAttribute("href")).toBe(
      "https://beian.miit.gov.cn/",
    );
    expect(screen.getByRole("link", { name: "隐私说明" }).getAttribute("href")).toBe("/service-info.html");

    fireEvent.click(screen.getByRole("button", { name: "登录" }));
    expect(poster?.querySelector(".auth-cover-filing")).toBeNull();
    expect(formStage?.querySelector(".auth-form-filing")).not.toBeNull();
    expect(screen.getByRole("link", { name: "湘ICP备2026055716号-1" })).toBeTruthy();
    expect(screen.getByRole("link", { name: "隐私说明" })).toBeTruthy();
  });

  it("4. 真题卡卡头集中来源和考点，主提交按钮位于作答输入下方，次要操作归组", () => {
    const onAction = vi.fn();
    const card = makeQuestionCard();
    const { container } = render(<QuestionCardView card={card} onAction={onAction} />);

    const header = container.querySelector("header.sheet-meta");
    expect(header?.textContent).toContain("2024-2025 高等数学期末试卷");
    expect(header?.textContent).toContain("微分中值定理");

    const input = screen.getByLabelText("输入你的答案");
    const submitBtn = screen.getByRole("button", { name: "提交核对" });
    expect(
      input.compareDocumentPosition(submitBtn) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "保存到错题本" }));
    expect(onAction).toHaveBeenCalledWith("record", card);
    expect(screen.getByRole("button", { name: "讲解这道题" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "查看参考答案" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "生成一道变式" })).toBeTruthy();
  });

  it("5. 练习卡步骤框首次打开为空且不显示冗余占位提示文字", () => {
    render(<ExerciseCard exercise={makeExercise()} onSubmitAnswer={vi.fn()} />);
    const textarea = screen.getByLabelText("解题步骤 / 推导思路（选填）") as HTMLTextAreaElement;
    expect(textarea.value).toBe("");
    expect(textarea.getAttribute("placeholder")).toBeNull();
    expect(screen.getByRole("button", { name: "＋ 上传过程图" })).toBeTruthy();
  });

  it("6. 「＋」弹出菜单通过 Portal 移出输入框容器且两个选项均可完整点击", () => {
    const onOpenLibrary = vi.fn();
    const { container } = render(
      <TurnComposer
        value=""
        running={false}
        disabled={false}
        activeProblem={null}
        files={[]}
        sourcePaperId=""
        sourceOptions={[]}
        onChange={vi.fn()}
        onAddFiles={vi.fn()}
        onUploadPdf={vi.fn()}
        onOpenMaterialLibrary={onOpenLibrary}
        onRemoveFile={vi.fn()}
        onSourceChange={vi.fn()}
        onSubmit={vi.fn()}
        onCancel={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "添加附件" }));
    const menu = screen.getByRole("menu", { name: "附件与资料来源" });
    expect(container.querySelector(".command-dock")?.contains(menu)).toBe(false);
    expect(document.body.contains(menu)).toBe(true);
    expect(screen.getByRole("menuitem", { name: "上传图片或 PDF" })).toBeTruthy();
    fireEvent.click(screen.getByRole("menuitem", { name: "从个人资料选择" }));
    expect(onOpenLibrary).toHaveBeenCalledTimes(1);
  });

  it("8. 「问 AI」抽屉直接显示真题和练习题并提供回到会话定位入口", () => {
    const onView = vi.fn();
    const choiceCard = makeQuestionCard({
      question_id: "q-es-1",
      question_type: "choice",
      statement: "关于静电场高斯定理，下列叙述正确的是",
      formulas: [],
      options: [
        { label: "A", text: "高斯面上各点场强只与面内电荷有关" },
        { label: "B", text: "通过闭合曲面的电通量只与面内净电荷有关" },
      ],
    });
    const turn: ConversationTurn = {
      request_id: "req-ask-1",
      seq: 3,
      kind: "dynamic",
      query: "来一道静电场题目",
      status: "completed",
      result: null,
      tutoring: null,
      assistant_message: "给你找了一道静电场选择题：",
      question: choiceCard,
      question_results: [choiceCard],
      exercise: makeExercise(),
      error: null,
      started_at: "2026-11-26T10:00:00Z",
      finished_at: "2026-11-26T10:00:02Z",
    };

    render(
      <ReviewWorkbenchAsk
        label="静电场"
        pages={[3]}
        turns={[turn]}
        busy={false}
        running={false}
        blocked={false}
        onClose={vi.fn()}
        onSend={vi.fn()}
        onStop={vi.fn()}
        onViewInConversation={onView}
      />,
    );

    expect(screen.getByText(/关于静电场高斯定理/)).toBeTruthy();
    expect(screen.getByText(/通过闭合曲面的电通量只与面内净电荷有关/)).toBeTruthy();
    expect(screen.getByText("AI 生成类似题")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "回到会话查看题目" }));
    expect(onView).toHaveBeenCalledWith("req-ask-1");
  });

  it("9 & 10. 章节测试按全卷稳定编号、单题提交不串题，原页对照提取文本渲染 LaTeX 公式", async () => {
    const pageFixture: MaterialPageView = {
      material_id: "mat-phys",
      page_no: 3,
      extracted_text: "点电荷场强：$\\vec{E} = \\frac{1}{4\\pi\\varepsilon_0} \\frac{q}{r^2} \\hat{r}$\n\n$$E_x = -\\frac{\\partial V}{\\partial x}$$",
      char_count: 80,
      scanned_suspect: false,
      garbled_ratio: 0,
      formula_warning: false,
      warnings: [],
    };
    vi.mocked(getMaterialPage).mockResolvedValue(pageFixture);

    const artifact: ArtifactDetailView = {
      id: "art-1",
      material_id: "mat-phys",
      file_sha256: "sha-phys",
      rule_version: "exampass-v1",
      course_hint: "",
      is_sample: false,
      reused: false,
      conversation_id: "conv-1",
      title: "静电场章节测试",
      start_page: 1,
      end_page: 10,
      status: "ready",
      current_step: "completed",
      error_code: null,
      error_message: null,
      notes_status: "ready",
      quiz_status: "ready",
      graph_status: "ready",
      skeleton: null,
      notes_html: "<h3 data-kc='kc.1'>电场强度</h3><p>正文</p><h3 data-kc='kc.2'>高斯定理</h3><p>正文</p>",
      graph_tree: null,
      coverage_warnings: [],
      graph_notes: {},
      kc_notes: {},
      kc_index: {
        "kc.1": { label: "电场强度", module: "静电场", importance: "high", pages: [3], note_anchor: "kc.1", graph_node_id: "n1", question_ids: ["q1", "q2"], deps: [], dependents: ["kc.2"] },
        "kc.2": { label: "高斯定理", module: "静电场", importance: "high", pages: [5], note_anchor: "kc.2", graph_node_id: "n2", question_ids: ["q3"], deps: ["kc.1"], dependents: [] },
      },
      questions: [
        { id: "q1", sort_order: 1, kc_id: "kc.1", q_type: "choice", stem: "题目一", options: ["选项A", "选项B"], cognitive: "understand", difficulty: "easy", points: 2, source_pages: [3], attempt: null, revealed_answer: null, revealed_explanation: null, pitfall: "" },
        { id: "q2", sort_order: 2, kc_id: "kc.1", q_type: "choice", stem: "题目二", options: ["选项C", "选项D"], cognitive: "understand", difficulty: "easy", points: 2, source_pages: [3], attempt: null, revealed_answer: null, revealed_explanation: null, pitfall: "" },
        { id: "q3", sort_order: 3, kc_id: "kc.2", q_type: "choice", stem: "题目三", options: ["选项E", "选项F"], cognitive: "apply", difficulty: "medium", points: 2, source_pages: [5], attempt: null, revealed_answer: null, revealed_explanation: null, pitfall: "" },
      ],
      created_at: "2026-11-26T10:00:00Z",
      updated_at: "2026-11-26T10:00:00Z",
    };

    const updatedArtifact: ArtifactDetailView = {
      ...artifact,
      questions: artifact.questions.map((q) =>
        q.id === "q1"
          ? {
              ...q,
              attempt: {
                question_id: "q1",
                user_answer: 0,
                is_correct: true,
                score: 2,
                max_points: 2,
                grading_status: "auto_graded",
                answered_after_revealed: false,
                feedback: "回答正确",
                revealed_solution_at: "2026-11-26T10:01:00Z",
                updated_at: "2026-11-26T10:01:00Z",
              },
              revealed_answer: 0,
              revealed_explanation: "题目一解析",
            }
          : q,
      ),
    };
    vi.mocked(submitQuizAttempt).mockResolvedValue(updatedArtifact);

    const onUpdate = vi.fn();
    const { rerender, container } = render(
      <ReviewWorkbench
        artifact={artifact}
        displayName="大学物理讲义.pdf"
        pageCount={36}
        conversationId="conv-1"
        accountKey="u1"
        progressKey="u1:art-1"
        initial={{ view: "quiz" }}
        retrying={null}
        onClose={vi.fn()}
        onUpdate={onUpdate}
        onGenerate={vi.fn()}
      />,
    );

    const indices = [...container.querySelectorAll(".epa-quiz-index")].map((el) => el.textContent);
    expect(indices).toEqual(["第 1 题", "第 2 题", "第 3 题"]);

    // 先在第 3 题（另一分组）勾选草稿但不提交，再提交第 1 题
    fireEvent.click(screen.getByLabelText(/选项F/));
    fireEvent.click(screen.getByLabelText(/选项A/));
    const submitButtons = screen.getAllByRole("button", { name: "提交本题" });
    fireEvent.click(submitButtons[0]);

    await waitFor(() => {
      expect(submitQuizAttempt).toHaveBeenCalledWith("art-1", "q1", 0);
    });
    expect(onUpdate).toHaveBeenCalledWith(updatedArtifact);

    rerender(
      <ReviewWorkbench
        artifact={updatedArtifact}
        displayName="大学物理讲义.pdf"
        pageCount={36}
        conversationId="conv-1"
        accountKey="u1"
        progressKey="u1:art-1"
        initial={{ view: "quiz" }}
        retrying={null}
        onClose={vi.fn()}
        onUpdate={onUpdate}
        onGenerate={vi.fn()}
      />,
    );

    expect(screen.getByText("题目一解析")).toBeTruthy();
    expect((screen.getByLabelText(/选项F/) as HTMLInputElement).checked).toBe(true);
    expect(screen.getAllByText(/当前：正确/)).toHaveLength(1);

    // 验证原页对照提取文本中的公式通过 KaTeX 渲染
    fireEvent.click(screen.getByRole("button", { name: "原页对照" }));
    fireEvent.click(screen.getByRole("button", { name: "查看提取文本" }));
    await waitFor(() => {
      expect(container.querySelector(".review-source-text .katex-html")).not.toBeNull();
    });
    expect(container.querySelector(".review-source-text .katex-error")).toBeNull();
    expect(container.querySelector(".review-source-text .katex-html")?.textContent).not.toContain("\\frac");

    // 同步验证 MaterialPageModal 的公式渲染
    const modal = render(
      <MaterialPageModal
        materialId="mat-phys"
        pageNo={3}
        highlightQuote="公式 $\\vec{E}$"
        loading={false}
        error={null}
        pageData={pageFixture}
        onClose={vi.fn()}
      />,
    );
    expect(modal.container.querySelector(".material-page-text .katex-html")).not.toBeNull();
    expect(modal.container.querySelector(".material-page-text .katex-error")).toBeNull();
    expect(modal.container.querySelector(".material-page-text .katex-html")?.textContent).not.toContain("\\vec");
  });

  it("复核返修：空错题本文案、资料卡直接打开已有成果、单题提交失败保留草稿", async () => {
    // 1. 空错题本文案包含“选定真题或完成讲解后”
    render(<MistakeBook selectedId={null} onSelectRecord={vi.fn()} />);
    await waitFor(() => {
      expect(screen.getByText(/在会话中选定真题或完成讲解后/)).toBeTruthy();
    });

    // 2. 会话资料卡在已有 ready 笔记时直接显示“打开章节笔记”并不发起生成请求
    const onGenerate = vi.fn();
    const onOpenArtifact = vi.fn();
    const materialItem: ConversationMaterialItem = {
      material: {
        id: "mat-phys-1",
        display_name: "大学物理讲义.pdf",
        file_sha256: "sha-phys-1",
        page_count: 36,
        size_bytes: 1024 * 500,
        dedicated_conversation_id: null,
        is_exam: false,
        created_at: "2026-11-26T10:00:00Z",
        updated_at: "2026-11-26T10:00:00Z",
      },
      attached_at: "2026-11-26T10:00:00Z",
      readability: {
        material_id: "mat-phys-1",
        page_count: 36,
        readable_pages: 36,
        total_chars: 12000,
        formula_warning_pages: [],
        sufficient: true,
        available_outputs: ["notes", "quiz", "graph"],
        summary: "共 36 页均可用",
        scanned_pages: [],
        ocr_pages: [],
        checked_pages: Array.from({ length: 36 }, (_, i) => i + 1),
      },
      artifacts: [
        {
          id: "art-ready-1",
          material_id: "mat-phys-1",
          file_sha256: "sha-phys-1",
          rule_version: "exampass-v1",
          is_sample: false,
          conversation_id: "conv-1",
          error_code: null,
          error_message: null,
          title: "静电场笔记",
          start_page: 1,
          end_page: 36,
          status: "ready",
          current_step: "completed",
          notes_status: "ready",
          quiz_status: "generating",
          graph_status: "none",
          question_count: 0,
          course_hint: "",
          created_at: "2026-11-26T10:00:00Z",
          updated_at: "2026-11-26T10:00:00Z",
        },
      ],
    };
    render(
      <ConversationMaterialPanel
        items={[materialItem]}
        generatingKey={null}
        recognizingId={null}
        quotaBlocked={false}
        onRecognize={vi.fn()}
        onGenerate={onGenerate}
        onOpenArtifact={onOpenArtifact}
        onDetach={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "查看已有章节笔记" }));
    expect(onOpenArtifact).toHaveBeenCalledWith("art-ready-1", "大学物理讲义.pdf", 36, "notes");
    expect(onGenerate).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "章节测试生成中…" })).toBeTruthy();

    // 3. 单题提交网络失败时保留本题选项草稿
    vi.mocked(submitQuizAttempt).mockRejectedValueOnce(new Error("网络连接失败"));
    const failArtifact: ArtifactDetailView = {
      id: "art-fail",
      material_id: "mat-phys-1",
      file_sha256: "sha",
      rule_version: "v1",
      course_hint: "",
      is_sample: false,
      reused: false,
      conversation_id: "conv-1",
      title: "失败测试",
      start_page: 1,
      end_page: 5,
      status: "ready",
      current_step: "completed",
      error_code: null,
      error_message: null,
      notes_status: "ready",
      quiz_status: "ready",
      graph_status: "ready",
      skeleton: null,
      notes_html: "<h3 data-kc='kc.1'>电场</h3><p>正文</p>",
      graph_tree: null,
      coverage_warnings: [],
      graph_notes: {},
      kc_notes: {},
      kc_index: {
        "kc.1": { label: "电场", module: "静电场", importance: "high", pages: [1], note_anchor: "kc.1", graph_node_id: "n1", question_ids: ["qf1"], deps: [], dependents: [] },
      },
      questions: [
        { id: "qf1", sort_order: 1, kc_id: "kc.1", q_type: "choice", stem: "失败测试题", options: ["选项甲", "选项乙"], cognitive: "understand", difficulty: "easy", points: 2, source_pages: [1], attempt: null, revealed_answer: null, revealed_explanation: null, pitfall: "" },
      ],
      created_at: "2026-11-26T10:00:00Z",
      updated_at: "2026-11-26T10:00:00Z",
    };
    render(
      <ReviewWorkbench
        artifact={failArtifact}
        displayName="大学物理讲义.pdf"
        pageCount={36}
        conversationId="conv-1"
        accountKey="u1"
        progressKey="u1:art-fail"
        initial={{ view: "quiz" }}
        retrying={null}
        onClose={vi.fn()}
        onUpdate={vi.fn()}
        onGenerate={vi.fn()}
      />,
    );
    const optB = screen.getByLabelText(/选项乙/) as HTMLInputElement;
    fireEvent.click(optB);
    expect(optB.checked).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "提交本题" }));
    await waitFor(() => {
      expect(screen.getByText("网络连接失败")).toBeTruthy();
    });
    expect(optB.checked).toBe(true);
  });

  it("二次复核：OCR 更新后旧笔记不占生成入口，新版生成中优先显示生成中", () => {
    const onGenerate = vi.fn();
    const onOpenArtifact = vi.fn();
    const staleAndRunningItem: ConversationMaterialItem = {
      material: {
        id: "mat-ocr-1",
        display_name: "物理讲义OCR版.pdf",
        file_sha256: "sha-ocr-1",
        page_count: 10,
        size_bytes: 1024 * 200,
        dedicated_conversation_id: null,
        is_exam: false,
        created_at: "2026-11-26T10:00:00Z",
        updated_at: "2026-11-26T10:00:00Z",
      },
      attached_at: "2026-11-26T10:00:00Z",
      readability: {
        material_id: "mat-ocr-1",
        page_count: 10,
        readable_pages: 10,
        total_chars: 5000,
        formula_warning_pages: [],
        sufficient: true,
        available_outputs: ["notes", "quiz", "graph"],
        summary: "共 10 页均可用",
        scanned_pages: [],
        ocr_pages: [1],
        checked_pages: Array.from({ length: 10 }, (_, i) => i + 1),
      },
      artifacts: [
        {
          id: "art-old-notes",
          material_id: "mat-ocr-1",
          file_sha256: "sha-ocr-1",
          rule_version: "exampass-v4:input:old",
          matches_current_input: false,
          is_sample: false,
          conversation_id: "conv-1",
          error_code: null,
          error_message: null,
          title: "旧版笔记",
          start_page: 1,
          end_page: 10,
          status: "ready",
          current_step: "completed",
          notes_status: "ready",
          quiz_status: "ready",
          graph_status: "none",
          question_count: 2,
          course_hint: "",
          created_at: "2026-11-26T09:00:00Z",
          updated_at: "2026-11-26T09:00:00Z",
        },
        {
          id: "art-new-quiz-running",
          material_id: "mat-ocr-1",
          file_sha256: "sha-ocr-1",
          rule_version: "exampass-v4:input:new",
          matches_current_input: true,
          is_sample: false,
          conversation_id: "conv-1",
          error_code: null,
          error_message: null,
          title: "新版测试",
          start_page: 1,
          end_page: 10,
          status: "generating",
          current_step: "quiz",
          notes_status: "none",
          quiz_status: "generating",
          graph_status: "none",
          question_count: 0,
          course_hint: "",
          created_at: "2026-11-26T10:00:00Z",
          updated_at: "2026-11-26T10:00:00Z",
        },
      ],
    };

    render(
      <ConversationMaterialPanel
        items={[staleAndRunningItem]}
        generatingKey={null}
        recognizingId={null}
        quotaBlocked={false}
        onRecognize={vi.fn()}
        onGenerate={onGenerate}
        onOpenArtifact={onOpenArtifact}
        onDetach={vi.fn()}
      />,
    );

    // 旧版笔记已过期，顶部仍显示“生成章节笔记”并触发生成，不误打开旧版
    fireEvent.click(screen.getByRole("button", { name: "生成章节笔记" }));
    expect(onGenerate).toHaveBeenCalledWith("mat-ocr-1", ["notes"], 1, 10, undefined, undefined);
    expect(onOpenArtifact).not.toHaveBeenCalled();

    // 新版测试正在生成时，顶部优先显示禁用态“章节测试生成中…”，不优先打开旧版
    const runningQuizBtn = screen.getByRole("button", { name: "章节测试生成中…" }) as HTMLButtonElement;
    expect(runningQuizBtn.disabled).toBe(true);
  });

  it("第四轮复核：个人资料页主按钮按已有可打开、生成中、过期重生成区分三态", async () => {
    const baseMaterial = {
      id: "mat-personal-1",
      display_name: "大学物理II期中讲座(1).pdf",
      file_sha256: "sha-p1",
      page_count: 36,
      size_bytes: 1024 * 600,
      dedicated_conversation_id: null,
      is_exam: false,
      created_at: "2026-11-26T10:00:00Z",
      updated_at: "2026-11-26T10:00:00Z",
    };

    // 1. 已有当前输入版本的全就绪成果 -> 显示“打开已有复习资料”，点击直接打开不重新生成
    vi.mocked(listMaterials).mockResolvedValueOnce([baseMaterial]);
    vi.mocked(getMaterialDetail).mockResolvedValueOnce({
      material: baseMaterial,
      guides: [],
      artifacts: [
        {
          id: "art-full-ready",
          material_id: "mat-personal-1",
          file_sha256: "sha-p1",
          rule_version: "exampass-v4:input:cur",
          matches_current_input: true,
          is_sample: false,
          conversation_id: "conv-1",
          error_code: null,
          error_message: null,
          title: "全套已就绪",
          start_page: 1,
          end_page: 36,
          status: "ready",
          current_step: "completed",
          notes_status: "ready",
          quiz_status: "ready",
          graph_status: "ready",
          question_count: 3,
          course_hint: "",
          created_at: "2026-11-26T10:00:00Z",
          updated_at: "2026-11-26T10:00:00Z",
        },
      ],
    });
    vi.mocked(getArtifact).mockResolvedValueOnce({
      id: "art-full-ready",
      material_id: "mat-personal-1",
      file_sha256: "sha-p1",
      rule_version: "exampass-v4:input:cur",
      course_hint: "",
      is_sample: false,
      reused: true,
      conversation_id: "conv-1",
      title: "全套已就绪",
      start_page: 1,
      end_page: 36,
      status: "ready",
      current_step: "completed",
      error_code: null,
      error_message: null,
      notes_status: "ready",
      quiz_status: "ready",
      graph_status: "ready",
      skeleton: null,
      notes_html: "<h3>笔记</h3>",
      graph_tree: null,
      coverage_warnings: [],
      graph_notes: {},
      kc_notes: {},
      kc_index: {},
      questions: [],
      created_at: "2026-11-26T10:00:00Z",
      updated_at: "2026-11-26T10:00:00Z",
    });

    const first = render(<MaterialWorkspace onStartStudy={vi.fn()} />);
    const openBtn = await screen.findByRole("button", { name: "打开已有复习资料" });
    fireEvent.click(openBtn);
    await waitFor(() => {
      expect(getArtifact).toHaveBeenCalledWith("art-full-ready");
    });
    expect(generateOrGetArtifact).not.toHaveBeenCalled();
    first.unmount();

    // 2. 当前输入版本正在生成 -> 禁用显示“正在生成…”
    vi.mocked(listMaterials).mockResolvedValueOnce([baseMaterial]);
    const runningDetail = {
      material: baseMaterial,
      guides: [],
      artifacts: [
        {
          id: "art-running-1",
          material_id: "mat-personal-1",
          file_sha256: "sha-p1",
          rule_version: "exampass-v4:input:cur",
          matches_current_input: true,
          is_sample: false,
          conversation_id: "conv-1",
          error_code: null,
          error_message: null,
          title: "生成中",
          start_page: 1,
          end_page: 36,
          status: "generating",
          current_step: "notes",
          notes_status: "generating",
          quiz_status: "none",
          graph_status: "none",
          question_count: 0,
          course_hint: "",
          created_at: "2026-11-26T10:00:00Z",
          updated_at: "2026-11-26T10:00:00Z",
        },
      ],
    } satisfies Awaited<ReturnType<typeof getMaterialDetail>>;
    vi.mocked(getMaterialDetail).mockResolvedValueOnce(runningDetail).mockResolvedValueOnce(runningDetail);
    vi.mocked(getMaterialProgress)
      .mockResolvedValueOnce([{
        task_id: "external-task", conversation_id: "conv-1", material_id: baseMaterial.id,
        material_name: baseMaterial.display_name, kind: "generate", start_page: 1, end_page: 36,
        outputs: ["notes"], stage: "notes", stage_label: "编写笔记（第 2/3 批）",
        ocr_done: 0, ocr_total: 0, ocr_failed_pages: [], updated_at: baseMaterial.updated_at,
      }])
      .mockResolvedValueOnce([]);
    const second = render(<MaterialWorkspace onStartStudy={vi.fn()} />);
    const runningBtn = (await screen.findByRole("button", { name: "正在生成…" })) as HTMLButtonElement;
    expect(runningBtn.disabled).toBe(true);
    expect(await screen.findByText("编写笔记（第 2/3 批）", {}, { timeout: 2500 })).toBeTruthy();
    vi.mocked(getMaterialDetail).mockResolvedValueOnce({ material: baseMaterial, guides: [], artifacts: [] });
    expect(await screen.findByRole("button", { name: "生成复习资料" }, { timeout: 4500 })).toBeTruthy();
    expect(generateOrGetArtifact).not.toHaveBeenCalled();
    second.unmount();

    // 3. OCR 更新后旧版 matches_current_input=false -> 恢复显示“生成复习资料”
    vi.mocked(listMaterials).mockResolvedValueOnce([baseMaterial]);
    vi.mocked(getMaterialDetail).mockResolvedValueOnce({
      material: baseMaterial,
      guides: [],
      artifacts: [
        {
          id: "art-stale-1",
          material_id: "mat-personal-1",
          file_sha256: "sha-p1",
          rule_version: "exampass-v4:input:old",
          matches_current_input: false,
          is_sample: false,
          conversation_id: "conv-1",
          error_code: null,
          error_message: null,
          title: "旧版全套",
          start_page: 1,
          end_page: 36,
          status: "ready",
          current_step: "completed",
          notes_status: "ready",
          quiz_status: "ready",
          graph_status: "ready",
          question_count: 3,
          course_hint: "",
          created_at: "2026-11-26T09:00:00Z",
          updated_at: "2026-11-26T09:00:00Z",
        },
      ],
    });
    const third = render(<MaterialWorkspace onStartStudy={vi.fn()} />);
    expect(await screen.findByRole("button", { name: "生成复习资料" })).toBeTruthy();
    third.unmount();
  }, 10000);
});
