/** R005 + R013：管理员运营总览、Agent 评测中心与诊断接口客户端。 */

import { apiFetch } from "./apiFetch.ts";

export type AdminRangeDays = 1 | 7 | 30 | 0;

export type TokenUsageRecord = {
  model?: string | null;
  input_tokens?: number | null;
  output_tokens?: number | null;
  cache_hit_tokens?: number | null;
  cache_miss_tokens?: number | null;
  usage_reported: boolean;
};

export type TraceEventView = {
  id: number;
  seq: number;
  event_type: "stage" | "llm_call" | "tool_call" | "pending_action";
  name: string;
  status: string;
  reason_code?: string | null;
  latency_ms?: number | null;
  usage?: TokenUsageRecord | null;
  public_meta: Record<string, unknown>;
  created_at: string;
};

export type TurnTraceSummary = {
  id: string;
  owner_id: string;
  conversation_id: string;
  request_id: string;
  retry_of_request_id?: string | null;
  attempt_no: number;
  billing_source?: "platform" | "personal" | null;
  scenario_tag?: string | null;
  status: "running" | "completed" | "failed" | "interrupted";
  failed_stage?: string | null;
  error_code?: string | null;
  model_calls: number;
  input_tokens?: number | null;
  output_tokens?: number | null;
  cache_hit_tokens?: number | null;
  cache_miss_tokens?: number | null;
  first_progress_ms?: number | null;
  first_delta_ms?: number | null;
  total_ms?: number | null;
  is_bad_case: boolean;
  bad_case_note?: string | null;
  expected_behavior?: string | null;
  started_at: string;
  finished_at?: string | null;
};

export type TurnTraceListResponse = {
  items: TurnTraceSummary[];
  total: number;
};

export type TurnTraceDetail = {
  trace: TurnTraceSummary;
  attempts: TurnTraceSummary[];
  events: TraceEventView[];
};

export type ScenarioMetricsItem = {
  scenario_tag: string;
  billing_source: string;
  total_turns: number;
  completed_turns: number;
  failed_turns: number;
  avg_model_calls: number;
  p50_total_ms?: number | null;
  p95_total_ms?: number | null;
  p50_first_delta_ms?: number | null;
  total_input_tokens?: number | null;
  total_output_tokens?: number | null;
  total_cache_hit_tokens?: number | null;
  total_cache_miss_tokens?: number | null;
  cache_hit_rate?: number | null;
};

export type TraceMetricsResponse = {
  scope: "chat_scheduler";
  items: ScenarioMetricsItem[];
};

export type ExportEvalResponse = {
  case_id: string;
  source: "beta_anonymized";
  preview: Record<string, unknown>;
  redacted_fields: string[];
};

// ---------------------------------------------------------------------------
// R013 Tab 1：运营总览类型
// ---------------------------------------------------------------------------

export type QuotaTodaySnapshot = {
  usage_date: string;
  site_used: number;
  site_limit: number;
  personal_used: number;
  admin_exempt_used: number;
  standard_user_limit: number;
  invited_user_limit: number;
};

export type FeatureUsageItem = {
  key: string;
  label: string;
  users: number;
  actions: number;
  action_unit: string;
};

export type FeatureUsageSummary = {
  active_users: number;
  items: FeatureUsageItem[];
};

export type OverviewSummary = {
  visitor_uv: number;
  papers_uv: number;
  download_uv: number;
  download_count: number;
  preview_count: number;
  download_and_preview_uv?: number;
  download_and_preview_count?: number;
  auth_open_uv: number;
  registered_new: number;
  registered_total: number;
  registered_standard_new: number;
  registered_invited_new: number;
  registered_standard_total: number;
  registered_invited_total: number;
  new_registered_ai_users: number;
  ai_active_users: number;
  ai_turns_total: number;
  ai_turns_completed: number;
  ai_turns_failed: number;
  materials_uploaded_new: number;
  materials_uploaded_total: number;
  artifacts_ready_total: number;
  feature_usage?: FeatureUsageSummary;
  quota_today: QuotaTodaySnapshot;
};

export type FunnelStep = {
  key: string;
  label: string;
  count: number;
  unit: "浏览器" | "人数";
  segment?: "visitor" | "activation";
  conversion_from_prev?: number | null;
  note?: string | null;
};

