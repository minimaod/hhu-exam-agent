import { apiFetch } from "./apiFetch";
import type { PendingActionView } from "../components/PendingActionCard";

async function extractErrorMessage(
  response: Response,
  fallback: string,
): Promise<string> {
  try {
    const body = (await response.json()) as {
      detail?: string | { message?: string };
      message?: string;
    };
    if (typeof body.detail === "string" && body.detail.trim()) {
      return body.detail;
    }
    if (
      body.detail &&
      typeof body.detail === "object" &&
      typeof body.detail.message === "string" &&
      body.detail.message.trim()
    ) {
      return body.detail.message;
    }
    if (typeof body.message === "string" && body.message.trim()) {
      return body.message;
    }
  } catch {
    // 忽略非 JSON 错误正文
  }
  return fallback;
}

export type StudyPlanItemStatus =
  | "pending"
  | "in_progress"
  | "needs_review"
  | "passed"
  | "skipped";

export type StudyPlanStatus = "active" | "paused" | "completed" | "archived";
export const MAX_STUDY_PLAN_DAILY_MINUTES = 24 * 60;

export type StudyPlanAttemptFeedback = {
  action: "check_material_and_retest" | "retry_calculation" | "supplement_steps" |
    "verify_with_new_question" | "advance_next_unit" | "plan_completed";
  message?: string | null;
  is_correct?: boolean | null;
};

export type PlanDraftItem = {
  item_key: string;
  knowledge_point: string;
  kp_slug?: string | null;
  estimated_minutes: number;
  priority_tier: "must_cover" | "repeated_error" | "exam_frequency" | "material_or_self";
  priority_reason: string;
  evidence?: Record<string, unknown>;
};

export type StudyPlanItemView = {
  id: string;
  plan_id: string;
  sort_order: number;
  knowledge_point: string;
  kp_slug?: string | null;
  estimated_minutes: number;
  status: StudyPlanItemStatus;
  priority_reason: string;
  evidence: Record<string, unknown>;
  active_question_id?: string | null;
  active_build_id?: string | null;
  active_content_sha256?: string | null;
  active_selection_id?: string | null;
  active_conversation_id?: string | null;
  active_attempt_id?: string | null;
  active_source_kind?: "real_question" | "material_question" | "generated_variant";
  active_exercise_id?: string | null;
  verification_required?: boolean;
  passed_evidence_id?: string | null;
  recent_diagnosis?:
    | "concept_confusion"
    | "calculation_error"
    | "insufficient_steps"
    | "independent_pass"
    | "evaluation_failed"
    | null;
  distinct_stuck_questions?: number;
  attempt_feedback?: StudyPlanAttemptFeedback | null;
  next_action_hint?: string | null;
  created_at: string;
  updated_at: string;
};

export type StudyPlanCounts = {
  total: number;
  pending: number;
  in_progress: number;
  needs_review: number;
  passed: number;
  skipped: number;
};

export type StudyPlanView = {
  id: string;
  course: string;
  exam_type?: "midterm" | "final" | "other" | null;
  target_date: string;
  daily_minutes: number;
  status: StudyPlanStatus;
  version: number;
  counts: StudyPlanCounts;
  items: StudyPlanItemView[];
  deferred_items: PlanDraftItem[];
  profile_snapshot: Record<string, unknown>;
  created_at: string;
  updated_at: string;
};

export type PlanPriorAttemptSummary = {
  source_conversation_id: string;
  has_answer: boolean;
  student_answer_excerpt?: string | null;
  evaluation_summary?: string | null;
  updated_at?: string | null;
};

export type StartPlanItemResponse = {
  plan: StudyPlanView;
  item: StudyPlanItemView;
  status: "opened_new" | "resumed_existing" | "no_question_available";
  reason_code?: string | null;
  message: string;
  question?: Record<string, unknown> | null;
  exercise?: Record<string, unknown> | null;
  turn_request_id?: string | null;
  selection_id?: string | null;
  reused_attempted_question: boolean;
  prior_attempt?: PlanPriorAttemptSummary | null;
};

