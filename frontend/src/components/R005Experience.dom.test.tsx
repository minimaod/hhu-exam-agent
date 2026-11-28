import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import ConversationWorkspace from "./ConversationWorkspace";
import TurnSteps from "./TurnSteps";
import PendingActionCard, { type PendingActionView } from "./PendingActionCard";
import AdminDiagnostics from "./AdminDiagnostics";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("R005 TurnSteps 可折叠执行步骤条", () => {
  it("纯概念短问答完成后隐藏冗余步骤条，有工具步骤时支持折叠与展开", () => {
    const { container } = render(
      <TurnSteps
        running={false}
        steps={[{ id: "s1", stage: "scheduling", message: "正在分析", status: "done" }]}
      />,
    );
    expect(container.firstChild).toBeNull();

    render(
      <TurnSteps
        running={false}
        steps={[
          { id: "s1", stage: "scheduling", message: "正在分析需求", status: "done" },
          { id: "s2", stage: "searching_questions", message: "已找到 1 道真题", status: "done" },
        ]}
      />,
    );
    const toggle = screen.getByRole("button", { name: /已完成 2 个执行步骤/ });
    expect(screen.queryByTestId("turn-steps-list")).toBeNull();
    fireEvent.click(toggle);
    expect(screen.getByTestId("turn-steps-list")).toBeTruthy();
    expect(screen.getByText("已找到 1 道真题")).toBeTruthy();
  });
});

describe("R005 PendingActionCard 结构化确认卡", () => {
  it("支持核对并修改 PDF 页码与产物后确认执行，并清晰显示后果", async () => {
    const onConfirm = vi.fn().mockRejectedValueOnce(new Error("目标已变化，请重新选择。"));
    const onCancel = vi.fn();
    const action: PendingActionView = {
      id: "pa-1",
      conversation_id: "c-1",
      turn_request_id: "req-1",
      action_type: "material_generate",
      status: "pending",
      title: "确认生成个人资料复习成果",
      consequence: "将用《物理讲义》第 1–10 页生成章节笔记与测试。",
      options: [],
      defaults: { start_page: 1, end_page: 10, outputs: ["notes", "quiz"] },
      editable_fields: ["start_page", "end_page", "outputs"],
      created_at: "2026-11-28T00:00:00Z",
    };

    render(<PendingActionCard action={action} onConfirm={onConfirm} onCancel={onCancel} />);
    expect(screen.getByTestId("pending-action-consequence").textContent).toContain("第 1–10 页");

    fireEvent.change(screen.getByLabelText("起始页"), { target: { value: "3" } });
    fireEvent.change(screen.getByLabelText("结束页"), { target: { value: "8" } });
    fireEvent.click(screen.getByRole("button", { name: "确认执行" }));

    await waitFor(() => {
      expect(onConfirm).toHaveBeenCalledWith("pa-1", {
        start_page: 3,
        end_page: 8,
        outputs: ["notes", "quiz"],
      });
    });

    expect((await screen.findByRole("alert")).textContent).toContain("目标已变化");
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    await waitFor(() => {
      expect(onCancel).toHaveBeenCalledWith("pa-1");
    });
  });
});

