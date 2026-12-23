import { useCallback, useEffect, useState } from "react";
import {
  exportTraceEvalCase,
  getAdminMetrics,
  getAdminTraceDetail,
  labelEventType,
  labelReasonCode,
  labelScenario,
  labelStage,
  labelTool,
  labelTraceStatus,
  listAdminTraces,
  markTraceBadCase,
  replayTraceEvalCase,
  SCENARIO_LABELS,
  type AdminRangeDays,
  type ExportEvalResponse,
  type ReplayTraceEvalResponse,
  type ScenarioMetricsItem,
  type TurnTraceDetail,
  type TurnTraceSummary,
} from "../lib/adminApi";

export type DiagnosticsFilterHint = {
  status?: string;
  scenarioTag?: string;
  badCaseOnly?: boolean;
  focusTarget?: { conversationId: string; requestId: string } | null;
  seq: number;
};

type Props = {
  days?: AdminRangeDays;
  embedded?: boolean;
  refreshSeq?: number;
  filterHint?: DiagnosticsFilterHint | null;
};

const EXPECTATION_TEMPLATES: Array<{ label: string; value: string }> = [
  {
    label: "查题失败应提示重试",
    value: '{"required_tools":["search_questions"],"must_contain":["稍后重试"],"must_succeed":false}',
  },
  {
    label: "资料生成需先确认页码",
    value: '{"required_tools":["list_conversation_materials","generate_material_artifact"],"must_contain":["确认","页码"]}',
  },
  {
    label: "概念答疑直出",
    value: '{"must_contain":["条件概率"],"must_succeed":true}',
  },
];

/**
 * R005 交付 A + R013 增强：管理员单轮诊断、Bad Case 标注与公开样例离线回放台。
 * 独立无参渲染时 100% 保持原 R005 默认行为与测试兼容。
 */
