import { useState } from "react";
import { MAX_STUDY_PLAN_DAILY_MINUTES, type StudyPlanView } from "../lib/studyPlansApi";

export type PendingActionOption = {
  id: string;
  label: string;
  description?: string | null;
  meta?: Record<string, unknown>;
};

export type PendingActionView = {
  id: string;
  conversation_id: string;
  turn_request_id: string;
  action_type:
    | "memory_mutate"
    | "material_generate"
    | "select_question"
    | "study_plan_create"
    | "study_plan_update"
    | "study_plan_skip_item";
  status: "pending" | "confirmed" | "cancelled" | "expired";
  title: string;
  consequence: string;
  target_ref?: string | null;
  target_version?: string | null;
  options: PendingActionOption[];
  defaults: Record<string, unknown>;
  editable_fields: string[];
  meta?: Record<string, unknown>;
  result?: Record<string, unknown> | null;
  created_at: string;
  resolved_at?: string | null;
};

type PendingActionCardProps = {
  action: PendingActionView;
  busy?: boolean;
  studyPlans?: readonly StudyPlanView[];
  onConfirm: (actionId: string, overrides: Record<string, unknown>) => Promise<void> | void;
  onCancel: (actionId: string) => Promise<void> | void;
  onRefreshProposal?: (action: PendingActionView) => Promise<void> | void;
  planStart?: { label: string; onStart: () => void };
};

const OUTPUT_LABELS: Record<string, string> = {
  notes: "章节笔记",
  quiz: "章节测试",
  graph: "知识图谱",
};

/**
 * R005 交付 C：结构化待确认动作卡（记忆删除/修改、PDF 页码与产物核对、多题消歧）。
 */
