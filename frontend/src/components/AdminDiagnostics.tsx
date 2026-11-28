import { useCallback, useEffect, useState } from "react";
import {
  exportTraceEvalCase,
  getAdminMetrics,
  getAdminTraceDetail,
  listAdminTraces,
  markTraceBadCase,
  type ExportEvalResponse,
  type ScenarioMetricsItem,
  type TurnTraceDetail,
  type TurnTraceSummary,
} from "../lib/adminApi";

/**
 * R005 交付 A：管理员诊断页。
 * 支持按会话/状态筛选轮次、查看阶段耗时与工具结果、查看延迟与缓存趋势、
 * 标注 Bad Case 并预览导出脱敏后的离线 Eval 样例。
 */
export default function AdminDiagnostics() {
  const [traces, setTraces] = useState<TurnTraceSummary[]>([]);
  const [metrics, setMetrics] = useState<ScenarioMetricsItem[]>([]);
  const [selected, setSelected] = useState<TurnTraceDetail | null>(null);
  const [exported, setExported] = useState<ExportEvalResponse | null>(null);
  const [badCaseOnly, setBadCaseOnly] = useState(false);
  const [statusFilter, setStatusFilter] = useState("");
  const [noteInput, setNoteInput] = useState("");
  const [expectedInput, setExpectedInput] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const loadData = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [traceRes, metricRes] = await Promise.all([
        listAdminTraces({
          badCaseOnly,
          status: statusFilter || undefined,
          limit: 50,
        }),
        getAdminMetrics(),
      ]);
      setTraces(traceRes.items);
      setMetrics(metricRes.items);
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载诊断数据失败");
    } finally {
      setLoading(false);
    }
  }, [badCaseOnly, statusFilter]);

  useEffect(() => {
    void loadData();
  }, [loadData]);

  const openDetail = async (trace: TurnTraceSummary) => {
    setExported(null);
    try {
      const detail = await getAdminTraceDetail(trace.conversation_id, trace.request_id);
      setSelected(detail);
      setNoteInput(detail.trace.bad_case_note ?? "");
      setExpectedInput(detail.trace.expected_behavior ?? "");
    } catch (err) {
      setError(err instanceof Error ? err.message : "读取轮次详情失败");
    }
  };

  const handleSaveBadCase = async (isBad: boolean) => {
    if (!selected) return;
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
  };

  const handleExport = async () => {
    if (!selected) return;
    const res = await exportTraceEvalCase(
      selected.trace.conversation_id,
      selected.trace.request_id,
    );
    setExported(res);
  };

  return (
    <div className="mx-auto max-w-6xl space-y-6 p-6" data-testid="admin-diagnostics">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-xl font-semibold text-slate-900">Agent 诊断与评测台</h2>
          <p className="text-xs text-slate-500">
            聊天调度与 R003 笔记审校分开统计；所有导出样例均自动脱敏。
          </p>
        </div>
        <div className="flex items-center gap-3">
          <select
            aria-label="状态筛选"
            className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs"
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value)}
          >
            <option value="">全部状态</option>
            <option value="completed">completed</option>
            <option value="failed">failed</option>
            <option value="interrupted">interrupted</option>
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
                    <td className="py-1.5 pr-3 font-medium">{m.scenario_tag}</td>
                    <td className="py-1.5 pr-3">{m.billing_source}</td>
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

      <div className="grid gap-4 md:grid-cols-2">
        <section className="rounded-xl border border-slate-200 bg-white p-4">
          <h3 className="mb-3 text-sm font-semibold text-slate-900">轮次列表</h3>
          {loading ? (
            <p className="text-xs text-slate-500">加载中…</p>
          ) : traces.length === 0 ? (
            <p className="text-xs text-slate-500">暂无轮次记录。</p>
          ) : (
            <ul className="space-y-2">
              {traces.map((t) => (
                <li key={t.id}>
                  <button
                    type="button"
                    className="w-full rounded-lg border border-slate-200 p-2.5 text-left text-xs hover:bg-slate-50"
                    onClick={() => void openDetail(t)}
                  >
                    <div className="flex items-center justify-between">
                      <span className="font-mono font-medium">{t.request_id.slice(0, 12)}</span>
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[11px]">
                        {t.status}
                        {t.is_bad_case ? " · Bad Case" : ""}
                      </span>
                    </div>
                    <div className="mt-1 text-slate-500">
                      场景：{t.scenario_tag ?? "general"} · 模型调用：{t.model_calls} · 耗时：
                      {t.total_ms ?? "—"}ms
                      {t.failed_stage ? ` · 失败阶段：${t.failed_stage}` : ""}
                    </div>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </section>

        <section className="rounded-xl border border-slate-200 bg-white p-4">
          <h3 className="mb-3 text-sm font-semibold text-slate-900">轮次详情与脱敏导出</h3>
          {!selected ? (
            <p className="text-xs text-slate-500">请从左侧选择一轮查看阶段时间线与工具结果。</p>
          ) : (
            <div className="space-y-3 text-xs">
              <div className="rounded bg-slate-50 p-2.5">
                <div>请求：{selected.trace.request_id}（第 {selected.trace.attempt_no} 次尝试）</div>
                <div>
                  状态：{selected.trace.status}
                  {selected.trace.failed_stage ? ` · 失败位置：${selected.trace.failed_stage}` : ""}
                  {selected.trace.error_code ? ` · 错误码：${selected.trace.error_code}` : ""}
                </div>
                <div>
                  Token：in={selected.trace.input_tokens ?? "未返回"} / out=
                  {selected.trace.output_tokens ?? "未返回"} / cache_hit=
                  {selected.trace.cache_hit_tokens ?? "未返回"} / cache_miss=
                  {selected.trace.cache_miss_tokens ?? "未返回"}
                </div>
              </div>

              <ol className="space-y-1.5">
                {selected.events.map((ev) => (
                  <li key={ev.id} className="rounded border border-slate-100 px-2 py-1">
                    <span className="font-mono text-slate-500">#{ev.seq} [{ev.event_type}]</span>{" "}
                    <span className="font-medium">{ev.name}</span> · {ev.status}
                    {ev.reason_code ? ` (${ev.reason_code})` : ""}
                    {ev.latency_ms != null ? ` · ${ev.latency_ms}ms` : ""}
                  </li>
                ))}
              </ol>

              <div className="space-y-2 border-t border-slate-200 pt-3">
                <input
                  type="text"
                  placeholder="Bad Case 备注"
                  aria-label="Bad Case 备注"
                  className="w-full rounded border border-slate-300 px-2 py-1"
                  value={noteInput}
                  onChange={(e) => setNoteInput(e.target.value)}
                />
                <input
                  type="text"
                  placeholder={'例如 {"required_tools":["search_questions"]}'}
                  aria-label="期望行为"
                  className="w-full rounded border border-slate-300 px-2 py-1"
                  value={expectedInput}
                  onChange={(e) => setExpectedInput(e.target.value)}
                />
                <div className="flex flex-wrap gap-2">
                  <button
                    type="button"
                    className="rounded bg-rose-600 px-3 py-1 text-white hover:bg-rose-700"
                    onClick={() => void handleSaveBadCase(true)}
                  >
                    标为 Bad Case
                  </button>
                  <button
                    type="button"
                    className="rounded bg-slate-800 px-3 py-1 text-white hover:bg-slate-900"
                    onClick={() => void handleExport()}
                  >
                    预览脱敏导出
                  </button>
                </div>
              </div>

              {exported && (
                <div className="rounded border border-emerald-200 bg-emerald-50 p-2.5" data-testid="export-eval-preview">
                  <div className="mb-1 font-medium text-emerald-900">
                    已脱敏字段：{exported.redacted_fields.join(", ")}
                  </div>
                  <a className="mb-2 inline-block underline"
                    href={`data:application/json;charset=utf-8,${encodeURIComponent(JSON.stringify(exported.preview, null, 2))}`}
                    download={`${exported.case_id}.json`}>下载评测 JSON</a>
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
