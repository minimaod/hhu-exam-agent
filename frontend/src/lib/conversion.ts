/**
 * R012 前端转化辅助工具：
 * 1. 受控白名单认证入口来源（?from=），确保仅使用固定路径和白名单值；
 * 2. 外部待问草稿的 sessionStorage 临时传递（仅存纯文本，渲染后消费清理，绝不自动扣额）。
 */

export const AUTH_ENTRY_SOURCES = [
  "cover_ask",
  "cover_cta",
  "papers_banner",
  "papers_empty",
  "papers_empty_material",
  "paper_download",
  "guest_prompt",
  "nav_auth",
] as const;

export type AuthEntrySource = (typeof AUTH_ENTRY_SOURCES)[number];
export type AuthRouteMode = "login" | "register" | "reset-password";

const AUTH_SOURCE_SET: ReadonlySet<string> = new Set(AUTH_ENTRY_SOURCES);
const PENDING_AI_INTENT_KEY = "hhu-exam-review.pending-ai-intent";
const MAX_PENDING_PROMPT_LENGTH = 500;

export type PendingAiIntent = {
  text: string;
  source: AuthEntrySource | null;
};

/** 仅接受白名单内的固定来源值，其余一律丢弃。 */
export function sanitizeAuthSource(
  raw: string | null | undefined,
): AuthEntrySource | null {
  if (!raw) {
    return null;
  }
  const normalized = raw.trim();
  return AUTH_SOURCE_SET.has(normalized)
    ? (normalized as AuthEntrySource)
    : null;
}

/** 从当前 URL 查询串读取合法来源值。 */
export function readAuthSourceFromLocation(
  search: string = typeof window !== "undefined" ? window.location.search : "",
): AuthEntrySource | null {
  if (!search) {
    return null;
  }
  try {
    const params = new URLSearchParams(search);
    return sanitizeAuthSource(params.get("from"));
  } catch {
    return null;
  }
}

/** 构造严格受控的同源认证路径（仅固定路径 + 白名单 from 参数）。 */
export function buildAuthPath(
  mode: AuthRouteMode,
  source?: AuthEntrySource | null,
): string {
  const safeSource = sanitizeAuthSource(source ?? null);
  return safeSource ? `/${mode}?from=${safeSource}` : `/${mode}`;
}

/**
 * 向固定同源认证路径发起轻量 GET 请求，确保公网 Nginx 访问日志真实记录站内入口点击。
 * 绝不请求外部域名、绝不传递非白名单路径或敏感参数，且失败静默忽略，不阻塞页面切换。
 */
export function recordAuthEntryVisit(
  mode: AuthRouteMode,
  source?: AuthEntrySource | null,
): void {
  const safeSource = sanitizeAuthSource(source ?? null);
  if (!safeSource || typeof fetch !== "function") {
    return;
  }
  const url = buildAuthPath(mode, safeSource);
  try {
    const result = fetch(url, {
      method: "GET",
      headers: { Accept: "text/html" },
      cache: "no-store",
      credentials: "same-origin",
    });
    if (result && typeof result.catch === "function") {
      result.catch(() => {});
    }
  } catch {
    // 统计探针失败不影响正常页面流转。
  }
}

/** 暂存外部带入的待问草稿到当前标签页 sessionStorage（不落库）。 */
export function savePendingAiIntent(
  text: string,
  source?: AuthEntrySource | null,
): void {
  const trimmed = text.trim().slice(0, MAX_PENDING_PROMPT_LENGTH);
  if (!trimmed) {
    clearPendingAiIntent();
    return;
  }
  try {
    const payload: PendingAiIntent = {
      text: trimmed,
      source: sanitizeAuthSource(source ?? null),
    };
    window.sessionStorage.setItem(
      PENDING_AI_INTENT_KEY,
      JSON.stringify(payload),
    );
  } catch {
    // 隐私模式禁用 sessionStorage 时静默忽略。
  }
}

/** 读取暂存的外部待问草稿。 */
export function readPendingAiIntent(): PendingAiIntent | null {
  try {
    const raw = window.sessionStorage.getItem(PENDING_AI_INTENT_KEY);
    if (!raw) {
      return null;
    }
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== "object" || parsed === null) {
      return null;
    }
    const record = parsed as Record<string, unknown>;
    if (typeof record.text !== "string") {
      return null;
    }
    const text = record.text.trim().slice(0, MAX_PENDING_PROMPT_LENGTH);
    if (!text) {
      return null;
    }
    return {
      text,
      source: sanitizeAuthSource(
        typeof record.source === "string" ? record.source : null,
      ),
    };
  } catch {
    return null;
  }
}

/** 清除外部待问草稿（预填完成、放弃流程或退出账号时调用）。 */
export function clearPendingAiIntent(): void {
  try {
    window.sessionStorage.removeItem(PENDING_AI_INTENT_KEY);
  } catch {
    // 忽略存储不可用错误。
  }
}
