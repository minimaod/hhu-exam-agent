import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import ProblemCard from "./ProblemCard";
import TurnComposer from "./TurnComposer";
import MaterialLibraryModal from "./MaterialLibraryModal";
import { ReviewGraph, detectCycleNodes, layoutFullGraph } from "./ReviewWorkbenchGraph";
import type { ReviewKnowledgePoint } from "../lib/reviewWorkbench";

vi.mock("../lib/materialsApi.ts", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../lib/materialsApi.ts")>();
  return {
    ...actual,
    fetchMaterialLibrary: vi.fn().mockResolvedValue([
      {
        material: {
          id: "mat-1",
          display_name: "数学物理方程第一章.pdf",
          file_sha256: "abc123",
          size_bytes: 204800,
          page_count: 26,
          created_at: "2026-11-25T00:00:00Z",
          updated_at: "2026-11-25T00:00:00Z",
        },
        readability: {
          sufficient: true,
          summary: "文字可读",
          scanned_pages: [],
          ocr_pages: [],
          formula_warning_pages: [],
        },
        guides: [],
        artifacts: [
          {
            id: "art-1",
            material_id: "mat-1",
            file_sha256: "abc123",
            start_page: 1,
            end_page: 26,
            rule_version: "v1",
            course_hint: "",
            title: "第一章笔记",
            is_sample: false,
            status: "ready",
            current_step: "completed",
            conversation_id: null,
            question_count: 4,
            error_code: null,
            error_message: null,
            created_at: "2026-11-25T00:00:00Z",
            updated_at: "2026-11-25T00:00:00Z",
          },
        ],
        conversation_ids: [],
        duplicate_material_ids: ["mat-legacy-dup"],
      },
    ]),
  };
});

afterEach(() => {
  cleanup();
});