export type FromSourceItem = {
  source: string;
  label: string;
  clicks: number;
  uv: number;
  registrations?: number;
};

export type DailyTrendPoint = {
  date: string;
  uv: number;
  downloads: number;
  registrations: number;
  ai_turns: number;
};

export type RankedCourseItem = {
  course: string;
  downloads: number;
  uv: number;
};

export type ZeroHitQueryItem = {
  query: string;
  searches: number;
  uv: number;
};

export type ClientBreakdownItem = {
  client_type: "desktop" | "mobile" | "wechat" | "qq" | "other";
  label: string;
  uv: number;
  share: number;
};

export type SystemHealthSnapshot = {
  disk_used_pct?: number | null;
  disk_free_gb?: number | null;
  mem_used_pct?: number | null;
  mem_available_mb?: number | null;
  uptime_seconds: number;
  study_db_size_mb?: number | null;
  analytics_db_size_mb?: number | null;
  platform: string;
};

export type RecentQueryItem = {
  user_code: string;
  account_tier: string;
  created_at: string;
  scenario_tag?: string | null;
  status: string;
  query_excerpt: string;
  conversation_id?: string | null;
  request_id?: string | null;
  has_trace: boolean;
};

export type AgentHealthBrief = {
  total_turns: number;
  success_rate?: number | null;
  p50_first_delta_ms?: number | null;
  cache_hit_rate?: number | null;
  estimated_cost_cny?: number | null;
  bad_cases_window: number;
  bad_cases_total: number;
  latest_eval_suite?: string | null;
  latest_eval_status?: string | null;
  latest_eval_passed?: number | null;
  latest_eval_total?: number | null;
  latest_eval_at?: string | null;
};

export type AdminOverviewResponse = {
  range_days: number;
  generated_at: string;
  window_start_date?: string | null;
  window_end_date: string;
  analytics_since?: string | null;
  trend_note?: string | null;
  uv_definition: string;
  summary: OverviewSummary;
  funnel: FunnelStep[];
  from_sources: FromSourceItem[];
  daily_trend: DailyTrendPoint[];
  top_downloaded_courses: RankedCourseItem[];
  top_zero_hit_queries: ZeroHitQueryItem[];
  client_breakdown: ClientBreakdownItem[];
  system_health: SystemHealthSnapshot;
  recent_queries: RecentQueryItem[];
  agent_health_brief: AgentHealthBrief;
};

// ---------------------------------------------------------------------------
// R013 Tab 2：Agent 评测中心类型
// ---------------------------------------------------------------------------

export type OutcomeQuadrants = {
  clean_completed: number;
  recovered_completed: number;
  guarded_confirmation: number;
  failed_or_interrupted: number;
};

export type OnlineQualitySummary = {
  total_turns: number;
  completed_turns: number;
  failed_turns: number;
  interrupted_turns: number;
  success_rate?: number | null;
  avg_model_calls: number;
  single_hop_rate?: number | null;
  outcome_quadrants?: OutcomeQuadrants;
  tool_total_calls?: number;
  tool_overall_success_rate?: number | null;
  repeat_tool_call_rate?: number | null;
  error_recovery_recovered?: number;
  error_recovery_total?: number;
  error_recovery_rate?: number | null;
  p50_first_progress_ms?: number | null;
  p50_first_delta_ms?: number | null;
  p50_total_ms?: number | null;
  p95_total_ms?: number | null;
  total_input_tokens?: number | null;
  total_output_tokens?: number | null;
  total_cache_hit_tokens?: number | null;
  total_cache_miss_tokens?: number | null;
  cache_hit_rate?: number | null;
  avg_tokens_per_turn?: number | null;
  avg_cost_per_turn_cny?: number | null;
  estimated_platform_cost_cny?: number | null;
  estimated_personal_cost_cny?: number | null;
  estimated_total_cost_cny?: number | null;
  pricing_note: string;
};

export type EvalScenarioMetricsItem = {
  scenario_tag: string;
  billing_source: string;
  total_turns: number;
  completed_turns: number;
  failed_turns: number;
  success_rate?: number | null;
  avg_model_calls: number;
  p50_first_delta_ms?: number | null;
  p50_total_ms?: number | null;
  p95_total_ms?: number | null;
  total_input_tokens?: number | null;
  total_output_tokens?: number | null;
  total_cache_hit_tokens?: number | null;
  total_cache_miss_tokens?: number | null;
  cache_hit_rate?: number | null;
  estimated_cost_cny?: number | null;
};

