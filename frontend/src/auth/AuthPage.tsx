/** 登录、注册和密码重置的公共入口。 */

import { useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import hhuEmblem from "../assets/hhu-emblem.png";
import { resetPassword } from "../lib/authApi";
import { useAuth } from "./AuthContext";
import CoverAskPreview from "./CoverAskPreview";
import EmailCodeControl from "./EmailCodeControl";

export type AuthMode = "login" | "register" | "reset-password";

type Props = {
  mode: AuthMode;
  onSwitch: (mode: AuthMode) => void;
  onSuccess?: () => void;
  onGuest?: () => void;
  startWithCover?: boolean;
  reason?: string;
  footer?: ReactNode;
};

export default function AuthPage({
  mode,
  onSwitch,
  onSuccess,
  onGuest,
  startWithCover = false,
  reason,
  footer,
}: Props) {
  const { emailAuth, login, register, registerEmail } = useAuth();
  const [showingCover, setShowingCover] = useState(startWithCover);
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

  function enterLogin() {
    focusForm.current = true;
    setShowingCover(false);
  }

  useEffect(() => {
    if (!showingCover && focusForm.current) {
      focusForm.current = false;
      authHeading.current?.focus();
    }
  }, [showingCover]);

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
            <PosterTitle className="auth-poster-title">河海大学<br className="auth-line-break" />考试复习助手</PosterTitle>
            <p className="auth-poster-description">查阅历年真题，练习解题推导，整理自己的错题。</p>
            {showingCover && (
              <div className="cover-actions">
                <button
                  type="button"
                  className="cover-continue"
                  onClick={enterLogin}
                >
                  登录
                </button>
                {onGuest && <button type="button" className="cover-guest" onClick={onGuest}>访客进入试卷库</button>}
              </div>
            )}
          </div>
          {showingCover && <CoverAskPreview onEnterLogin={enterLogin} />}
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
          {!emailRegistration && <p className="auth-description">
            {isReset
              ? emailAuth ? "使用已验证的邮箱设置新密码。" : "邮箱找回密码暂不可用。"
              : isRegister
              ? "邀请码由管理员发放，注册成功后会自动登录。"
              : reason ?? "登录后可以保存学习会话、查看学习记忆和整理错题。"}
          </p>}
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