export default function PendingActionCard({
  action,
  busy = false,
  studyPlans,
  onConfirm,
  onCancel,
  onRefreshProposal,
  planStart,
}: PendingActionCardProps) {
  const [selectedId, setSelectedId] = useState<string>(() => {
    const def =
      action.action_type === "memory_mutate"
        ? action.defaults.entry_id
        : action.action_type === "select_question"
          ? action.defaults.question_id
          : action.action_type === "material_generate"
            ? action.defaults.material_id
            : "";
    if (typeof def === "string" && def) return def;
    return action.action_type === "material_generate" ? "" : action.options[0]?.id ?? "";
  });
  const [startPage, setStartPage] = useState<string>(
    String(action.defaults.start_page ?? 1),
  );
  const [endPage, setEndPage] = useState<string>(
    String(action.defaults.end_page ?? 1),
  );
  const [outputs, setOutputs] = useState<string[]>(() =>
    Array.isArray(action.defaults.outputs)
      ? action.defaults.outputs.map(String)
      : ["notes"],
  );
  const [memoryChanges, setMemoryChanges] = useState<Record<string, string>>({});
  const [coverageMode, setCoverageMode] = useState("full");
  const [planTargetDate, setPlanTargetDate] = useState<string>(
    String(action.defaults.target_date ?? ""),
  );
  const [planDailyMinutes, setPlanDailyMinutes] = useState<string>(
    String(action.defaults.daily_minutes ?? 120),
  );
  const [planSelectedKeys, setPlanSelectedKeys] = useState<string[]>(() =>
    Array.isArray(action.defaults.selected_item_keys)
      ? action.defaults.selected_item_keys.map(String)
      : action.options
          .filter((opt) => !opt.meta?.deferred)
          .map((opt) => opt.id),
  );
  const [skipReason, setSkipReason] = useState<string>(
    String(action.defaults.reason ?? ""),
  );
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const isStudyPlanEdit =
    action.action_type === "study_plan_create" ||
    action.action_type === "study_plan_update";
  const isStudyPlan = isStudyPlanEdit || action.action_type === "study_plan_skip_item";
  const dailyMinutes = Number(planDailyMinutes);
  const invalidDailyMinutes = isStudyPlanEdit && action.editable_fields.includes("daily_minutes") &&
    (!/^\d+$/u.test(planDailyMinutes.trim()) || !Number.isInteger(dailyMinutes) ||
      dailyMinutes < 1 || dailyMinutes > MAX_STUDY_PLAN_DAILY_MINUTES);
  const planResult = action.status === "confirmed" && isStudyPlanEdit ? action.result : null;
  const savedItemCount = (planResult?.plan as StudyPlanView | undefined)?.counts?.total;
  const planToUpdate = action.action_type === "study_plan_update"
    ? studyPlans?.find((plan) => `${plan.id}:${plan.version}` === action.target_version)
    : undefined;
  const optionKeys = new Set(action.options.filter(({ id }) => planSelectedKeys.includes(id))
    .map(({ label, meta }) => String(meta?.kp_slug || label).trim().toLowerCase()));
  const removedItems = planToUpdate?.items.filter((item) =>
    item.status === "pending" && !optionKeys.has((item.kp_slug || item.knowledge_point).trim().toLowerCase()));
  const protectedItems = planToUpdate?.items.filter(({ status }) => status !== "pending") ?? [];
  const protectedKeys = new Set(protectedItems.map((item) =>
    (item.kp_slug || item.knowledge_point).trim().toLowerCase()));
  const editableOptions = action.options.filter(({ label, meta }) =>
    !protectedKeys.has(String(meta?.kp_slug || label).trim().toLowerCase()));
  const editableIds = new Set(editableOptions.map(({ id }) => id));
  const reorderable = planSelectedKeys.filter((key) => editableIds.has(key));
  const disabled = busy || submitting || action.status !== "pending";

  const togglePlanItemKey = (key: string) => {
    setPlanSelectedKeys((prev) =>
      prev.includes(key)
        ? prev.filter((item) => item !== key)
        : [...prev, key],
    );
  };

  const movePlanItemKey = (key: string, delta: -1 | 1) => {
    setPlanSelectedKeys((prev) => {
      const movable = prev.filter((entry) => editableIds.has(entry));
      const index = movable.indexOf(key);
      const neighbor = index < 0 ? undefined : movable[index + delta];
      if (!neighbor) return prev;
      const idx = prev.indexOf(key);
      const next = prev.indexOf(neighbor);
      const copy = [...prev];
      [copy[idx], copy[next]] = [copy[next], copy[idx]];
      return copy;
    });
  };

  const toggleOutput = (key: string) => {
    setOutputs((prev) =>
      prev.includes(key)
        ? prev.length > 1
          ? prev.filter((item) => item !== key)
          : prev
        : [...prev, key],
    );
  };

  const handleConfirm = async () => {
    if (disabled || invalidDailyMinutes) return;
    setError("");
    setSubmitting(true);
    try {
      const overrides: Record<string, unknown> = {};
      if (action.action_type === "memory_mutate") {
        overrides.entry_id = selectedId;
        Object.assign(overrides, memoryChanges);
      } else if (action.action_type === "select_question") {
        overrides.question_id = selectedId;
      } else if (action.action_type === "material_generate") {
        if (action.options.length > 0 && selectedId) {
          overrides.material_id = selectedId;
        }
        overrides.start_page = Number(startPage);
        overrides.end_page = Number(endPage);
        overrides.outputs = outputs;
        if (coverageMode !== "full") overrides.coverage_mode = coverageMode;
      } else if (isStudyPlanEdit) {
        if (action.editable_fields.includes("target_date") && planTargetDate) {
          overrides.target_date = planTargetDate;
        }
        if (action.editable_fields.includes("daily_minutes")) {
          overrides.daily_minutes = dailyMinutes;
        }
        if (action.editable_fields.includes("selected_item_keys") && planSelectedKeys.length > 0) {
          overrides.selected_item_keys = planSelectedKeys;
        }
      } else if (action.action_type === "study_plan_skip_item") {
        if (action.editable_fields.includes("reason") && skipReason.trim()) {
          overrides.reason = skipReason.trim();
        }
      }
      await onConfirm(action.id, overrides);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "操作未完成，请刷新后重试。");
    } finally {
      setSubmitting(false);
    }
  };

  const handleCancel = async () => {
    if (disabled) return;
    setError("");
    setSubmitting(true);
    try {
      await onCancel(action.id);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "操作未完成，请刷新后重试。");
    } finally {
      setSubmitting(false);
    }
  };

  const handleRefresh = async () => {
    if (busy || submitting || !onRefreshProposal) return;
    setError("");
    setSubmitting(true);
    try {
      await onRefreshProposal(action);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "暂时无法刷新提案，请稍后重试。");
    } finally {
      setSubmitting(false);
    }
  };

  const question = action.result?.question as Record<string, unknown> | undefined;
  const questionAnchor = question && typeof question.question_id === "string"
    ? [question.question_id, question.build_id, question.content_sha256].join(":")
    : undefined;
  return (
    <section
      className={`my-3 rounded-xl border border-amber-300 bg-amber-50/70 p-4 text-sm text-slate-800 shadow-sm${isStudyPlan ? " study-plan-confirmation" : ""}`}
      data-testid="pending-action-card"
      id={isStudyPlan ? `plan-proposal-${action.id}` : undefined}
      data-status={action.status}
    >
      <div className="flex items-center justify-between gap-2">
        <h4 className="font-semibold text-slate-900">
          {planResult && typeof planResult.course === "string" ? `${planResult.course}冲刺计划` : action.title}
        </h4>
        {(!isStudyPlan || action.status !== "pending") && <span className="rounded-full bg-white px-2.5 py-0.5 text-xs font-medium text-slate-600">
          {action.status === "pending"
            ? "待确认"
            : action.status === "confirmed"
              ? "已确认"
              : action.status === "cancelled"
                ? "已取消"
                : "已失效"}
        </span>}
      </div>

      {action.consequence && (!isStudyPlan || (action.status === "pending" &&
        (action.action_type === "study_plan_skip_item" ||
          (action.action_type === "study_plan_create" && (action.meta?.existing_active_plan || action.target_version && action.target_version !== "none"))))) && (
        <p className="mt-1.5 text-xs text-slate-700" data-testid="pending-action-consequence">
          {action.consequence}
        </p>
      )}

      {error && <p role="alert" className="mt-2 break-words text-rose-700">{error}</p>}

      {action.status === "pending" && (
        <div className="mt-3 space-y-3">
          {(action.action_type === "memory_mutate" ||
            action.action_type === "select_question") &&
            action.options.length > 0 && (
              <div className="space-y-1.5" role="radiogroup" aria-label={action.title}>
                {action.options.map((opt) => (
                  <label
                    key={opt.id}
                    className="flex cursor-pointer items-start gap-2 rounded-lg border border-amber-200 bg-white px-3 py-2"
                  >
                    <input
                      type="radio"
                      name={`pa-${action.id}`}
                      value={opt.id}
                      checked={selectedId === opt.id}
                      onChange={() => setSelectedId(opt.id)}
                      disabled={disabled}
                    />
                    <span className="min-w-0 flex-1">
                      <span className="block font-medium text-slate-900">{opt.label}</span>
                      {opt.description && (
                        <span className="block text-xs text-slate-500">{opt.description}</span>
                      )}
                    </span>
                  </label>
                ))}
              </div>
            )}

          {action.action_type === "memory_mutate" && Object.entries({
            course: "课程归属", knowledge_point: "知识点", note: "补充说明", reason: "移除原因",
          }).filter(([field]) => action.editable_fields.includes(field)).map(([field, label]) => (
            <label key={field} className="flex items-center gap-2 text-xs">
              {label}
              <input value={memoryChanges[field] ?? String(action.defaults[field] ?? "")}
                onChange={(event) => setMemoryChanges({ ...memoryChanges, [field]: event.target.value })}
                disabled={disabled} className="rounded border bg-white px-2 py-1" />
            </label>
          ))}
          {action.action_type === "material_generate" && (
            <div className="space-y-2 rounded-lg border border-amber-200 bg-white p-3">
              {action.options.length > 0 && (
                <div className="space-y-1.5" role="radiogroup" aria-label="选择 PDF 资料">
                  {action.options.map((opt) => (
                    <label
                      key={opt.id}
                      className="flex cursor-pointer items-start gap-2 rounded-lg border border-slate-200 bg-slate-50/70 px-3 py-2"
                    >
                      <input
                        type="radio"
                        name={`pa-${action.id}`}
                        value={opt.id}
                        checked={selectedId === opt.id}
                        onChange={() => {
                          setSelectedId(opt.id);
                          const pc = Number(opt.meta?.page_count ?? 0);
                          if (pc > 0 && Number(endPage) > pc) {
                            setEndPage(String(pc));
                          }
                        }}
                        disabled={disabled}
                      />
                      <span className="min-w-0 flex-1">
                        <span className="block font-medium text-slate-900">{opt.label}</span>
                        {opt.description && (
                          <span className="block text-xs text-slate-500">{opt.description}</span>
                        )}
                      </span>
                    </label>
                  ))}
                </div>
              )}
              <div className="flex flex-wrap items-center gap-3">
                <label className="flex items-center gap-1.5 text-xs">
                  <span>起始页</span>
                  <input
                    type="number"
                    min={1}
                    aria-label="起始页"
                    className="w-20 rounded border border-slate-300 px-2 py-1"
                    value={startPage}
                    onChange={(e) => setStartPage(e.target.value)}
                    disabled={disabled}
                  />
                </label>
                <label className="flex items-center gap-1.5 text-xs">
                  <span>结束页</span>
                  <input
                    type="number"
                    min={1}
                    aria-label="结束页"
                    className="w-20 rounded border border-slate-300 px-2 py-1"
                    value={endPage}
                    onChange={(e) => setEndPage(e.target.value)}
                    disabled={disabled}
                  />
                </label>
              </div>
              {action.editable_fields.includes("coverage_mode") && (
                <label className="flex items-center gap-2 text-xs">
                  遇到缺页时
                  <select value={coverageMode} onChange={(event) => setCoverageMode(event.target.value)} disabled={disabled}>
                    <option value="full">暂停生成，先通知我</option>
                    <option value="recognize">识别缺页后生成（会使用模型额度）</option>
                    <option value="partial">仅用已读页生成</option>
                  </select>
                </label>
              )}
              <div className="flex flex-wrap gap-3">
                {(["notes", "quiz", "graph"] as const).map((key) => (
                  <label key={key} className="flex items-center gap-1.5 text-xs">
                    <input
                      type="checkbox"
                      checked={outputs.includes(key)}
                      onChange={() => toggleOutput(key)}
                      disabled={disabled}
                    />
                    <span>{OUTPUT_LABELS[key]}</span>
                  </label>
                ))}
              </div>
            </div>
          )}

          {isStudyPlanEdit && (
            <div className="min-w-0 space-y-3">
              {action.action_type === "study_plan_update" && (
                <p className="text-xs text-slate-700">保留已完成和正在复习的单元，调整其余安排。</p>
              )}
              {Boolean(removedItems?.length) && (
                <p className="text-xs text-slate-700">将移出 {removedItems?.map(({ knowledge_point }) => knowledge_point).join("、")}</p>
              )}
              <div className="study-plan-fields">
                {action.editable_fields.includes("target_date") && (
                  <label>
                    <span>目标日期</span>
                    <input
                      type="date"
                      aria-label="目标日期"
                      className="rounded border border-slate-300 px-2 py-1"
                      value={planTargetDate}
                      onChange={(e) => setPlanTargetDate(e.target.value)}
                      disabled={disabled}
                    />
                  </label>
                )}
                {action.editable_fields.includes("daily_minutes") && (
                  <label>
                    <span>每日分钟</span>
                    <input
                      type="number"
                      min={1}
                      max={MAX_STUDY_PLAN_DAILY_MINUTES}
                      step={1}
                      inputMode="numeric"
                      onFocus={(event) => event.currentTarget.select()}
                      aria-label="每日分钟"
                      aria-invalid={invalidDailyMinutes}
                      aria-describedby={invalidDailyMinutes ? `plan-minutes-error-${action.id}` : undefined}
                      className="rounded border border-slate-300 px-2 py-1"
                      value={planDailyMinutes}
                      onChange={(e) => setPlanDailyMinutes(e.target.value)}
                      disabled={disabled}
                    />
                  </label>
                )}
              </div>
              {invalidDailyMinutes && (
                <p id={`plan-minutes-error-${action.id}`} className="text-xs text-rose-700">
                  每日学习时间请输入 1 到 {MAX_STUDY_PLAN_DAILY_MINUTES} 之间的整数分钟。
                </p>
              )}

              {(() => {
                const minsPerDay = Math.max(0, Number(planDailyMinutes) || 0);
                const todayStr = new Date(Date.now() + 8 * 3600 * 1000).toISOString().slice(0, 10);
                const days =
                  planTargetDate && /^\d{4}-\d{2}-\d{2}$/.test(planTargetDate)
                    ? Math.max(
                        1,
                        Math.round(
                          (Date.parse(`${planTargetDate}T00:00:00Z`) -
                            Date.parse(`${todayStr}T00:00:00Z`)) /
                            86400000,
                        ),
                      )
                    : Math.max(1, Number(action.meta?.days_remaining ?? 1));
                const budgetMins = days * minsPerDay;
                const selectedMins = planSelectedKeys.reduce((sum, k) => {
                  const opt = action.options.find((o) => o.id === k);
                  return sum + Number(opt?.meta?.estimated_minutes ?? 30);
                }, 0);
                const overBudget = budgetMins > 0 && selectedMins > budgetMins;
                const emptySelected = planSelectedKeys.length === 0;
                return (
                  <p
                    data-testid="study-plan-budget-preview"
                    className={`text-xs ${emptySelected || overBudget ? "font-medium text-rose-700" : "text-slate-600"}`}
                  >
                    {emptySelected
                      ? "请至少勾选 1 个复习单元。"
                      : invalidDailyMinutes ? `预计 ${selectedMins} 分钟`
                      : `预计 ${selectedMins} 分钟 · ${days} 天可用 ${budgetMins} 分钟${
                          overBudget
                            ? "（已超出总时间，请调大每日时间、延后日期或取消部分单元）"
                            : ""
                        }`}
                  </p>
                );
              })()}

              {action.options.length > 0 && (
                <div className="space-y-1.5" data-testid="study-plan-proposal-items">
                  <h5 className="text-xs font-medium text-slate-700">复习顺序</h5>
                  {protectedItems.map((item) => (
                    <p key={item.id} className="flex items-center justify-between gap-2 rounded-lg bg-slate-100 px-3 py-2 text-xs">
                      <span>{item.knowledge_point}</span>
                      <span className="shrink-0 text-slate-600">保留进度</span>
                    </p>
                  ))}
                  {[
                    ...reorderable
                      .map((k) => editableOptions.find((opt) => opt.id === k))
                      .filter((opt): opt is PendingActionOption => Boolean(opt)),
                    ...editableOptions.filter((opt) => !planSelectedKeys.includes(opt.id)),
                  ].map((opt) => {
                    const checked = planSelectedKeys.includes(opt.id);
                    const orderIdx = reorderable.indexOf(opt.id);
                    return (
                      <div
                        key={opt.id}
                        className={`flex items-start justify-between gap-2 rounded-lg border px-2.5 py-2 text-xs ${
                          checked
                            ? "border-amber-200 bg-amber-50/40"
                            : "border-dashed border-slate-200 bg-slate-50 text-slate-500"
                        }`}
                      >
                        <label className="flex min-w-0 flex-1 cursor-pointer items-start gap-2">
                          <input
                            type="checkbox"
                            checked={checked}
                            onChange={() => togglePlanItemKey(opt.id)}
                            disabled={disabled}
                          />
                          <span className="min-w-0 flex-1">
                            <span className="block font-medium text-slate-900">
                              {opt.label}
                            </span>
                            {typeof opt.meta?.estimated_minutes === "number" && (
                              <span className="block text-[11px] text-slate-600">
                                {opt.meta.estimated_minutes} 分钟
                              </span>
                            )}
                          </span>
                        </label>
                        {checked && action.editable_fields.includes("selected_item_keys") && (
                          <div className="flex shrink-0 items-center gap-1">
                            <button
                              type="button"
                              aria-label={`上移 ${opt.label}`}
                              disabled={disabled || orderIdx <= 0}
                              onClick={() => movePlanItemKey(opt.id, -1)}
                              className="study-plan-reorder rounded border border-slate-300 bg-white disabled:opacity-40"
                            >
                              ↑
                            </button>
                            <button
                              type="button"
                              aria-label={`下移 ${opt.label}`}
                              disabled={disabled || orderIdx >= reorderable.length - 1}
                              onClick={() => movePlanItemKey(opt.id, 1)}
                              className="study-plan-reorder rounded border border-slate-300 bg-white disabled:opacity-40"
                            >
                              ↓
                            </button>
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
              {(typeof action.meta?.basis_summary === "string" && action.meta.basis_summary ||
                action.options.some(({ description }) => Boolean(description))) && (
                <details className="lesson-disclosure text-xs text-slate-600">
                  <summary className="cursor-pointer">查看安排依据</summary>
                  {typeof action.meta?.basis_summary === "string" && (
                    <p data-testid="study-plan-proposal-basis">{action.meta.basis_summary}</p>
                  )}
                  <ul className="space-y-1">
                    {action.options.filter(({ description }) => Boolean(description)).map(({ id, label, description }) =>
                      <li key={id}>{label} · {description?.replace(/^预计 \d+ 分钟 · /u, "")}</li>)}
                  </ul>
                </details>
              )}
            </div>
          )}

          {action.action_type === "study_plan_skip_item" &&
            action.editable_fields.includes("reason") && (
              <label className="flex flex-col gap-1 text-xs">
                <span>跳过说明（可选）</span>
                <input
                  type="text"
                  maxLength={120}
                  aria-label="跳过说明"
                  placeholder="例如：这部分已经掌握，优先复习其他考点"
                  className="rounded border border-slate-300 bg-white px-2.5 py-1.5"
                  value={skipReason}
                  onChange={(e) => setSkipReason(e.target.value)}
                  disabled={disabled}
                />
              </label>
            )}

          <div className="flex items-center gap-2">
            <button
              type="button"
              className="rounded-lg bg-emerald-700 px-3.5 py-1.5 text-xs font-medium text-white hover:bg-emerald-800 disabled:opacity-50"
              onClick={handleConfirm}
              disabled={
                disabled ||
                (isStudyPlanEdit
                  ? planSelectedKeys.length === 0 || invalidDailyMinutes
                  : action.action_type !== "study_plan_skip_item" &&
                    action.options.length > 0 &&
                    !selectedId)
              }
            >
              {submitting ? (isStudyPlanEdit ? "保存中…" : "执行中…") : isStudyPlanEdit ? "保存计划" : "确认执行"}
            </button>
            <button
              type="button"
              className="rounded-lg border border-slate-300 bg-white px-3.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
              onClick={handleCancel}
              disabled={disabled}
            >
              取消
            </button>
          </div>
        </div>
      )}

      {!isStudyPlan && action.status === "confirmed" && action.result && (
        <p className="mt-2 rounded bg-emerald-50 px-2.5 py-1.5 text-xs text-emerald-800">
          {String(action.result.message ?? "已确认并执行完成。")}
          {questionAnchor && <a className="ml-2 underline" href={`#question-${encodeURIComponent(questionAnchor)}`}>查看所选真题</a>}
        </p>
      )}
      {planResult && (
        <>
          {typeof planResult.target_date === "string" && typeof planResult.daily_minutes === "number" && (
            <p className="mt-2 text-xs text-slate-700">
              目标 {planResult.target_date} · 每日 {planResult.daily_minutes} 分钟
              {typeof savedItemCount === "number" && ` · ${savedItemCount} 个单元`}
            </p>
          )}
          {planStart && (
            <button type="button" className="primary-button mt-3" disabled={busy} onClick={planStart.onStart}>
              {planStart.label}
            </button>
          )}
        </>
      )}
      {!isStudyPlan && action.status === "cancelled" && (
        <p className="mt-2 text-xs text-slate-600">已取消该操作，未产生任何修改。</p>
      )}
      {action.status === "expired" && (
        <div className="mt-2 flex flex-wrap items-center gap-2 text-xs text-rose-700">
          <span>目标状态已变化，请重新生成提案。</span>
          {onRefreshProposal && (
            <button
              type="button"
              onClick={() => void (isStudyPlan ? handleRefresh() : onRefreshProposal(action))}
              disabled={isStudyPlan && (busy || submitting)}
              className="rounded border border-rose-300 bg-white px-2.5 py-1 font-medium text-rose-800 hover:bg-rose-50 disabled:opacity-50"
            >
              刷新提案
            </button>
          )}
        </div>
      )}
    </section>
  );
}
