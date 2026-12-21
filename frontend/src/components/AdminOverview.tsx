import { useCallback, useEffect, useState } from "react";
import {
  getAdminOverview,
  labelScenario,
  SUITE_LABELS,
  type AdminOverviewResponse,
  type AdminRangeDays,
  type DailyTrendPoint,
} from "../lib/adminApi";

type TrendMetricKey = "uv" | "downloads" | "registrations" | "ai_turns";

const TREND_OPTIONS: Array<{ key: TrendMetricKey; label: string; unit: string }> = [
  { key: "uv", label: "匿名访客 UV", unit: "个" },
  { key: "downloads", label: "试卷下载", unit: "次" },
  { key: "registrations", label: "新增注册", unit: "人" },
  { key: "ai_turns", label: "AI 对话轮次", unit: "轮" },
];

function formatPercent(value?: number | null): string {
  if (value == null || !Number.isFinite(value)) return "—";
  return `${(value * 100).toFixed(1)}%`;
}

function formatUptime(seconds: number): string {
  if (seconds < 60) return `${seconds} 秒`;
  const mins = Math.floor(seconds / 60);
  if (mins < 60) return `${mins} 分钟`;
  const hours = Math.floor(mins / 60);
  const remMins = mins % 60;
  if (hours < 24) return `${hours} 小时 ${remMins} 分`;
  const days = Math.floor(hours / 24);
  return `${days} 天 ${hours % 24} 小时`;
}

