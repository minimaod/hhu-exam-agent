/**
 * 试卷查询与下载的接口客户端。
 *
 * 页面只调用这里导出的函数，不自己拼请求地址、不直接读 JSON。
 * 这样接口变化、错误文案和响应校验都集中在一个文件里，
 * 以后换成 SSE 或加入自然语言查询时，页面代码不需要跟着改。
 */

export type ExamType = "midterm" | "final" | "other";

/** 筛选用的类型值：all 表示不按类型过滤。 */
export type ExamTypeFilter = ExamType | "all";

export type PaperItem = {
  id: string;
  title: string;
  course: string;
  academic_year: string;
  exam_type: ExamType;
  /** 未知时为 null；后端不会用猜测值填空。 */
  exam_date: string | null;
  download_url: string;
};

export type PaperListResponse = {
  items: PaperItem[];
  total: number;
};

export type PaperQuery = {
  course?: string;
  examType?: ExamTypeFilter;
};

const PAPERS_PATH = "/api/papers";

export class PapersApiError extends Error {
  readonly status: number | undefined;

  constructor(message: string, status?: number) {
    super(message);
    this.name = "PapersApiError";
    this.status = status;
  }
}

function isExamType(value: unknown): value is ExamType {
  return value === "midterm" || value === "final" || value === "other";
}

export function isPaperItem(value: unknown): value is PaperItem {
  if (typeof value !== "object" || value === null) {
    return false;
  }

  const record = value as Record<string, unknown>;
  return (
    typeof record.id === "string" &&
    typeof record.title === "string" &&
    typeof record.course === "string" &&
    typeof record.academic_year === "string" &&
    isExamType(record.exam_type) &&
    (record.exam_date === null || typeof record.exam_date === "string") &&
    typeof record.download_url === "string"
  );
}

function isPaperListResponse(value: unknown): value is PaperListResponse {
  if (typeof value !== "object" || value === null) {
    return false;
  }

  const record = value as Record<string, unknown>;
  return (
    Array.isArray(record.items) &&
    record.items.every(isPaperItem) &&
    typeof record.total === "number" &&
    record.total === record.items.length
  );
}

/** 读取后端错误体里的 detail；取不到时给出状态码文案。 */
export async function readErrorDetail(response: Response): Promise<string> {
  try {
    const payload: unknown = await response.json();
    if (typeof payload === "object" && payload !== null) {
      const detail = (payload as Record<string, unknown>).detail;
      if (typeof detail === "string" && detail.trim()) {
        return detail;
      }
    }
  } catch {
    // 错误体不是 JSON 时继续使用下面的兜底文案。
  }

  return `请求失败（HTTP ${response.status}），请稍后重试。`;
}

export async function fetchPapers(
  query: PaperQuery = {},
  signal?: AbortSignal,
): Promise<PaperListResponse> {
  const params = new URLSearchParams();
  const course = query.course?.trim();
  if (course) {
    params.set("course", course);
  }
  if (query.examType && query.examType !== "all") {
    params.set("exam_type", query.examType);
  }

  const search = params.toString();
  const url = search ? `${PAPERS_PATH}?${search}` : PAPERS_PATH;

  let response: Response;
  try {
    response = await fetch(url, {
      method: "GET",
      headers: { Accept: "application/json" },
      cache: "no-store",
      signal,
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") {
      throw error;
    }

    throw new PapersApiError(
      "无法连接到后端服务。请确认 FastAPI 已在 127.0.0.1:8000 启动。",
    );
  }

  if (!response.ok) {
    throw new PapersApiError(await readErrorDetail(response), response.status);
  }

  let payload: unknown;
  try {
    payload = await response.json();
  } catch {
    throw new PapersApiError("后端响应不是有效 JSON，无法读取试卷目录。");
  }

  if (!isPaperListResponse(payload)) {
    throw new PapersApiError("后端返回的试卷列表格式不符合约定。");
  }

  return payload;
}

const QUESTION_BANK_PATH = "/api/papers/question-bank";

export type QuestionBankCoursesResult = {
  courses: Record<string, number>;
  degraded: boolean;
};

/**
 * 公开只读拉取已审核真题库课程及题数；网络或响应异常时返回 null（供调用方降级并允许后续重试），
 * 正常响应返回课程题数映射及服务端降级标志，绝不阻塞试卷库检索与下载。
 */
export async function fetchQuestionBankCourses(
  signal?: AbortSignal,
): Promise<QuestionBankCoursesResult | null> {
  try {
    const response = await fetch(QUESTION_BANK_PATH, {
      method: "GET",
      headers: { Accept: "application/json" },
      cache: "no-store",
      signal,
    });
    if (!response.ok) {
      return null;
    }
    const payload: unknown = await response.json();
    if (typeof payload !== "object" || payload === null) {
      return null;
    }
    const rawCourses = (payload as { courses?: unknown }).courses;
    if (typeof rawCourses !== "object" || rawCourses === null || Array.isArray(rawCourses)) {
      return null;
    }
    const result: Record<string, number> = {};
    for (const [course, rawCount] of Object.entries(rawCourses)) {
      if (typeof rawCount === "number" && Number.isInteger(rawCount) && rawCount > 0) {
        result[course] = rawCount;
      }
    }
    const degraded = (payload as { degraded?: unknown }).degraded === true;
    return { courses: result, degraded };
  } catch {
    return null;
  }
}

/** 从 Content-Disposition 中取回原文件名（后端用 RFC 5987 编码中文名）。 */
function filenameFromDisposition(
  header: string | null,
  fallback: string,
): string {
  if (!header) {
    return fallback;
  }

  const encoded = /filename\*=UTF-8''([^;]+)/i.exec(header);
  if (encoded?.[1]) {
    try {
      return decodeURIComponent(encoded[1]);
    } catch {
      return fallback;
    }
  }

  const plain = /filename="([^"]+)"/i.exec(header) ?? /filename=([^;]+)/i.exec(header);
  return plain?.[1]?.trim() || fallback;
}

