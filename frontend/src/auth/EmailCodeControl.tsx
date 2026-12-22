import { useEffect, useRef, useState } from "react";
import { AuthApiError, requestEmailCode, type EmailAuthOptions, type EmailCodePurpose } from "../lib/authApi";

type Turnstile = {
  render: (element: HTMLElement, options: {
    sitekey: string;
    action: string;
    theme?: "light" | "dark" | "auto";
    callback: (token: string) => void;
    "expired-callback": () => void;
    "error-callback": () => void;
    "timeout-callback": () => void;
    size: "flexible" | "compact";
  }) => string;
  reset: (id: string) => void;
  remove: (id: string) => void;
};

const scripts = new Map<string, Promise<Turnstile>>();

function turnstile(): Turnstile | undefined {
  return (window as Window & { turnstile?: Turnstile }).turnstile;
}

function loadTurnstile(region: EmailAuthOptions["region"]): Promise<Turnstile> {
  const current = turnstile();
  if (current) return Promise.resolve(current);
  const host = region === "china" ? "challenges.cloudflare-cn.com" : "challenges.cloudflare.com";
  const url = `https://${host}/turnstile/v0/api.js?render=explicit`;
  const existing = scripts.get(url);
  if (existing) return existing;

  const promise = new Promise<Turnstile>((resolve, reject) => {
    const script = document.createElement("script");
    script.src = url;
    script.async = true;
    const timeout = window.setTimeout(failed, 12_000);
    function failed() {
      window.clearTimeout(timeout);
      script.remove();
      reject(new Error("无法加载人机校验，请重试。"));
    }
    script.addEventListener("error", failed, { once: true });
    script.addEventListener("load", () => {
      const api = turnstile();
      if (!api) {
        failed();
        return;
      }
      window.clearTimeout(timeout);
      resolve(api);
    }, { once: true });
    document.head.appendChild(script);
  });
  scripts.set(url, promise);
  void promise.catch(() => scripts.delete(url));
  return promise;
}

type Props = {
  options: EmailAuthOptions;
  purpose: EmailCodePurpose;
  email: string;
  code: string;
  onCodeChange: (code: string) => void;
  disabled?: boolean;
};

export default function EmailCodeControl({ options, purpose, email, code, onCodeChange, disabled = false }: Props) {
  const host = useRef<HTMLDivElement>(null);
  const widget = useRef<{ api: Turnstile; id: string } | null>(null);
  const sending = useRef<AbortController | null>(null);
  const [token, setToken] = useState<string | null>(null);
  const [widgetError, setWidgetError] = useState<string | null>(null);
  const [widgetAttempt, setWidgetAttempt] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [deadline, setDeadline] = useState(0);
  const [remaining, setRemaining] = useState(0);

  useEffect(() => () => sending.current?.abort(), []);

  useEffect(() => {
    let alive = true;
    setToken(null);
    setWidgetError(null);
    loadTurnstile(options.region).then((api) => {
      if (!alive || !host.current) return;
      const clear = () => { if (alive) setToken(null); };
      const failed = () => {
        clear();
        if (alive) setWidgetError("人机校验暂不可用，请重试。");
      };
      const id = api.render(host.current, {
        sitekey: options.siteKey,
        action: `email-${purpose}`,
        theme: "light",
        size: purpose === "bind" ? "compact" : "flexible",
        callback: (value) => { if (alive) { setToken(value); setWidgetError(null); } },
        "expired-callback": clear,
        "timeout-callback": failed,
        "error-callback": failed,
      });
      widget.current = { api, id };
    }).catch(() => {
      if (alive) setWidgetError("无法加载人机校验，请重试。");
    });
    return () => {
      alive = false;
      if (widget.current) widget.current.api.remove(widget.current.id);
      widget.current = null;
    };
  }, [options.region, options.siteKey, purpose, widgetAttempt]);

  useEffect(() => {
    if (!deadline) return;
    const timer = window.setInterval(() => {
      const seconds = Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
      setRemaining(seconds);
      if (!seconds) setDeadline(0);
    }, 1000);
    return () => window.clearInterval(timer);
  }, [deadline]);

  function startCooldown(seconds: number) {
    setRemaining(seconds);
    setDeadline(Date.now() + seconds * 1000);
  }

  async function sendCode() {
    if (!token || sending.current || remaining || disabled) return;
    setError(null);
    setMessage(null);
    const recipient = email.trim();
    if (!/^[^\s@]+@[^\s@]+$/.test(recipient)) {
      setError("请先输入有效邮箱地址。");
      return;
    }
    const controller = new AbortController();
    sending.current = controller;
    setBusy(true);
    try {
      const result = await requestEmailCode(recipient, purpose, token, controller.signal);
      if (controller.signal.aborted) return;
      setMessage(result);
      onCodeChange("");
      startCooldown(60);
    } catch (err: unknown) {
      if (controller.signal.aborted) return;
      setError(err instanceof Error ? err.message : "验证码请求失败，请稍后重试。");
      if (err instanceof AuthApiError && err.retryAfter) startCooldown(err.retryAfter);
    } finally {
      sending.current = null;
      if (!controller.signal.aborted) {
        setToken(null);
        if (widget.current) widget.current.api.reset(widget.current.id);
        setBusy(false);
      }
    }
  }

  return (
    <div className="space-y-2">
      <div
        className="min-h-[68px] rounded-lg border border-slate-200/80 bg-white/95 p-1"
        data-testid="turnstile-container"
      >
        <div ref={host} aria-label="人机校验" />
        {!token && !widgetError && (
          <p className="mt-1 px-1 text-xs text-slate-500">请先完成上方人机校验，通过后即可发送验证码。</p>
        )}
      </div>
      {widgetError && (
        <div className="text-sm text-rose-700" role="status">
          {widgetError}{" "}
          <button type="button" className="auth-switch" onClick={() => setWidgetAttempt((value) => value + 1)}>
            重新加载
          </button>
        </div>
      )}
      <label className="block text-sm text-slate-700">
        邮箱验证码
        <input
          className="field-control"
          value={code}
          onChange={(event) => onCodeChange(event.target.value)}
          autoComplete="one-time-code"
          inputMode="numeric"
          pattern="[0-9]{6}"
          maxLength={6}
          required
        />
      </label>
      <button type="button" className="quiet-button min-h-10" onClick={() => void sendCode()} disabled={disabled || busy || !token || remaining > 0}>
        {busy ? "正在发送…" : remaining > 0 ? `${remaining} 秒后可重发` : !token ? "完成校验后发送验证码" : "发送验证码"}
      </button>
      {message && <p className="text-sm text-slate-700" role="status">{message}</p>}
      {error && <p className="text-sm text-rose-700" role="alert">{error}</p>}
    </div>
  );
}