describe("R003 线上问题返修前端回归", () => {
  it("问题1：ProblemCard 需要你确认区域通过 MathText 渲染极限、分式与指数公式", () => {
    const { container } = render(
      <ProblemCard
        result={{
          kind: "explanation",
          problem: {
            id: "p1",
            root_problem_id: "p1",
            version: 1,
            source: { type: "student_text", text: "高数练习" },
            statement_text: "求极限 $\\lim_{x \\to 0} \\frac{e^x - 1}{x}$",
            student_answer_text: null,
            solution_text: null,
            status: "explained",
            clarity: "clear",
            self_reported_understood: false,
            attachments: [],
            created_at: "2026-11-25T00:00:00Z",
            updated_at: "2026-11-25T00:00:00Z",
          },
          knowledge_points: [],
          steps: [],
          final_answer: "2",
          error_analysis: null,
          self_reported_understood: false,
          record_id: null,
          uncertainties: [
            "请确认题干中的极限是否为 $\\lim_{x \\to 0} \\frac{e^{2x} - 1}{x}$，指数部分是否含系数 $2$。",
          ],
        }}
        busy={false}
        onFeedback={vi.fn()}
        onRecord={vi.fn()}
        onCorrect={vi.fn()}
        onSupplement={vi.fn()}
      />,
    );

    const confirmHeading = screen.getByText("需要你确认");
    const confirmBox = confirmHeading.parentElement!;
    expect(confirmBox.querySelectorAll(".katex").length).toBeGreaterThanOrEqual(2);
    expect(confirmBox.querySelectorAll(".katex-html").length).toBeGreaterThanOrEqual(2);
    expect(confirmBox.textContent).not.toContain("$");
    expect(confirmBox.textContent).toContain("请确认题干中的极限是否为");
    expect(container.querySelector("ul.list-disc")).not.toBeNull();
  });

  it("问题3：TurnComposer 的＋菜单提供从个人资料选择，MaterialLibraryModal 支持加入会话并打开成果", async () => {
    const onOpenLibrary = vi.fn();
    render(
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
    const fromLibrary = screen.getByRole("menuitem", { name: "从个人资料选择" });
    expect(screen.getByRole("menuitem", { name: "上传图片或 PDF" })).toBeTruthy();
    fireEvent.click(fromLibrary);
    expect(onOpenLibrary).toHaveBeenCalledTimes(1);

    const onOpenArtifact = vi.fn().mockResolvedValue(undefined);
    const onClose = vi.fn();
    render(
      <MaterialLibraryModal
        conversationId="conv-1"
        attachedMaterialIds={new Set()}
        onAttachMaterial={vi.fn().mockResolvedValue(undefined)}
        onOpenArtifact={onOpenArtifact}
        onStartGuideStudy={vi.fn()}
        onClose={onClose}
      />,
    );

    const openBtn = await screen.findByRole("button", {
      name: "加入会话并打开第 1–26 页成果",
    });
    expect(screen.getByText(/已合并 1 条同内容历史记录/)).toBeTruthy();
    fireEvent.click(openBtn);

    await waitFor(() => {
      expect(onOpenArtifact).toHaveBeenCalledWith(
        "art-1",
        "数学物理方程第一章.pdf",
        26,
        undefined,
        "mat-1",
      );
      expect(onClose).toHaveBeenCalled();
    });
  });

  it("问题4：ReviewGraph 默认按模块浏览、显示直接前置与后续、支持完整依赖图切换并标出循环依赖", () => {
    const index: Record<string, ReviewKnowledgePoint> = {
      kc1: {
        label: "波动方程建立",
        importance: "must",
        module: "波动方程",
        note_anchor: "kc1",
        graph_node_id: "g1",
        question_ids: ["q1"],
        pages: [1],
        deps: [],
        dependents: ["kc2"],
      },
      kc2: {
        label: "达朗贝尔公式",
        importance: "must",
        module: "波动方程",
        note_anchor: "kc2",
        graph_node_id: "g2",
        question_ids: ["q2"],
        pages: [5],
        deps: ["kc1"],
        dependents: ["kc3"],
      },
      kc3: {
        label: "依赖区间与影响区域",
        importance: "key",
        module: "定解性质",
        note_anchor: "kc3",
        graph_node_id: "g3",
        question_ids: [],
        pages: [10],
        deps: ["kc2", "kc4"],
        dependents: ["kc4"],
      },
      kc4: {
        label: "能量积分法",
        importance: "key",
        module: "定解性质",
        note_anchor: "kc4",
        graph_node_id: "g4",
        question_ids: [],
        pages: [15],
        deps: ["kc3"],
        dependents: ["kc3"],
      },
    };

    const cycles = detectCycleNodes(Object.entries(index));
    expect(cycles.has("kc3")).toBe(true);
    expect(cycles.has("kc4")).toBe(true);
    expect(cycles.has("kc2")).toBe(false);

    const layoutRes = layoutFullGraph(Object.entries(index));
    expect(layoutRes.positions.size).toBe(4);

    const onSelect = vi.fn();
    const go = vi.fn();
    render(
      <ReviewGraph
        index={index}
        selected="kc2"
        statuses={{ kc1: "read", kc2: "unread", kc3: "unread", kc4: "unread" }}
        onSelect={onSelect}
        go={go}
        annotation={() => null}
        legacyTree={null}
      />,
    );

    // 默认按模块浏览，且标出循环依赖待核对
    expect(screen.getByRole("button", { name: "按模块浏览" }).getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByText(/存在循环依赖（待核对）/)).toBeTruthy();

    // 选中「达朗贝尔公式」后显示直接前置与直接后续，并可跳转笔记和测试
    const relations = screen.getByLabelText("当前知识点的直接前置与后续");
    expect(relations.textContent).toContain("波动方程建立");
    expect(relations.textContent).toContain("依赖区间与影响区域");

    fireEvent.click(screen.getByRole("button", { name: "读这一节笔记" }));
    expect(go).toHaveBeenCalledWith("kc2", "notes");
    fireEvent.click(screen.getByRole("button", { name: "做题" }));
    expect(go).toHaveBeenCalledWith("kc2", "quiz");

    // 切换完整依赖图
    fireEvent.click(screen.getByRole("button", { name: "完整依赖图" }));
    expect(screen.getByRole("button", { name: "完整依赖图" }).getAttribute("aria-pressed")).toBe("true");
  });

  it("返修点1：个人资料列表页按 PDF 内容 SHA-256 归组历史重复资料", async () => {
    const materialsApi = await import("../lib/materialsApi.ts");
    const listSpy = vi.spyOn(materialsApi, "listMaterials").mockResolvedValue([
      {
        id: "m-new",
        display_name: "数学物理方程第一章.pdf",
        file_sha256: "same-sha-001",
        size_bytes: 204800,
        page_count: 26,
        dedicated_conversation_id: null,
        created_at: "2026-11-25T01:00:00Z",
        updated_at: "2026-11-25T01:00:00Z",
      },
      {
        id: "m-old",
        display_name: "数学物理方程第一章.pdf",
        file_sha256: "same-sha-001",
        size_bytes: 204800,
        page_count: 26,
        dedicated_conversation_id: null,
        created_at: "2026-11-25T00:00:00Z",
        updated_at: "2026-11-25T00:00:00Z",
      },
    ]);
    const detailSpy = vi.spyOn(materialsApi, "getMaterialDetail").mockResolvedValue({
      material: {
        id: "m-new",
        display_name: "数学物理方程第一章.pdf",
        file_sha256: "same-sha-001",
        size_bytes: 204800,
        page_count: 26,
        dedicated_conversation_id: null,
        created_at: "2026-11-25T01:00:00Z",
        updated_at: "2026-11-25T01:00:00Z",
      },
      guides: [],
      artifacts: [],
    });

    const MaterialWorkspace = (await import("./MaterialWorkspace")).default;
    render(<MaterialWorkspace onStartStudy={vi.fn()} />);

    expect(await screen.findByText("已上传资料（1）")).toBeTruthy();
    expect(await screen.findByText(/已合并 1 条同内容记录/)).toBeTruthy();
    listSpy.mockRestore();
    detailSpy.mockRestore();
  });
});