export type NextVerificationQuestionResponse = {
  plan: StudyPlanView;
  item: StudyPlanItemView;
  status:
    | "opened_real_question"
    | "opened_material_question"
    | "opened_generated_variant"
    | "no_question_available";
  source_kind?: "real_question" | "material_question" | "generated_variant" | null;
  source_label?: string | null;
  message: string;
  question?: Record<string, unknown> | null;
  exercise?: Record<string, unknown> | null;
  turn_request_id?: string | null;
  selection_id?: string | null;
};

const STUDY_PLANS_PATH = "/api/study-plans";

export async function listStudyPlans(
  params?: { status?: string; course?: string },
): Promise<StudyPlanView[]> {
  const qs = new URLSearchParams();
  if (params?.status) qs.set("status", params.status);
  if (params?.course) qs.set("course", params.course);
  const url = qs.toString() ? `${STUDY_PLANS_PATH}?${qs.toString()}` : STUDY_PLANS_PATH;
  const response = await apiFetch(url, { method: "GET" });
  if (!response.ok) {
    throw new Error(await extractErrorMessage(response, "读取冲刺计划失败。"));
  }
  const data = (await response.json()) as { items?: unknown[] };
  if (!Array.isArray(data.items)) {
    return [];
  }
  return data.items.filter(
    (item): item is StudyPlanView =>
      Boolean(item) &&
      typeof item === "object" &&
      typeof (item as StudyPlanView).id === "string" &&
      typeof (item as StudyPlanView).course === "string" &&
      Boolean((item as StudyPlanView).counts) &&
      typeof (item as StudyPlanView).counts.total === "number" &&
      Array.isArray((item as StudyPlanView).items),
  );
}

export async function startStudyPlanItem(
  planId: string,
  itemId: string,
  conversationId: string,
): Promise<StartPlanItemResponse> {
  const response = await apiFetch(
    `${STUDY_PLANS_PATH}/${encodeURIComponent(planId)}/items/${encodeURIComponent(itemId)}/start`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ conversation_id: conversationId }),
    },
  );
  if (!response.ok) {
    throw new Error(await extractErrorMessage(response, "开始冲刺单元失败。"));
  }
  return (await response.json()) as StartPlanItemResponse;
}

export async function proposeStudyPlanUpdate(
  planId: string,
  payload: {
    conversation_id: string;
    target_date?: string;
    daily_minutes?: number;
  },
): Promise<PendingActionView> {
  const response = await apiFetch(
    `${STUDY_PLANS_PATH}/${encodeURIComponent(planId)}/propose-update`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
  );
  if (!response.ok) {
    throw new Error(await extractErrorMessage(response, "生成调整提案失败。"));
  }
  return (await response.json()) as PendingActionView;
}

export async function proposeStudyPlanSkipItem(
  planId: string,
  itemId: string,
  payload: { conversation_id: string; reason?: string },
): Promise<PendingActionView> {
  const response = await apiFetch(
    `${STUDY_PLANS_PATH}/${encodeURIComponent(planId)}/items/${encodeURIComponent(itemId)}/propose-skip`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
  );
  if (!response.ok) {
    throw new Error(await extractErrorMessage(response, "生成跳过确认失败。"));
  }
  return (await response.json()) as PendingActionView;
}

export async function requestNextVerificationQuestion(
  planId: string,
  itemId: string,
  conversationId: string,
  reason?: string,
): Promise<NextVerificationQuestionResponse> {
  const response = await apiFetch(
    `${STUDY_PLANS_PATH}/${encodeURIComponent(planId)}/items/${encodeURIComponent(itemId)}/next-question`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        conversation_id: conversationId,
        ...(reason ? { reason } : {}),
      }),
    },
  );
  if (!response.ok) {
    throw new Error(await extractErrorMessage(response, "换题验证失败。"));
  }
  return (await response.json()) as NextVerificationQuestionResponse;
}
