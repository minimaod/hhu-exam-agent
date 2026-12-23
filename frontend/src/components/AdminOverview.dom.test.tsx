import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  _resetAnalyticsStateForTests,
  detectClientType,
  getVisitorId,
  trackEvent,
  VISITOR_ID_STORAGE_KEY,
} from "../lib/analytics";
import AdminConsole from "./AdminConsole";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  localStorage.clear();
  _resetAnalyticsStateForTests();
});

const SAMPLE_OVERVIEW = {
  range_days: 7,
  generated_at: "2026-12-21T06:00:00Z",
  window_start_date: "2026-12-15",
  window_end_date: "2026-12-21",
  analytics_since: "2026-12-18",
  uv_definition: "成功入库的匿名浏览器 ID 去重数；下载、注册与 AI 对话人数以服务端记录为准",
  summary: {
    visitor_uv: 128,
    papers_uv: 96,
    download_uv: 42,
    download_count: 88,
    preview_count: 6,
    download_and_preview_uv: 45,
    download_and_preview_count: 94,
    auth_open_uv: 25,
    registered_new: 14,
    registered_total: 46,
    registered_standard_new: 12,
    registered_invited_new: 2,
    registered_standard_total: 30,
    registered_invited_total: 16,
    new_registered_ai_users: 10,
    ai_active_users: 11,
    ai_turns_total: 67,
    ai_turns_completed: 63,
    ai_turns_failed: 4,
    materials_uploaded_new: 5,
    materials_uploaded_total: 18,
    artifacts_ready_total: 12,
    feature_usage: {
      active_users: 12,
      items: [
        { key: "ai_chat", label: "AI 对话复习", users: 11, actions: 67, action_unit: "轮" },
        { key: "material_review", label: "真题速通与课件拆解", users: 5, actions: 8, action_unit: "次" },
        { key: "practice_quiz", label: "刷题与章节测验", users: 4, actions: 16, action_unit: "次" },
        { key: "mistake_book", label: "错题本沉淀", users: 3, actions: 7, action_unit: "条" },
      ],
    },
    quota_today: {
      usage_date: "2026-12-21",
      site_used: 120,
      site_limit: 1000,
      personal_used: 9,
      admin_exempt_used: 3,
      standard_user_limit: 50,
      invited_user_limit: 50,
    },
  },
  funnel: [
    { key: "visit", label: "访问网站", count: 128, unit: "浏览器", segment: "visitor", conversion_from_prev: null },
    { key: "papers", label: "进入试卷库", count: 96, unit: "浏览器", segment: "visitor", conversion_from_prev: 0.75 },
    { key: "download", label: "下载/预览试卷", count: 45, unit: "浏览器", segment: "visitor", conversion_from_prev: 0.4688, note: "直接下载 88 次 · 内置预览 6 次" },
    { key: "registered", label: "本窗口新注册", count: 14, unit: "人数", segment: "activation", conversion_from_prev: null },
    { key: "feature_active", label: "使用任一站内核心功能", count: 11, unit: "人数", segment: "activation", conversion_from_prev: 0.7857, note: "窗口内总功能使用 12 人（含老用户）" },
    { key: "ai_active", label: "发起 AI 对话", count: 10, unit: "人数", segment: "activation", conversion_from_prev: 0.9091, note: "窗口内总 AI 活跃 11 人（含老用户）" },
  ],
  from_sources: [
    { source: "papers_empty_material", label: "搜空态上传课件生成笔记", clicks: 9, uv: 7 },
  ],
  daily_trend: [
    { date: "2026-12-20", uv: 55, downloads: 38, registrations: 6, ai_turns: 28 },
    { date: "2026-12-21", uv: 73, downloads: 50, registrations: 8, ai_turns: 39 },
  ],
  top_downloaded_courses: [
    { course: "高等数学", downloads: 40, uv: 24 },
  ],
  top_zero_hit_queries: [
    { query: "工程制图", searches: 7, uv: 5 },
  ],
  client_breakdown: [
    { client_type: "wechat", label: "微信内置", uv: 50, share: 0.3906 },
    { client_type: "desktop", label: "桌面浏览器", uv: 78, share: 0.6094 },
  ],
  system_health: {
    disk_used_pct: 42.5,
    disk_free_gb: 28.4,
    mem_used_pct: 51.0,
    mem_available_mb: 1840,
    uptime_seconds: 7320,
    study_db_size_mb: 3.4,
    analytics_db_size_mb: 0.25,
    platform: "Linux",
  },
  recent_queries: [
    {
      user_code: "U08",
      account_tier: "公开注册",
      created_at: "2026-12-21T05:50:00Z",
      scenario_tag: "question_retrieval",
      status: "completed",
      query_excerpt: "找一道高等数学不定积分真题",
      conversation_id: "conv-1",
      request_id: "req-1",
      has_trace: true,
    },
  ],
  agent_health_brief: {
    total_turns: 67,
    success_rate: 0.9403,
    p50_first_delta_ms: 480,
    cache_hit_rate: 0.885,
    estimated_cost_cny: 0.142,
    bad_cases_window: 1,
    bad_cases_total: 2,
    latest_eval_suite: "r005_core",
    latest_eval_status: "passed",
    latest_eval_passed: 12,
    latest_eval_total: 12,
    latest_eval_at: "2026-12-21T05:00:00Z",
  },
};

