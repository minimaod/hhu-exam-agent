import { useCallback, useEffect, useState } from "react";
import {
  getAdminOverview,
  SUITE_LABELS,
  type AdminOverviewResponse,
  type AdminRangeDays,
  type DailyTrendPoint,
  type FunnelStep,
} from "../lib/adminApi";

type TrendMetricKey = "uv" | "downloads" | "registrations" | "ai_turns";

const TREND_OPTIONS: Array<{ key: TrendMetricKey; label: string; unit: string }> = [
  { key: "uv", label: "访问人数 UV", unit: "个" },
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

function SvgTrendChart({
  points,
  metric,
  unit,
  dedupTotal,
}: {
  points: DailyTrendPoint[];
  metric: TrendMetricKey;
  unit: string;
  dedupTotal?: number;
}) {
  if (points.length === 0) {
    return <p className="admin-empty-hint">当前时间窗口暂无按日趋势记录。</p>;
  }

  const values = points.map((p) => p[metric]);
  const maxVal = Math.max(1, ...values);
  const sumVal = values.reduce((acc, v) => acc + v, 0);
  const peakVal = Math.max(...values);
  const avgVal = (sumVal / values.length).toFixed(1);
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
        {metric === "uv" ? (
          <>
            <span>窗口去重总计：<strong>{dedupTotal ?? 0}</strong> {unit}</span>
            <span>日均：<strong>{avgVal}</strong> {unit}</span>
            <span>单日峰值：<strong>{peakVal}</strong> {unit}</span>
          </>
        ) : (
          <>
            <span>窗口合计：<strong>{sumVal}</strong> {unit}</span>
            <span>单日峰值：<strong>{peakVal}</strong> {unit}</span>
          </>
        )}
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

function FunnelSegmentList({ steps }: { steps: FunnelStep[] }) {
  if (steps.length === 0) {
    return <p className="admin-empty-hint">暂无漏斗样本。</p>;
  }
  const baseCount = Math.max(1, steps[0].count);
  return (
    <ol className="admin-funnel-list">
      {steps.map((step, index) => {
        const barPct =
          step.conversion_from_prev != null
            ? Math.min(100, Math.max(0, Math.round(step.conversion_from_prev * 100)))
            : index === 0
              ? step.count > 0
                ? 100
                : 0
              : step.count > 0
                ? Math.max(4, Math.round((step.count / baseCount) * 100))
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
  const dpUv = summary.download_and_preview_uv ?? summary.download_uv;
  const dpCount = summary.download_and_preview_count ?? summary.download_count + summary.preview_count;
  const featureUsage = summary.feature_usage;
  const featureActiveUsers = featureUsage?.active_users ?? summary.ai_active_users;
  const featureItems = featureUsage?.items ?? [];
  const maxFeatureUsers = Math.max(1, ...featureItems.map((i) => i.users));

  const visitorSteps = data.funnel.filter((s) => (s.segment ?? "visitor") === "visitor");
  const activationSteps = data.funnel.filter((s) => s.segment === "activation");

  const quotaPct =
    summary.quota_today.site_limit > 0
      ? Math.min(100, Math.round((summary.quota_today.site_used / summary.quota_today.site_limit) * 100))
      : 0;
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
          匿名访客统计刚启用、暂无前端访问样本；下方注册账号、核心功能使用、全站额度与 Agent 质量均为业务库真实记录。
        </div>
      )}

      {/* 顶部 4 张核心指标大卡（统一当前窗口口径） */}
      <section className="admin-kpi-grid admin-kpi-grid--4" aria-label="核心运营指标">
        <article className="admin-kpi-card">
          <div className="admin-kpi-head">
            <p className="admin-kpi-label">网站访问人数（UV）</p>
            <span className="admin-scope-tag">当前窗口</span>
          </div>
          <p className="admin-kpi-value">
            {summary.visitor_uv} <span className="admin-kpi-unit">个浏览器</span>
          </p>
          <p className="admin-kpi-sub">
            窗口内去重浏览器 · 逛过试卷库 {summary.papers_uv} 个
          </p>
        </article>

        <article className="admin-kpi-card">
          <div className="admin-kpi-head">
            <p className="admin-kpi-label">试卷下载人数与次数</p>
            <span className="admin-scope-tag">当前窗口</span>
          </div>
          <p className="admin-kpi-value">
            {dpUv} <span className="admin-kpi-unit">人 · {dpCount} 次</span>
          </p>
          <p className="admin-kpi-sub">
            直接下载 {summary.download_count} 次 · 内置预览 {summary.preview_count} 次
          </p>
        </article>

        <article className="admin-kpi-card">
          <div className="admin-kpi-head">
            <p className="admin-kpi-label">注册人数</p>
            <span className="admin-scope-tag">当前窗口</span>
          </div>
          <p className="admin-kpi-value">
            +{summary.registered_new} <span className="admin-kpi-unit">/ 累计 {summary.registered_total}</span>
          </p>
          <p className="admin-kpi-sub">
            公开注册 {summary.registered_standard_new} · 特邀 {summary.registered_invited_new}（窗口新增）
          </p>
        </article>

        <article className="admin-kpi-card">
          <div className="admin-kpi-head">
            <p className="admin-kpi-label">站内核心功能使用人数</p>
            <span className="admin-scope-tag">当前窗口</span>
          </div>
          <p className="admin-kpi-value">
            {featureActiveUsers} <span className="admin-kpi-unit">人</span>
          </p>
          <p className="admin-kpi-sub">
            窗口内使用任一核心功能的去重账号
          </p>
        </article>
      </section>

      {/* 站内功能使用分布卡片 */}
      <section className="admin-panel" aria-label="站内功能使用分布">
        <div className="admin-panel-head">
          <div>
            <h3>站内核心功能使用分布</h3>
            <p className="admin-panel-sub">
              按窗口内实际使用记录统计四项核心能力的使用人数与操作规模，总计去重 {featureActiveUsers} 人。
            </p>
          </div>
        </div>
        {featureItems.length === 0 ? (
          <p className="admin-empty-hint">当前窗口暂无站内功能使用记录。</p>
        ) : (
          <div className="admin-feature-grid">
            {featureItems.map((item) => {
              const barPct = item.users > 0 ? Math.max(6, Math.round((item.users / maxFeatureUsers) * 100)) : 0;
              return (
                <div key={item.key} className="admin-feature-card">
                  <div className="admin-feature-top">
                    <span className="admin-feature-label">{item.label}</span>
                    <span className="admin-feature-nums">
                      <strong>{item.users}</strong> 人 · {item.actions} {item.action_unit}
                    </span>
                  </div>
                  <div className="admin-bar-track">
                    <div className="admin-bar-fill" style={{ width: `${barPct}%` }} />
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </section>

      {/* 两段式转化漏斗 */}
      <section className="admin-panel" aria-label="两段式转化漏斗">
        <div className="admin-panel-head">
          <div>
            <h3>转化漏斗</h3>
            <p className="admin-panel-sub">{data.uv_definition}</p>
          </div>
        </div>
        <div className="admin-two-col">
          <div className="admin-funnel-segment">
            <h4 className="admin-sub-heading">访客查卷转化（按浏览器）</h4>
            <FunnelSegmentList steps={visitorSteps} />
          </div>
          <div className="admin-funnel-segment">
            <h4 className="admin-sub-heading">新注册激活转化（按同批账号）</h4>
            {activationSteps.length > 0 ? (
              <FunnelSegmentList steps={activationSteps} />
            ) : (
              <p className="admin-empty-hint">当前窗口暂无新注册激活队列数据。</p>
            )}
          </div>
        </div>
      </section>

      {/* 每日趋势图 */}
      <section className="admin-panel" aria-label="每日增长趋势">
        <div className="admin-panel-head">
          <div>
            <h3>每日趋势</h3>
            <p className="admin-panel-sub">
              按北京时间自然日对齐展示核心运营曲线。{data.trend_note ? `（${data.trend_note}）` : ""}
            </p>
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
        <SvgTrendChart
          points={data.daily_trend}
          metric={metric}
          unit={activeTrend.unit}
          dedupTotal={summary.visitor_uv}
        />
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

      {/* 注册/登录引导入口分布 + 客户端分布 */}
      <div className="admin-two-col">
        <section className="admin-panel" aria-label="认证引导入口分布">
          <div className="admin-panel-head">
            <div>
              <h3>注册/登录引导入口分布</h3>
              <p className="admin-panel-sub">对比封面、试卷库、下载后与搜空态各触点的拉新转化效果。</p>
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
      </div>

      {/* 底部紧凑实时状态栏 */}
      <section className="admin-live-bar" aria-label="实时状态与评测入口">
        <div className="admin-live-cell">
          <div className="admin-live-head">
            <span className="admin-live-title">今日全站共享额度</span>
            <span className="admin-scope-tag admin-scope-tag--live">今日实时</span>
          </div>
          <p className="admin-live-value">
            {summary.quota_today.site_used}{" "}
            <span className="admin-kpi-unit">/ {summary.quota_today.site_limit}</span>
          </p>
          <div className="admin-progress-track" aria-label={`全站额度已使用 ${quotaPct}%`}>
            <div className="admin-progress-fill" style={{ width: `${quotaPct}%` }} />
          </div>
          <p className="admin-live-sub">
            个人密钥 {summary.quota_today.personal_used} 次 · 管理员豁免 {summary.quota_today.admin_exempt_used} 次
          </p>
        </div>

        <div className="admin-live-cell">
          <div className="admin-live-head">
            <span className="admin-live-title">服务运行状态</span>
            <span className="admin-scope-tag admin-scope-tag--live">实时快照</span>
          </div>
          <div className="admin-live-kv">
            <span>磁盘：{data.system_health.disk_used_pct != null ? `${data.system_health.disk_used_pct}%（余 ${data.system_health.disk_free_gb ?? "—"} GB）` : "—"}</span>
            <span>内存：{data.system_health.mem_used_pct != null ? `${data.system_health.mem_used_pct}%（余 ${data.system_health.mem_available_mb ?? "—"} MB）` : "—"}</span>
            <span>持续运行：{formatUptime(data.system_health.uptime_seconds)}</span>
            <span>课件/产物：{summary.materials_uploaded_total} 份 / {summary.artifacts_ready_total} 份</span>
          </div>
        </div>

        <div className="admin-live-cell admin-live-cell--actions">
          <div className="admin-live-head">
            <span className="admin-live-title">Agent 质量速览</span>
            <span className="admin-scope-tag">当前窗口</span>
          </div>
          <p className="admin-live-sub">
            成功率 <strong>{formatPercent(brief.success_rate)}</strong> · 首字中位{" "}
            <strong>{brief.p50_first_delta_ms != null ? `${brief.p50_first_delta_ms} ms` : "—"}</strong> · 缓存命中{" "}
            <strong>{formatPercent(brief.cache_hit_rate)}</strong>
          </p>
          <p className="admin-live-sub">
            最近回归：
            {brief.latest_eval_total != null
              ? `${brief.latest_eval_passed}/${brief.latest_eval_total}（${brief.latest_eval_suite ? SUITE_LABELS[brief.latest_eval_suite] ?? "黄金集" : "核心集"}）`
              : "尚未运行"}
          </p>
          <div className="admin-panel-actions">
            <button type="button" className="primary-button admin-mini-btn" onClick={onOpenEvalCenter}>
              打开评测中心
            </button>
            <button
              type="button"
              className="quiet-button admin-mini-btn"
              onClick={() => onOpenDiagnostics({ badCaseOnly: true })}
            >
              Bad Case（{brief.bad_cases_total}）
            </button>
          </div>
        </div>
      </section>
    </div>
  );
}
