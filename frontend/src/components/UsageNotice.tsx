import { useState } from "react";
import { ModelSettingsApiError, updateBillingMode } from "../lib/modelSettingsApi";
import {
  formatResetTime,
  quotaBlocksImages,
  quotaBlocksRequests,
  quotaReason,
  type UsageSnapshot,
} from "../lib/usageApi";

type UsageNoticeProps = {
  usage: UsageSnapshot | null;
  error?: string | null;
  placement?: "all" | "summary" | "warnings";
  onOpenModelSettings?: () => void;
  onUsageChanged?: () => void;
};

export default function UsageNotice({
  usage,
  error = null,
  placement = "all",
  onOpenModelSettings,
  onUsageChanged,
}: UsageNoticeProps) {
  const [switching, setSwitching] = useState(false);
  const [switchError, setSwitchError] = useState<string | null>(null);
  const showSummary = placement !== "warnings";
  const showWarnings = placement !== "summary";
  if (!usage) {
    return error && showWarnings ? <p role="status" className="quota-warning">{error}</p> : null;
  }

  const { requests } = usage;
  const isPersonal = usage.billing_mode === "personal";
  const hasPersonalKey = Boolean(usage.has_personal_key);
  const personal = usage.personal_requests;
  const blocked = quotaBlocksRequests(usage);
  const imageBlocked = quotaBlocksImages(usage);
  const reason = quotaReason(usage);
  const canDirectSwitch = isPersonal || hasPersonalKey;
  const showActionRow = canDirectSwitch
    ? Boolean(onUsageChanged || onOpenModelSettings)
    : Boolean(onOpenModelSettings);

  const handleQuickSwitch = async () => {
    if (!canDirectSwitch || !onUsageChanged) {
      onOpenModelSettings?.();
      return;
    }
    if (switching || usage.active_turn) return;
    setSwitching(true);
    setSwitchError(null);
    try {
      await updateBillingMode(isPersonal ? "platform" : "personal");
      onUsageChanged();
    } catch (err: unknown) {
      setSwitchError(err instanceof ModelSettingsApiError ? err.message : "切换模式失败，请稍后重试。");
    } finally {
      setSwitching(false);
    }
  };

  return (
    <>
      {showSummary && (
        <section className="quota-widget" aria-label="今日模型额度">
          <p className="quota-meta">
            <span>{isPersonal ? "个人 API" : "平台体验额度"}</span>
            {showActionRow && (
              <span className="inline-flex items-center gap-2">
                <button
                  type="button"
                  disabled={switching || (canDirectSwitch && Boolean(usage.active_turn))}
                  className="inline-flex min-h-9 min-w-9 items-center justify-center px-1.5 underline decoration-stone-400 underline-offset-2 hover:text-stone-900 disabled:opacity-50"
                  onClick={() => void handleQuickSwitch()}
                >
                  {switching ? "切换中…" : "切换"}
                </button>
                {canDirectSwitch && onOpenModelSettings && (
                  <button
                    type="button"
                    className="underline decoration-stone-400 underline-offset-2 hover:text-stone-900"
                    onClick={onOpenModelSettings}
                  >
                    密钥
                  </button>
                )}
              </span>
            )}
          </p>
          {isPersonal ? (
            <p className="quota-heading">
              <span>今日已调用</span>
              <strong>
                {!hasPersonalKey
                  ? "未配置密钥"
                  : `${personal?.used ?? 0} 次（非账单）`}
              </strong>
            </p>
          ) : (
            <>
              <p className="quota-heading">
                <span>{requests.limit === null ? "今日模型请求" : "今日剩余模型请求"}</span>
                <strong>{requests.limit === null ? "不限" : <>{requests.remaining} / {requests.limit}</>}</strong>
              </p>
              {requests.limit !== null && requests.remaining !== null && (
                <progress
                  className="quota-meter"
                  aria-label="剩余模型请求比例"
                  max={Math.max(requests.limit, 1)}
                  value={Math.max(0, requests.remaining)}
                  data-blocked={blocked}
                />
              )}
            </>
          )}
          {switchError && <p role="alert" className="quota-warning mt-1">{switchError}</p>}
        </section>
      )}
      {showWarnings && (
        <>
          {error && <p role="status" className="quota-warning">{error}</p>}
          {blocked && reason && (
            <p role="alert" className="quota-warning">
              {isPersonal && !hasPersonalKey ? (
                <>
                  {reason}。
                  {onOpenModelSettings && (
                    <>
                      {" "}
                      <button
                        type="button"
                        className="underline font-medium"
                        onClick={onOpenModelSettings}
                      >
                        打开模型服务设置
                      </button>
                    </>
                  )}
                </>
              ) : (
                <>
                  {reason}，北京时间 {formatResetTime(usage.reset_at)} 重置。查询目录、下载试卷、
                  浏览历史、错题本和学习记忆不受影响。
                  {!isPersonal && onOpenModelSettings && (
                    <>
                      {" "}
                      <button type="button" className="underline font-medium" onClick={onOpenModelSettings}>
                        配置个人 API
                      </button>
                    </>
                  )}
                </>
              )}
            </p>
          )}
          {!blocked && imageBlocked && (
            <p role="status" className="quota-warning">
              今天已上传 {usage.images.limit} 张图片，明天 00:00 重置；文字输入仍可用。
            </p>
          )}
        </>
      )}
    </>
  );
}
