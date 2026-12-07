import { useMemo, useState } from "react";
import type { StudyPlanItemStatus, StudyPlanItemView, StudyPlanView } from "../lib/studyPlansApi";

type StudyPlanPanelProps = {
  plans: StudyPlanView[];
  busy?: boolean;
  notice?: string | null;
  inlineItems?: ReadonlySet<string>;
  expanded?: boolean;
  onExpandedChange?: (expanded: boolean) => void;
  preferredPlanId?: string;
  preferredItemId?: string;
  onStartItem: (planId: string, itemId: string) => Promise<void> | void;
  onNextQuestion?: (planId: string, itemId: string) => Promise<void> | void;
  onProposeUpdate: (plan: StudyPlanView) => Promise<void> | void;
  onProposeSkipItem: (planId: string, itemId: string) => Promise<void> | void;
};

const ITEM_STATUS_LABELS: Record<StudyPlanItemStatus, string> = {
  pending: "未开始",
  in_progress: "进行中",
  needs_review: "待复习",
  passed: "已过关",
  skipped: "已跳过",
};

const ITEM_STATUS_CLASSES: Record<StudyPlanItemStatus, string> = {
  pending: "bg-slate-100 text-slate-600",
  in_progress: "bg-amber-100 text-amber-800",
  needs_review: "bg-orange-100 text-orange-800",
  passed: "bg-emerald-100 text-emerald-800",
  skipped: "bg-slate-200 text-slate-500",
};

const EXAM_TYPE_LABELS: Record<string, string> = {
  midterm: "期中",
  final: "期末",
  other: "综合",
};

/**
 * R009 A：会话顶部「冲刺计划」折叠面板（桌面/手机自适应）。
 */