describe("R005 AdminDiagnostics 管理员诊断页", () => {
  it("展示场景指标、轮次详情并支持脱敏预览导出", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/admin/metrics")) {
        return new Response(
          JSON.stringify({
            scope: "chat_scheduler",
            items: [
              {
                scenario_tag: "question_retrieval",
                billing_source: "platform",
                total_turns: 4,
                completed_turns: 4,
                failed_turns: 0,
                avg_model_calls: 1.25,
                p50_total_ms: 820,
                p95_total_ms: 1400,
                p50_first_delta_ms: 320,
                cache_hit_rate: 0.65,
              },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/export-eval")) {
        return new Response(
          JSON.stringify({
            case_id: "beta-abc123",
            source: "beta_anonymized",
            preview: { id: "beta-abc123", input: { query: "来一道不定积分" } },
            redacted_fields: ["credentials", "owner_id"],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/admin/traces/c-1/req-1")) {
        return new Response(
          JSON.stringify({
            trace: {
              id: "t-1",
              owner_id: "u-1",
              conversation_id: "c-1",
              request_id: "req-1",
              attempt_no: 1,
              billing_source: "platform",
              scenario_tag: "question_retrieval",
              status: "failed",
              failed_stage: "tool:search_questions",
              error_code: "QUESTION_BANK_UNAVAILABLE",
              model_calls: 1,
              input_tokens: 400,
              output_tokens: 50,
              cache_hit_tokens: 260,
              cache_miss_tokens: 140,
              total_ms: 900,
              is_bad_case: false,
              started_at: "2026-11-28T00:00:00Z",
            },
            attempts: [],
            events: [
              {
                id: 1,
                seq: 1,
                event_type: "tool_call",
                name: "search_questions",
                status: "failed",
                reason_code: "QUESTION_BANK_UNAVAILABLE",
                latency_ms: 42,
                public_meta: {},
                created_at: "2026-11-28T00:00:01Z",
              },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(
        JSON.stringify({
          total: 1,
          items: [
            {
              id: "t-1",
              owner_id: "u-1",
              conversation_id: "c-1",
              request_id: "req-1",
              attempt_no: 1,
              billing_source: "platform",
              scenario_tag: "question_retrieval",
              status: "failed",
              failed_stage: "tool:search_questions",
              model_calls: 1,
              total_ms: 900,
              is_bad_case: false,
              started_at: "2026-11-28T00:00:00Z",
            },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });

    render(<AdminDiagnostics />);
    await waitFor(() => {
      expect(screen.getByText("question_retrieval")).toBeTruthy();
      expect(screen.getByText("65.0%")).toBeTruthy();
    });

    fireEvent.click(screen.getByRole("button", { name: /req-1/ }));
    await waitFor(() => {
      expect(screen.getByText(/失败位置：tool:search_questions/)).toBeTruthy();
    });

    fireEvent.click(screen.getByRole("button", { name: "预览脱敏导出" }));
    await waitFor(() => {
      expect(screen.getByTestId("export-eval-preview").textContent).toContain("beta-abc123");
    });
    expect(fetchMock).toHaveBeenCalled();
  });
});

describe("R005 会话页接线回归（SSE 步骤元数据 + 确认卡渲染 + 客户端指标上报）", () => {
  it("streamTurn 保留 progress 的 step_id/status/detail，reportClientMetrics 正常上报", async () => {
    const { streamTurn, reportClientMetrics } = await import("../lib/conversationsApi");
    const convId = "11111111-1111-1111-1111-111111111111";
    const reqId = "22222222-2222-2222-2222-222222222222";
    const encoder = new TextEncoder();
    const sseBody = [
      `event: progress\ndata: ${JSON.stringify({
        type: "progress",
        conversation_id: convId,
        request_id: reqId,
        stage: "searching_questions",
        message: "正在查题",
        step_id: "step-search-1",
        status: "running",
        detail: "高等数学",
      })}\n\n`,
      `event: result\ndata: ${JSON.stringify({
        type: "result",
        conversation_id: convId,
        request_id: reqId,
        kind: "dynamic",
        assistant_message: "已找到真题。",
        question_results: [],
        composite_results: [],
        suggestions: [],
      })}\n\n`,
    ].join("");

    const seenProgress: Array<{ step_id?: string | null; status?: string; detail?: string | null }> = [];
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/client-metrics")) {
        return new Response(null, { status: 204 });
      }
      return new Response(
        new ReadableStream({
          start(controller) {
            controller.enqueue(encoder.encode(sseBody));
            controller.close();
          },
        }),
        { status: 200, headers: { "Content-Type": "text/event-stream" } },
      );
    });

    await streamTurn({
      conversationId: convId,
      requestId: reqId,
      query: "来一道不定积分",
      kind: "auto",
      onProgress: (ev) => {
        seenProgress.push({ step_id: ev.step_id, status: ev.status, detail: ev.detail });
      },
    });
    expect(seenProgress).toEqual([
      { step_id: "step-search-1", status: "running", detail: "高等数学" },
    ]);

    await reportClientMetrics(convId, reqId, { firstProgressMs: 95, firstDeltaMs: 420 });
    expect(
      fetchMock.mock.calls.some(([url]) => String(url).includes(`/turns/${reqId}/client-metrics`)),
    ).toBe(true);
  });
});

describe("R005 原会话首个可读结果", () => {
  it.each([false, true])("同一批收到最终结果，只在正文渲染后上报一次（含 delta=%s）", async (withDelta) => {
    const cid = "11111111-1111-4111-8111-111111111111";
    const date = "2026-11-28T00:00:00Z";
    const conversation = { id: cid, title: "首字验收", created_at: date, updated_at: date };
    const metrics: Record<string, unknown>[] = [];
    const receipt = "公开回执已就绪";
    let requestId = "";
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const path = String(input);
      if (path.endsWith("/client-metrics")) {
        expect(screen.getByText(receipt).closest(".assistant-prose")).toBeTruthy();
        metrics.push(JSON.parse(String(init?.body)));
        return new Response(null, { status: 204 });
      }
      if (path.endsWith("/turns")) {
        requestId = JSON.parse(String(init?.body)).request_id;
        const frames = [
          ...(withDelta ? [{ type: "message_delta", seq: 1, delta: "公开" }] : []),
          { type: "result", kind: "dynamic", assistant_message: receipt, business_status: "succeeded" },
        ];
        return new Response(frames.map((event) => `data: ${JSON.stringify({ ...event, conversation_id: cid, request_id: requestId })}\n\n`).join(""),
          { headers: { "Content-Type": "text/event-stream" } });
      }
      if (path.endsWith(cid)) {
        const turns = requestId ? [{ request_id: requestId, seq: 1, kind: "dynamic", query: "什么是极限",
          status: "completed", result: null, tutoring: null, error: null, started_at: date,
          finished_at: date, assistant_message: receipt }] : [];
        return Response.json({ conversation, turns, active_problem: null, active_exercise: null, record: null });
      }
      return Response.json({ items: [conversation], total: 1 });
    });
    render(<ConversationWorkspace downloads={{}} onDownload={vi.fn()} onOpenRecord={vi.fn()} />);
    fireEvent.click(await screen.findByRole("button", { name: /首字验收/ }));
    await screen.findByText(/这是新会话/);
    fireEvent.change(screen.getByPlaceholderText(/输入完整题干|围绕当前题目|输入题目或复习需求/), { target: { value: "什么是极限" } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() => expect(metrics).toHaveLength(1));
    expect(metrics[0].first_delta_ms).toEqual(expect.any(Number));
  });
});