export type InAppBrowserKind = "wechat" | "qq" | null;

/**
 * 识别微信或 QQ 内置 WebView（排除独立手机 QQ 浏览器）。
 * 这些内置环境会拦截 blob: 下载并在异步 fetch 后脱离同步用户点击手势。
 */
export function detectInAppBrowser(
  userAgent: string = typeof navigator !== "undefined" ? navigator.userAgent : "",
): InAppBrowserKind {
  if (/MicroMessenger/i.test(userAgent)) {
    return "wechat";
  }
  if (/\bQQ\/\d/i.test(userAgent)) {
    return "qq";
  }
  return null;
}

/** 构造用于内置浏览器尝试内联预览的同源 URL（保留后端原文件名和 nosniff 安全头）。 */
export function buildPaperInlineUrl(item: PaperItem): string {
  const separator = item.download_url.includes("?") ? "&" : "?";
  return `${item.download_url}${separator}disposition=inline`;
}

/** 构造同源绝对附件下载直链（不含 inline，供学生粘贴到系统浏览器直接保存原卷）。 */
export function buildPaperAbsoluteDownloadUrl(
  item: PaperItem,
  origin: string = typeof window !== "undefined" ? window.location.origin : "",
): string {
  if (!origin) {
    return item.download_url;
  }
  try {
    return new URL(item.download_url, origin).toString();
  } catch {
    return item.download_url;
  }
}

/**
 * 微信/QQ 内置浏览器同步直开：在用户点击手势内通过真实同源链接尝试打开原卷预览，
 * 不走会静默失败的 fetch + Blob。
 */
export function openPaperInApp(item: PaperItem): void {
  const url = buildPaperInlineUrl(item);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.target = "_blank";
  anchor.rel = "noopener";
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
}

const PDF_MAGIC_HEADER = [0x25, 0x50, 0x44, 0x46, 0x2d] as const; // "%PDF-"

function isBoundedHeadResponse(response: Response, count: number): boolean {
  const contentRange = response.headers.get("content-range") ?? "";
  const rangeMatch = contentRange.match(/^bytes\s+0-(\d+)\/(\d+|\*)$/i);
  if (response.status === 206 && rangeMatch) {
    const end = Number(rangeMatch[1]);
    if (Number.isFinite(end) && end < count) {
      return true;
    }
  }
  const contentLength = response.headers.get("content-length");
  if (contentLength !== null && contentLength.trim() !== "") {
    const length = Number(contentLength);
    if (Number.isFinite(length) && length >= 0 && length <= count) {
      return true;
    }
  }
  return false;
}

async function readHeadBytes(
  response: Response,
  count: number,
  controller: AbortController,
): Promise<Uint8Array | null> {
  if (response.body && typeof response.body.getReader === "function") {
    const reader = response.body.getReader();
    const collected = new Uint8Array(count);
    let offset = 0;
    try {
      while (offset < count) {
        const { done, value } = await reader.read();
        if (done || !value) {
          break;
        }
        const take = Math.min(count - offset, value.length);
        collected.set(value.subarray(0, take), offset);
        offset += take;
      }
    } finally {
      try {
        await reader.cancel();
      } catch {
        // 忽略取消流时的浏览器实现差异。
      }
      controller.abort();
    }
    return collected.subarray(0, offset);
  }
  // 无流式 reader 能力时，仅在确认服务端只返回前 count 字节时读取，避免整卷下载。
  if (!isBoundedHeadResponse(response, count)) {
    controller.abort();
    return null;
  }
  const full = new Uint8Array(await response.arrayBuffer());
  return full.subarray(0, Math.min(count, full.length));
}