const SAMPLE_EVAL_SUMMARY = {
  range_days: 7,
  generated_at: "2026-12-21T06:00:00Z",
  window_start_date: "2026-12-15",
  window_end_date: "2026-12-21",
  online_quality: {
    total_turns: 67,
    completed_turns: 63,
    failed_turns: 3,
    interrupted_turns: 1,
    success_rate: 0.9403,
    avg_model_calls: 1.65,
    single_hop_rate: 0.42,
    outcome_quadrants: {
      clean_completed: 58,
      recovered_completed: 2,
      guarded_confirmation: 3,
      failed_or_interrupted: 4,
    },
    tool_total_calls: 31,
    tool_overall_success_rate: 0.9677,
    repeat_tool_call_rate: 0.0149,
    error_recovery_recovered: 0,
    error_recovery_total: 1,
    error_recovery_rate: 0.0,
    avg_tokens_per_turn: 1552,
    avg_cost_per_turn_cny: 0.001293,
    p50_first_progress_ms: 120,
    p50_first_delta_ms: 480,
    p50_total_ms: 1450,
    p95_total_ms: 3600,
    total_input_tokens: 90000,
    total_output_tokens: 14000,
    total_cache_hit_tokens: 79650,
    total_cache_miss_tokens: 10350,
    cache_hit_rate: 0.885,
    estimated_platform_cost_cny: 0.07863,
    estimated_personal_cost_cny: 0.008,
    estimated_total_cost_cny: 0.08663,
    pricing_note: "按公开参考单价估算",
  },
  scenario_metrics: [
    {
      scenario_tag: "question_retrieval",
      billing_source: "platform",
      total_turns: 30,
      completed_turns: 29,
      failed_turns: 1,
      success_rate: 0.9667,
      avg_model_calls: 1.3,
      p50_first_delta_ms: 410,
      p50_total_ms: 980,
      p95_total_ms: 2100,
      cache_hit_rate: 0.91,
      estimated_cost_cny: 0.032,
    },
  ],
  tool_health: [
    {
      tool_name: "search_questions",
      total_calls: 31,
      success_calls: 30,
      failed_calls: 1,
      success_rate: 0.9677,
      avg_latency_ms: 38,
      p50_latency_ms: 30,
      top_reason_code: "QUESTION_BANK_UNAVAILABLE",
    },
  ],
  failure_breakdown: [
    { failed_stage: "tool:search_questions", error_code: "QUESTION_BANK_UNAVAILABLE", count: 1 },
  ],
  pending_actions_summary: [
    {
      action_type: "material_generate",
      total: 4,
      confirmed: 3,
      cancelled: 1,
      expired: 0,
      pending: 0,
      confirm_rate: 0.75,
    },
  ],
  bad_case_summary: {
    window_total: 1,
    all_time_total: 2,
    executable_total: 1,
    needs_spec_total: 1,
  },
  daily_agent_trend: [
    { date: "2026-12-20", total_turns: 28, success_rate: 0.9286, p50_first_delta_ms: 500, cache_hit_rate: 0.87, estimated_cost_cny: 0.04 },
    { date: "2026-12-21", total_turns: 39, success_rate: 0.9487, p50_first_delta_ms: 460, cache_hit_rate: 0.9, estimated_cost_cny: 0.046 },
  ],
  latest_eval_runs: [
    {
      id: "run-ab-1",
      created_at: "2026-12-21T05:00:00Z",
      run_date: "2026-12-21",
      suite: "imported_live_ab",
      mode: "live_ab",
      trigger_source: "cli_import",
      label: "R005 实模 10 组对照",
      git_commit: "bc7186b",
      status: "passed",
      total_cases: 10,
      passed_cases: 10,
      failed_cases: 0,
      pass_rate: 1.0,
      duration_ms: 12000,
      summary: {
        report_format: "r005_live_ab",
        model: "deepseek-chat",
        budget_used: 58,
        budget_limit: 58,
        before_baseline: { sample_size: 10, passed: 10, total_model_calls: 30, avg_first_delta_ms: 2100, cache_hit_rate: 0.9198, total_cost_cny: 0.076257 },
        after_r005: { sample_size: 10, passed: 10, total_model_calls: 27, avg_first_delta_ms: 530, cache_hit_rate: 0.9239, total_cost_cny: 0.061676 },
      },
    },
  ],
  available_suites: [
    {
      suite: "r005_core",
      title: "核心调度黄金集回归（12 例）",
      description: "确定性沙箱验证核心场景（0 外部调用）",
      mode: "fake",
      available: true,
    },
  ],
};

