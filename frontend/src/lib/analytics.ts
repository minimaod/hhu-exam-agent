/**
 * R013：前端匿名访客标识与静默埋点模块。
 *
 * 仅保存随机匿名浏览器 ID，不采集 IP、邮箱、手机号或完整 UA；
 * 任何上报失败静默吞掉，绝不阻塞主业务交互。
 */

import { CSRF_HEADER } from "./apiFetch.ts";
import { sanitizeAuthSource, type AuthEntrySource } from "./conversion.ts";
import { detectInAppBrowser } from "./papersApi.ts";

export const VISITOR_ID_STORAGE_KEY = "hhu-exam-review.visitor-id";
export const VISITOR_ID_HEADER = "X-HHU-Visitor-Id";

export type AnalyticsClientType = "desktop" | "mobile" | "wechat" | "qq" | "other";
export type ClientAnalyticsEvent =
  | "page_view"
  | "papers_view"
  | "paper_search"
  | "auth_open";

const VISITOR_ID_RE = /^[A-Za-z0-9_-]{8,64}$/;

let fallbackVisitorId: string | null = null;
let pageViewTracked = false;

function generateVisitorId(): string {
  try {
    if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
      return `v_${crypto.randomUUID().replace(/-/g, "").slice(0, 24)}`;
    }
    if (typeof crypto !== "undefined" && typeof crypto.getRandomValues === "function") {
      const bytes = new Uint8Array(12);
      crypto.getRandomValues(bytes);
      const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
      return `v_${hex}`;
    }
  } catch {
    // 忽略受限环境加密接口异常
  }
  const rand = Math.random().toString(36).slice(2, 12);
  const stamp = Date.now().toString(36);
  return `v_${stamp}${rand}`.slice(0, 32);
}

function syncVisitorCookie(visitorId: string): void {
  try {
    if (typeof document === "undefined" || typeof window === "undefined") {
      return;
    }
    const secure = window.location?.protocol === "https:" ? "; Secure" : "";
    document.cookie = `hhu_vid=${visitorId}; Path=/; Max-Age=31536000; SameSite=Lax${secure}`;
  } catch {
    // 忽略禁用 Cookie 的浏览器环境
  }
}

/** 获取或创建持久化的匿名浏览器 ID（同步写入同源轻量 Cookie 以覆盖微信/QQ 直链）。 */
export function getVisitorId(): string {
  try {
    if (typeof window !== "undefined" && window.localStorage) {
      const existing = window.localStorage.getItem(VISITOR_ID_STORAGE_KEY);
      if (existing && VISITOR_ID_RE.test(existing)) {
        syncVisitorCookie(existing);
        return existing;
      }
      const created = generateVisitorId();
      window.localStorage.setItem(VISITOR_ID_STORAGE_KEY, created);
      syncVisitorCookie(created);
      return created;
    }
  } catch {
    // 隐私模式或存储受限时降级为内存级 ID
  }
  if (!fallbackVisitorId) {
    fallbackVisitorId = generateVisitorId();
  }
  syncVisitorCookie(fallbackVisitorId);
  return fallbackVisitorId;
}

/** 识别客户端粗粒度类型（不发送完整 UA 原文）。 */
export function detectClientType(
  userAgent: string = typeof navigator !== "undefined" ? navigator.userAgent : "",
): AnalyticsClientType {
  const inApp = detectInAppBrowser(userAgent);
  if (inApp === "wechat" || inApp === "qq") {
    return inApp;
  }
  if (/Mobile|Android|iPhone|iPad|iPod|HarmonyOS/i.test(userAgent)) {
    return "mobile";
  }
  if (userAgent.trim()) {
    return "desktop";
  }
  return "other";
}

export type TrackEventExtra = {
  fromSource?: AuthEntrySource | string | null;
  course?: string | null;
  query?: string | null;
  zeroHit?: boolean;
};

/** 静默上报客户端白名单事件（带同源 CSRF 头与 keepalive）。 */
export function trackEvent(
  event: ClientAnalyticsEvent,
  extra: TrackEventExtra = {},
): void {
  if (typeof fetch !== "function") {
    return;
  }
  try {
    const body: Record<string, unknown> = {
      visitor_id: getVisitorId(),
      event,
      client_type: detectClientType(),
    };
    const safeSource = sanitizeAuthSource(extra.fromSource ?? null);
    if (safeSource) {
      body.from_source = safeSource;
    }
    if (typeof extra.course === "string" && extra.course.trim()) {
      body.course = extra.course.trim().slice(0, 60);
    }
    if (typeof extra.query === "string" && extra.query.trim()) {
      body.query = extra.query.trim().slice(0, 60);
    }
    if (extra.zeroHit) {
      body.zero_hit = true;
    }

    const res = fetch("/api/analytics/event", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        [CSRF_HEADER]: "1",
      },
      body: JSON.stringify(body),
      keepalive: true,
      credentials: "same-origin",
    });
    if (res && typeof res.catch === "function") {
      res.catch(() => {});
    }
  } catch {
    // 埋点异常一律静默吞掉
  }
}

/** 单标签页去重上报一次首页访问，避免账号切换重挂重复计数。 */
export function trackPageViewOnce(): void {
  if (pageViewTracked) {
    return;
  }
  pageViewTracked = true;
  trackEvent("page_view");
}

/** 仅用于测试重置内存状态。 */
export function _resetAnalyticsStateForTests(): void {
  fallbackVisitorId = null;
  pageViewTracked = false;
}