export type ToolHealthItem = {
  tool_name: string;
  total_calls: number;
  success_calls: number;
  failed_calls: number;
  success_rate: number;
  avg_latency_ms?: number | null;
  p50_latency_ms?: number | null;
  top_reason_code?: string | null;
};

export type FailureBreakdownItem = {
  failed_stage: string;
  error_code: string;
  count: number;
};

export type PendingActionSummaryItem = {
  action_type: string;
  total: number;
  confirmed: number;
  cancelled: number;
  expired: number;
  pending: number;
  confirm_rate?: number | null;
};

export type BadCaseSummary = {
  window_total: number;
  all_time_total: number;
  executable_total: number;
  needs_spec_total: number;
};

export type DailyAgentTrendPoint = {
  date: string;
  total_turns: number;
  success_rate?: number | null;
  p50_first_delta_ms?: number | null;
  cache_hit_rate?: number | null;
  estimated_cost_cny?: number | null;
};

export type RunnableEvalSuiteName =
  | "r005_core"
  | "bad_case_regression"
  | "r006_short_reply"
  | "r006_shortcuts"
  | "r006_tool_profiles";

export type EvalSuiteInfo = {
  suite: RunnableEvalSuiteName;
  title: string;
  description: string;
  mode: "fake";
  available: boolean;
  unavailable_reason?: string | null;
};

export type EvalRunSummary = {
  id: string;
  created_at: string;
  run_date: string;
  suite: RunnableEvalSuiteName | "imported_live_ab";
  mode: "fake" | "live_ab";
  trigger_source: "admin_ui" | "cli_import";
  label?: string | null;
  git_commit?: string | null;
  status: "passed" | "failed" | "error";
  total_cases: number;
  passed_cases: number;
  failed_cases: number;
  pass_rate?: number | null;
  duration_ms: number;
  summary: Record<string, unknown>;
};

export type EvalRunDetail = EvalRunSummary & {
  results: Array<Record<string, unknown>>;
};

export type EvalRunListResponse = {
  items: EvalRunSummary[];
  total: number;
};

export type AdminEvalSummaryResponse = {
  range_days: number;
  generated_at: string;
  window_start_date?: string | null;
  window_end_date: string;
  online_quality: OnlineQualitySummary;
  scenario_metrics: EvalScenarioMetricsItem[];
  tool_health: ToolHealthItem[];
  failure_breakdown: FailureBreakdownItem[];
  pending_actions_summary: PendingActionSummaryItem[];
  bad_case_summary: BadCaseSummary;
  daily_agent_trend: DailyAgentTrendPoint[];
  latest_eval_runs: EvalRunSummary[];
  available_suites: EvalSuiteInfo[];
};

export type ReplayTraceEvalResponse = {
  case_id: string;
  replay_kind: "public_fixture_replay";
  executed: boolean;
  passed?: boolean | null;
  reason: string;
  model_calls: number;
  needs_specification: boolean;
  preview: Record<string, unknown>;
  redacted_fields: string[];
};

export const SCENARIO_LABELS: Record<string, string> = {
  concept_qa: "概念单跳答疑",
  question_retrieval: "真题检索与出卡",
  tutoring_diagnosis: "解题诊断与辅导",
  material_review: "课件资料复习",
  paper_lookup: "试卷目录查找",
  learning_memory: "学习记忆管理",
  general: "通用复习对话",
};

export const PENDING_ACTION_LABELS: Record<string, string> = {
  select_question: "多题消歧确认",
  material_generate: "课件页码与产物确认",
  memory_mutate: "学习记忆变更确认",
};

export const SUITE_LABELS: Record<string, string> = {
  r005_core: "核心调度黄金集回归（12 例）",
  bad_case_regression: "线上 Bad Case 回归集",
  r006_short_reply: "精简教学回复对照",
  r006_shortcuts: "单卡提示与轻追问快路径",
  r006_tool_profiles: "两档固定工具前缀对照",
  imported_live_ab: "实模 A/B 归档报告",
};

