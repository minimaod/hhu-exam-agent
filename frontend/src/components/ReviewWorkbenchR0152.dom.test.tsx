import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import ConversationMaterialPanel from "./ConversationMaterialPanel";
import ReviewWorkbench from "./ReviewWorkbench";
import { looksLikeExam, type ArtifactDetailView, type ConversationMaterialItem } from "../lib/materialsApi";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function makeExamArtifact(): ArtifactDetailView {
  return {
    id: "art-r0152",
    material_id: "mat-1",
    file_sha256: "sha1",
    start_page: 1,
    end_page: 5,
    rule_version: "exampass-v6:exam:input:abc",
    doc_kind: "exam_paper",
    course_hint: "C语言",
    title: "C语言期末真题速通",
    is_sample: false,
    status: "ready",
    current_step: "completed",
    requested_outputs: ["notes", "graph", "quiz"],
    notes_status: "ready",
    quiz_status: "ready",
    graph_status: "ready",
    conversation_id: "conv-1",
    reused: false,
    skeleton: {
      doc_kind: "exam_paper",
      exam_profile: {
        summary: "重点考查指针与循环。",
        question_types: ["选择题", "阅读程序题"],
        strategy: "先保选择再攻程序填空。",
      },
      chapters: [
        {
          id: "ch1",
          label: "语法基础",
          kcs: [
            {
              id: "kc1",
              label: "头文件与循环边界",
              source_refs: ["3-4"],
              question_refs: ["一(2)", "一(5)"],
            },
          ],
        },
      ],
    },
    notes_html: [
      "<h2>语法基础</h2>",
      '<h3 data-kc="kc1">头文件与循环边界<span data-slides="3,4"></span></h3>',
      '<div class="exam-origin">',
      '<div class="exam-origin-head"><strong>本卷原题示例</strong>（原卷 一(2)）</div>',
      "<p>若 a&lt;b &amp;&amp; b&gt;0，执行循环。</p>",
      '<p class="exam-origin-tip"><strong>破题一眼看穿：</strong>先看边界条件。</p>',
      "</div>",
      '<div class="tldr"><strong>速通拿分结论：</strong>注意 &lt; 与 &lt;= 的区别。</div>',
    ].join(""),
    graph_tree: {
      title: "语法基础",
      nodes: [{ id: "n1", label: "头文件与循环边界", kc_id: "kc1", summary: "边界条件", children: [] }],
    },
    graph_notes: {},
    kc_notes: {},
    kc_index: {
      kc1: {
        label: "头文件与循环边界",
        importance: "key",
        module: "语法基础",
        note_anchor: "kc1",
        graph_node_id: "n1",
        question_ids: ["q1"],
        question_refs: ["一(2)", "一(5)"],
        pages: [3, 4],
        deps: [],
        dependents: [],
      },
    },
    coverage_warnings: [],
    error_code: null,
    error_message: null,
    questions: [
      {
        id: "q1",
        sort_order: 0,
        kc_id: "kc1",
        q_type: "tf",
        stem: "循环条件 a<b 在 a==b 时不执行。",
        options: null,
        points: 5,
        source_pages: [3],
        difficulty: "basic",
        cognitive: "understand",
        pitfall: "",
        attempt: {
          question_id: "q1",
          user_answer: false,
          is_correct: false,
          score: 0,
          max_points: 5,
          grading_status: "auto_graded",
          feedback: "边界判断错误。",
          revealed_solution_at: null,
          answered_after_revealed: false,
          updated_at: "2026-12-23T00:00:00Z",
        },
        revealed_answer: null,
        revealed_explanation: null,
      },
    ],
    created_at: "2026-12-23T00:00:00Z",
    updated_at: "2026-12-23T00:00:00Z",
  } as ArtifactDetailView;
}