export default function StudyPlanPanel({
  plans,
  busy = false,
  notice = null,
  inlineItems,
  expanded,
  onExpandedChange,
  preferredPlanId,
  preferredItemId,
  onStartItem,
  onNextQuestion,
  onProposeUpdate,
  onProposeSkipItem,
}: StudyPlanPanelProps) {
  const visiblePlans = useMemo(
    () => plans.filter((p) => p.status !== "archived"),
    [plans],
  );
  const [selectedPlanId, setSelectedPlanId] = useState<string>("");
  const [localExpanded, setLocalExpanded] = useState(false);
  const isExpanded = expanded ?? localExpanded;
  const setExpanded = onExpandedChange ?? setLocalExpanded;

  if (visiblePlans.length === 0) {
    return null;
  }

  const activePlan =
    visiblePlans.find((p) => p.id === selectedPlanId) ??
    visiblePlans.find((p) => p.id === preferredPlanId) ??
    visiblePlans.find((p) => p.status === "active") ??
    visiblePlans[0];

  const examLabel = activePlan.exam_type
    ? EXAM_TYPE_LABELS[activePlan.exam_type] ?? ""
    : "";
  const firstUnfinished = activePlan.items.find((item) => item.status !== "passed" && item.status !== "skipped");
  const currentItem = activePlan.items.find(({ id }) => id === preferredItemId) ??
    activePlan.items.find(({ status }) => status === "in_progress" || status === "needs_review") ?? firstUnfinished;
  const canAdjust = activePlan.status === "active";
  const renderOpen = (item: StudyPlanItemView) => {
    if (!canAdjust || item.status === "passed" || item.status === "skipped" || (!isExpanded && inlineItems?.has(item.id))) return null;
    const action = item.attempt_feedback?.action;
    const verify = Boolean(!isExpanded && onNextQuestion && (action
      ? action === "check_material_and_retest" || action === "verify_with_new_question"
      : item.status === "needs_review" && item.recent_diagnosis !== "calculation_error"));
    const label = verify ? "换题验证"
      : item.active_question_id || item.active_exercise_id ? "继续" : "开始";
    return (
      <button
        type="button"
        disabled={busy}
        onClick={() => {
          setExpanded(false);
          void (verify ? onNextQuestion?.(activePlan.id, item.id) : onStartItem(activePlan.id, item.id));
        }}
        className="quiet-button"
        aria-label={`${label} ${item.knowledge_point}`}
      >
        {label}
      </button>
    );
  };

  return (
    <section
      className="study-plan-panel"
      data-testid="study-plan-panel"
      aria-label="冲刺计划"
    >
      <div className="study-plan-bar">
        <div className="study-plan-bar-summary">
          <span className="study-plan-bar-course" title={activePlan.course}>{activePlan.course}冲刺</span>
          <span className="text-slate-600" data-testid="study-plan-counts">
            已过关 {activePlan.counts.passed}/{activePlan.counts.total}
          </span>
          {currentItem && <span className="study-plan-bar-topic" title={currentItem.knowledge_point}>
            · {currentItem.knowledge_point}
          </span>}
        </div>
        <div className="study-plan-bar-actions">
          {!isExpanded && currentItem && renderOpen(currentItem)}
          <button
            type="button"
            className="rounded-lg border border-slate-200 px-2 py-1 text-slate-600 hover:bg-slate-50"
            onClick={() => setExpanded(!isExpanded)}
            aria-expanded={isExpanded}
            aria-controls="study-plan-details"
          >
            {isExpanded ? "收起计划" : "查看计划"}
          </button>
        </div>
      </div>

      {notice && (
        <p
          role="status"
          data-testid="study-plan-notice"
          className="mt-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-1.5 text-xs text-amber-900"
        >
          {notice}
        </p>
      )}

      {isExpanded && (
        <div id="study-plan-details" className="study-plan-details space-y-2">
          {visiblePlans.length > 1 && (
            <select aria-label="切换冲刺计划课程" value={activePlan.id} onChange={(e) => setSelectedPlanId(e.target.value)}>
              {visiblePlans.map((p) => (
                <option key={p.id} value={p.id}>{p.course}{p.status === "completed" ? "（已完成）" : ""}</option>
              ))}
            </select>
          )}
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-slate-600">
            <span>{examLabel ? `${examLabel} · ` : ""}目标 {activePlan.target_date} · 每日 {activePlan.daily_minutes} 分钟
              {activePlan.counts.skipped > 0 && ` · 跳过 ${activePlan.counts.skipped}`}
            </span>
            {canAdjust && (
              <button type="button" disabled={busy} className="quiet-button" onClick={() => {
                setExpanded(false);
                void onProposeUpdate(activePlan);
              }}>
                调整计划
              </button>
            )}
          </div>
          <ul className="space-y-2" data-testid="study-plan-items">
            {activePlan.items.map((item) => (
                <li
                  key={item.id}
                  data-testid={`study-plan-item-${item.id}`}
                  data-status={item.status}
                  className="study-plan-item flex flex-col gap-2 rounded-lg border border-slate-200 bg-slate-50/70 p-2.5 sm:flex-row sm:items-center sm:justify-between"
                >
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="font-medium text-slate-900">
                        {item.knowledge_point}
                      </span>
                      <span
                        className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${ITEM_STATUS_CLASSES[item.status]}`}
                      >
                        {ITEM_STATUS_LABELS[item.status]}
                      </span>
                      <span className="text-xs text-slate-500">
                        约 {item.estimated_minutes} 分钟
                      </span>
                    </div>
                  </div>

                  <div className="flex shrink-0 flex-wrap items-center gap-1.5">
                    {renderOpen(item)}
                    {canAdjust &&
                      item.status !== "passed" &&
                      item.status !== "skipped" && (
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => {
                            setExpanded(false);
                            void onProposeSkipItem(activePlan.id, item.id);
                          }}
                          className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-600 hover:bg-slate-100 disabled:opacity-50"
                        >
                          跳过
                        </button>
                      )}
                  </div>
                </li>
            ))}
          </ul>

          {activePlan.deferred_items.length > 0 && (
            <details className="lesson-disclosure text-xs text-slate-600">
              <summary className="cursor-pointer">待补单元（{activePlan.deferred_items.length}）</summary>
              <p>{activePlan.deferred_items.map((d) => d.knowledge_point).join("、")}</p>
            </details>
          )}
        </div>
      )}
    </section>
  );
}
