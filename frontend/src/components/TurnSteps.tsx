import { useState } from "react";

export type ExecutionStep = {
  id: string;
  stage: string;
  message: string;
  status: "running" | "done" | "failed";
  detail?: string | null;
};

type TurnStepsProps = {
  steps: ExecutionStep[];
  running?: boolean;
};

/**
 * R005：由真实 SSE progress 事件驱动的可折叠执行步骤条。
 * 短问答（无工具执行步骤且已完成）直接隐藏，不干扰正文阅读。
 */
export default function TurnSteps({ steps, running = false }: TurnStepsProps) {
  const [expanded, setExpanded] = useState(false);

  if (!steps.length) {
    return null;
  }
  const hasRealWorkStep = steps.some((s) => s.stage !== "scheduling");
  if (!running && !hasRealWorkStep) {
    return null;
  }

  const latest = steps[steps.length - 1];
  const summaryLabel = running
    ? latest.message
    : `已完成 ${steps.length} 个执行步骤`;

  return (
    <div
      className="my-2 rounded-lg border border-slate-200 bg-slate-50/80 text-xs text-slate-700"
      data-testid="turn-steps"
    >
      <button
        type="button"
        className="flex w-full items-center justify-between px-3 py-2 text-left font-medium hover:bg-slate-100/70"
        aria-expanded={expanded}
        onClick={() => setExpanded((prev) => !prev)}
      >
        <span className="flex items-center gap-2">
          <span
            className={`inline-block h-2 w-2 rounded-full ${
              running ? "animate-pulse bg-emerald-500" : "bg-emerald-600"
            }`}
          />
          <span>{summaryLabel}</span>
        </span>
        <span className="text-slate-500">{expanded ? "收起步骤" : "查看步骤"}</span>
      </button>
      {expanded && (
        <ol className="space-y-1.5 border-t border-slate-200 px-3 py-2" data-testid="turn-steps-list">
          {steps.map((step) => (
            <li key={step.id} className="flex items-start gap-2">
              <span className="mt-0.5 font-mono text-[11px] text-slate-500">
                {step.status === "failed" ? "✗" : step.status === "done" ? "✓" : "…"}
              </span>
              <div className="min-w-0 flex-1">
                <span>{step.message}</span>
                {step.detail && (
                  <span className="ml-1.5 text-slate-500">({step.detail})</span>
                )}
              </div>
            </li>
          ))}
        </ol>
      )}
    </div>
  );
}
