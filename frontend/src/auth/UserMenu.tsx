/** 顶栏用户区：已登录显示用户名和退出，访客显示登录/注册。 */

import { useState, type FormEvent } from "react";
import { useAuth } from "./AuthContext";
import EmailCodeControl from "./EmailCodeControl";

export default function UserMenu({
  onLogin,
  onRegister,
}: {
  onLogin: () => void;
  onRegister: () => void;
}) {
  const { user, logout, emailAuth, bindEmail } = useAuth();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [showBinding, setShowBinding] = useState(false);
  const [email, setEmail] = useState("");
  const [code, setCode] = useState("");
  const [password, setPassword] = useState("");
  const [binding, setBinding] = useState(false);
  const [bindingError, setBindingError] = useState<string | null>(null);
  const [bound, setBound] = useState(false);

  function toggleBinding() {
    setShowBinding(!showBinding);
    setBindingError(null);
    setEmail("");
    setCode("");
    setPassword("");
  }

  async function handleBind(event: FormEvent) {
    event.preventDefault();
    if (!emailAuth || !user || user.email || binding || busy) return;
    setBinding(true);
    setBindingError(null);
    try {
      await bindEmail(email.trim(), password, code);
      setShowBinding(false);
      setBound(true);
      setEmail("");
      setCode("");
    } catch (err: unknown) {
      setBindingError(err instanceof Error ? err.message : "绑定失败，请稍后重试。");
    } finally {
      setPassword("");
      setBinding(false);
    }
  }

  if (!user) {
    return (
      <div className="flex items-center gap-2 text-xs">
        <button
          type="button"
          onClick={onLogin}
          className="quiet-button"
        >
          登录
        </button>
        <button
          type="button"
          onClick={onRegister}
          className="primary-button"
        >
          注册
        </button>
      </div>
    );
  }

  return (
    <>
      <div className="user-row">
        <span className="user-identity">
          <span className="user-avatar" aria-hidden="true">{Array.from(user.username)[0]?.toUpperCase()}</span>
          <span className="user-name" title={user.username}>{user.username}</span>
        </span>
        {emailAuth && !user.email && (
          <button
            type="button"
            className="quiet-button"
            aria-expanded={showBinding}
            disabled={busy || binding}
            onClick={toggleBinding}
          >
            {showBinding ? "收起" : "绑定邮箱"}
          </button>
        )}
        <button
          type="button"
          disabled={busy || binding}
          onClick={async () => {
            setBusy(true);
            setError(null);
            try {
              await logout();
            } catch (err: unknown) {
              setError(err instanceof Error ? err.message : "退出失败，请重试。");
            } finally {
              setBusy(false);
            }
          }}
          className="quiet-button"
        >
          {busy ? "退出中…" : "退出登录"}
        </button>
        {error && <span role="alert" className="text-rose-700">{error}</span>}
      </div>
      {showBinding && emailAuth && !user.email && (
        <div
          className="material-modal-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label="绑定邮箱"
          onClick={(event) => {
            if (event.target === event.currentTarget && !binding) {
              setShowBinding(false);
            }
          }}
        >
          <div className="material-modal-card max-h-[88dvh] w-[min(420px,94vw)] overflow-y-auto">
            <header className="material-modal-header">
              <h2>绑定邮箱</h2>
              <button
                type="button"
                className="quiet-button min-h-9"
                disabled={binding}
                onClick={() => setShowBinding(false)}
              >
                关闭
              </button>
            </header>
            <form className="mt-3 space-y-3" aria-label="绑定邮箱" onSubmit={handleBind}>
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
                  disabled={binding || busy}
                  required
                />
              </label>
              <EmailCodeControl
                options={emailAuth}
                purpose="bind"
                email={email}
                code={code}
                onCodeChange={setCode}
                disabled={binding || busy}
              />
              <label className="block text-sm text-slate-700">
                当前密码
                <input
                  className="field-control"
                  type="password"
                  value={password}
                  onChange={(event) => setPassword(event.target.value)}
                  autoComplete="current-password"
                  disabled={binding || busy}
                  required
                />
              </label>
              {bindingError && <p role="alert" className="text-sm text-rose-700">{bindingError}</p>}
              <button type="submit" className="primary-button min-h-10 w-full" disabled={binding || busy}>
                {binding ? "绑定中…" : "确认绑定"}
              </button>
            </form>
          </div>
        </div>
      )}
      {bound && <p role="status" className="text-sm">邮箱绑定成功。</p>}
    </>
  );
}