export type PaperProbeResult = "verified" | "unverified";

/**
 * 轻量文件头探活（Range: bytes=0-4）：仅读取并校验 5 字节 "%PDF-" 文件头，
 * 读够即取消剩余响应，避免代理忽略 Range 时误把整份大 PDF 读入内存。
 */
export async function probePaperDownload(item: PaperItem): Promise<PaperProbeResult> {
  const controller = new AbortController();
  let response: Response;
  try {
    response = await fetch(item.download_url, {
      method: "GET",
      headers: {
        Accept: "application/pdf",
        Range: "bytes=0-4",
      },
      cache: "no-store",
      signal: controller.signal,
    });
  } catch {
    throw new PapersApiError("检查请求没有到达后端，请检查网络或服务状态。");
  }

  if (!response.ok) {
    throw new PapersApiError(await readErrorDetail(response), response.status);
  }

  const contentType = (response.headers.get("content-type") ?? "").toLowerCase();
  if (!contentType.includes("application/pdf")) {
    controller.abort();
    throw new PapersApiError(
      "原卷响应不是有效的 PDF 文件，请复制本卷下载链接在系统浏览器中打开。",
      response.status,
    );
  }

  const head = await readHeadBytes(response, PDF_MAGIC_HEADER.length, controller);
  if (head === null) {
    // 已确认 2xx + application/pdf，但运行环境无法流式截断且响应范围未限定在前 5 字节：
    // 跳过整卷读取，标记为未预检文件内容，仍保留打开和复制入口。
    return "unverified";
  }
  const matchesPdfHeader =
    head.length === PDF_MAGIC_HEADER.length &&
    PDF_MAGIC_HEADER.every((byte, idx) => head[idx] === byte);
  if (!matchesPdfHeader) {
    throw new PapersApiError(
      "原卷文件校验未通过，请复制本卷下载链接在系统浏览器中打开。",
      response.status,
    );
  }
  return "verified";
}

/**
 * 尝试写入剪贴板；只有确认写入成功才返回 true，失败时由调用方展示可长按复制的明文链接。
 */
export async function copyTextToClipboard(text: string): Promise<boolean> {
  if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // 微信/QQ WebView 可能拒绝 Clipboard API，继续尝试 execCommand 降级。
    }
  }
  if (typeof document === "undefined") {
    return false;
  }
  try {
    const textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.setAttribute("readonly", "");
    textarea.style.position = "fixed";
    textarea.style.opacity = "0";
    textarea.style.pointerEvents = "none";
    document.body.append(textarea);
    textarea.focus();
    textarea.select();
    textarea.setSelectionRange(0, text.length);
    const copied = typeof document.execCommand === "function" && document.execCommand("copy");
    textarea.remove();
    return Boolean(copied);
  } catch {
    return false;
  }
}

/**
 * 下载一份试卷；失败时抛出可展示的错误。
 *
 * 用 fetch + Blob 而不是普通 <a href>，是因为只有这样才能在失败时
 * 读出后端错误并提示用户；文件名仍取自响应头，保持原文件名。
 */
export async function downloadPaper(item: PaperItem): Promise<void> {
  let response: Response;
  const headers: Record<string, string> = { Accept: "application/pdf" };
  try {
    if (typeof window !== "undefined" && window.localStorage) {
      const vid = window.localStorage.getItem("hhu-exam-review.visitor-id");
      if (vid && /^[A-Za-z0-9_-]{8,64}$/.test(vid)) {
        headers["X-HHU-Visitor-Id"] = vid;
      }
    }
  } catch {
    // 忽略受限存储
  }
  try {
    response = await fetch(item.download_url, {
      method: "GET",
      headers,
      cache: "no-store",
    });
  } catch {
    throw new PapersApiError("下载请求没有到达后端，请检查服务是否在运行。");
  }

  if (!response.ok) {
    throw new PapersApiError(await readErrorDetail(response), response.status);
  }

  const blob = await response.blob();
  if (blob.size === 0) {
    throw new PapersApiError("后端返回的文件为空，下载未完成。");
  }

  const filename = filenameFromDisposition(
    response.headers.get("content-disposition"),
    `${item.title}.pdf`,
  );

  const objectUrl = URL.createObjectURL(blob);
  try {
    const anchor = document.createElement("a");
    anchor.href = objectUrl;
    anchor.download = filename;
    anchor.rel = "noopener";
    document.body.append(anchor);
    anchor.click();
    anchor.remove();
  } finally {
    // 延迟回收：下载较大时浏览器尚未读取完 blob，过早 revoke 会取消下载。
    // 这里保留一分钟，足够本地 PDF 完成写盘。
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), 60_000);
  }
}
