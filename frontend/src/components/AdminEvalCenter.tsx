import { useCallback, useEffect, useState, type ChangeEvent, type FormEvent } from "react";
import {
  getAdminEvalRunDetail,
  getAdminEvalSummary,
  importAdminEvalReport,
  labelScenario,
  PENDING_ACTION_LABELS,
  runAdminOfflineEval,
  SUITE_LABELS,
  type AdminEvalSummaryResponse,
  type AdminRangeDays,
  type DailyAgentTrendPoint,
  type EvalRunDetail,
  type RunnableEvalSuiteName,
} from "../lib/adminApi";

type AgentTrendKey = "total_turns" | "success_rate" | "p50_first_delta_ms" | "cache_hit_rate" | "estimated_cost_cny";

const AGENT_TREND_OPTIONS: Array<{ key: AgentTrendKey; label: string }> = [
  { key: "total_turns", label: "对话轮次" },
  { key: "success_rate", label: "成功率(%)" },
  { key: "p50_first_delta_ms", label: "P50 首字(ms)" },
  { key: "cache_hit_rate", label: "缓存命中率(%)" },
  { key: "estimated_cost_cny", label: "估算花费(元)" },
];

const MAX_IMPORT_FILE_BYTES = 512 * 1024;

function pct(value?: number | null): string {
  if (value == null || !Number.isFinite(value)) return "—";
  return `${(value * 100).toFixed(1)}%`;
}

function fmtCost(value?: number | null): string {
  if (value == null || !Number.isFinite(value)) return "未上报";
  if (value < 0.01) return `¥${value.toFixed(4)}`;
  return `¥${value.toFixed(2)}`;
}