function formatShortTime(iso: string): string {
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

function formatCost(cost?: number | null): string {
  if (cost == null) return "未上报";
  if (cost < 0.01) return `¥${cost.toFixed(4)}`;
  return `¥${cost.toFixed(2)}`;
}

function SvgTrendChart({
  points,
  metric,
  unit,
}: {
  points: DailyTrendPoint[];
  metric: TrendMetricKey;
  unit: string;
}) {
  if (points.length === 0) {
    return <p className="admin-empty-hint">当前时间窗口暂无按日趋势记录。</p>;
  }

  const values = points.map((p) => p[metric]);
  const maxVal = Math.max(1, ...values);
  const totalVal = values.reduce((acc, v) => acc + v, 0);
  const width = 640;
  const height = 190;
  const padLeft = 38;
  const padRight = 18;
  const padTop = 18;
  const padBottom = 28;
  const plotW = width - padLeft - padRight;
  const plotH = height - padTop - padBottom;

  const coords = points.map((p, idx) => {
    const x =
      points.length === 1
        ? padLeft + plotW / 2
        : padLeft + (idx / (points.length - 1)) * plotW;
    const y = padTop + plotH - (p[metric] / maxVal) * plotH;
    return { x, y, date: p.date, value: p[metric] };
  });

  const linePoints = coords.map((c) => `${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(" ");
  const areaPath =
    coords.length > 0
      ? `M ${coords[0].x.toFixed(1)} ${(padTop + plotH).toFixed(1)} ` +
        coords.map((c) => `L ${c.x.toFixed(1)} ${c.y.toFixed(1)}`).join(" ") +
        ` L ${coords[coords.length - 1].x.toFixed(1)} ${(padTop + plotH).toFixed(1)} Z`
      : "";

  const labelStep = Math.max(1, Math.ceil(coords.length / 6));

  const yRatios = maxVal <= 1 ? [0, 1] : [0, 0.5, 1];

  return (
    <div className="admin-svg-wrap">
      <div className="admin-chart-meta">
        <span>窗口合计：<strong>{totalVal}</strong> {unit}</span>
        <span>单日峰值：<strong>{Math.max(...values)}</strong> {unit}</span>
      </div>
      <svg
        viewBox={`0 0 ${width} ${height}`}
        className="admin-trend-svg"
        role="img"
        aria-label="每日趋势折线图"
      >
        {yRatios.map((ratio) => {
          const y = padTop + plotH * (1 - ratio);
          const tick = Math.round(maxVal * ratio);
          return (
            <g key={ratio}>
              <line
                x1={padLeft}
                y1={y}
                x2={width - padRight}
                y2={y}
                className="admin-svg-grid"
              />
              <text x={padLeft - 6} y={y + 4} textAnchor="end" className="admin-svg-axis">
                {tick}
              </text>
            </g>
          );
        })}
        {areaPath && <path d={areaPath} className="admin-svg-area" />}
        {coords.length > 1 && (
          <polyline fill="none" points={linePoints} className="admin-svg-line" />
        )}
        {coords.map((c, idx) => (
          <g key={c.date}>
            <circle cx={c.x} cy={c.y} r={coords.length <= 14 ? 3.5 : 2.5} className="admin-svg-dot">
              <title>{`${c.date}：${c.value} ${unit}`}</title>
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

type Props = {
  days: AdminRangeDays;
  refreshSeq: number;
  onOpenEvalCenter: () => void;
  onOpenDiagnostics: (filter?: {
    badCaseOnly?: boolean;
    focusTarget?: { conversationId: string; requestId: string };
  }) => void;
};

export default function AdminOverview({
  days,
  refreshSeq,
  onOpenEvalCenter,
  onOpenDiagnostics,
}: Props) {
  const [data, setData] = useState<AdminOverviewResponse | null>(null);
  const [metric, setMetric] = useState<TrendMetricKey>("uv");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await getAdminOverview(days);
      setData(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载运营总览失败，请稍后重试。");
    } finally {
      setLoading(false);
    }
  }, [days]);

  useEffect(() => {
    void load();
  }, [load, refreshSeq]);

  if (loading && !data) {
    return <p className="admin-empty-hint" role="status">正在加载运营总览…</p>;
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

  const { summary, agent_health_brief: brief } = data;
  const quotaPct =
    summary.quota_today.site_limit > 0
      ? Math.min(100, Math.round((summary.quota_today.site_used / summary.quota_today.site_limit) * 100))
      : 0;
  const maxFunnel = Math.max(1, ...data.funnel.map((f) => f.count));
  const activeTrend = TREND_OPTIONS.find((item) => item.key === metric) ?? TREND_OPTIONS[0];

  return (
    <div className="admin-section-stack" data-testid="admin-overview">
      {error && (
        <div role="alert" className="admin-alert">
          <span>{error}</span>
        </div>
      )}

      {!data.analytics_since && (
        <div className="admin-note-banner" role="status">
          匿名访客埋点库刚启用、暂无埋点样本；下方注册用户、AI 对话、全站额度与 Agent 质量均为业务库真实历史统计。
        </div>
      )}

      {/* 6 张核心增长指标卡 */}
      <section className="admin-kpi-grid" aria-label="核心运营指标">
        <article className="admin-kpi-card">
          <p className="admin-kpi-label">匿名访客（UV）</p>
          <p className="admin-kpi-value">{summary.visitor_uv}</p>
          <p className="admin-kpi-sub">
            {data.analytics_since ? `埋点始于 ${data.analytics_since}` : "等待首批访客进入"}
          </p>
        </article>
        <article className="admin-kpi-card">
          <p className="admin-kpi-label">查卷访客（UV）</p>
          <p className="admin-kpi-value">{summary.papers_uv}</p>
          <p className="admin-kpi-sub">进入、搜索或下载试卷库</p>
        </article>
        <article className="admin-kpi-card">
          <p className="admin-kpi-label">试卷下载（服务端附件）</p>
          <p className="admin-kpi-value">
            {summary.download_count} <span className="admin-kpi-unit">次</span>
          </p>
          <p className="admin-kpi-sub">
            去重浏览器 {summary.download_uv} 个
            {summary.preview_count > 0 ? ` · 另含预览 ${summary.preview_count} 次` : ""}
          </p>
        </article>
        <article className="admin-kpi-card">
          <p className="admin-kpi-label">注册用户（新增 / 累计）</p>
          <p className="admin-kpi-value">
            +{summary.registered_new} <span className="admin-kpi-unit">/ {summary.registered_total}</span>
          </p>
          <p className="admin-kpi-sub">
            公开注册 {summary.registered_standard_total} · 特邀 {summary.registered_invited_total}
          </p>
        </article>
        <article className="admin-kpi-card">
          <p className="admin-kpi-label">AI 对话（活跃人 / 轮次）</p>
          <p className="admin-kpi-value">
            {summary.ai_active_users} <span className="admin-kpi-unit">人 · {summary.ai_turns_total} 轮</span>
          </p>
          <p className="admin-kpi-sub">
            成功 {summary.ai_turns_completed} · 失败/中断 {summary.ai_turns_failed}
          </p>
        </article>
        <article className="admin-kpi-card">
          <p className="admin-kpi-label">今日全站共享额度</p>
          <p className="admin-kpi-value">
            {summary.quota_today.site_used}{" "}
            <span className="admin-kpi-unit">/ {summary.quota_today.site_limit}</span>
          </p>
          <div className="admin-progress-track" aria-label={`全站额度已使用 ${quotaPct}%`}>
            <div className="admin-progress-fill" style={{ width: `${quotaPct}%` }} />
          </div>
          <p className="admin-kpi-sub">
            个人 API {summary.quota_today.personal_used} 次 · 管理员豁免 {summary.quota_today.admin_exempt_used} 次
          </p>
        </article>
      </section>

      {/* Agent 质量与评测健康速览（运营 ↔ 评测桥接） */}
      <section className="admin-panel admin-bridge-panel" aria-label="Agent 质量与评测健康速览">
        <div className="admin-panel-head">
          <div>
            <h3>Agent 质量与评测健康速览</h3>
            <p className="admin-panel-sub">
              直接联动线上 Trace 质量与离线回归状态；点击右侧按钮查看完整评测大盘或排查单轮。
            </p>
          </div>
          <div className="admin-panel-actions">
            <button type="button" className="primary-button" onClick={onOpenEvalCenter}>
              打开 Agent 评测中心
            </button>
            <button
              type="button"
              className="quiet-button"
              onClick={() => onOpenDiagnostics({ badCaseOnly: true })}
            >
              查看 Bad Case（{brief.bad_cases_total}）
            </button>
          </div>
        </div>
        <div className="admin-bridge-grid">
          <div className="admin-bridge-item">
            <span className="admin-bridge-label">线上成功率</span>
            <strong>{formatPercent(brief.success_rate)}</strong>
            <span className="admin-bridge-hint">{brief.total_turns} 轮追踪</span>
          </div>
          <div className="admin-bridge-item">
            <span className="admin-bridge-label">P50 首字延迟</span>
            <strong>{brief.p50_first_delta_ms != null ? `${brief.p50_first_delta_ms} ms` : "—"}</strong>
            <span className="admin-bridge-hint">浏览器首字渲染中位数</span>
          </div>
          <div className="admin-bridge-item">
            <span className="admin-bridge-label">前缀缓存命中率</span>
            <strong>{formatPercent(brief.cache_hit_rate)}</strong>
            <span className="admin-bridge-hint">未上报与 0 严格区分</span>
          </div>
          <div className="admin-bridge-item">
            <span className="admin-bridge-label">窗口参考估算费用</span>
            <strong>{formatCost(brief.estimated_cost_cny)}</strong>
            <span className="admin-bridge-hint">按公开单价估算</span>
          </div>
          <div className="admin-bridge-item">
            <span className="admin-bridge-label">最近一次离线评测</span>
            <strong>
              {brief.latest_eval_total != null
                ? `${brief.latest_eval_passed}/${brief.latest_eval_total}`
                : "尚未运行"}
            </strong>
            <span className="admin-bridge-hint">
              {brief.latest_eval_suite
                ? SUITE_LABELS[brief.latest_eval_suite] ?? brief.latest_eval_suite
                : "可在评测中心一键跑 0 付费回归"}
            </span>
          </div>
        </div>
      </section>

      {/* 转化漏斗 + ?from= 入口归因 */}
      <div className="admin-two-col">
        <section className="admin-panel" aria-label="全链路转化漏斗">
          <div className="admin-panel-head">
            <div>
              <h3>转化漏斗</h3>
              <p className="admin-panel-sub">{data.uv_definition}</p>
            </div>
          </div>
          <ol className="admin-funnel-list">
            {data.funnel.map((step, index) => {
              const barPct =
                step.conversion_from_prev != null
                  ? Math.min(100, Math.max(0, Math.round(step.conversion_from_prev * 100)))
                  : index === 0
                    ? step.count > 0
                      ? 100
                      : 0
                    : step.count > 0
                      ? Math.max(4, Math.round((step.count / maxFunnel) * 100))
                      : 0;
              return (
                <li key={step.key} className="admin-funnel-row">
                  <div className="admin-funnel-top">
                    <span className="admin-funnel-label">{step.label}</span>
                    <span className="admin-funnel-nums">
                      <strong>{step.count}</strong> {step.unit}
                      {step.conversion_from_prev != null && (
                        <span className="admin-pill-muted">
                          转化 {formatPercent(step.conversion_from_prev)}
                        </span>
                      )}
                    </span>
                  </div>
                  <div className="admin-bar-track">
                    <div className="admin-bar-fill" style={{ width: `${barPct}%` }} />
                  </div>
                  {step.note && <p className="admin-funnel-note">{step.note}</p>}
                </li>
              );
            })}
          </ol>
        </section>

        <section className="admin-panel" aria-label="认证引导入口分布">
          <div className="admin-panel-head">
            <div>
              <h3>注册/登录引导入口分布（?from=）</h3>
              <p className="admin-panel-sub">对比封面、试卷库、下载后与搜空态各触点的拉新效果。</p>
            </div>
          </div>
          {data.from_sources.length === 0 ? (
            <p className="admin-empty-hint">窗口内暂无入口来源点击记录。</p>
          ) : (
            <ul className="admin-rank-list">
              {data.from_sources.map((item) => (
                <li key={item.source} className="admin-rank-row">
                  <span className="admin-rank-name">{item.label}</span>
                  <span className="admin-rank-meta">
                    <strong>{item.clicks}</strong> 次 · {item.uv} 浏览器
                    {item.registrations ? ` · 注册 ${item.registrations} 人` : ""}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </section>
      </div>

      {/* 每日趋势图 */}
      <section className="admin-panel" aria-label="每日增长趋势">
        <div className="admin-panel-head">
          <div>
            <h3>每日趋势</h3>
            <p className="admin-panel-sub">按北京时间自然日对齐展示核心运营曲线。</p>
          </div>
          <div className="admin-chip-group" role="group" aria-label="切换趋势指标">
            {TREND_OPTIONS.map((opt) => (
              <button
                key={opt.key}
                type="button"
                className={metric === opt.key ? "admin-chip is-active" : "admin-chip"}
                onClick={() => setMetric(opt.key)}
              >
                {opt.label}
              </button>
            ))}
          </div>
        </div>
        <SvgTrendChart points={data.daily_trend} metric={metric} unit={activeTrend.unit} />
      </section>

      {/* 热门下载 & 搜空缺口双榜 */}
      <div className="admin-two-col">
        <section className="admin-panel" aria-label="热门下载课程">
          <div className="admin-panel-head">
            <h3>热门下载课程 Top 10</h3>
          </div>
          {data.top_downloaded_courses.length === 0 ? (
            <p className="admin-empty-hint">窗口内暂无服务端确认下载记录。</p>
          ) : (
            <ol className="admin-rank-list">
              {data.top_downloaded_courses.map((item, index) => (
                <li key={item.course} className="admin-rank-row">
                  <span className="admin-rank-name">
                    <span className="admin-rank-idx">{index + 1}</span>
                    {item.course}
                  </span>
                  <span className="admin-rank-meta">
                    <strong>{item.downloads}</strong> 次 · {item.uv} 浏览器
                  </span>
                </li>
              ))}
            </ol>
          )}
        </section>

        <section className="admin-panel" aria-label="高频搜空词">
          <div className="admin-panel-head">
            <div>
              <h3>高频搜空词 Top 10</h3>
              <p className="admin-panel-sub">已自动过滤隐私内容，用于优先扩充试卷或别名映射。</p>
            </div>
          </div>
          {data.top_zero_hit_queries.length === 0 ? (
            <p className="admin-empty-hint">窗口内暂无有效搜空词记录。</p>
          ) : (
            <ol className="admin-rank-list">
              {data.top_zero_hit_queries.map((item, index) => (
                <li key={item.query} className="admin-rank-row">
                  <span className="admin-rank-name">
                    <span className="admin-rank-idx">{index + 1}</span>
                    {item.query}
                  </span>
                  <span className="admin-rank-meta">
                    <strong>{item.searches}</strong> 次 · {item.uv} 浏览器
                  </span>
                </li>
              ))}
            </ol>
          )}
        </section>
      </div>

      {/* 客户端分布 + 服务器健康 + 讲义产物 */}
      <div className="admin-two-col">
        <section className="admin-panel" aria-label="客户端分布">
          <div className="admin-panel-head">
            <h3>客户端分布</h3>
          </div>
          {data.client_breakdown.length === 0 ? (
            <p className="admin-empty-hint">窗口内暂无客户端分布样本。</p>
          ) : (
            <ul className="admin-funnel-list">
              {data.client_breakdown.map((item) => (
                <li key={item.client_type} className="admin-funnel-row">
                  <div className="admin-funnel-top">
                    <span>{item.label}</span>
                    <span>
                      <strong>{item.uv}</strong> ({formatPercent(item.share)})
                    </span>
                  </div>
                  <div className="admin-bar-track">
                    <div
                      className="admin-bar-fill"
                      style={{ width: `${Math.max(4, Math.round(item.share * 100))}%` }}
                    />
                  </div>
                </li>
              ))}
            </ul>
          )}
        </section>

        <section className="admin-panel" aria-label="服务健康与资料概况">
          <div className="admin-panel-head">
            <h3>服务健康与资料统计</h3>
          </div>
          <dl className="admin-kv-grid">
            <div>
              <dt>磁盘使用率</dt>
              <dd>
                {data.system_health.disk_used_pct != null
                  ? `${data.system_health.disk_used_pct}%（余 ${data.system_health.disk_free_gb ?? "—"} GB）`
                  : "暂不可用"}
              </dd>
            </div>
            <div>
              <dt>内存使用率</dt>
              <dd>
                {data.system_health.mem_used_pct != null
                  ? `${data.system_health.mem_used_pct}%（可用 ${data.system_health.mem_available_mb ?? "—"} MB）`
                  : "暂不可用"}
              </dd>
            </div>
            <div>
              <dt>服务持续运行</dt>
              <dd>{formatUptime(data.system_health.uptime_seconds)}</dd>
            </div>
            <div>
              <dt>数据库体积</dt>
              <dd>
                业务库 {data.system_health.study_db_size_mb ?? "—"} MB · 统计库{" "}
                {data.system_health.analytics_db_size_mb ?? 0} MB
              </dd>
            </div>
            <div>
              <dt>个人课件 PDF</dt>
              <dd>
                新增 {summary.materials_uploaded_new} / 累计 {summary.materials_uploaded_total} 份
              </dd>
            </div>
            <div>
              <dt>就绪复习产物</dt>
              <dd>{summary.artifacts_ready_total} 份</dd>
            </div>
          </dl>
        </section>
      </div>

      {/* 最近 10 条脱敏提问 */}
      <section className="admin-panel" aria-label="最近脱敏提问">
        <div className="admin-panel-head">
          <div>
            <h3>最近 10 条脱敏提问</h3>
            <p className="admin-panel-sub">已隐藏用户名、邮箱、手机号、密钥及多行私有材料片段；含 Trace 记录的条目可直达单轮诊断。</p>
          </div>
        </div>
        {data.recent_queries.length === 0 ? (
          <p className="admin-empty-hint">暂无学生提问记录。</p>
        ) : (
          <ul className="admin-recent-list">
            {data.recent_queries.map((item, idx) => (
              <li key={`${item.request_id ?? idx}`} className="admin-recent-row">
                <div className="admin-recent-meta">
                  <span className="admin-badge-code">{item.user_code}</span>
                  <span className="admin-pill-muted">{item.account_tier}</span>
                  {item.scenario_tag && (
                    <span className="admin-pill-muted">{labelScenario(item.scenario_tag)}</span>
                  )}
                  <span className={item.status === "completed" ? "admin-status-ok" : "admin-status-warn"}>
                    {item.status === "completed" ? "完成" : item.status === "failed" ? "失败" : "中断"}
                  </span>
                  <span className="admin-recent-time">{formatShortTime(item.created_at)}</span>
                </div>
                <div className="admin-recent-body">
                  <p className="admin-recent-text">{item.query_excerpt}</p>
                  {item.has_trace && item.conversation_id && item.request_id && (
                    <button
                      type="button"
                      className="quiet-button admin-mini-btn"
                      onClick={() =>
                        onOpenDiagnostics({
                          focusTarget: {
                            conversationId: item.conversation_id!,
                            requestId: item.request_id!,
                          },
                        })
                      }
                    >
                      查看诊断
                    </button>
                  )}
                </div>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}