export const TOOL_LABELS: Record<string, string> = {
  search_papers: "查找历年试卷",
  search_questions: "检索真题库",
  select_question: "选中真题",
  reveal_question_answer: "查看真题答案",
  tutor_problem: "解题辅导与诊断",
  evaluate_exercise: "练习作答批改",
  list_conversation_materials: "查看会话资料",
  read_material_pages: "读取课件页码",
  generate_material_artifact: "生成复习产物",
  get_learning_memory: "读取学习记忆",
  update_learning_memory: "更新学习记忆",
  save_mistake_record: "保存错题记录",
};

export const TRACE_STATUS_LABELS: Record<string, string> = {
  running: "进行中",
  completed: "已完成",
  failed: "失败",
  interrupted: "已中断",
  ok: "成功",
  success: "成功",
  pending: "待处理",
  confirmed: "已确认",
  cancelled: "已取消",
  expired: "已过期",
  error: "错误",
};

export const EVENT_TYPE_LABELS: Record<string, string> = {
  stage: "流程阶段",
  llm_call: "模型调用",
  tool_call: "工具调用",
  pending_action: "确认卡拦截",
};

export const STAGE_LABELS: Record<string, string> = {
  scheduling: "意图调度",
  llm: "模型生成",
  model_call: "模型调用",
  tool: "工具执行",
  streaming: "流式输出",
  persistence: "记录落盘",
  quota: "额度校验",
  unknown_stage: "未标记阶段",
};

export const REASON_CODE_LABELS: Record<string, string> = {
  QUESTION_BANK_UNAVAILABLE: "题库服务暂不可用",
  TUTORING_FAILED: "解题辅导执行失败",
  MODEL_TIMEOUT: "模型响应超时",
  MODEL_UNAVAILABLE: "模型服务暂不可用",
  MODEL_ERROR: "模型调用异常",
  QUOTA_EXCEEDED: "额度已达上限",
  RATE_LIMITED: "请求过于频繁",
  TOOL_TIMEOUT: "工具调用超时",
  TOOL_ERROR: "工具执行异常",
  INVALID_ARGS: "工具参数无效",
  NOT_FOUND: "未找到对应内容",
  NEEDS_CONFIRMATION: "等待用户确认",
  MATERIAL_NOT_READY: "课件尚未就绪",
  INTERRUPTED: "客户端中断连接",
  CLIENT_ABORTED: "用户取消或断开",
  INTERNAL_ERROR: "服务内部异常",
  completed: "正常完成",
  failed: "执行失败",
  interrupted: "中途中断",
};

export function labelScenario(tag?: string | null): string {
  if (!tag) return SCENARIO_LABELS.general;
  return SCENARIO_LABELS[tag] ?? "通用复习对话";
}

export function labelTool(name?: string | null): string {
  if (!name) return "未知工具";
  return TOOL_LABELS[name] ?? name;
}

export function labelTraceStatus(status?: string | null): string {
  if (!status) return "未知";
  return TRACE_STATUS_LABELS[status] ?? status;
}

export function labelEventType(eventType?: string | null): string {
  if (!eventType) return "事件";
  return EVENT_TYPE_LABELS[eventType] ?? eventType;
}

export function labelStage(stage?: string | null): string {
  if (!stage) return "未标记阶段";
  if (stage.startsWith("tool:")) {
    const toolName = stage.slice(5);
    return `工具：${labelTool(toolName)}`;
  }
  return STAGE_LABELS[stage] ?? stage;
}

export function labelReasonCode(code?: string | null): string {
  if (!code) return "—";
  return REASON_CODE_LABELS[code] ?? code;
}

async function readJson<T>(res: Response): Promise<T> {
  if (!res.ok) {
    let msg = "操作未能完成，请稍后重试。";
    try {
      const data = await res.json();
      if (typeof data?.detail === "string" && data.detail.trim()) {
        msg = data.detail;
      }
    } catch {
      // ignore
    }
    throw new Error(msg);
  }
  return (await res.json()) as T;
}

export async function getAdminOverview(
  days: AdminRangeDays = 7,
): Promise<AdminOverviewResponse> {
  const res = await apiFetch(`/api/admin/overview?days=${days}`, { method: "GET" });
  return readJson<AdminOverviewResponse>(res);
}