function fmtTime(iso: string): string {
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso.slice(0, 16);
  return dt.toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

function metricNumericValue(point: DailyAgentTrendPoint, key: AgentTrendKey): number {
  const raw = point[key];
  if (raw == null || !Number.isFinite(raw)) return 0;
  if (key === "success_rate" || key === "cache_hit_rate") {
    return Math.round(raw * 1000) / 10;
  }
  return raw;
}

function AgentSvgTrend({
  points,
  metric,
}: {
  points: DailyAgentTrendPoint[];
  metric: AgentTrendKey;
}) {
  if (points.length === 0) {
    return <p className="admin-empty-hint">当前窗口暂无按日 Agent 质量数据。</p>;
  }
  const values = points.map((p) => metricNumericValue(p, metric));
  const maxVal =
    metric === "success_rate" || metric === "cache_hit_rate"
      ? 100
      : Math.max(metric === "estimated_cost_cny" ? 0.01 : 1, ...values);

  const width = 640;
  const height = 180;
  const padLeft = 44;
  const padRight = 18;
  const padTop = 16;
  const padBottom = 26;
  const plotW = width - padLeft - padRight;
  const plotH = height - padTop - padBottom;

  const coords = points.map((p, idx) => {
    const val = values[idx];
    const x =
      points.length === 1
        ? padLeft + plotW / 2
        : padLeft + (idx / (points.length - 1)) * plotW;
    const y = padTop + plotH - (val / maxVal) * plotH;
    return { x, y, date: p.date, val };
  });

  const linePoints = coords.map((c) => `${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(" ");
  const labelStep = Math.max(1, Math.ceil(coords.length / 6));

  return (
    <div className="admin-svg-wrap">
      <svg
        viewBox={`0 0 ${width} ${height}`}
        className="admin-trend-svg"
        role="img"
        aria-label="Agent 质量趋势图"
      >
        {[0, 0.5, 1].map((ratio) => {
          const y = padTop + plotH * (1 - ratio);
          const tickVal = maxVal * ratio;
          const tickLabel =
            metric === "estimated_cost_cny"
              ? tickVal.toFixed(3)
              : Math.round(tickVal).toString();
          return (
            <g key={ratio}>
              <line x1={padLeft} y1={y} x2={width - padRight} y2={y} className="admin-svg-grid" />
              <text x={padLeft - 6} y={y + 4} textAnchor="end" className="admin-svg-axis">
                {tickLabel}
              </text>
            </g>
          );
        })}
        {coords.length > 1 && (
          <polyline fill="none" points={linePoints} className="admin-svg-line" />
        )}
        {coords.map((c, idx) => (
          <g key={c.date}>
            <circle cx={c.x} cy={c.y} r={coords.length <= 14 ? 3.5 : 2.5} className="admin-svg-dot">
              <title>{`${c.date}：${c.val}`}</title>
            </circle>
            {(idx % labelStep === 0 || idx === coords.length - 1) && (
              <text x={c.x} y={height - 6} textAnchor="middle" className="admin-svg-axis">
                {c.date.slice(5)}
              </text>
            )}
          </g>
        ))}
      </svg>
    </div>
  );
}

function LiveAbComparisonCard({ summary }: { summary: Record<string, unknown> }) {
  const format = summary.report_format;
  if (format === "r005_live_ab") {
    const before = (summary.before_baseline ?? {}) as Record<string, number | null | undefined>;
    const after = (summary.after_r005 ?? {}) as Record<string, number | null | undefined>;
    const beforeCost = before.total_cost_cny;
    const afterCost = after.total_cost_cny;
    const costDelta =
      typeof beforeCost === "number" && beforeCost > 0 && typeof afterCost === "number"
        ? ((afterCost - beforeCost) / beforeCost) * 100
        : null;
    return (
      <div className="admin-ab-box" data-testid="eval-ab-comparison">
        <p className="admin-ab-title">
          R005 实模优化前后对照（模型：{String(summary.model ?? "—")} · 预算消耗{" "}
          {String(summary.budget_used ?? "—")}/{String(summary.budget_limit ?? "—")}）
        </p>
        <div className="admin-table-scroll">
          <table className="admin-table">
            <thead>
              <tr>
                <th>对比组</th>
                <th>通过 / 样本</th>
                <th>总调用</th>
                <th>平均首字(ms)</th>
                <th>缓存命中率</th>
                <th>折算费用(元)</th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <td>优化前基线</td>
                <td>{`${before.passed ?? "—"}/${before.sample_size ?? "—"}`}</td>
                <td>{before.total_model_calls ?? "—"}</td>
                <td>{before.avg_first_delta_ms ?? "—"}</td>
                <td>{pct(before.cache_hit_rate)}</td>
                <td>{fmtCost(before.total_cost_cny)}</td>
              </tr>
              <tr>
                <td><strong>优化后（R005）</strong></td>
                <td><strong>{`${after.passed ?? "—"}/${after.sample_size ?? "—"}`}</strong></td>
                <td><strong>{after.total_model_calls ?? "—"}</strong></td>
                <td><strong>{after.avg_first_delta_ms ?? "—"}</strong></td>
                <td><strong>{pct(after.cache_hit_rate)}</strong></td>
                <td>
                  <strong>{fmtCost(after.total_cost_cny)}</strong>
                  {costDelta != null && (
                    <span className="admin-pill-muted">
                      {costDelta <= 0 ? `降 ${Math.abs(costDelta).toFixed(1)}%` : `增 ${costDelta.toFixed(1)}%`}
                    </span>
                  )}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    );
  }

  if (format === "r006_experiment" && typeof summary.variants === "object" && summary.variants !== null) {
    const entries = Object.entries(summary.variants as Record<string, Record<string, number | null | undefined>>);
    return (
      <div className="admin-ab-box" data-testid="eval-ab-comparison">
        <p className="admin-ab-title">
          R006 实验对照：{String(summary.experiment ?? "—")}（模型：{String(summary.model ?? "—")} · HTTP 调用{" "}
          {String(summary.http_calls ?? "—")}）
        </p>
        <div className="admin-table-scroll">
          <table className="admin-table">
            <thead>
              <tr>
                <th>实验组</th>
                <th>通过 / 计划</th>
                <th>HTTP 调用</th>
                <th>子模型追问调用</th>
                <th>单次成功成本</th>
              </tr>
            </thead>
            <tbody>
              {entries.map(([name, val]) => (
                <tr key={name}>
                  <td><strong>{name}</strong></td>
                  <td>{`${val.passed ?? "—"}/${val.planned ?? val.evaluated ?? "—"}`}</td>
                  <td>{val.http_calls ?? "—"}</td>
                  <td>{val.tutor_followup_http_calls ?? "—"}</td>
                  <td>{val.cost_per_success != null ? fmtCost(val.cost_per_success) : "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    );
  }

  return null;
}

type Props = {
  days: AdminRangeDays;
  refreshSeq: number;
  onOpenDiagnostics: (filter?: {
    scenarioTag?: string;
    badCaseOnly?: boolean;
    status?: string;
  }) => void;
};

export default function AdminEvalCenter({
  days,
  refreshSeq,
  onOpenDiagnostics,
}: Props) {
  const [data, setData] = useState<AdminEvalSummaryResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [trendMetric, setTrendMetric] = useState<AgentTrendKey>("total_turns");

  const [runningSuite, setRunningSuite] = useState<RunnableEvalSuiteName | null>(null);
  const [runNotice, setRunNotice] = useState<string | null>(null);
  const [selectedRun, setSelectedRun] = useState<EvalRunDetail | null>(null);
  const [loadingRunId, setLoadingRunId] = useState<string | null>(null);

  const [importOpen, setImportOpen] = useState(false);
  const [importLabel, setImportLabel] = useState("");
  const [importCommit, setImportCommit] = useState("");
  const [importJsonText, setImportJsonText] = useState("");
  const [importing, setImporting] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await getAdminEvalSummary(days);
      setData(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载评测数据失败，请稍后重试。");
    } finally {
      setLoading(false);
    }
  }, [days]);

  useEffect(() => {
    void load();
  }, [load, refreshSeq]);

  const handleRunSuite = async (suite: RunnableEvalSuiteName) => {
    setRunningSuite(suite);
    setError(null);
    setRunNotice(null);
    try {
      const detail = await runAdminOfflineEval({ suite });
      setSelectedRun(detail);
      setRunNotice(
        `已完成「${SUITE_LABELS[suite] ?? suite}」离线回归：${detail.passed_cases}/${detail.total_cases} 通过（耗时 ${detail.duration_ms} ms，0 次付费调用）。`,
      );
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "运行离线评测失败，请稍后重试。");
    } finally {
      setRunningSuite(null);
    }
  };

  const handleOpenRunDetail = async (runId: string) => {
    setLoadingRunId(runId);
    setError(null);
    try {
      const detail = await getAdminEvalRunDetail(runId);
      setSelectedRun(detail);
    } catch (err) {
      setError(err instanceof Error ? err.message : "读取评测明细失败。");
    } finally {
      setLoadingRunId(null);
    }
  };

  const handleImportFileChange = async (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    if (!file) return;
    if (file.size > MAX_IMPORT_FILE_BYTES) {
      setError("报告文件超过 512 KB 上限，请确认选择的是 R005/R006 评测 JSON 文件。");
      return;
    }
    try {
      const text = await file.text();
      setImportJsonText(text);
      if (!importLabel.trim()) {
        setImportLabel(file.name.replace(/\.json$/i, "").slice(0, 60));
      }
      setError(null);
    } catch {
      setError("无法读取所选文件，请重试。");
    }
  };

  const handleImportSubmit = async (event: FormEvent) => {
    event.preventDefault();
    if (!importLabel.trim()) {
      setError("请先填写报告名称标签。");
      return;
    }
    let parsed: unknown;
    try {
      parsed = JSON.parse(importJsonText);
    } catch {
      setError("报告内容不是合法的 JSON，请检查后重试。");
      return;
    }
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
      setError("报告根节点必须为 JSON 对象。");
      return;
    }
    setImporting(true);
    setError(null);
    setRunNotice(null);
    try {
      const detail = await importAdminEvalReport({
        label: importLabel.trim(),
        git_commit: importCommit.trim() || undefined,
        report: parsed as Record<string, unknown>,
      });
      setSelectedRun(detail);
      setImportOpen(false);
      setImportLabel("");
      setImportCommit("");
      setImportJsonText("");
      setRunNotice(`已归档评测报告「${detail.label ?? detail.id}」（${detail.passed_cases}/${detail.total_cases} 通过）。`);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "导入评测报告失败。");
    } finally {
      setImporting(false);
    }
  };

  if (loading && !data) {
    return <p className="admin-empty-hint" role="status">正在加载 Agent 评测中心…</p>;
  }

  if (error && !data) {
    return (
      <div role="alert" className="admin-alert">
        <p>{error}</p>
        <button type="button" className="quiet-button" onClick={() => void load()}>
          重新加载
        </button>
      </div>
    );
  }

  if (!data) return null;

  const { online_quality: oq, bad_case_summary: bc } = data;

  return (
    <div className="admin-section-stack" data-testid="admin-eval-center">
      {error && (
        <div role="alert" className="admin-alert">
          <span>{error}</span>
        </div>
      )}
      {runNotice && (
        <div role="status" className="admin-note-banner">
          {runNotice}
        </div>
      )}

      {/* 线上 Agent 质量指标卡 */}
      <section className="admin-kpi-grid" aria-label="线上 Agent 质量指标">
        <article className="admin-kpi-card">
          <p className="admin-kpi-label">线上对话成功率</p>
          <p className="admin-kpi-value">{pct(oq.success_rate)}</p>
          <p className="admin-kpi-sub">
            完成 {oq.completed_turns} / 总 {oq.total_turns} 轮（失败 {oq.failed_turns} · 中断 {oq.interrupted_turns}）
          </p>
        </article>
        <article className="admin-kpi-card">
          <p className="admin-kpi-label">调度效率（平均调用 / 单跳率）</p>
          <p className="admin-kpi-value">
            {oq.avg_model_calls} <span className="admin-kpi-unit">次 · {pct(oq.single_hop_rate)}</span>
          </p>
          <p className="admin-kpi-sub">单次模型调用直出完成的轮次占比</p>
        </article>
        <article className="admin-kpi-card">
          <p className="admin-kpi-label">首字延迟 & 整轮耗时</p>
          <p className="admin-kpi-value">
            {oq.p50_first_delta_ms != null ? `${oq.p50_first_delta_ms} ms` : "—"}
          </p>
          <p className="admin-kpi-sub">
            P50 整轮 {oq.p50_total_ms ?? "—"} ms · P95 {oq.p95_total_ms ?? "—"} ms
          </p>
        </article>
        <article className="admin-kpi-card">
          <p className="admin-kpi-label">前缀缓存命中率</p>
          <p className="admin-kpi-value">{pct(oq.cache_hit_rate)}</p>
          <p className="admin-kpi-sub">
            命中 {oq.total_cache_hit_tokens ?? "未上报"} · 未命中 {oq.total_cache_miss_tokens ?? "未上报"}
          </p>
        </article>
        <article className="admin-kpi-card">
          <p className="admin-kpi-label">参考估算费用（平台 / 个人）</p>
          <p className="admin-kpi-value">{fmtCost(oq.estimated_total_cost_cny)}</p>
          <p className="admin-kpi-sub">
            平台 {fmtCost(oq.estimated_platform_cost_cny)} · 个人 API {fmtCost(oq.estimated_personal_cost_cny)}
          </p>
        </article>
        <article className="admin-kpi-card">
          <p className="admin-kpi-label">线上 Bad Case 池</p>
          <p className="admin-kpi-value">
            {bc.all_time_total} <span className="admin-kpi-unit">条</span>
          </p>
          <p className="admin-kpi-sub">
            可执行回放 {bc.executable_total} · 待补期望 {bc.needs_spec_total}
          </p>
          <button
            type="button"
            className="quiet-button admin-mini-btn mt-1"
            onClick={() => onOpenDiagnostics({ badCaseOnly: true })}
          >
            去诊断台处理
          </button>
        </article>
      </section>

      {/* 离线评测一键运行区 + 实模报告归档入口 */}
      <section className="admin-panel" aria-label="离线 Agent 评测与报告归档">
        <div className="admin-panel-head">
          <div>
            <h3>一键离线评测（0 付费调用）与实模报告归档</h3>
            <p className="admin-panel-sub">
              所有在线触发均在无密钥、禁外网的隔离子进程运行离线 fake 套件；实模 A/B 实验请在本地按预算运行后导入 JSON 归档对比。
            </p>
          </div>
          <button
            type="button"
            className="quiet-button"
            onClick={() => setImportOpen((prev) => !prev)}
          >
            {importOpen ? "收起导入面板" : "导入 CLI 实模/离线报告"}
          </button>
        </div>

        {importOpen && (
          <form className="admin-import-box" onSubmit={(e) => void handleImportSubmit(e)}>
            <div className="admin-import-grid">
              <label className="admin-field">
                <span>报告名称标签（必填）</span>
                <input
                  type="text"
                  maxLength={80}
                  placeholder="例如：R012 线上基线实模 10 组对照"
                  value={importLabel}
                  onChange={(e) => setImportLabel(e.target.value)}
                  required
                />
              </label>
              <label className="admin-field">
                <span>Git 提交或版本（可选）</span>
                <input
                  type="text"
                  maxLength={40}
                  placeholder="例如：50b06e1"
                  value={importCommit}
                  onChange={(e) => setImportCommit(e.target.value)}
                />
              </label>
              <label className="admin-field">
                <span>从本地选择 JSON 报告（≤ 512 KB）</span>
                <input type="file" accept=".json,application/json" onChange={(e) => void handleImportFileChange(e)} />
              </label>
            </div>
            <label className="admin-field">
              <span>或直接粘贴 R005 / R006 导出的 JSON 报告（导入时自动剔除回复原文）</span>
              <textarea
                rows={5}
                value={importJsonText}
                onChange={(e) => setImportJsonText(e.target.value)}
                placeholder='{"mode": "live_ab", "summary": {...}}'
                required
              />
            </label>
            <div className="admin-panel-actions">
              <button type="submit" className="primary-button" disabled={importing}>
                {importing ? "正在校验归档…" : "确认归档导入"}
              </button>
              <button type="button" className="quiet-button" onClick={() => setImportOpen(false)}>
                取消
              </button>
            </div>
          </form>
        )}

        <div className="admin-suite-grid">
          {data.available_suites.map((item) => {
            const isRunning = runningSuite === item.suite;
            const disabled = !item.available || runningSuite !== null;
            return (
              <article key={item.suite} className="admin-suite-card">
                <div className="admin-suite-head">
                  <h4>{item.title}</h4>
                  <span className={item.available ? "admin-status-ok" : "admin-pill-muted"}>
                    {item.available ? "离线可用" : "需本地运行"}
                  </span>
                </div>
                <p className="admin-suite-desc">{item.description}</p>
                {!item.available && item.unavailable_reason && (
                  <p className="admin-suite-reason">{item.unavailable_reason}</p>
                )}
                <button
                  type="button"
                  className={item.suite === "r005_core" ? "primary-button" : "quiet-button"}
                  disabled={disabled}
                  onClick={() => void handleRunSuite(item.suite)}
                >
                  {isRunning ? "正在隔离执行…" : "运行离线回归"}
                </button>
              </article>
            );
          })}
        </div>
      </section>

      {/* 历史评测记录 + 逐例明细 / 实模 A/B 对照 */}
      <section className="admin-panel" aria-label="历史评测快照与明细">
        <div className="admin-panel-head">
          <div>
            <h3>历史评测快照</h3>
            <p className="admin-panel-sub">保留历次离线回归与导入的实模 A/B 报告，点击条目展开逐例结果或前后对照。</p>
          </div>
        </div>
        {data.latest_eval_runs.length === 0 ? (
          <p className="admin-empty-hint">尚未留档评测快照，可点击上方「R005 核心闭环（12 例）」立即生成首份离线基线。</p>
        ) : (
          <div className="admin-table-scroll">
            <table className="admin-table">
              <thead>
                <tr>
                  <th>时间</th>
                  <th>名称 / 套件</th>
                  <th>模式</th>
                  <th>通过 / 总数</th>
                  <th>耗时</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {data.latest_eval_runs.map((run) => (
                  <tr
                    key={run.id}
                    className={selectedRun?.id === run.id ? "is-selected-row" : undefined}
                  >
                    <td className="admin-nowrap">{fmtTime(run.created_at)}</td>
                    <td>
                      <div className="font-medium">{run.label || SUITE_LABELS[run.suite] || run.suite}</div>
                      <div className="admin-table-sub">
                        {SUITE_LABELS[run.suite] ?? run.suite}
                        {run.git_commit ? ` · ${run.git_commit}` : ""}
                      </div>
                    </td>
                    <td className="admin-nowrap">
                      <span className="admin-pill-muted">
                        {run.mode === "live_ab" ? "实模归档" : "离线 fake"}
                      </span>
                    </td>
                    <td className="admin-nowrap">
                      <span className={run.status === "passed" ? "admin-status-ok" : "admin-status-warn"}>
                        {run.passed_cases}/{run.total_cases} ({pct(run.pass_rate)})
                      </span>
                    </td>
                    <td className="admin-nowrap">{run.duration_ms} ms</td>
                    <td className="admin-nowrap">
                      <button
                        type="button"
                        className="quiet-button admin-mini-btn"
                        disabled={loadingRunId === run.id}
                        onClick={() => void handleOpenRunDetail(run.id)}
                      >
                        {loadingRunId === run.id ? "加载中…" : "查看明细"}
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        {selectedRun && (
          <div className="admin-run-detail" data-testid="eval-run-detail">
            <div className="admin-panel-head">
              <div>
                <h4>
                  评测明细：{selectedRun.label || SUITE_LABELS[selectedRun.suite] || selectedRun.suite}
                </h4>
                <p className="admin-panel-sub">
                  {fmtTime(selectedRun.created_at)} · 通过 {selectedRun.passed_cases}/{selectedRun.total_cases} · 耗时{" "}
                  {selectedRun.duration_ms} ms
                  {selectedRun.suite === "bad_case_regression" &&
                  typeof selectedRun.summary.skipped_needs_specification === "number"
                    ? ` · 跳过待补全期望 ${selectedRun.summary.skipped_needs_specification} 条`
                    : ""}
                </p>
              </div>
              <button
                type="button"
                className="quiet-button admin-mini-btn"
                onClick={() => setSelectedRun(null)}
              >
                收起明细
              </button>
            </div>

            <LiveAbComparisonCard summary={selectedRun.summary} />

            {selectedRun.results.length > 0 && (
              <div className="admin-table-scroll mt-3">
                <table className="admin-table">
                  <thead>
                    <tr>
                      <th>用例</th>
                      <th>来源 / 组别</th>
                      <th>结果</th>
                      <th>模型调用</th>
                      <th>耗时</th>
                      <th>判定说明</th>
                    </tr>
                  </thead>
                  <tbody>
                    {selectedRun.results.map((row, idx) => {
                      const passed = Boolean(row.passed);
                      const latency = row.total_ms ?? row.latency_ms;
                      return (
                        <tr key={`${String(row.id ?? idx)}-${String(row.variant ?? "")}-${idx}`}>
                          <td className="font-mono">{String(row.id ?? `case-${idx + 1}`)}</td>
                          <td>
                            {String(row.variant || row.source || "—")}
                            {row.wave ? ` (${String(row.wave)})` : ""}
                          </td>
                          <td>
                            <span className={passed ? "admin-status-ok" : "admin-status-warn"}>
                              {passed ? "通过" : "未通过"}
                            </span>
                          </td>
                          <td>{String(row.model_calls ?? 0)}</td>
                          <td>{latency != null ? `${String(latency)} ms` : "—"}</td>
                          <td>{String(row.reason ?? "—")}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        )}
      </section>

      {/* 按日 Agent 质量趋势 */}
      <section className="admin-panel" aria-label="按日 Agent 质量趋势">
        <div className="admin-panel-head">
          <div>
            <h3>按日 Agent 质量趋势</h3>
            <p className="admin-panel-sub">{oq.pricing_note}</p>
          </div>
          <div className="admin-chip-group" role="group" aria-label="切换质量趋势指标">
            {AGENT_TREND_OPTIONS.map((opt) => (
              <button
                key={opt.key}
                type="button"
                className={trendMetric === opt.key ? "admin-chip is-active" : "admin-chip"}
                onClick={() => setTrendMetric(opt.key)}
              >
                {opt.label}
              </button>
            ))}
          </div>
        </div>
        <AgentSvgTrend points={data.daily_agent_trend} metric={trendMetric} />
      </section>

      {/* 按场景拆解表 */}
      <section className="admin-panel" aria-label="按场景质量与成本拆解">
        <div className="admin-panel-head">
          <div>
            <h3>按场景质量与参考成本拆解</h3>
            <p className="admin-panel-sub">聊天调度全量窗口统计，按场景与计费源分列；点击场景可跳转查看对应轮次。</p>
          </div>
        </div>
        {data.scenario_metrics.length === 0 ? (
          <p className="admin-empty-hint">当前窗口暂无轮次追踪记录。</p>
        ) : (
          <div className="admin-table-scroll">
            <table className="admin-table">
              <thead>
                <tr>
                  <th>场景</th>
                  <th>计费源</th>
                  <th>轮次（成功率）</th>
                  <th>平均调用</th>
                  <th>P50 首字</th>
                  <th>P50 / P95 整轮</th>
                  <th>缓存命中率</th>
                  <th>估算费用</th>
                </tr>
              </thead>
              <tbody>
                {data.scenario_metrics.map((m) => (
                  <tr key={`${m.scenario_tag}-${m.billing_source}`}>
                    <td>
                      <button
                        type="button"
                        className="admin-link-btn"
                        onClick={() => onOpenDiagnostics({ scenarioTag: m.scenario_tag })}
                      >
                        {labelScenario(m.scenario_tag)}
                      </button>
                    </td>
                    <td>{m.billing_source === "personal" ? "个人 API" : "平台额度"}</td>
                    <td>
                      {m.total_turns} ({pct(m.success_rate)})
                    </td>
                    <td>{m.avg_model_calls}</td>
                    <td>{m.p50_first_delta_ms != null ? `${m.p50_first_delta_ms} ms` : "—"}</td>
                    <td>
                      {m.p50_total_ms ?? "—"} / {m.p95_total_ms ?? "—"} ms
                    </td>
                    <td>{pct(m.cache_hit_rate)}</td>
                    <td>{fmtCost(m.estimated_cost_cny)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* 工具健康榜 + 失败分布 & 确认卡转化 */}
      <div className="admin-two-col">
        <section className="admin-panel" aria-label="工具调用健康榜">
          <div className="admin-panel-head">
            <h3>工具调用健康榜</h3>
          </div>
          {data.tool_health.length === 0 ? (
            <p className="admin-empty-hint">窗口内暂无工具调用记录。</p>
          ) : (
            <div className="admin-table-scroll">
              <table className="admin-table">
                <thead>
                  <tr>
                    <th>工具名</th>
                    <th>调用</th>
                    <th>成功率</th>
                    <th>平均耗时</th>
                    <th>高频失败原因</th>
                  </tr>
                </thead>
                <tbody>
                  {data.tool_health.map((t) => (
                    <tr key={t.tool_name}>
                      <td className="font-mono">{t.tool_name}</td>
                      <td>{t.total_calls}</td>
                      <td>
                        <span className={t.failed_calls === 0 ? "admin-status-ok" : "admin-status-warn"}>
                          {pct(t.success_rate)}
                        </span>
                      </td>
                      <td>{t.avg_latency_ms != null ? `${t.avg_latency_ms} ms` : "—"}</td>
                      <td className="font-mono">{t.top_reason_code ?? "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>

        <section className="admin-panel" aria-label="失败阶段分布与确认卡转化">
          <div className="admin-panel-head">
            <h3>失败阶段分布与确认卡转化</h3>
          </div>
          <h4 className="admin-sub-heading">高频失败/中断位置</h4>
          {data.failure_breakdown.length === 0 ? (
            <p className="admin-empty-hint">窗口内无失败或中断轮次。</p>
          ) : (
            <ul className="admin-rank-list">
              {data.failure_breakdown.map((f) => (
                <li key={`${f.failed_stage}-${f.error_code}`} className="admin-rank-row">
                  <span className="admin-rank-name font-mono">
                    {f.failed_stage} · {f.error_code}
                  </span>
                  <span className="admin-rank-meta">
                    <strong>{f.count}</strong> 次
                  </span>
                </li>
              ))}
            </ul>
          )}

          <h4 className="admin-sub-heading mt-4">结构化确认卡（Pending Action）</h4>
          {data.pending_actions_summary.length === 0 ? (
            <p className="admin-empty-hint">窗口内暂无确认卡触发记录。</p>
          ) : (
            <ul className="admin-rank-list">
              {data.pending_actions_summary.map((pa) => (
                <li key={pa.action_type} className="admin-rank-row">
                  <span className="admin-rank-name">
                    {PENDING_ACTION_LABELS[pa.action_type] ?? pa.action_type}
                  </span>
                  <span className="admin-rank-meta">
                    确认 {pa.confirmed} / 取消 {pa.cancelled} / 过期 {pa.expired}（确认率 {pct(pa.confirm_rate)}）
                  </span>
                </li>
              ))}
            </ul>
          )}
        </section>
      </div>
    </div>
  );
}
