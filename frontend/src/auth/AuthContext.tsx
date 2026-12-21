/** F012 登录状态：启动时读取 /api/me，401 时回到访客。 */

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import {
  bindEmail as apiBindEmail,
  fetchEmailAuthOptions,
  fetchMe,
  login as apiLogin,
  logout as apiLogout,
  register as apiRegister,
  registerEmail as apiRegisterEmail,
  type EmailAuthOptions,
  type AuthUser,
} from "../lib/authApi";
import { UNAUTHORIZED_EVENT } from "../lib/apiFetch";
import { clearPendingAiIntent } from "../lib/conversion";

export type AuthPhase = "checking" | "anonymous" | "authenticated" | "error";

type AuthContextValue = {
  phase: AuthPhase;
  user: AuthUser | null;
  error: string | null;
  emailAuth: EmailAuthOptions | null;
  login: (username: string, password: string) => Promise<void>;
  register: (inviteCode: string, username: string, password: string) => Promise<void>;
  registerEmail: (email: string, username: string, password: string, code: string) => Promise<void>;
  bindEmail: (email: string, password: string, code: string) => Promise<void>;
  logout: () => Promise<void>;
  retry: () => void;
};

const AuthContext = createContext<AuthContextValue | null>(null);

const STORAGE_PREFIX = "hhu-exam-review.current-conversation";

export function storageKeyFor(userId: string | null): string | null {
  return userId ? `${STORAGE_PREFIX}.${userId}` : null;
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const [phase, setPhase] = useState<AuthPhase>("checking");
  const [user, setUser] = useState<AuthUser | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [emailAuth, setEmailAuth] = useState<EmailAuthOptions | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    fetchEmailAuthOptions(controller.signal).then((options) => {
      if (!controller.signal.aborted) setEmailAuth(options);
    }).catch(() => {
      if (!controller.signal.aborted) setEmailAuth(null);
    });
    return () => controller.abort();
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    setPhase("checking");
    setError(null);
    fetchMe(controller.signal)
      .then((result) => {
        setUser(result);
        setPhase(result ? "authenticated" : "anonymous");
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted) {
          return;
        }
        setError(err instanceof Error ? err.message : "无法确认登录状态。");
        setPhase("error");
      });
    return () => controller.abort();
  }, [attempt]);

  useEffect(() => {
    const onUnauthorized = () => {
      setUser(null);
      setPhase("anonymous");
      if (window.location.pathname !== "/login") {
        window.history.replaceState(null, "", "/login");
      }
    };
    window.addEventListener(UNAUTHORIZED_EVENT, onUnauthorized);
    return () => window.removeEventListener(UNAUTHORIZED_EVENT, onUnauthorized);
  }, []);

  const login = useCallback(async (username: string, password: string) => {
    const next = await apiLogin(username, password);
    setUser(next);
    setPhase("authenticated");
    setError(null);
  }, []);

  const register = useCallback(
    async (inviteCode: string, username: string, password: string) => {
      const next = await apiRegister(inviteCode, username, password);
      setUser(next);
      setPhase("authenticated");
      setError(null);
    },
    [],
  );

  const registerEmail = useCallback(async (email: string, username: string, password: string, code: string) => {
    const next = await apiRegisterEmail(email, username, password, code);
    setUser(next);
    setPhase("authenticated");
    setError(null);
  }, []);

  const bindEmail = useCallback(async (email: string, password: string, code: string) => {
    const next = await apiBindEmail(email, password, code);
    setUser((current) => current?.id === next.id ? next : current);
  }, []);

  const logout = useCallback(async () => {
    // 只有服务端确认退出（204/401）才切换界面；网络错误或 5xx 时保留
    // 当前用户，避免服务端会话仍有效却在刷新后“自动登录”。
    await apiLogout();
    clearPendingAiIntent();
    if (user) {
      try {
        window.localStorage.removeItem(`${STORAGE_PREFIX}.${user.id}`);
      } catch {
        // 隐私模式下无法清理，不影响内存状态。
      }
    }
    setUser(null);
    setPhase("anonymous");
    window.history.replaceState(null, "", "/login");
  }, [user]);

  const retry = useCallback(() => setAttempt((value) => value + 1), []);

  const value = useMemo(
    () => ({ phase, user, error, emailAuth, login, register, registerEmail, bindEmail, logout, retry }),
    [phase, user, error, emailAuth, login, register, registerEmail, bindEmail, logout, retry],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const value = useContext(AuthContext);
  if (value === null) {
    throw new Error("useAuth 必须在 AuthProvider 内使用");
  }
  return value;
}
