import { useState } from "react";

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
  action_type: "memory_mutate" | "material_generate" | "select_question";
  status: "pending" | "confirmed" | "cancelled" | "expired";
  title: string;
  consequence: string;
  target_ref?: string | null;
  target_version?: string | null;
  options: PendingActionOption[];
  defaults: Record<string, unknown>;
  editable_fields: string[];
  result?: Record<string, unknown> | null;
  created_at: string;
  resolved_at?: string | null;
};

type PendingActionCardProps = {
  action: PendingActionView;
  busy?: boolean;
  onConfirm: (actionId: string, overrides: Record<string, unknown>) => Promise<void> | void;
  onCancel: (actionId: string) => Promise<void> | void;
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
  onConfirm,
  onCancel,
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
  const [coverageMode, setCoverageMode] = useState(
    typeof action.defaults.coverage_mode === "string" && action.defaults.coverage_mode
      ? action.defaults.coverage_mode
      : "recognize",
  );
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const disabled = busy || submitting || action.status !== "pending";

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
    if (disabled) return;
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
        if (action.editable_fields.includes("coverage_mode")) {
          overrides.coverage_mode = coverageMode;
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

  const question = action.result?.question as Record<string, unknown> | undefined;
  const questionAnchor = question && typeof question.question_id === "string"
    ? [question.question_id, question.build_id, question.content_sha256].join(":")
    : undefined;
  return (
    <section
      className="my-3 rounded-xl border border-amber-300 bg-amber-50/70 p-4 text-sm text-slate-800 shadow-sm"
      data-testid="pending-action-card"
      data-status={action.status}
    >
      <div className="flex items-center justify-between gap-2">
        <h4 className="font-semibold text-slate-900">{action.title}</h4>
        <span className="shrink-0 whitespace-nowrap rounded-full bg-white px-2.5 py-0.5 text-xs font-medium text-slate-600">
          {action.status === "pending"
            ? "待确认"
            : action.status === "confirmed"
              ? "已确认"
              : action.status === "cancelled"
                ? "已取消"
                : "已失效"}
        </span>
      </div>

      {action.consequence && (
        <p className="mt-1.5 text-xs text-slate-700" data-testid="pending-action-consequence">
          {action.consequence}
        </p>
      )}

      {error && <p role="alert" className="mt-2 text-rose-700">{error}</p>}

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
                    inputMode="numeric"
                    min={1}
                    aria-label="起始页"
                    className="min-h-9 w-20 rounded border border-slate-300 px-2 py-1"
                    value={startPage}
                    onChange={(e) => setStartPage(e.target.value)}
                    disabled={disabled}
                  />
                </label>
                <label className="flex items-center gap-1.5 text-xs">
                  <span>结束页</span>
                  <input
                    type="number"
                    inputMode="numeric"
                    min={1}
                    aria-label="结束页"
                    className="min-h-9 w-20 rounded border border-slate-300 px-2 py-1"
                    value={endPage}
                    onChange={(e) => setEndPage(e.target.value)}
                    disabled={disabled}
                  />
                </label>
              </div>
              {action.editable_fields.includes("coverage_mode") && (
                <label className="flex flex-wrap items-center gap-2 text-xs">
                  <span>扫描页处理方式</span>
                  <select
                    className="min-h-9 rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs text-slate-800"
                    value={coverageMode}
                    onChange={(event) => setCoverageMode(event.target.value)}
                    disabled={disabled}
                  >
                    <option value="recognize">自动识别扫描页并生成（推荐）</option>
                    <option value="partial">跳过扫描页，仅用已有文字生成</option>
                    <option value="full">先暂停，让我确认扫描页</option>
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

          <div className="flex items-center gap-2">
            <button
              type="button"
              className="rounded-lg bg-emerald-700 px-3.5 py-1.5 text-xs font-medium text-white hover:bg-emerald-800 disabled:opacity-50"
              onClick={handleConfirm}
              disabled={disabled || (action.options.length > 0 && !selectedId)}
            >
              {submitting ? "执行中…" : "确认执行"}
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

      {action.status === "confirmed" && action.result && (
        <p className="mt-2 rounded bg-emerald-50 px-2.5 py-1.5 text-xs text-emerald-800">
          {String(action.result.message ?? "已确认并执行完成。")}
          {questionAnchor && <a className="ml-2 underline" href={`#question-${encodeURIComponent(questionAnchor)}`}>查看所选真题</a>}
        </p>
      )}
      {action.status === "cancelled" && (
        <p className="mt-2 text-xs text-slate-600">已取消该操作，未产生任何修改。</p>
      )}
      {action.status === "expired" && (
        <p className="mt-2 text-xs text-rose-700">目标状态已变化，请重新发起选择。</p>
      )}
    </section>
  );
}