export async function getAdminEvalSummary(
  days: AdminRangeDays = 7,
): Promise<AdminEvalSummaryResponse> {
  const res = await apiFetch(`/api/admin/evals/summary?days=${days}`, { method: "GET" });
  return readJson<AdminEvalSummaryResponse>(res);
}

export async function listAdminEvalRuns(params?: {
  suite?: string;
  limit?: number;
}): Promise<EvalRunListResponse> {
  const qs = new URLSearchParams();
  if (params?.suite) qs.set("suite", params.suite);
  if (params?.limit) qs.set("limit", String(params.limit));
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  const res = await apiFetch(`/api/admin/evals/runs${suffix}`, { method: "GET" });
  return readJson<EvalRunListResponse>(res);
}

export async function getAdminEvalRunDetail(runId: string): Promise<EvalRunDetail> {
  const res = await apiFetch(
    `/api/admin/evals/runs/${encodeURIComponent(runId)}`,
    { method: "GET" },
  );
  return readJson<EvalRunDetail>(res);
}

export async function runAdminOfflineEval(payload: {
  suite: RunnableEvalSuiteName;
  label?: string;
}): Promise<EvalRunDetail> {
  const res = await apiFetch("/api/admin/evals/run", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return readJson<EvalRunDetail>(res);
}

export async function importAdminEvalReport(payload: {
  label: string;
  git_commit?: string;
  report: Record<string, unknown>;
}): Promise<EvalRunDetail> {
  const res = await apiFetch("/api/admin/evals/import", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return readJson<EvalRunDetail>(res);
}

export async function listAdminTraces(params?: {
  conversationId?: string;
  status?: string;
  scenarioTag?: string;
  badCaseOnly?: boolean;
  days?: AdminRangeDays;
  limit?: number;
}): Promise<TurnTraceListResponse> {
  const qs = new URLSearchParams();
  if (params?.conversationId) qs.set("conversation_id", params.conversationId);
  if (params?.status) qs.set("status", params.status);
  if (params?.scenarioTag) qs.set("scenario_tag", params.scenarioTag);
  if (params?.badCaseOnly) qs.set("bad_case_only", "true");
  if (params?.days !== undefined) qs.set("days", String(params.days));
  if (params?.limit) qs.set("limit", String(params.limit));
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  const res = await apiFetch(`/api/admin/traces${suffix}`, { method: "GET" });
  return readJson<TurnTraceListResponse>(res);
}

export async function getAdminTraceDetail(
  conversationId: string,
  requestId: string,
): Promise<TurnTraceDetail> {
  const res = await apiFetch(
    `/api/admin/traces/${encodeURIComponent(conversationId)}/${encodeURIComponent(requestId)}`,
    { method: "GET" },
  );
  return readJson<TurnTraceDetail>(res);
}

export async function getAdminMetrics(
  days?: AdminRangeDays,
): Promise<TraceMetricsResponse> {
  const suffix = days !== undefined ? `?days=${days}` : "";
  const res = await apiFetch(`/api/admin/metrics${suffix}`, { method: "GET" });
  return readJson<TraceMetricsResponse>(res);
}

export async function markTraceBadCase(
  conversationId: string,
  requestId: string,
  payload: { is_bad_case: boolean; note?: string; expected_behavior?: string },
): Promise<TurnTraceSummary> {
  const res = await apiFetch(
    `/api/admin/traces/${encodeURIComponent(conversationId)}/${encodeURIComponent(requestId)}/bad-case`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
  );
  return readJson<TurnTraceSummary>(res);
}

export async function exportTraceEvalCase(
  conversationId: string,
  requestId: string,
): Promise<ExportEvalResponse> {
  const res = await apiFetch(
    `/api/admin/traces/${encodeURIComponent(conversationId)}/${encodeURIComponent(requestId)}/export-eval`,
    { method: "POST" },
  );
  return readJson<ExportEvalResponse>(res);
}

export async function replayTraceEvalCase(
  conversationId: string,
  requestId: string,
): Promise<ReplayTraceEvalResponse> {
  const res = await apiFetch(
    `/api/admin/traces/${encodeURIComponent(conversationId)}/${encodeURIComponent(requestId)}/replay-eval`,
    { method: "POST" },
  );
  return readJson<ReplayTraceEvalResponse>(res);
}
