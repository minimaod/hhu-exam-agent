/** F012 认证客户端。 */

import { apiFetch } from "./apiFetch.ts";
import { readAuthSourceFromLocation } from "./conversion.ts";

export type AuthUser = {
  id: string;
  username: string;
  created_at: string;
  is_admin?: boolean;
  email?: string | null;
  email_verified_at?: string | null;
  account_tier?: "standard" | "invited";
};

export type EmailCodePurpose = "register" | "reset" | "bind";

export type EmailAuthOptions = {
  siteKey: string;
  region: "global" | "china";
  standardDailyLimit?: number | null;
};

export class AuthApiError extends Error {
  readonly status: number | undefined;
  readonly retryAfter: number | undefined;

  constructor(message: string, status?: number, retryAfter?: number) {
    super(message);
    this.name = "AuthApiError";
    this.status = status;
    this.retryAfter = retryAfter;
  }
}

async function responseError(response: Response): Promise<AuthApiError> {
  const seconds = Number(response.headers.get("Retry-After"));
  return new AuthApiError(await readDetail(response), response.status,
    Number.isFinite(seconds) && seconds > 0 ? Math.ceil(seconds) : undefined,
  );
}

async function readDetail(response: Response): Promise<string> {
  try {
    const payload: unknown = await response.json();
    if (typeof payload === "object" && payload !== null) {
      const detail = (payload as Record<string, unknown>).detail;
      if (typeof detail === "string" && detail.trim()) {
        return detail;
      }
    }
  } catch {
    // 继续使用兜底文案。
  }
  return `请求失败（HTTP ${response.status}），请稍后重试。`;
}

function isUser(value: unknown): value is AuthUser {
  if (typeof value !== "object" || value === null) {
    return false;
  }
  const record = value as Record<string, unknown>;
  return (
    typeof record.id === "string" &&
    typeof record.username === "string" &&
    typeof record.created_at === "string"
  );
}

export async function fetchMe(signal?: AbortSignal): Promise<AuthUser | null> {
  const response = await apiFetch("/api/me", {
    method: "GET",
    headers: { Accept: "application/json" },
    cache: "no-store",
    signal,
    skipAuthEvent: true,
  });
  if (response.status === 401) {
    return null;
  }
  if (!response.ok) {
    throw await responseError(response);
  }
  const payload: unknown = await response.json();
  if (!isUser(payload)) {
    throw new AuthApiError("后端返回的用户信息格式不符合约定。");
  }
  return payload;
}

async function postAuth(path: string, body: Record<string, string>, signal?: AbortSignal): Promise<Response> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    "Content-Type": "application/json",
  };
  if (path === "/api/auth/register" || path === "/api/auth/email/register") {
    const source = readAuthSourceFromLocation();
    if (source) {
      headers["X-HHU-From-Source"] = source;
    }
  }
  const response = await apiFetch(path, {
    method: "POST",
    headers,
    body: JSON.stringify(body),
    cache: "no-store",
    signal,
    skipAuthEvent: true,
  });
  if (!response.ok) {
    throw await responseError(response);
  }
  return response;
}

async function authenticate(path: string, body: Record<string, string>): Promise<AuthUser> {
  const response = await postAuth(path, body);
  const payload: unknown = await response.json();
  if (!isUser(payload)) {
    throw new AuthApiError("后端返回的用户信息格式不符合约定。");
  }
  return payload;
}

export async function fetchEmailAuthOptions(signal?: AbortSignal): Promise<EmailAuthOptions | null> {
  const response = await apiFetch("/api/auth/options", { signal, cache: "no-store", skipAuthEvent: true });
  if (!response.ok) throw await responseError(response);
  const data = (await response.json()) as Record<string, unknown> | null;
  if (data?.email_auth_enabled !== true || typeof data.turnstile_site_key !== "string"
      || !data.turnstile_site_key.trim() || !["global", "china"].includes(String(data.turnstile_region))) {
    return null;
  }
  const limit =
    typeof data.standard_daily_limit === "number" &&
    Number.isFinite(data.standard_daily_limit) &&
    data.standard_daily_limit >= 0
      ? Math.floor(data.standard_daily_limit)
      : null;
  return {
    siteKey: data.turnstile_site_key,
    region: data.turnstile_region === "china" ? "china" : "global",
    ...(limit !== null ? { standardDailyLimit: limit } : {}),
  };
}

export async function requestEmailCode(
  email: string, purpose: EmailCodePurpose, token: string, signal?: AbortSignal,
): Promise<string> {
  const body = { email, turnstile_token: token };
  const response = purpose === "bind"
    ? await postAuth("/api/me/email/code", body, signal)
    : await postAuth("/api/auth/email/code", { ...body, purpose }, signal);
  const data = (await response.json()) as { message?: unknown } | null;
  return typeof data?.message === "string" ? data.message : "已提交验证码请求。";
}

export function registerEmail(email: string, username: string, password: string, code: string): Promise<AuthUser> {
  return authenticate("/api/auth/email/register", { email, username, password, code });
}

export async function resetPassword(email: string, password: string, code: string): Promise<void> {
  await postAuth("/api/auth/password/reset", { email, password, code });
}

export function bindEmail(email: string, password: string, code: string): Promise<AuthUser> {
  return authenticate("/api/me/email", { email, password, code });
}

export function login(username: string, password: string): Promise<AuthUser> {
  return authenticate("/api/auth/login", { username, password });
}

export function register(
  inviteCode: string,
  username: string,
  password: string,
): Promise<AuthUser> {
  return authenticate("/api/auth/register", {
    invite_code: inviteCode,
    username,
    password,
  });
}

export async function logout(): Promise<void> {
  const response = await apiFetch("/api/auth/logout", {
    method: "POST",
    cache: "no-store",
    skipAuthEvent: true,
  });
  if (response.status === 401 || response.status === 204) {
    return;
  }
  if (!response.ok) {
    throw new AuthApiError(await readDetail(response), response.status);
  }
}
