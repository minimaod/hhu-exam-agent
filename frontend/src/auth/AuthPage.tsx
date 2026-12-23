/** 登录、注册和密码重置的公共入口。 */

import { useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import hhuEmblem from "../assets/hhu-emblem.png";
import { resetPassword } from "../lib/authApi";
import { trackEvent } from "../lib/analytics";
import { readAuthSourceFromLocation, type AuthEntrySource } from "../lib/conversion";
import { useAuth } from "./AuthContext";
import CoverAskPreview from "./CoverAskPreview";
import EmailCodeControl from "./EmailCodeControl";

export type AuthMode = "login" | "register" | "reset-password";

type Props = {
  mode: AuthMode;
  onSwitch: (mode: AuthMode) => void;
  onEnterAuth?: (mode: AuthMode, source: AuthEntrySource, promptText?: string) => void;
  onSuccess?: () => void;
  onGuest?: () => void;
  startWithCover?: boolean;
  reason?: string;
  targetHint?: "materials" | "conversations" | null;
  pendingPrompt?: string | null;
  onClearPendingPrompt?: () => void;
  footer?: ReactNode;
};

export default function AuthPage({
  mode,
  onSwitch,
  onEnterAuth,
  onSuccess,
  onGuest,
  startWithCover = false,
  reason,
  targetHint = null,
  pendingPrompt = null,
  onClearPendingPrompt,
  footer,
}: Props) {
  const { emailAuth, login, register, registerEmail } = useAuth();
  const [showingCover, setShowingCover] = useState(startWithCover);
  const authOpenTrackedRef = useRef(false);
  const authHeading = useRef<HTMLHeadingElement>(null);
  const focusForm = useRef(Boolean(onGuest && !startWithCover));
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [inviteCode, setInviteCode] = useState("");
  const [useInvite, setUseInvite] = useState(false);
  const [email, setEmail] = useState("");
  const [code, setCode] = useState("");
  const [confirm, setConfirm] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<string | null>(null);

  const isRegister = mode === "register";
  const isReset = mode === "reset-password";
  const inviteRegistration = isRegister && (useInvite || !emailAuth);
  const emailRegistration = isRegister && !inviteRegistration;
  const emailPurpose = isReset ? "reset" : "register";
  const usesEmailCode = Boolean(emailAuth && (emailRegistration || isReset));
  const canSubmit = !isReset || Boolean(emailAuth);
  const PosterTitle = showingCover ? "h1" : "p";
  const title = isReset ? "找回密码" : isRegister
    ? inviteRegistration ? "用邀请码注册" : "用邮箱注册"
    : "登录学习工作区";

  const standardDailyLimit = emailAuth?.standardDailyLimit ?? null;
  const freeQuotaCopy = standardDailyLimit && standardDailyLimit > 0
    ? `公开邮箱免费注册，每天赠送 ${standardDailyLimit} 次免费站内 AI 请求体验`
    : "公开邮箱免费注册，每日赠送免费站内 AI 体验额度";

  function enterAuth(nextMode: AuthMode, source: AuthEntrySource, promptText?: string) {
    focusForm.current = true;
    setShowingCover(false);
    if (onEnterAuth) {
      onEnterAuth(nextMode, source, promptText);
    } else if (nextMode !== mode) {
      onSwitch(nextMode);
    }
  }

  useEffect(() => {
    if (!showingCover && focusForm.current) {
      focusForm.current = false;
      authHeading.current?.focus();
    }
  }, [showingCover]);

  useEffect(() => {
    if (!showingCover && (mode === "login" || mode === "register") && !authOpenTrackedRef.current) {
      authOpenTrackedRef.current = true;
      trackEvent("auth_open", { fromSource: readAuthSourceFromLocation() });
    }
  }, [showingCover, mode]);

  useEffect(() => {
    setPassword("");
    setConfirm("");
    setCode("");
    setError(null);
    setUseInvite(false);
  }, [mode]);

  function switchMode(next: AuthMode) {
    setStatus(null);
    onSwitch(next);
  }

  function switchRegistration() {
    setUseInvite(!useInvite);
    setCode("");
    setError(null);
  }

  async function handleSubmit(event: FormEvent) {
    event.preventDefault();
    if (!canSubmit || submitting) return;
    setError(null);
    setStatus(null);
    if (mode !== "login" && password !== confirm) {
      setError("两次输入的密码不一致。");
      return;
    }
    setSubmitting(true);
    try {
      if (isReset) {
        await resetPassword(email.trim(), password, code);
        setUsername(email.trim());
        setPassword("");
        setConfirm("");
        setCode("");
        setStatus("密码已重置，请重新登录。");
        onSwitch("login");
        return;
      }
      if (emailRegistration) {
        await registerEmail(email.trim(), username.trim(), password, code);
      } else if (inviteRegistration) {
        await register(inviteCode.trim(), username.trim(), password);
      } else {
        await login(username.trim(), password);
      }
      onSuccess?.();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "请求失败，请稍后再试。");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <section className="auth-split" data-cover={showingCover}>
      <div className="auth-poster">
        <div className="auth-poster-content">
          <div className="auth-poster-intro">
            <img className="brand-emblem auth-emblem" src={hhuEmblem} alt="河海大学校徽" />
            <p className="brand-subtitle">HOHAI UNIVERSITY · EXAM REVIEW</p>
            <PosterTitle className="auth-poster-title"><span className="whitespace-nowrap">河海大学</span><br className="auth-line-break" /><span className="whitespace-nowrap">考试复习助手</span></PosterTitle>
            <p className="auth-poster-description">
              {emailAuth
                ? "查阅 162 份历年真题，AI 讲题、刷真题，上传课件 PDF 生成笔记与测试题。"
                : "查阅历年真题，练习解题推导，整理自己的错题。"}
            </p>
            {showingCover && emailAuth && (
              <p className="cover-benefit">{freeQuotaCopy}</p>
            )}
            {showingCover && (
              <div className="cover-actions">
                {emailAuth ? (
                  <>
                    <button
                      type="button"
                      className="cover-continue"
                      onClick={() => enterAuth("register", "cover_cta")}
                    >
                      免费注册体验 AI
                    </button>
                    <button
                      type="button"
                      className="cover-guest"
                      onClick={() => enterAuth("login", "cover_cta")}
                    >
                      登录
                    </button>
                  </>
                ) : (
                  <button
                    type="button"
                    className="cover-continue"
                    onClick={() => enterAuth("login", "cover_cta")}
                  >
                    登录
                  </button>
                )}
                {onGuest && <button type="button" className="cover-guest" onClick={onGuest}>访客进入试卷库</button>}
              </div>
            )}
          </div>
          {showingCover && (
            <CoverAskPreview
              onEnterLogin={(promptText) =>
                enterAuth(emailAuth ? "register" : "login", "cover_ask", promptText)
              }
            />
          )}
        </div>
        {showingCover && footer && (
          <footer className="entry-filing auth-cover-filing">{footer}</footer>
        )}
      </div>
      <div className="auth-form-stage" inert={showingCover} aria-hidden={showingCover || undefined}>
        <div className="auth-box">
          <h1 ref={authHeading} tabIndex={-1} className="auth-title">
            {title}
          </h1>
          <p className="auth-description">
            {isReset
              ? emailAuth ? "使用已验证的邮箱设置新密码。" : "邮箱找回密码暂不可用。"
              : emailRegistration
              ? `${freeQuotaCopy}，注册成功后自动登录。`
              : isRegister
              ? "邀请码由管理员发放，注册成功后会自动登录。"
              : reason ?? "登录后可以使用 AI 复习、上传课件生成笔记与测试题，以及整理错题。"}
          </p>
          {pendingPrompt && !isReset && (
            <div className="auth-pending-prompt" role="status">
              <p>
                {isRegister ? "注册" : "登录"}后将自动填入「{pendingPrompt}」到 AI 输入框，确认后即可发送。
              </p>
              {onClearPendingPrompt && (
                <button
                  type="button"
                  className="auth-pending-clear"
                  onClick={onClearPendingPrompt}
                >
                  清除
                </button>
              )}
            </div>
          )}
          {!pendingPrompt && !isReset && reason && isRegister && (
            <div className="auth-pending-prompt" role="status">
              <p>{reason}</p>
            </div>
          )}
          {!pendingPrompt && !isReset && targetHint === "materials" && (
            <div className="auth-pending-prompt" role="status">
              <p>
                {isRegister ? "注册" : "登录"}后将直接进入「AI 复习」页，点击「上传老师 PPT（转 PDF）生成笔记与测试题」或输入框左下角「＋」上传课件 PDF，上传后点击「生成章节笔记」或「生成章节测试」，即可在当前会话生成复习笔记、知识图谱和模拟测试题（原件与成果仅自己可见）。
              </p>
            </div>
          )}
          {!pendingPrompt && !isReset && targetHint === "conversations" && (
            <div className="auth-pending-prompt" role="status">
              <p>
                {isRegister ? "注册" : "登录"}后将直接进入「AI 复习」页，无需新建会话即可直接提问、拍题讲题或上传课件 PDF。
              </p>
            </div>
          )}
          {status && mode === "login" && <p role="status" className="mt-4 text-sm text-slate-700">{status}</p>}

          {canSubmit && <form className="mt-6 space-y-4" onSubmit={handleSubmit}>
            {inviteRegistration && (
              <label className="block text-sm text-slate-700">
                邀请码
                <input
                  className="field-control"
                  value={inviteCode}
                  onChange={(event) => setInviteCode(event.target.value)}
                  autoComplete="one-time-code"
                  required
                />
              </label>
            )}
            {usesEmailCode && emailAuth && (
              <>
                <label className="block text-sm text-slate-700">
                  邮箱
                  <input
                    className="field-control"
                    type="email"
                    value={email}
                    onChange={(event) => {
                      setEmail(event.target.value);
                      setCode("");
                    }}
                    autoComplete="email"
                    disabled={submitting}
                    required
                  />
                </label>
                {!showingCover && <EmailCodeControl
                  key={emailPurpose}
                  options={emailAuth}
                  purpose={emailPurpose}
                  email={email}
                  code={code}
                  onCodeChange={setCode}
                  disabled={submitting}
                />}
              </>
            )}
            {!isReset && <label className="block text-sm text-slate-700">
              {isRegister ? "用户名" : "用户名或邮箱"}
              <input
                className="field-control"
                value={username}
                onChange={(event) => setUsername(event.target.value)}
                autoComplete="username"
                required
              />
            </label>}
            <label className="block text-sm text-slate-700">
              {isReset ? "新密码" : "密码"}
              <input
                className="field-control"
                type="password"
                value={password}
                onChange={(event) => setPassword(event.target.value)}
                autoComplete={mode === "login" ? "current-password" : "new-password"}
                required
              />
            </label>
            {mode !== "login" && (
              <label className="block text-sm text-slate-700">
                确认密码
                <input
                  className="field-control"
                  type="password"
                  value={confirm}
                  onChange={(event) => setConfirm(event.target.value)}
                  autoComplete="new-password"
                  required
                />
              </label>
            )}

            {error && (
              <p role="alert" className="text-sm text-rose-700">
                {error}
              </p>
            )}

            <button
              type="submit"
              disabled={submitting}
              className="primary-button w-full"
            >
              {submitting ? "提交中…" : isReset ? "重置密码" : isRegister ? "注册并进入" : "登录"}
            </button>
          </form>}

          <div className="auth-options">
            {onGuest && (
              <button type="button" className="quiet-button auth-guest" onClick={onGuest} disabled={submitting}>
                访客进入试卷库
              </button>
            )}
            {emailAuth && mode === "login" && (
              <button type="button" className="auth-switch" onClick={() => switchMode("reset-password")} disabled={submitting}>
                忘记密码？
              </button>
            )}
            {emailAuth && isRegister && (
              <button type="button" className="auth-switch" onClick={switchRegistration} disabled={submitting}>
                {inviteRegistration ? "使用邮箱注册" : "使用邀请码注册"}
              </button>
            )}
            <button
              type="button"
              className="auth-switch"
              onClick={() => switchMode(mode === "login" ? "register" : "login")}
              disabled={submitting}
            >
              {isReset ? "返回登录" : isRegister ? "已有账号，去登录" : emailAuth ? "没有账号？注册" : "没有账号？用邀请码注册"}
            </button>
          </div>
        </div>
        {!showingCover && footer && (
          <footer className="entry-filing auth-form-filing">{footer}</footer>
        )}
      </div>
    </section>
  );
}
