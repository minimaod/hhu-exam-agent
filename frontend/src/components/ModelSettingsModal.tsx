/** 设置：模型服务（平台体验额度 / 个人 DeepSeek API）。 */

import { useEffect, useState, type FormEvent } from "react";
import {
  deletePersonalApiKey,
  fetchModelSettings,
  ModelSettingsApiError,
  savePersonalApiKey,
  updateBillingMode,
  type BillingMode,
  type ModelSettingsView,
} from "../lib/modelSettingsApi";

type ModelSettingsModalProps = {
  open: boolean;
  onClose: () => void;
  onChanged?: () => void;
};

export default function ModelSettingsModal({
  open,
  onClose,
  onChanged,
}: ModelSettingsModalProps) {
  const [settings, setSettings] = useState<ModelSettingsView | null>(null);
  const [loading, setLoading] = useState(false);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [apiKeyInput, setApiKeyInput] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    if (!open) {
      setApiKeyInput("");
      setError(null);
      setNotice(null);
      return;
    }
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    fetchModelSettings(controller.signal)
      .then((view) => {
        if (!controller.signal.aborted) {
          setSettings(view);
        }
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted) return;
        setError(err instanceof Error ? err.message : "读取模型服务配置失败。");
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [open]);

  if (!open) return null;

  const isBusy = busyAction !== null;
  const lockedByTurn = Boolean(settings?.active_turn);

  const handleModeChange = async (mode: BillingMode) => {
    if (!settings || settings.billing_mode === mode || isBusy) return;
    setBusyAction("mode");
    setError(null);
    setNotice(null);
    try {
      const updated = await updateBillingMode(mode);
      setSettings(updated);
      setNotice(
        mode === "personal"
          ? "已切换为个人 DeepSeek API 模式，后续模型调用将使用你的个人密钥。"
          : "已切换为平台体验额度模式。",
      );
      onChanged?.();
    } catch (err: unknown) {
      setError(err instanceof ModelSettingsApiError ? err.message : "切换模式失败，请稍后重试。");
    } finally {
      setBusyAction(null);
    }
  };

  const handleSaveKey = async (event: FormEvent) => {
    event.preventDefault();
    const raw = apiKeyInput.trim();
    if (!raw || isBusy) return;
    setBusyAction("save");
    setError(null);
    setNotice(null);
    try {
      const updated = await savePersonalApiKey(raw);
      setSettings(updated);
      setNotice(
        updated.billing_mode === "personal"
          ? "个人密钥已验证并更新。"
          : "个人密钥已验证并保存。如需使用请在上方手动选择「个人 API」。",
      );
      onChanged?.();
    } catch (err: unknown) {
      setError(err instanceof ModelSettingsApiError ? err.message : "验证并保存个人密钥失败，请重试。");
    } finally {
      setApiKeyInput("");
      setBusyAction(null);
    }
  };

  const handleDeleteKey = async () => {
    if (!settings || !settings.has_personal_key || isBusy) return;
    setBusyAction("delete");
    setError(null);
    setNotice(null);
    try {
      const updated = await deletePersonalApiKey();
      setSettings(updated);
      setApiKeyInput("");
      setNotice(
        updated.billing_mode === "personal"
          ? "已删除个人密钥。当前仍处于个人 API 模式，不会自动切回平台体验额度，请重新配置密钥或主动切换到平台模式。"
          : "已删除个人密钥。",
      );
      onChanged?.();
    } catch (err: unknown) {
      setError(err instanceof ModelSettingsApiError ? err.message : "删除个人密钥失败，请重试。");
    } finally {
      setBusyAction(null);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/45 p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="model-settings-title"
    >
      <div className="w-full max-w-lg rounded-xl border border-stone-200 bg-white p-5 shadow-xl">
        <header className="mb-4 flex items-center justify-between gap-3">
          <h2 id="model-settings-title" className="text-base font-semibold text-stone-900">
            模型服务设置
          </h2>
          <button type="button" className="quiet-button" onClick={onClose}>
            关闭
          </button>
        </header>

        {loading && !settings ? (
          <p className="py-6 text-center text-sm text-stone-500">正在读取配置…</p>
        ) : (
          <div className="space-y-4 text-sm text-stone-800">
            {lockedByTurn && (
              <p role="status" className="rounded-lg bg-amber-50 px-3 py-2 text-xs text-amber-800">
                当前有正在执行的模型任务，请等待完成后再切换模式、更换或删除密钥。
              </p>
            )}

            {settings && !settings.encryption_configured && (
              <p role="alert" className="rounded-lg bg-rose-50 px-3 py-2 text-xs text-rose-800">
                服务端尚未配置加密主密钥，暂时无法保存或启用个人 API；平台体验额度仍可正常使用。
              </p>
            )}

            <section className="space-y-2">
              <p className="text-xs font-medium text-stone-600">当前调用模式</p>
              <div className="grid grid-cols-2 gap-2" role="group" aria-label="模型调用模式">
                <button
                  type="button"
                  aria-pressed={settings?.billing_mode === "platform"}
                  disabled={isBusy || lockedByTurn}
                  onClick={() => void handleModeChange("platform")}
                  className={
                    settings?.billing_mode === "platform"
                      ? "primary-button justify-center"
                      : "quiet-button justify-center"
                  }
                >
                  平台体验额度
                </button>
                <button
                  type="button"
                  aria-pressed={settings?.billing_mode === "personal"}
                  disabled={
                    isBusy ||
                    lockedByTurn ||
                    !settings?.has_personal_key ||
                    !settings?.encryption_configured
                  }
                  onClick={() => void handleModeChange("personal")}
                  className={
                    settings?.billing_mode === "personal"
                      ? "primary-button justify-center"
                      : "quiet-button justify-center"
                  }
                >
                  个人 API
                </button>
              </div>
              {settings?.billing_mode === "personal" && !settings.has_personal_key && (
                <p role="alert" className="text-xs text-rose-700">
                  当前为个人 API 模式但未配置密钥，发送请求将被阻止且不会自动回退到平台体验额度。
                </p>
              )}
            </section>

            <section className="space-y-2 rounded-lg border border-stone-200 bg-stone-50/70 p-3">
              <div className="flex items-center justify-between gap-2">
                <span className="text-xs font-medium text-stone-700">个人 DeepSeek API Key</span>
                <span className="text-xs text-stone-500">
                  {settings?.has_personal_key ? `已配置（${settings.key_hint ?? "****"}）` : "未配置"}
                </span>
              </div>

              <form onSubmit={(e) => void handleSaveKey(e)} className="space-y-2">
                <label className="sr-only" htmlFor="personal-api-key-input">
                  个人 DeepSeek API Key
                </label>
                <input
                  id="personal-api-key-input"
                  type="password"
                  autoComplete="off"
                  spellCheck={false}
                  placeholder={
                    settings?.has_personal_key
                      ? "输入新的 DeepSeek API Key 以替换"
                      : "输入你的 DeepSeek API Key（sk-...）"
                  }
                  value={apiKeyInput}
                  onChange={(e) => setApiKeyInput(e.target.value)}
                  disabled={isBusy || lockedByTurn || !settings?.encryption_configured}
                  className="w-full rounded-lg border border-stone-300 bg-white px-3 py-2 text-sm text-stone-900 focus:border-stone-500 focus:outline-none"
                />
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <button
                      type="submit"
                      disabled={
                        isBusy ||
                        lockedByTurn ||
                        !apiKeyInput.trim() ||
                        !settings?.encryption_configured
                      }
                      className="primary-button"
                    >
                      {busyAction === "save"
                        ? "验证中…"
                        : settings?.has_personal_key
                          ? "验证并替换"
                          : "验证并保存"}
                    </button>
                    {settings?.has_personal_key && (
                      <button
                        type="button"
                        disabled={isBusy || lockedByTurn}
                        onClick={() => void handleDeleteKey()}
                        className="quiet-button text-rose-700"
                      >
                        {busyAction === "delete" ? "删除中…" : "删除密钥"}
                      </button>
                    )}
                  </div>
                </div>
              </form>
            </section>

            <section className="rounded-lg bg-stone-50 px-3 py-2.5 text-xs leading-5 text-stone-600">
              <p>· 密钥由本站加密代存并调用 DeepSeek，调用费用由你的个人账户承担。</p>
              <p>· 为防误触发异常扣费，个人 API 模式每日上限 300 次请求，密钥验证每日上限 10 次。</p>
              <p>
                · 个人密钥异常或删除后请求会直接停止，<strong>不会自动切回平台体验额度</strong>。
              </p>
            </section>

            {error && (
              <p role="alert" className="rounded-lg bg-rose-50 px-3 py-2 text-xs text-rose-700">
                {error}
              </p>
            )}
            {notice && (
              <p role="status" className="rounded-lg bg-emerald-50 px-3 py-2 text-xs text-emerald-800">
                {notice}
              </p>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
