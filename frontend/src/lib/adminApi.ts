/** R005：管理员诊断接口客户端。 */

import { apiFetch } from "./apiFetch.ts";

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

async function readJson<T>(res: Response): Promise<T> {
  if (!res.ok) {
    let msg = `请求失败（HTTP ${res.status}）`;
    try {
      const data = await res.json();
      if (typeof data?.detail === "string") msg = data.detail;
    } catch {
      // ignore
    }
    throw new Error(msg);
  }
  return (await res.json()) as T;
}

export async function listAdminTraces(params?: {
  conversationId?: string;
  status?: string;
  badCaseOnly?: boolean;
  limit?: number;
}): Promise<TurnTraceListResponse> {
  const qs = new URLSearchParams();
  if (params?.conversationId) qs.set("conversation_id", params.conversationId);
  if (params?.status) qs.set("status", params.status);
  if (params?.badCaseOnly) qs.set("bad_case_only", "true");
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

export async function getAdminMetrics(): Promise<TraceMetricsResponse> {
  const res = await apiFetch("/api/admin/metrics", { method: "GET" });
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
