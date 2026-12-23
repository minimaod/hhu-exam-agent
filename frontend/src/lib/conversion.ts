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
  "paper_analyze",
  "guest_prompt",
  "nav_auth",
] as const;

export type AuthEntrySource = (typeof AUTH_ENTRY_SOURCES)[number];
export type AuthRouteMode = "login" | "register" | "reset-password";

const AUTH_SOURCE_SET: ReadonlySet<string> = new Set(AUTH_ENTRY_SOURCES);
const PENDING_AI_INTENT_KEY = "hhu-exam-review.pending-ai-intent";
const PENDING_CATALOG_PAPER_KEY = "hhu-exam-review.pending-catalog-paper";
const MAX_PENDING_PROMPT_LENGTH = 500;
const PENDING_CATALOG_TTL_MS = 30 * 60 * 1000;
const PAPER_ID_RE = /^[A-Za-z0-9._-]{1,120}$/;

export type PendingAiIntent = {
  text: string;
  source: AuthEntrySource | null;
};

export type PendingCatalogPaperIntent = {
  paperId: string;
  paperTitle: string;
  paperCourse: string;
  clientConversationId: string;
  createdAt: number;
  /** 仅站内真实点击为 true（自动挂接并拆考点）；外部裸链接为 false（仅预选待确认）。 */
  autoStart: boolean;
};

export function sanitizePaperId(raw: string | null | undefined): string | null {
  if (!raw) return null;
  const trimmed = raw.trim();
  return PAPER_ID_RE.test(trimmed) ? trimmed : null;
}

export function readPaperIdFromLocation(
  search: string = typeof window !== "undefined" ? window.location.search : "",
): string | null {
  if (!search) return null;
  try {
    const params = new URLSearchParams(search);
    return sanitizePaperId(params.get("paper_id"));
  } catch {
    return null;
  }
}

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

/** 构造严格受控的同源认证路径（仅固定路径 + 白名单 from 参数 + 可选合法 paper_id）。 */
export function buildAuthPath(
  mode: AuthRouteMode,
  source?: AuthEntrySource | null,
  paperId?: string | null,
): string {
  const safeSource = sanitizeAuthSource(source ?? null);
  const safePaperId = sanitizePaperId(paperId ?? null);
  const params = new URLSearchParams();
  if (safeSource) params.set("from", safeSource);
  if (safePaperId) params.set("paper_id", safePaperId);
  const qs = params.toString();
  return qs ? `/${mode}?${qs}` : `/${mode}`;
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

export function makeClientConversationId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  const hex = () => Math.floor(Math.random() * 0x10000).toString(16).padStart(4, "0");
  return `${hex()}${hex()}-${hex()}-4${hex().slice(1)}-8${hex().slice(1)}-${hex()}${hex()}${hex()}`;
}

/** 站内点击馆藏试卷「AI 拆考点」时写入短时一次性接力意图。 */
export function savePendingCatalogPaperIntent(input: {
  paperId: string;
  paperTitle?: string;
  paperCourse?: string;
  autoStart?: boolean;
}): PendingCatalogPaperIntent | null {
  const safePaperId = sanitizePaperId(input.paperId);
  if (!safePaperId) {
    clearPendingCatalogPaperIntent();
    return null;
  }
  const payload: PendingCatalogPaperIntent = {
    paperId: safePaperId,
    paperTitle: (input.paperTitle ?? "").trim().slice(0, 160),
    paperCourse: (input.paperCourse ?? "").trim().slice(0, 80),
    clientConversationId: makeClientConversationId(),
    createdAt: Date.now(),
    autoStart: Boolean(input.autoStart),
  };
  try {
    window.sessionStorage.setItem(PENDING_CATALOG_PAPER_KEY, JSON.stringify(payload));
  } catch {
    // 隐私模式禁用 sessionStorage 时静默忽略。
  }
  return payload;
}

/** 读取未过期的站内馆藏拆解意图（不清除）。 */
export function readPendingCatalogPaperIntent(): PendingCatalogPaperIntent | null {
  try {
    const raw = window.sessionStorage.getItem(PENDING_CATALOG_PAPER_KEY);
    if (!raw) return null;
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== "object" || parsed === null) return null;
    const rec = parsed as Record<string, unknown>;
    const safePaperId = sanitizePaperId(typeof rec.paperId === "string" ? rec.paperId : null);
    const createdAt = typeof rec.createdAt === "number" ? rec.createdAt : 0;
    if (!safePaperId || Date.now() - createdAt > PENDING_CATALOG_TTL_MS) {
      clearPendingCatalogPaperIntent();
      return null;
    }
    return {
      paperId: safePaperId,
      paperTitle: typeof rec.paperTitle === "string" ? rec.paperTitle.slice(0, 160) : "",
      paperCourse: typeof rec.paperCourse === "string" ? rec.paperCourse.slice(0, 80) : "",
      clientConversationId:
        typeof rec.clientConversationId === "string" && rec.clientConversationId
          ? rec.clientConversationId
          : makeClientConversationId(),
      createdAt,
      autoStart: Boolean(rec.autoStart),
    };
  } catch {
    return null;
  }
}

/** 消费并立即删除馆藏拆解意图，防止刷新或重复打开触发二次扣额。 */
export function consumePendingCatalogPaperIntent(): PendingCatalogPaperIntent | null {
  const intent = readPendingCatalogPaperIntent();
  clearPendingCatalogPaperIntent();
  return intent;
}

export function clearPendingCatalogPaperIntent(): void {
  try {
    window.sessionStorage.removeItem(PENDING_CATALOG_PAPER_KEY);
  } catch {
    // 忽略存储不可用错误。
  }
}