describe("ReviewWorkbench R015.2", () => {
  it("renders exam-origin card, question_refs badge, clickable P3/P4 pills and zoom controls", () => {
    render(
      <ReviewWorkbench
        artifact={makeExamArtifact()}
        displayName="C语言期末试卷A.pdf"
        pageCount={5}
        conversationId="conv-1"
        accountKey="u1"
        progressKey="p1"
        retrying={null}
        onClose={vi.fn()}
        onUpdate={vi.fn()}
        onGenerate={vi.fn(async () => {})}
      />,
    );

    // .exam-origin 原题卡片与 question_refs 徽章
    expect(screen.getByText("本卷原题示例")).toBeTruthy();
    expect(screen.getByText("原卷 一(2)、一(5)")).toBeTruthy();

    // 多页码胶囊 P3 / P4 均可点击并打开对应原页
    const p3 = screen.getByRole("button", { name: "P3" });
    const p4 = screen.getByRole("button", { name: "P4" });
    expect(p3).toBeTruthy();
    expect(p4).toBeTruthy();

    fireEvent.click(p4);
    expect(screen.getByText("原页 · 第 4 / 5 页")).toBeTruthy();

    // 原页缩放控件
    const zoomIn = screen.getByRole("button", { name: "放大原页" });
    const resetZoom = screen.getByRole("button", { name: "重置原页缩放" });
    expect(resetZoom.textContent).toBe("适应");
    fireEvent.click(zoomIn);
    expect(resetZoom.textContent).toBe("125%");
    const img = screen.getByAltText("资料第 4 页原件") as HTMLImageElement;
    expect(img.style.width).toBe("125%");
    fireEvent.click(resetZoom);
    expect(img.style.width).toBe("100%");
    // 点击图片快速放大/还原
    fireEvent.click(img);
    expect(img.style.width).toBe("150%");
    fireEvent.click(img);
    expect(img.style.width).toBe("100%");
  });

  it("toggles quick view text, hides exam-origin in quick mode, hides quick button on quiz/graph, and deduplicates review-note button", () => {
    render(
      <ReviewWorkbench
        artifact={makeExamArtifact()}
        displayName="C语言期末试卷A.pdf"
        pageCount={5}
        conversationId="conv-1"
        accountKey="u1"
        progressKey="p1"
        retrying={null}
        onClose={vi.fn()}
        onUpdate={vi.fn()}
        onGenerate={vi.fn(async () => {})}
      />,
    );

    const quickBtn = screen.getByRole("button", { name: "速览" });
    fireEvent.click(quickBtn);
    expect(screen.getByRole("button", { name: "退出速览" })).toBeTruthy();
    // 速览模式不塞入 .exam-origin
    expect(screen.queryByText("本卷原题示例")).toBeNull();
    // 但保留题号与页码入口
    expect(screen.getByText("原卷 一(2)、一(5)")).toBeTruthy();
    expect(screen.getByRole("button", { name: "P3" })).toBeTruthy();

    // 切换到「拿分路径」与「类似变式题」时隐藏「速览」按钮
    fireEvent.click(screen.getByRole("button", { name: "拿分路径" }));
    expect(screen.queryByRole("button", { name: /速览/ })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "类似变式题" }));
    expect(screen.queryByRole("button", { name: /速览/ })).toBeNull();

    // 错题卡片下方不再重复显示「回到该节笔记」
    expect(screen.getAllByRole("button", { name: "回看笔记" })).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "回到该节笔记" })).toBeNull();
  });

  it("shows legacy same-range v5 exam artifact in history while keeping v6 generate button available", () => {
    const onOpenArtifact = vi.fn();
    const item: ConversationMaterialItem = {
      material: {
        id: "mat-exam-1",
        display_name: "高数期末试卷A.pdf",
        file_sha256: "sha1",
        size_bytes: 1024,
        page_count: 5,
        dedicated_conversation_id: "conv-1",
        created_at: "2026-12-23T00:00:00Z",
        updated_at: "2026-12-23T00:00:00Z",
        is_exam: true,
      },
      artifacts: [
        {
          id: "art-v5-old",
          material_id: "mat-exam-1",
          file_sha256: "sha1",
          start_page: 1,
          end_page: 5,
          rule_version: "exampass-v5:exam:input:old",
          doc_kind: "exam_paper",
          matches_current_input: false,
          course_hint: "",
          title: "旧版速通",
          is_sample: false,
          status: "ready",
          current_step: "completed",
          requested_outputs: ["notes"],
          notes_status: "ready",
          quiz_status: "none",
          graph_status: "none",
          conversation_id: "conv-1",
          question_count: 0,
          error_code: null,
          error_message: null,
          created_at: "2026-12-20T00:00:00Z",
          updated_at: "2026-12-20T00:00:00Z",
        },
      ],
      readability: {
        material_id: "mat-exam-1",
        page_count: 5,
        readable_pages: 5,
        total_chars: 1200,
        scanned_pages: [],
        formula_warning_pages: [],
        sufficient: true,
        summary: "可读",
        available_outputs: ["notes", "quiz", "graph"],
      },
      attached_at: "2026-12-23T00:00:00Z",
    };

    render(
      <ConversationMaterialPanel
        items={[item]}
        generatingKey={null}
        recognizingId={null}
        onRecognize={vi.fn()}
        quotaBlocked={false}
        onGenerate={vi.fn()}
        onOpenArtifact={onOpenArtifact}
        onDetach={vi.fn()}
      />,
    );

    // 新版生成按钮不被旧版挡住
    expect(screen.getByRole("button", { name: "拆解主要考点" })).toBeTruthy();
    // 历史区展示同页段旧版 v5 成果，带「旧版」标记且可点击打开
    expect(screen.getByText("旧版")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "打开考点速通" }));
    expect(onOpenArtifact).toHaveBeenCalledWith("art-v5-old", "高数期末试卷A.pdf", 5, "notes");
  });

  it("recognizes exam titles containing 试题 such as 期末考试试题", () => {
    expect(looksLikeExam("2024-2025学年第二学期《高等数学AⅡ》期末考试试题.pdf")).toBe(true);
    expect(looksLikeExam("高等数学第三章讲义.pdf")).toBe(false);
  });
});