export default function AdminDiagnostics({
  days,
  embedded = false,
  refreshSeq = 0,
  filterHint = null,
}: Props = {}) {
  const [traces, setTraces] = useState<TurnTraceSummary[]>([]);
  const [metrics, setMetrics] = useState<ScenarioMetricsItem[]>([]);
  const [selected, setSelected] = useState<TurnTraceDetail | null>(null);
  const [exported, setExported] = useState<ExportEvalResponse | null>(null);
  const [replayed, setReplayed] = useState<ReplayTraceEvalResponse | null>(null);
  const [replaying, setReplaying] = useState(false);
  const [badCaseOnly, setBadCaseOnly] = useState(false);
  const [statusFilter, setStatusFilter] = useState("");
  const [scenarioFilter, setScenarioFilter] = useState("");
  const [noteInput, setNoteInput] = useState("");
  const [expectedInput, setExpectedInput] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const openDetailByIds = useCallback(async (conversationId: string, requestId: string) => {
    setExported(null);
    setReplayed(null);
    try {
      const detail = await getAdminTraceDetail(conversationId, requestId);
      setSelected(detail);
      setNoteInput(detail.trace.bad_case_note ?? "");
      setExpectedInput(detail.trace.expected_behavior ?? "");
    } catch (err) {
      setError(err instanceof Error ? err.message : "读取轮次详情失败");
    }
  }, []);

  useEffect(() => {
    if (!filterHint) return;
    if (filterHint.status !== undefined) setStatusFilter(filterHint.status);
    if (filterHint.scenarioTag !== undefined) setScenarioFilter(filterHint.scenarioTag);
    if (filterHint.badCaseOnly !== undefined) setBadCaseOnly(filterHint.badCaseOnly);
    if (filterHint.focusTarget) {
      void openDetailByIds(
        filterHint.focusTarget.conversationId,
        filterHint.focusTarget.requestId,
      );
    }
  }, [filterHint, openDetailByIds]);

  const loadData = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [traceRes, metricRes] = await Promise.all([
        listAdminTraces({
          badCaseOnly,
          status: statusFilter || undefined,
          scenarioTag: scenarioFilter || undefined,
          days,
          limit: 50,
        }),
        getAdminMetrics(days),
      ]);
      setTraces(traceRes.items);
      setMetrics(metricRes.items);
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载诊断数据失败");
    } finally {
      setLoading(false);
    }
  }, [badCaseOnly, statusFilter, scenarioFilter, days]);

  useEffect(() => {
    void loadData();
  }, [loadData, refreshSeq]);

  const openDetail = async (trace: TurnTraceSummary) => {
    await openDetailByIds(trace.conversation_id, trace.request_id);
  };

  const handleSaveBadCase = async (isBad: boolean) => {
    if (!selected) return;
    setError(null);
    try {
      const updated = await markTraceBadCase(
        selected.trace.conversation_id,
        selected.trace.request_id,
        {
          is_bad_case: isBad,
          note: noteInput.trim() || undefined,
          expected_behavior: expectedInput.trim() || undefined,
        },
      );
      setSelected({ ...selected, trace: updated });
      await loadData();
    } catch (err) {
      setError(err instanceof Error ? err.message : "保存 Bad Case 标注失败");
    }
  };

  const handleExport = async () => {
    if (!selected) return;
    setError(null);
    try {
      const res = await exportTraceEvalCase(
        selected.trace.conversation_id,
        selected.trace.request_id,
      );
      setExported(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "导出脱敏样例失败");
    }
  };

  const handleReplay = async () => {
    if (!selected) return;
    setReplaying(true);
    setError(null);
    try {
      const res = await replayTraceEvalCase(
        selected.trace.conversation_id,
        selected.trace.request_id,
      );
      setReplayed(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "执行公开样例回放失败");
    } finally {
      setReplaying(false);
    }
  };

  return (
    <div
      className={embedded ? "admin-section-stack" : "mx-auto max-w-6xl space-y-6 p-6"}
      data-testid="admin-diagnostics"
    >
      <header className="flex flex-wrap items-center justify-between gap-3">
        <div>
          {!embedded && <h2 className="text-xl font-semibold text-slate-900">Agent 诊断与评测台</h2>}
          <p className="text-xs text-slate-500">
            聚焦单轮执行轨迹、异常定位与 Bad Case 回归标注；所有导出与确定性沙箱验证均自动脱敏（0 外部调用）。
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2.5">
          <select
            aria-label="场景筛选"
            className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs"
            value={scenarioFilter}
            onChange={(e) => setScenarioFilter(e.target.value)}
          >
            <option value="">全部场景</option>
            {Object.entries(SCENARIO_LABELS).map(([key, label]) => (
              <option key={key} value={key}>
                {label}
              </option>
            ))}
          </select>
          <select
            aria-label="状态筛选"
            className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs"
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value)}
          >
            <option value="">全部状态</option>
            <option value="completed">已完成</option>
            <option value="failed">失败</option>
            <option value="interrupted">已中断</option>
          </select>
          <label className="flex items-center gap-1.5 text-xs text-slate-700">
            <input
              type="checkbox"
              checked={badCaseOnly}
              onChange={(e) => setBadCaseOnly(e.target.checked)}
            />
            <span>仅看 Bad Case</span>
          </label>
          <button
            type="button"
            className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs hover:bg-slate-50"
            onClick={() => void loadData()}
          >
            刷新
          </button>
        </div>
      </header>

      {error && (
        <div role="alert" className="rounded-lg border border-rose-200 bg-rose-50 p-3 text-xs text-rose-700">
          {error}
        </div>
      )}

      {!embedded && (
        <section className="rounded-xl border border-slate-200 bg-white p-4">
          <h3 className="mb-3 text-sm font-semibold text-slate-900">按场景延迟与缓存趋势（聊天调度）</h3>
          {metrics.length === 0 ? (
            <p className="text-xs text-slate-500">暂无聚合指标数据。</p>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead className="border-b border-slate-200 text-slate-500">
                  <tr>
                    <th className="py-1.5 pr-3">场景</th>
                    <th className="py-1.5 pr-3">计费源</th>
                    <th className="py-1.5 pr-3">轮次</th>
                    <th className="py-1.5 pr-3">平均调用</th>
                    <th className="py-1.5 pr-3">P50 首字(ms)</th>
                    <th className="py-1.5 pr-3">P50/P95 整轮(ms)</th>
                    <th className="py-1.5">缓存命中率</th>
                  </tr>
                </thead>
                <tbody>
                  {metrics.map((m) => (
                    <tr key={`${m.scenario_tag}-${m.billing_source}`} className="border-b border-slate-100">
                      <td className="py-1.5 pr-3 font-medium">
                        <span>{m.scenario_tag}</span>
                        {SCENARIO_LABELS[m.scenario_tag] && (
                          <span className="ml-1.5 text-[11px] font-normal text-slate-500">
                            {SCENARIO_LABELS[m.scenario_tag]}
                          </span>
                        )}
                      </td>
                      <td className="py-1.5 pr-3">{m.billing_source === "personal" ? "个人 API" : "平台额度"}</td>
                      <td className="py-1.5 pr-3">{m.total_turns}</td>
                      <td className="py-1.5 pr-3">{m.avg_model_calls}</td>
                      <td className="py-1.5 pr-3">{m.p50_first_delta_ms ?? "—"}</td>
                      <td className="py-1.5 pr-3">
                        {m.p50_total_ms ?? "—"} / {m.p95_total_ms ?? "—"}
                      </td>
                      <td className="py-1.5">
                        {m.cache_hit_rate != null ? `${(m.cache_hit_rate * 100).toFixed(1)}%` : "未上报"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      )}

      <div className="grid gap-4 md:grid-cols-2">
        <section className="rounded-xl border border-slate-200 bg-white p-4">
          <h3 className="mb-3 text-sm font-semibold text-slate-900">轮次列表</h3>
          {loading ? (
            <p className="text-xs text-slate-500">加载中…</p>
          ) : traces.length === 0 ? (
            <p className="text-xs text-slate-500">暂无轮次记录。</p>
          ) : (
            <ul className="space-y-2 admin-trace-list-scroll">
              {traces.map((t) => (
                <li key={t.id}>
                  <button
                    type="button"
                    className={`w-full rounded-lg border p-2.5 text-left text-xs hover:bg-slate-50 ${
                      selected?.trace.request_id === t.request_id
                        ? "border-emerald-600 bg-emerald-50/40"
                        : "border-slate-200"
                    }`}
                    onClick={() => void openDetail(t)}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-mono font-medium">{t.request_id.slice(0, 12)}</span>
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[11px]">
                        {labelTraceStatus(t.status)}
                        {t.is_bad_case ? " · Bad Case" : ""}
                      </span>
                    </div>
                    <div className="mt-1 text-slate-500">
                      场景：{labelScenario(t.scenario_tag)} · 模型调用：{t.model_calls} · 耗时：
                      {t.total_ms ?? "—"}ms
                      {t.failed_stage ? ` · 失败阶段：${labelStage(t.failed_stage)}` : ""}
                    </div>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </section>

        <section className="rounded-xl border border-slate-200 bg-white p-4">
          <h3 className="mb-3 text-sm font-semibold text-slate-900">轮次详情、公开样例回放与脱敏导出</h3>
          {!selected ? (
            <p className="text-xs text-slate-500">请从左侧选择一轮查看阶段时间线与工具结果。</p>
          ) : (
            <div className="space-y-3 text-xs">
              <div className="rounded bg-slate-50 p-2.5 space-y-1">
                <div>请求：{selected.trace.request_id}（第 {selected.trace.attempt_no} 次尝试）</div>
                <div>
                  状态：{labelTraceStatus(selected.trace.status)}
                  {selected.trace.failed_stage ? ` · 失败位置：${labelStage(selected.trace.failed_stage)}` : ""}
                  {selected.trace.error_code ? ` · 原因：${labelReasonCode(selected.trace.error_code)}` : ""}
                </div>
                <div>
                  Token：输入 {selected.trace.input_tokens ?? "未返回"} / 输出{" "}
                  {selected.trace.output_tokens ?? "未返回"} / 缓存命中{" "}
                  {selected.trace.cache_hit_tokens ?? "未返回"} / 未命中{" "}
                  {selected.trace.cache_miss_tokens ?? "未返回"}
                </div>
                <div>
                  首字延迟：{selected.trace.first_delta_ms ?? "—"}ms · 整轮耗时：{selected.trace.total_ms ?? "—"}ms
                </div>
              </div>

              <ol className="space-y-1.5">
                {selected.events.map((ev) => (
                  <li key={ev.id} className="rounded border border-slate-100 px-2 py-1">
                    <span className="font-mono text-slate-500">#{ev.seq} [{labelEventType(ev.event_type)}]</span>{" "}
                    <span className="font-medium">{ev.event_type === "tool_call" ? labelTool(ev.name) : ev.name}</span> · {labelTraceStatus(ev.status)}
                    {ev.reason_code ? `（${labelReasonCode(ev.reason_code)}）` : ""}
                    {ev.latency_ms != null ? ` · ${ev.latency_ms}ms` : ""}
                  </li>
                ))}
              </ol>

              <div className="space-y-2 border-t border-slate-200 pt-3">
                <input
                  type="text"
                  placeholder="问题备注（仅后台可见，不进入导出）"
                  aria-label="Bad Case 备注"
                  className="w-full rounded border border-slate-300 px-2 py-1"
                  value={noteInput}
                  onChange={(e) => setNoteInput(e.target.value)}
                />
                <details className="rounded border border-slate-200 bg-slate-50/60 px-2.5 py-2">
                  <summary className="cursor-pointer select-none text-[11px] font-medium text-slate-600">
                    高级：自动化回归断言配置（可选）
                  </summary>
                  <div className="mt-2 space-y-2">
                    <input
                      type="text"
                      placeholder={'例如 {"required_tools":["search_questions"]}'}
                      aria-label="期望行为"
                      className="w-full rounded border border-slate-300 bg-white px-2 py-1"
                      value={expectedInput}
                      onChange={(e) => setExpectedInput(e.target.value)}
                    />
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="text-[11px] text-slate-500">快捷模板：</span>
                      {EXPECTATION_TEMPLATES.map((tpl) => (
                        <button
                          key={tpl.label}
                          type="button"
                          className="rounded border border-slate-200 bg-white px-2 py-0.5 text-[11px] text-slate-700 hover:bg-slate-100"
                          onClick={() => setExpectedInput(tpl.value)}
                        >
                          {tpl.label}
                        </button>
                      ))}
                    </div>
                  </div>
                </details>
                <div className="flex flex-wrap gap-2">
                  <button
                    type="button"
                    className="rounded bg-rose-600 px-3 py-1 text-white hover:bg-rose-700"
                    onClick={() => void handleSaveBadCase(true)}
                  >
                    标为 Bad Case
                  </button>
                  {selected.trace.is_bad_case && (
                    <button
                      type="button"
                      className="rounded border border-slate-300 bg-white px-3 py-1 text-slate-700 hover:bg-slate-50"
                      onClick={() => void handleSaveBadCase(false)}
                    >
                      取消标记
                    </button>
                  )}
                  <button
                    type="button"
                    className="rounded bg-emerald-700 px-3 py-1 text-white hover:bg-emerald-800"
                    disabled={replaying}
                    onClick={() => void handleReplay()}
                  >
                    {replaying ? "验证中…" : "确定性沙箱验证"}
                  </button>
                  <button
                    type="button"
                    className="rounded bg-slate-800 px-3 py-1 text-white hover:bg-slate-900"
                    onClick={() => void handleExport()}
                  >
                    导出脱敏样例
                  </button>
                </div>
              </div>

              {replayed && (
                <div
                  className={`rounded border p-2.5 ${
                    !replayed.executed
                      ? "border-amber-200 bg-amber-50 text-amber-900"
                      : replayed.passed
                        ? "border-emerald-200 bg-emerald-50 text-emerald-900"
                        : "border-rose-200 bg-rose-50 text-rose-900"
                  }`}
                  data-testid="replay-eval-result"
                >
                  <div className="font-medium">
                    确定性沙箱验证（{replayed.case_id}）：
                    {!replayed.executed
                      ? "待补充断言配置（尚未执行）"
                      : replayed.passed
                        ? "通过"
                        : "未通过"}
                  </div>
                  <p className="mt-1">{replayed.reason}</p>
                  <p className="mt-1 text-[11px] opacity-80">
                    说明：在隔离子进程使用确定性夹具验证当前调度与断言规则（0 外部调用，模拟调度 {replayed.model_calls} 次），不直接重放学生私有原文。
                  </p>
                </div>
              )}

              {exported && (
                <div className="rounded border border-emerald-200 bg-emerald-50 p-2.5" data-testid="export-eval-preview">
                  <div className="mb-1 font-medium text-emerald-900">
                    已脱敏字段：{exported.redacted_fields.join(", ")}
                  </div>
                  <a
                    className="mb-2 inline-block underline"
                    href={`data:application/json;charset=utf-8,${encodeURIComponent(JSON.stringify(exported.preview, null, 2))}`}
                    download={`${exported.case_id}.json`}
                  >
                    下载评测 JSON
                  </a>
                  <pre className="max-h-48 overflow-auto whitespace-pre-wrap text-[11px]">
                    {JSON.stringify(exported.preview, null, 2)}
                  </pre>
                </div>
              )}
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