describe("R013 前端匿名埋点与客户端识别", () => {
  it("持久化匿名 visitor_id，识别微信/QQ/移动/桌面并带 CSRF 头静默上报", () => {
    const id1 = getVisitorId();
    const id2 = getVisitorId();
    expect(id1).toBe(id2);
    expect(localStorage.getItem(VISITOR_ID_STORAGE_KEY)).toBe(id1);

    expect(detectClientType("Mozilla/5.0 MicroMessenger/8.0")).toBe("wechat");
    expect(detectClientType("Mozilla/5.0 QQ/8.9.0")).toBe("qq");
    expect(detectClientType("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0)")).toBe("mobile");
    expect(detectClientType("Mozilla/5.0 (Windows NT 10.0; Win64; x64)")).toBe("desktop");

    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(null, { status: 204 }));
    trackEvent("auth_open", { fromSource: "papers_empty_material" });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("/api/analytics/event");
    expect((init?.headers as Record<string, string>)["X-HHU-CSRF"]).toBe("1");
    expect(JSON.parse(String(init?.body))).toMatchObject({
      visitor_id: id1,
      event: "auth_open",
      from_source: "papers_empty_material",
    });
  });
});

describe("R013 AdminConsole 三 Tab 一体化看板", () => {
  it("默认渲染运营总览，支持切时间范围、切评测中心触发离线回归、查看实模对照及下钻单轮回放", async () => {
    const overviewDaysSeen: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.startsWith("/api/admin/overview")) {
        overviewDaysSeen.push(url);
        return Response.json(SAMPLE_OVERVIEW);
      }
      if (url.startsWith("/api/admin/evals/summary")) {
        return Response.json(SAMPLE_EVAL_SUMMARY);
      }
      if (url === "/api/admin/evals/run") {
        return Response.json({
          id: "run-new-1",
          created_at: "2026-12-21T06:05:00Z",
          run_date: "2026-12-21",
          suite: "r005_core",
          mode: "fake",
          trigger_source: "admin_ui",
          label: "R005 核心闭环（12 例）",
          status: "passed",
          total_cases: 12,
          passed_cases: 12,
          failed_cases: 0,
          pass_rate: 1.0,
          duration_ms: 340,
          summary: { mode: "fake" },
          results: [{ id: "fast-01-concept-single-hop", source: "constructed", passed: true, model_calls: 1, latency_ms: 12, reason: "ok" }],
        });
      }
      if (url === "/api/admin/evals/runs/run-ab-1") {
        return Response.json({
          ...SAMPLE_EVAL_SUMMARY.latest_eval_runs[0],
          results: [{ id: "fast-01", variant: "after_r005", passed: true, model_calls: 1, total_ms: 530, reason: "ok" }],
        });
      }
      if (url.includes("/api/admin/traces/conv-1/req-1/replay-eval")) {
        return Response.json({
          case_id: "beta-112233",
          replay_kind: "public_fixture_replay",
          executed: true,
          passed: true,
          reason: "公开合成场景离线回放通过",
          model_calls: 2,
          needs_specification: false,
          preview: { id: "beta-112233" },
          redacted_fields: ["owner_id"],
        });
      }
      if (url.includes("/api/admin/traces/conv-1/req-1")) {
        return Response.json({
          trace: {
            id: "t-1",
            owner_id: "u-1",
            conversation_id: "conv-1",
            request_id: "req-1",
            attempt_no: 1,
            billing_source: "platform",
            scenario_tag: "question_retrieval",
            status: "completed",
            model_calls: 1,
            total_ms: 520,
            is_bad_case: false,
            started_at: "2026-12-21T05:50:00Z",
          },
          attempts: [],
          events: [],
        });
      }
      if (url.startsWith("/api/admin/metrics")) {
        return Response.json({ scope: "chat_scheduler", items: [] });
      }
      return Response.json({ total: 0, items: [] });
    });

    render(<AdminConsole />);

    // 1. 运营总览首屏与时间窗口切换
    await waitFor(() => {
      expect(screen.getByTestId("admin-overview")).toBeTruthy();
      expect(screen.getByText("工程制图")).toBeTruthy();
      expect(screen.getByText("搜空态上传课件生成笔记")).toBeTruthy();
      expect(screen.getByText("AI 对话复习")).toBeTruthy();
      expect(screen.getByText(/窗口去重总计/)).toBeTruthy();
      expect(screen.queryByText("最近 10 条脱敏提问")).toBeNull();
    });
    const overviewText = screen.getByTestId("admin-overview").textContent ?? "";
    expect(overviewText).not.toMatch(/\?from=|R005|R006|R012|R013|面试|话术|离线 fake|需本地运行/);

    fireEvent.click(screen.getByRole("button", { name: "今日" }));
    await waitFor(() => {
      expect(overviewDaysSeen.some((u) => u.includes("days=1"))).toBe(true);
    });

    // 2. 切到 Agent 评测中心，查看实模对照 & 运行沙箱回归
    fireEvent.click(screen.getByRole("tab", { name: "Agent 评测中心" }));
    await waitFor(() => {
      expect(screen.getByTestId("admin-eval-center")).toBeTruthy();
      expect(screen.getByText("检索真题库")).toBeTruthy();
      expect(screen.getByText("四象限终局分布")).toBeTruthy();
    });
    const evalText = screen.getByTestId("admin-eval-center").textContent ?? "";
    expect(evalText).not.toMatch(/离线 fake|需本地运行|面试|话术/);

    fireEvent.click(screen.getByRole("button", { name: "查看明细" }));
    await waitFor(() => {
      expect(screen.getByTestId("eval-ab-comparison")).toBeTruthy();
      expect(screen.getByText(/降 19\.1%/)).toBeTruthy();
    });
    fireEvent.click(screen.getByRole("button", { name: "运行沙箱回归" }));
    await waitFor(() => {
      expect(screen.getByText(/12\/12 通过/)).toBeTruthy();
      expect(screen.getByText("fast-01-concept-single-hop")).toBeTruthy();
    });

    // 3. 从 Bad Case 飞轮入口下钻到轮次诊断，确认不重复渲染按场景表并支持沙箱验证
    fireEvent.click(screen.getByRole("button", { name: "前往诊断台" }));
    await waitFor(() => {
      expect(screen.getByTestId("admin-diagnostics")).toBeTruthy();
      expect(screen.queryByText("按场景延迟与缓存趋势（聊天调度）")).toBeNull();
    });
  });
});
