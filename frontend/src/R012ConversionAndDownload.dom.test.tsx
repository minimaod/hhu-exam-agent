import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import App from "./App";
import ConversationTurn from "./components/ConversationTurn";
import QueryResult from "./components/QueryResult";
import ConversationWorkspace from "./components/ConversationWorkspace";
import {
  buildAuthPath,
  clearPendingAiIntent,
  readPendingAiIntent,
  sanitizeAuthSource,
  savePendingAiIntent,
} from "./lib/conversion";
import { detectInAppBrowser, PapersApiError, type PaperItem } from "./lib/papersApi";

const { fetchMe, fetchEmailAuthOptions, login, register, registerEmail, logout } = vi.hoisted(() => ({
  fetchMe: vi.fn(),
  fetchEmailAuthOptions: vi.fn(),
  login: vi.fn(),
  register: vi.fn(),
  registerEmail: vi.fn(),
  logout: vi.fn(),
}));
const {
  fetchPapers,
  fetchQuestionBankCourses,
  downloadPaper,
  openPaperInApp,
  probePaperDownload,
  copyTextToClipboard,
} = vi.hoisted(() => ({
  fetchPapers: vi.fn(),
  fetchQuestionBankCourses: vi.fn(),
  downloadPaper: vi.fn(),
  openPaperInApp: vi.fn(),
  probePaperDownload: vi.fn(),
  copyTextToClipboard: vi.fn(),
}));
const { fetchHealth } = vi.hoisted(() => ({ fetchHealth: vi.fn() }));

vi.mock("./lib/authApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./lib/authApi")>()),
  fetchEmailAuthOptions,
  fetchMe,
  login,
  register,
  registerEmail,
  logout,
}));
vi.mock("./lib/papersApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./lib/papersApi")>()),
  fetchPapers,
  fetchQuestionBankCourses,
  downloadPaper,
  openPaperInApp,
  probePaperDownload,
  copyTextToClipboard,
}));
vi.mock("./lib/healthApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./lib/healthApi")>()),
  fetchHealth,
}));

const SAMPLE_PAPER: PaperItem = {
  id: "eng-2023-2024-final",
  title: "2023-2024学年第二学期《大学英语II》期末试卷",
  course: "大学英语",
  academic_year: "2023-2024",
  exam_type: "final",
  exam_date: "2024-06-20",
  download_url: "/api/papers/eng-2023-2024-final/download",
};

const originalUserAgent = navigator.userAgent;

function setUserAgent(ua: string) {
  Object.defineProperty(navigator, "userAgent", {
    value: ua,
    configurable: true,
  });
}

beforeEach(() => {
  setUserAgent(originalUserAgent);
  window.history.replaceState(null, "", "/");
  window.sessionStorage.clear();
  window.localStorage.clear();
  fetchMe.mockResolvedValue(null);
  fetchEmailAuthOptions.mockResolvedValue({
    siteKey: "test-site-key",
    region: "global",
    standardDailyLimit: 50,
  });
  fetchHealth.mockResolvedValue({ status: "ok", service: "hhu-exam-review" });
  fetchPapers.mockResolvedValue({ items: [SAMPLE_PAPER], total: 1 });
  fetchQuestionBankCourses.mockResolvedValue({ courses: {}, degraded: false });
  downloadPaper.mockResolvedValue(undefined);
  openPaperInApp.mockImplementation(() => undefined);
  probePaperDownload.mockResolvedValue(undefined);
  copyTextToClipboard.mockResolvedValue(true);
});

afterEach(() => {
  setUserAgent(originalUserAgent);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("R012：来源白名单与封面转化链路", () => {
  test("来源参数仅允许白名单值，非法值被丢弃", () => {
    expect(sanitizeAuthSource("cover_ask")).toBe("cover_ask");
    expect(sanitizeAuthSource("papers_empty")).toBe("papers_empty");
    expect(sanitizeAuthSource("javascript:alert(1)")).toBeNull();
    expect(sanitizeAuthSource("https://evil.example")).toBeNull();
    expect(buildAuthPath("register", "cover_ask")).toBe("/register?from=cover_ask");
    expect(buildAuthPath("login", null)).toBe("/login");
  });

  test("封面展示每日 50 次免费额度，输入问题回车带意图直达注册并透传来源且记录同源请求", async () => {
    const fetchSpy = vi.fn(() => Promise.resolve(new Response("", { status: 200 })));
    vi.stubGlobal("fetch", fetchSpy);

    render(<App />);

    expect(await screen.findByText(/每天赠送 50 次免费站内 AI 请求体验/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "免费注册体验 AI" })).toBeTruthy();

    const input = screen.getByLabelText("输入你想复习的课程或问题");
    fireEvent.change(input, { target: { value: "帮我复习高数B期末" } });
    fireEvent.submit(input.closest("form")!);

    expect(await screen.findByRole("heading", { name: "用邮箱注册" })).toBeTruthy();
    expect(window.location.pathname).toBe("/register");
    expect(window.location.search).toBe("?from=cover_ask");
    expect(screen.getByText(/帮我复习高数B期末/)).toBeTruthy();
    expect(readPendingAiIntent()).toEqual({ text: "帮我复习高数B期末", source: "cover_ask" });

    // 验证发出真实同源页面 GET 请求供 Nginx 日志统计
    expect(fetchSpy).toHaveBeenCalledWith(
      "/register?from=cover_ask",
      expect.objectContaining({ method: "GET", credentials: "same-origin" }),
    );

    // 注册 -> 登录 -> 找回密码互切均保留 ?from=cover_ask
    fireEvent.click(screen.getByRole("button", { name: "已有账号，去登录" }));
    expect(window.location.pathname).toBe("/login");
    expect(window.location.search).toBe("?from=cover_ask");

    fireEvent.click(screen.getByRole("button", { name: "忘记密码？" }));
    expect(window.location.pathname).toBe("/reset-password");
    expect(window.location.search).toBe("?from=cover_ask");

    // 切回访客进入试卷库会清理残留待问草稿
    fireEvent.click(screen.getByRole("button", { name: "访客进入试卷库" }));
    expect(readPendingAiIntent()).toBeNull();
  });

  test("浏览器返回离开登录注册流程时清理残留待问草稿，下次普通登录不再带入旧问题", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response("", { status: 200 }))));
    render(<App />);

    const input = await screen.findByLabelText("输入你想复习的课程或问题");
    fireEvent.change(input, { target: { value: "我要复习概率论" } });
    fireEvent.submit(input.closest("form")!);
    expect(await screen.findByRole("heading", { name: "用邮箱注册" })).toBeTruthy();
    expect(readPendingAiIntent()?.text).toBe("我要复习概率论");

    // 模拟浏览器按返回键回到根目录
    window.history.replaceState(null, "", "/");
    fireEvent(window, new PopStateEvent("popstate"));
    await waitFor(() => expect(readPendingAiIntent()).toBeNull());
  });

  test("整页回到封面后点击无题注册或登录入口会清理历史残留待问草稿", async () => {
    savePendingAiIntent("之前放弃的旧问题", "cover_ask");
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response("", { status: 200 }))));
    render(<App />);

    fireEvent.click(await screen.findByRole("button", { name: "登录" }));
    expect(await screen.findByRole("heading", { name: "登录学习工作区" })).toBeTruthy();
    expect(readPendingAiIntent()).toBeNull();
    expect(screen.queryByText(/之前放弃的旧问题/)).toBeNull();
  });
});

describe("R012：试卷库防重转化与两类空态精确区分", () => {
  test("未收录课程空态隐藏通用引导条并展示用 AI 复习主按钮；筛选过严空态不误报暂未收录", async () => {
    fetchPapers.mockImplementation(async (query?: { course?: string; examType?: string }) => {
      if (query?.course === "工程制图") {
        return { items: [], total: 0 };
      }
      if (query?.examType === "midterm") {
        return { items: [], total: 0 };
      }
      return { items: [SAMPLE_PAPER], total: 1 };
    });

    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "访客进入试卷库" }));
    expect(await screen.findByText("共 1 份试卷")).toBeTruthy();

    // 有结果时展示通用 AI 引导条
    expect(screen.getByLabelText("AI 复习入口")).toBeTruthy();

    // 普通浏览器下载成功后附轻量访客态承接按钮
    fireEvent.click(screen.getByRole("button", { name: "下载原始 PDF" }));
    expect(await screen.findByRole("button", { name: "免费注册，用 AI 复习这门课" })).toBeTruthy();

    // 搜索未收录课程“工程制图”
    fireEvent.change(screen.getByPlaceholderText(/高数B、大英/), { target: { value: "工程制图" } });
    fireEvent.click(screen.getByRole("button", { name: "查询试卷" }));

    expect(await screen.findByText("暂未收录「工程制图」的馆藏原卷")).toBeTruthy();
    expect(screen.getByRole("button", { name: "免费注册 / 登录，上传课件生成笔记与测试题" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "免费注册，让 AI 梳理「工程制图」重点" })).toBeTruthy();
    // 搜空主卡展示时必须隐藏上方通用引导条，避免同一区域重复出现 AI 入口
    expect(screen.queryByLabelText("AI 复习入口")).toBeNull();

    // 清空后改为筛选“期中”导致 0 份：绝不误报“暂未收录”
    fireEvent.click(screen.getByRole("button", { name: "查看全部馆藏课程" }));
    expect(await screen.findByText("共 1 份试卷")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("考试类型"), { target: { value: "midterm" } });
    fireEvent.click(screen.getByRole("button", { name: "查询试卷" }));

    expect(await screen.findByText("当前筛选条件下没有匹配试卷")).toBeTruthy();
    expect(screen.queryByText(/暂未收录/)).toBeNull();
    expect(screen.getByRole("button", { name: "查看全部类型" })).toBeTruthy();
  });

  test("带题残留后整页返回试卷库，再点无题入口「免费注册体验 AI」会清理旧草稿并展示承接提示", async () => {
    sessionStorage.setItem("hhu-exam-review.guest-entry", "yes");
    savePendingAiIntent("上一次放弃的高数问题", "papers_empty");
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response("", { status: 200 }))));

    render(<App />);
    expect(await screen.findByText("共 1 份试卷")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "免费注册体验 AI" }));
    expect(await screen.findByRole("heading", { name: "用邮箱注册" })).toBeTruthy();
    expect(window.location.search).toBe("?from=papers_banner");
    expect(readPendingAiIntent()).toBeNull();
    expect(screen.queryByText(/上一次放弃的高数问题/)).toBeNull();
    expect(screen.getByText(/注册后将直接进入「AI 复习」页/)).toBeTruthy();
  });

  test("未收录课程点访客态上传课件入口直达注册，承接提示指向 AI 复习单会话上传，且侧栏精简为 3 项", async () => {
    sessionStorage.setItem("hhu-exam-review.guest-entry", "yes");
    savePendingAiIntent("旧残留问题", "cover_ask");
    fetchPapers.mockImplementation(async (query?: { course?: string }) =>
      query?.course === "工程制图" ? { items: [], total: 0 } : { items: [SAMPLE_PAPER], total: 1 },
    );
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response("", { status: 200 }))));

    render(<App />);
    expect(await screen.findByText("共 1 份试卷")).toBeTruthy();

    // 侧栏主导航仅保留 3 项：AI 复习 / 试卷库 / 错题本，不再显示孤立的讲义笔记与学习记忆
    const mainNav = within(screen.getByRole("navigation", { name: "主导航" }));
    expect(mainNav.getByRole("button", { name: /AI 复习/ })).toBeTruthy();
    expect(mainNav.getByRole("button", { name: /试卷库/ })).toBeTruthy();
    expect(mainNav.getByRole("button", { name: /错题本/ })).toBeTruthy();
    expect(mainNav.queryByRole("button", { name: /讲义笔记|个人资料/ })).toBeNull();
    expect(mainNav.queryByRole("button", { name: /学习记忆/ })).toBeNull();

    fireEvent.change(screen.getByPlaceholderText(/高数B、大英/), { target: { value: "工程制图" } });
    fireEvent.click(screen.getByRole("button", { name: "查询试卷" }));
    fireEvent.click(await screen.findByRole("button", { name: "免费注册 / 登录，上传课件生成笔记与测试题" }));

    expect(await screen.findByRole("heading", { name: "用邮箱注册" })).toBeTruthy();
    expect(window.location.search).toBe("?from=papers_empty_material");
    expect(window.history.state).toEqual({ hhuAuthTarget: "conversations" });
    expect(readPendingAiIntent()).toBeNull();
    expect(screen.getByText(/注册后将直接进入「AI 复习」页.*生成章节笔记.*生成章节测试/)).toBeTruthy();

    // 切到登录页时，目标与承接文案自动切为登录后进入 AI 复习单会话上传
    fireEvent.click(screen.getByRole("button", { name: "已有账号，去登录" }));
    expect(window.location.pathname).toBe("/login");
    expect(window.location.search).toBe("?from=papers_empty_material");
    expect(window.history.state).toEqual({ hhuAuthTarget: "conversations" });
    expect(screen.getByText(/登录后将直接进入「AI 复习」页.*生成章节笔记.*生成章节测试/)).toBeTruthy();
  });

  test("搜索或下载已有真题库课程试卷时，引导条与下载承接自动升级为刷真题入口；无题库课程保持普通 AI 复习", async () => {
    const mathPaper: PaperItem = {
      id: "math-bi-20250116-final",
      title: "2024-2025学年第一学期《高等数学BⅠ》期末试题及答案",
      course: "高等数学",
      academic_year: "2024-2025",
      exam_type: "final",
      exam_date: "2025-01-16",
      download_url: "/api/papers/math-bi-20250116-final/download",
    };
    sessionStorage.setItem("hhu-exam-review.guest-entry", "yes");
    fetchQuestionBankCourses.mockResolvedValue({
      courses: {
        高等数学: 80,
        Python语言程序设计: 1152,
      },
      degraded: false,
    });
    fetchPapers.mockImplementation(async (query?: { course?: string }) => {
      if (query?.course === "高数B") {
        return { items: [mathPaper], total: 1 };
      }
      return { items: [SAMPLE_PAPER, mathPaper], total: 2 };
    });
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response("", { status: 200 }))));

    render(<App />);
    expect(await screen.findByText("共 2 份试卷")).toBeTruthy();
    // 全部课程态自然展示总真题数
    expect(await screen.findByText(/刷 1232 道历年真题/)).toBeTruthy();

    // 分别下载无真题库课程（大学英语）与有真题库课程（高等数学）的试卷
    const downloadBtns = screen.getAllByRole("button", { name: "下载原始 PDF" });
    fireEvent.click(downloadBtns[0]);
    expect(await screen.findByRole("button", { name: "免费注册，用 AI 复习这门课" })).toBeTruthy();

    fireEvent.click(downloadBtns[1]);
    expect(await screen.findByRole("button", { name: "免费注册，去刷这门课真题" })).toBeTruthy();

    // 按别名搜“高数B”命中单一课程《高等数学》：顶部引导条升级为 80 道历年真题刷题入口
    fireEvent.change(screen.getByPlaceholderText(/高数B、大英/), { target: { value: "高数B" } });
    fireEvent.click(screen.getByRole("button", { name: "查询试卷" }));
    expect(await screen.findByText(/「高等数学」已收录 80 道历年真题/)).toBeTruthy();
    const practiceBtn = screen.getByRole("button", { name: "免费注册，去刷「高等数学」真题" });

    fireEvent.click(practiceBtn);
    expect(await screen.findByRole("heading", { name: "用邮箱注册" })).toBeTruthy();
    expect(window.location.search).toBe("?from=papers_banner");
    expect(readPendingAiIntent()?.text).toBe("找一道高等数学历年真题，先让我自己做");
  });

  test("已有未发草稿或待传图片的空会话，从试卷库点上传课件切入时保留旧草稿并进入干净欢迎态", async () => {
    const emptyConv = {
      id: "conv-empty-draft",
      title: "新会话",
      created_at: "2026-12-21T10:00:00+08:00",
      updated_at: "2026-12-21T10:00:00+08:00",
    };
    window.localStorage.setItem("hhu-exam-review.current-conversation", emptyConv.id);
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        const path = url.split("?")[0];
        if (path === "/api/conversations") {
          return Response.json({ items: [emptyConv], total: 1 });
        }
        if (path === `/api/conversations/${emptyConv.id}`) {
          return Response.json({
            conversation: emptyConv,
            turns: [],
            active_problem: null,
            record: null,
            materials: [],
          });
        }
        if (path === `/api/conversations/${emptyConv.id}/materials`) {
          return Response.json({ items: [], total: 0 });
        }
        if (path === `/api/conversations/${emptyConv.id}/materials/progress`) {
          return Response.json({ items: [] });
        }
        if (path === "/api/usage/today") {
          return Response.json({
            date: "2026-12-21",
            reset_at: "2099-01-01T00:00:00+08:00",
            requests: { limit: 50, used: 0, remaining: 50 },
            images: { limit: 20, used: 0, remaining: 20 },
            site_exhausted: false,
            active_turn: false,
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    const onConsumed = vi.fn();
    const { rerender } = render(
      <ConversationWorkspace
        downloads={{}}
        onDownload={vi.fn()}
        onOpenRecord={vi.fn()}
        materialUploadHint={null}
        onMaterialUploadHintConsumed={onConsumed}
      />,
    );

    const textarea = (await screen.findByRole("textbox", { name: "学习指令" })) as HTMLTextAreaElement;
    // 在已建空会话里粘入高数题草稿
    fireEvent.change(textarea, { target: { value: "上一门课还没发的草稿" } });
    expect(textarea.value).toBe("上一门课还没发的草稿");

    // 模拟从试卷库为另一门课“工程制图”点上传课件切入 AI 复习
    rerender(
      <ConversationWorkspace
        downloads={{}}
        onDownload={vi.fn()}
        onOpenRecord={vi.fn()}
        materialUploadHint={{ course: "工程制图", seq: 1 }}
        onMaterialUploadHintConsumed={onConsumed}
      />,
    );

    // 切入干净新欢迎态：旧草稿被剥离清空，提示文案指向真实会话按钮名
    await waitFor(() => expect(textarea.value).toBe(""));
    expect(onConsumed).toHaveBeenCalledTimes(1);
    expect(
      screen.getByText(/上传《工程制图》课件 PDF，上传后点击「生成章节笔记」或「生成章节测试」/),
    ).toBeTruthy();

    // 切回原来的空会话，旧草稿完整保留未丢失
    fireEvent.click(screen.getByRole("button", { name: "会话列表" }));
    fireEvent.click(screen.getByRole("button", { name: /新会话/ }));
    await waitFor(() =>
      expect(
        (screen.getByRole("textbox", { name: "学习指令" }) as HTMLTextAreaElement).value,
      ).toBe("上一门课还没发的草稿"),
    );
  });
});

describe("R012：登录后零摩擦首聊、同步锁防重入与仅预填不自动扣额", () => {
  test("无历史会话时外部待问草稿仅预填并清 sessionStorage，双击发送仅创建 1 次会话", async () => {
    savePendingAiIntent("我要复习工程制图", "papers_empty");
    let resolveCreate: ((resp: Response) => void) | null = null;
    const createCalls: string[] = [];
    const turnCalls: string[] = [];

    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      const path = url.split("?")[0];
      if (path === "/api/conversations" && (!init?.method || init.method === "GET")) {
        return Response.json({ items: [], total: 0 });
      }
      if (path === "/api/conversations" && init?.method === "POST") {
        createCalls.push(path);
        return await new Promise<Response>((resolve) => {
          resolveCreate = resolve;
        });
      }
      if (path === "/api/conversations/conv-new/turns" && init?.method === "POST") {
        turnCalls.push(path);
        const body =
          'event: result\ndata: {"request_id":"req-1","kind":"dynamic","business_status":"succeeded","assistant_message":"好的，我们来复习工程制图。","result":null}\n\n';
        return new Response(body, {
          status: 200,
          headers: { "Content-Type": "text/event-stream" },
        });
      }
      if (path === "/api/conversations/conv-new" && (!init?.method || init.method === "GET")) {
        return Response.json({
          conversation: {
            id: "conv-new",
            title: "我要复习工程制图",
            created_at: "2026-12-21T10:00:00+08:00",
            updated_at: "2026-12-21T10:00:01+08:00",
          },
          turns: [],
          active_problem: null,
          record: null,
        });
      }
      if (path === "/api/usage/today") {
        return Response.json({
          date: "2026-12-21",
          reset_at: "2099-01-01T00:00:00+08:00",
          requests: { limit: 50, used: 0, remaining: 50 },
          images: { limit: 20, used: 0, remaining: 20 },
          site_exhausted: false,
          active_turn: false,
        });
      }
      throw new Error(`Unexpected fetch: ${init?.method ?? "GET"} ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    const onConsumed = vi.fn(() => clearPendingAiIntent());
    render(
      <ConversationWorkspace
        downloads={{}}
        onDownload={vi.fn()}
        onOpenRecord={vi.fn()}
        pendingPrompt={{ text: "我要复习工程制图", seq: 1 }}
        onPendingPromptConsumed={onConsumed}
      />,
    );

    // 无会话时输入框直接可用且预填外部草稿，绝不自动建会话或自动发模型请求
    const textarea = (await screen.findByRole("textbox", { name: "学习指令" })) as HTMLTextAreaElement;
    await waitFor(() => expect(textarea.value).toBe("我要复习工程制图"));
    expect(onConsumed).toHaveBeenCalledTimes(1);
    expect(readPendingAiIntent()).toBeNull();
    expect(createCalls).toHaveLength(0);
    expect(turnCalls).toHaveLength(0);

    // 连续双击发送按钮：同步锁确保只创建 1 个会话、只发 1 轮
    const sendBtn = screen.getByRole("button", { name: "发送" });
    fireEvent.click(sendBtn);
    fireEvent.click(sendBtn);
    await waitFor(() => expect(createCalls).toHaveLength(1));

    resolveCreate!(
      Response.json(
        {
          id: "conv-new",
          title: "新会话",
          created_at: "2026-12-21T10:00:00+08:00",
          updated_at: "2026-12-21T10:00:00+08:00",
        },
        { status: 201 },
      ),
    );

    await waitFor(() => expect(turnCalls).toHaveLength(1));
    expect(createCalls).toHaveLength(1);
  });

  test("无会话欢迎态已有文字或待传图片时，外部刷真题与上传课件都会暂存旧输入不混发，且可一键恢复", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        const path = url.split("?")[0];
        if (path === "/api/conversations") return Response.json({ items: [], total: 0 });
        if (path === "/api/usage/today") {
          return Response.json({
            date: "2026-12-21",
            reset_at: "2099-01-01T00:00:00+08:00",
            requests: { limit: 50, used: 0, remaining: 50 },
            images: { limit: 20, used: 0, remaining: 20 },
            site_exhausted: false,
            active_turn: false,
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );
    const originalCreateObjectURL = URL.createObjectURL;
    const originalRevokeObjectURL = URL.revokeObjectURL;
    URL.createObjectURL = vi.fn(() => "blob:r012-unbound-img");
    URL.revokeObjectURL = vi.fn();

    try {
      const { rerender } = render(
        <ConversationWorkspace downloads={{}} onDownload={vi.fn()} onOpenRecord={vi.fn()} />,
      );
      const textarea = (await screen.findByRole("textbox", { name: "学习指令" })) as HTMLTextAreaElement;
      fireEvent.change(textarea, { target: { value: "我自己手打了一半的题" } });
      const fileInput = screen.getByLabelText("选择附件") as HTMLInputElement;
      const imageFile = new File(["fake-png"], "old-question.png", { type: "image/png" });
      fireEvent.change(fileInput, { target: { files: [imageFile] } });
      expect(await screen.findByText("old-question.png")).toBeTruthy();

      // 场景 1：无会话带草稿 A 和图片 A 时，从试卷库点刷真题 → 暂存 A，填入新问题且不混带旧图
      const onConsumed = vi.fn();
      rerender(
        <ConversationWorkspace
          downloads={{}}
          onDownload={vi.fn()}
          onOpenRecord={vi.fn()}
          pendingPrompt={{ text: "找一道高等数学历年真题，先让我自己做", seq: 2 }}
          onPendingPromptConsumed={onConsumed}
        />,
      );

      await waitFor(() => expect(onConsumed).toHaveBeenCalledTimes(1));
      expect(textarea.value).toBe("找一道高等数学历年真题，先让我自己做");
      expect(screen.queryByText("old-question.png")).toBeNull();

      // 场景 2：用户编辑新草稿 B 后连续再次切换去上传课件 → B 入栈，A 绝不被覆盖丢失
      fireEvent.change(textarea, { target: { value: "第二份未发草稿 B" } });
      const onUploadConsumed = vi.fn();
      rerender(
        <ConversationWorkspace
          downloads={{}}
          onDownload={vi.fn()}
          onOpenRecord={vi.fn()}
          materialUploadHint={{ course: "工程制图", seq: 3 }}
          onMaterialUploadHintConsumed={onUploadConsumed}
        />,
      );
      await waitFor(() => expect(onUploadConsumed).toHaveBeenCalledTimes(1));
      expect(textarea.value).toBe("");
      expect(screen.queryByText("old-question.png")).toBeNull();
      expect(screen.getByRole("button", { name: "恢复上次未发草稿（剩余 2 条）" })).toBeTruthy();

      // 场景 3：恢复前在当前输入框写了草稿 C，点恢复先拿回 B 且把 C 保留进队列，再依次可找回 A（含图片）和 C
      fireEvent.change(textarea, { target: { value: "恢复前刚写的草稿 C" } });
      fireEvent.click(screen.getByRole("button", { name: "恢复上次未发草稿（剩余 2 条）" }));
      expect(textarea.value).toBe("第二份未发草稿 B");

      // 再恢复一次找回最初的 A（含旧图片）
      fireEvent.click(screen.getByRole("button", { name: "恢复上次未发草稿（剩余 2 条）" }));
      expect(textarea.value).toBe("我自己手打了一半的题");
      expect(await screen.findByText("old-question.png")).toBeTruthy();

      // 再恢复一次找回恢复前写的 C（验证恢复操作也不会丢当前输入）
      fireEvent.click(screen.getByRole("button", { name: "恢复上次未发草稿（剩余 2 条）" }));
      expect(textarea.value).toBe("恢复前刚写的草稿 C");
    } finally {
      URL.createObjectURL = originalCreateObjectURL;
      URL.revokeObjectURL = originalRevokeObjectURL;
    }
  });

  test("首发慢建会话期间禁用恢复草稿按钮，待取消或完成后才允许恢复，绝不串会话", async () => {
    let resolveCreate: ((resp: Response) => void) | null = null;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const path = url.split("?")[0];
        if (path === "/api/conversations" && (!init?.method || init.method === "GET")) {
          return Response.json({ items: [], total: 0 });
        }
        if (path === "/api/conversations" && init?.method === "POST") {
          return await new Promise<Response>((resolve, reject) => {
            resolveCreate = resolve;
            init.signal?.addEventListener("abort", () => {
              reject(new DOMException("Aborted", "AbortError"));
            });
          });
        }
        if (path === "/api/usage/today") {
          return Response.json({
            date: "2026-12-21",
            reset_at: "2099-01-01T00:00:00+08:00",
            requests: { limit: 50, used: 0, remaining: 50 },
            images: { limit: 20, used: 0, remaining: 20 },
            site_exhausted: false,
            active_turn: false,
          });
        }
        throw new Error(`Unexpected fetch: ${init?.method ?? "GET"} ${url}`);
      }),
    );

    const { rerender } = render(
      <ConversationWorkspace downloads={{}} onDownload={vi.fn()} onOpenRecord={vi.fn()} />,
    );
    const textarea = (await screen.findByRole("textbox", { name: "学习指令" })) as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: "旧草稿 A" } });

    rerender(
      <ConversationWorkspace
        downloads={{}}
        onDownload={vi.fn()}
        onOpenRecord={vi.fn()}
        pendingPrompt={{ text: "新问题 B", seq: 1 }}
        onPendingPromptConsumed={vi.fn()}
      />,
    );
    await waitFor(() => expect(textarea.value).toBe("新问题 B"));

    // 发送新问题 B，建会话请求挂起中：恢复按钮必须禁用，点击不会覆盖当前输入
    fireEvent.click(screen.getByRole("button", { name: "发送" }));
    const restoreBtn = (await screen.findByRole("button", { name: "恢复上次未发草稿" })) as HTMLButtonElement;
    await waitFor(() => expect(restoreBtn.disabled).toBe(true));
    fireEvent.click(restoreBtn);
    expect(textarea.value).toBe("新问题 B");

    // 点击停止取消慢建会话后，恢复按钮重新可用并可安全找回旧草稿 A
    fireEvent.click(await screen.findByRole("button", { name: "停止" }));
    await waitFor(() => expect(restoreBtn.disabled).toBe(false));
    fireEvent.click(restoreBtn);
    expect(textarea.value).toBe("旧草稿 A");
    expect(resolveCreate).not.toBeNull();
  });

  test("实际点击停止按钮、切到其他视图及建会话响应丢失重试的幂等保护", async () => {
    const createBodies: Array<{ client_conversation_id?: string }> = [];
    const turnCalls: string[] = [];
    let pendingResolve = null as ((resp: Response) => void) | null;
    const resolvePending = (resp: Response) => {
      pendingResolve?.(resp);
    };
    let mode: "hang" | "fail-once" | "ok" = "hang";

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const path = url.split("?")[0];
        if (path === "/api/conversations" && (!init?.method || init.method === "GET")) {
          return Response.json({ items: [], total: 0 });
        }
        if (path === "/api/conversations" && init?.method === "POST") {
          const parsed = JSON.parse(String(init.body ?? "{}")) as { client_conversation_id?: string };
          createBodies.push(parsed);
          if (mode === "fail-once") {
            mode = "ok";
            throw new TypeError("network lost after server insert");
          }
          if (mode === "ok") {
            return Response.json(
              {
                id: parsed.client_conversation_id ?? "conv-ok",
                title: "新会话",
                created_at: "2026-12-21T10:00:00+08:00",
                updated_at: "2026-12-21T10:00:00+08:00",
              },
              { status: 201 },
            );
          }
          return await new Promise<Response>((resolve, reject) => {
            pendingResolve = resolve;
            init.signal?.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")));
          });
        }
        if (path.endsWith("/turns")) {
          turnCalls.push(path);
          return new Response(
            'event: result\ndata: {"request_id":"req-ok","kind":"dynamic","business_status":"succeeded","assistant_message":"ok","result":null}\n\n',
            { status: 200, headers: { "Content-Type": "text/event-stream" } },
          );
        }
        if (path.startsWith("/api/conversations/")) {
          return Response.json({
            conversation: {
              id: createBodies[createBodies.length - 1]?.client_conversation_id ?? "conv-ok",
              title: "新会话",
              created_at: "2026-12-21T10:00:00+08:00",
              updated_at: "2026-12-21T10:00:00+08:00",
            },
            turns: [],
            active_problem: null,
            record: null,
          });
        }
        if (path === "/api/usage/today") {
          return Response.json({
            date: "2026-12-21",
            reset_at: "2099-01-01T00:00:00+08:00",
            requests: { limit: 50, used: 0, remaining: 50 },
            images: { limit: 20, used: 0, remaining: 20 },
            site_exhausted: false,
            active_turn: false,
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    const { rerender } = render(
      <ConversationWorkspace active={true} downloads={{}} onDownload={vi.fn()} onOpenRecord={vi.fn()} />,
    );

    // 1. 实际点击「停止」取消等待中的建会话，不发出首轮
    fireEvent.click(await screen.findByRole("button", { name: "我要复习高数期末" }));
    const stopBtn = await screen.findByRole("button", { name: "停止" });
    fireEvent.click(stopBtn);
    await new Promise((r) => setTimeout(r, 20));
    expect(turnCalls).toHaveLength(0);

    // 2. 切到试卷库（active=false）中止等待中的建会话，迟到响应不发出首轮
    fireEvent.click(screen.getByRole("button", { name: "我要复习高数期末" }));
    await waitFor(() => expect(createBodies.length).toBe(2));
    rerender(
      <ConversationWorkspace active={false} downloads={{}} onDownload={vi.fn()} onOpenRecord={vi.fn()} />,
    );
    resolvePending(
      Response.json(
        {
          id: createBodies[1].client_conversation_id,
          title: "新会话",
          created_at: "2026-12-21T10:00:00+08:00",
          updated_at: "2026-12-21T10:00:00+08:00",
        },
        { status: 201 },
      ),
    );
    await new Promise((r) => setTimeout(r, 20));
    expect(turnCalls).toHaveLength(0);

    // 3. 切回后模拟响应丢失再重试：两次请求携带同一个 client_conversation_id 实现幂等复用
    mode = "fail-once";
    rerender(
      <ConversationWorkspace active={true} downloads={{}} onDownload={vi.fn()} onOpenRecord={vi.fn()} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "我要复习高数期末" }));
    await waitFor(() => expect(createBodies.length).toBe(3));
    const lostKey = createBodies[2].client_conversation_id;
    expect(lostKey).toMatch(/^[0-9a-f-]{36}$/i);

    fireEvent.click(screen.getByRole("button", { name: "我要复习高数期末" }));
    await waitFor(() => expect(turnCalls).toHaveLength(1));
    expect(createBodies[3].client_conversation_id).toBe(lostKey);
    expect(turnCalls[0]).toBe(`/api/conversations/${lostKey}/turns`);
  });

  test("从试卷库点侧栏新建 AI 复习先切页再真正创建会话；双 PDF 入口共用同步上传锁", async () => {
    const createCalls: string[] = [];
    const uploadCalls: string[] = [];
    let resolveCreate: ((resp: Response) => void) | null = null;
    fetchMe.mockResolvedValue({
      id: "user-r012",
      username: "tester",
      created_at: "2026-12-21T10:00:00+08:00",
    });

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const path = url.split("?")[0];
        if (path === "/api/conversations" && (!init?.method || init.method === "GET")) {
          return Response.json({ items: [], total: 0 });
        }
        if (path === "/api/conversations" && init?.method === "POST") {
          createCalls.push(path);
          return await new Promise<Response>((resolve) => {
            resolveCreate = resolve;
          });
        }
        if (path.endsWith("/materials/upload")) {
          uploadCalls.push(path);
          return Response.json({
            item: {
              material: {
                id: "m-1",
                display_name: "a.pdf",
                page_count: 3,
                is_exam: false,
              },
            },
          });
        }
        if (path.startsWith("/api/conversations/")) {
          return Response.json({
            conversation: {
              id: "conv-from-papers",
              title: "新会话",
              created_at: "2026-12-21T10:00:00+08:00",
              updated_at: "2026-12-21T10:00:00+08:00",
            },
            turns: [],
            active_problem: null,
            record: null,
          });
        }
        if (path === "/api/learning-memory/courses") return Response.json({ items: [], pending: 0 });
        if (path === "/api/mistake-records") return Response.json({ items: [], total: 0 });
        if (path === "/api/usage/today") {
          return Response.json({
            date: "2026-12-21",
            reset_at: "2099-01-01T00:00:00+08:00",
            requests: { limit: 50, used: 0, remaining: 50 },
            images: { limit: 20, used: 0, remaining: 20 },
            site_exhausted: false,
            active_turn: false,
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    render(<App />);
    const mainNav = within(await screen.findByRole("navigation", { name: "主导航" }));
    fireEvent.click(mainNav.getByRole("button", { name: "试卷库" }));
    expect(await screen.findByText("共 1 份试卷")).toBeTruthy();

    // 在试卷库视图点侧栏「新建 AI 复习」：先切页，激活后必须真正发起建会话请求
    fireEvent.click(screen.getByRole("button", { name: "新建 AI 复习" }));
    await waitFor(() => expect(createCalls).toHaveLength(1));

    const finishCreate = resolveCreate as ((resp: Response) => void) | null;
    finishCreate?.(
      Response.json(
        {
          id: "conv-from-papers",
          title: "新会话",
          created_at: "2026-12-21T10:00:00+08:00",
          updated_at: "2026-12-21T10:00:00+08:00",
        },
        { status: 201 },
      ),
    );
    expect(await screen.findByText(/这是新会话/)).toBeTruthy();

    // 欢迎区和编辑器同时选 PDF 时共用同步上传锁，不重复提交第二份文件
    const starterInput = screen.getByLabelText("上传课件或讲义 PDF") as HTMLInputElement;
    const composerInput = screen.getByLabelText("选择附件") as HTMLInputElement;
    const pdfA = new File(["%PDF-1.4 A"], "a.pdf", { type: "application/pdf" });
    const pdfB = new File(["%PDF-1.4 B"], "b.pdf", { type: "application/pdf" });
    fireEvent.change(starterInput, { target: { files: [pdfA] } });
    fireEvent.change(composerInput, { target: { files: [pdfB] } });
    await waitFor(() => expect(uploadCalls).toHaveLength(1));
  });

  test("旧回答进行中带外部草稿切到新草稿时清理 live 状态，发送按钮不被卡死", async () => {
    const convA = {
      id: "conv-running",
      title: "进行中会话",
      created_at: "2026-12-21T10:00:00+08:00",
      updated_at: "2026-12-21T10:00:00+08:00",
    };
    window.localStorage.setItem("hhu-exam-review.current-conversation", convA.id);
    let resolveTurnA: ((resp: Response) => void) | null = null;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const path = url.split("?")[0];
        if (path === "/api/conversations" && (!init?.method || init.method === "GET")) {
          return Response.json({ items: [convA], total: 1 });
        }
        if (path === "/api/conversations/conv-running" && (!init?.method || init.method === "GET")) {
          return Response.json({ conversation: convA, turns: [], active_problem: null, record: null });
        }
        if (path === "/api/conversations/conv-running/turns" && init?.method === "POST") {
          return await new Promise<Response>((resolve, reject) => {
            resolveTurnA = resolve;
            init.signal?.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")));
          });
        }
        if (path === "/api/usage/today") {
          return Response.json({
            date: "2026-12-21",
            reset_at: "2099-01-01T00:00:00+08:00",
            requests: { limit: 50, used: 0, remaining: 50 },
            images: { limit: 20, used: 0, remaining: 20 },
            site_exhausted: false,
            active_turn: false,
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    const { rerender } = render(
      <ConversationWorkspace downloads={{}} onDownload={vi.fn()} onOpenRecord={vi.fn()} />,
    );
    await screen.findByText(/这是新会话/);
    fireEvent.click(screen.getByRole("button", { name: "我要复习高数期末" }));
    await waitFor(() => expect(resolveTurnA).not.toBeNull());
    expect((screen.getByRole("button", { name: "处理中…" }) as HTMLButtonElement).disabled).toBe(true);

    // 旧轮次尚在进行中，从试卷库带入新待问草稿：必须清理旧 live/submitting，新草稿立即可发送
    rerender(
      <ConversationWorkspace
        downloads={{}}
        onDownload={vi.fn()}
        onOpenRecord={vi.fn()}
        pendingPrompt={{ text: "我要复习工程制图", seq: 9 }}
        onPendingPromptConsumed={vi.fn()}
      />,
    );

    const textarea = (await screen.findByRole("textbox", { name: "学习指令" })) as HTMLTextAreaElement;
    await waitFor(() => expect(textarea.value).toBe("我要复习工程制图"));
    const sendButton = screen.getByRole("button", { name: "发送" }) as HTMLButtonElement;
    expect(sendButton.disabled).toBe(false);
  });

  test("等待自动建会话期间用户点取消，迟到响应不会继续提交首轮", async () => {
    let resolveCreate: ((resp: Response) => void) | null = null;
    const turnCalls: string[] = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const path = url.split("?")[0];
        if (path === "/api/conversations" && (!init?.method || init.method === "GET")) {
          return Response.json({ items: [], total: 0 });
        }
        if (path === "/api/conversations" && init?.method === "POST") {
          return await new Promise<Response>((resolve) => {
            resolveCreate = resolve;
          });
        }
        if (path.endsWith("/turns")) {
          turnCalls.push(path);
          return new Response("", { status: 200 });
        }
        if (path === "/api/usage/today") {
          return Response.json({
            date: "2026-12-21",
            reset_at: "2099-01-01T00:00:00+08:00",
            requests: { limit: 50, used: 0, remaining: 50 },
            images: { limit: 20, used: 0, remaining: 20 },
            site_exhausted: false,
            active_turn: false,
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    const { unmount } = render(
      <ConversationWorkspace downloads={{}} onDownload={vi.fn()} onOpenRecord={vi.fn()} />,
    );
    const starter = await screen.findByRole("button", { name: "我要复习高数期末" });
    fireEvent.click(starter);
    await waitFor(() => expect(resolveCreate).not.toBeNull());

    // 建会话尚未返回前用户离开/卸载组件
    unmount();
    resolveCreate!(
      Response.json(
        {
          id: "conv-late",
          title: "新会话",
          created_at: "2026-12-21T10:00:00+08:00",
          updated_at: "2026-12-21T10:00:00+08:00",
        },
        { status: 201 },
      ),
    );
    await new Promise((r) => setTimeout(r, 20));
    expect(turnCalls).toHaveLength(0);
  });
});

describe("R012：微信 / QQ 内置浏览器下载兼容与聊天防重", () => {
  test("UA 识别精确区分微信、QQ 内置 WebView 与独立手机 QQ 浏览器", () => {
    expect(detectInAppBrowser("Mozilla/5.0 MicroMessenger/8.0.50")).toBe("wechat");
    expect(detectInAppBrowser("Mozilla/5.0 QQ/8.9.90.12345 NetType/WIFI")).toBe("qq");
    expect(detectInAppBrowser("Mozilla/5.0 MQQBrowser/14.1 Mobile Safari/537.36")).toBeNull();
    expect(detectInAppBrowser("Mozilla/5.0 Chrome/131.0.0.0 Safari/537.36")).toBeNull();
  });

  test("微信内置浏览器不走 Blob、顶部为复制网站链接、卡片提供复制试卷下载链接与失败长按降级及检查重试", async () => {
    setUserAgent("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) MicroMessenger/8.0.50");
    copyTextToClipboard.mockResolvedValueOnce(true).mockResolvedValueOnce(false);
    probePaperDownload.mockRejectedValueOnce(
      new PapersApiError("该试卷的原始文件不存在或不可读取。", 404),
    );

    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "访客进入试卷库" }));
    expect(await screen.findByText("共 1 份试卷")).toBeTruthy();

    // 顶部通用提示条明确为“复制网站链接”
    const copySiteBtn = screen.getByRole("button", { name: "复制网站链接" });
    fireEvent.click(copySiteBtn);
    expect(await screen.findByRole("button", { name: "已复制网站链接" })).toBeTruthy();

    // 点击卡片打开原始 PDF：不调用 downloadPaper（Blob），不显示“已开始下载”，但在直开反馈区保留复习入口
    fireEvent.click(screen.getByRole("button", { name: "打开原始 PDF" }));
    expect(openPaperInApp).toHaveBeenCalledWith(SAMPLE_PAPER);
    expect(downloadPaper).not.toHaveBeenCalled();
    expect(screen.queryByText(/已开始下载/)).toBeNull();
    expect(screen.getByRole("button", { name: "免费注册，用 AI 复习这门课" })).toBeTruthy();

    // 卡片复制退路带走本卷绝对下载直链，剪贴板失败时显示可长按复制地址
    fireEvent.click(screen.getByRole("button", { name: "复制试卷下载链接" }));
    const fallbackInput = (await screen.findByLabelText("试卷下载链接")) as HTMLInputElement;
    expect(fallbackInput.value).toBe(
      `${window.location.origin}/api/papers/eng-2023-2024-final/download`,
    );
    expect(fallbackInput.value).not.toContain("disposition=inline");

    // 检查原卷状态：先验证 404 错误在页内清晰提示后端真实错误原因
    fireEvent.click(screen.getByRole("button", { name: "检查原卷状态" }));
    await waitFor(() =>
      expect(screen.getByRole("alert").textContent).toContain("该试卷的原始文件不存在或不可读取"),
    );

    // 再次打开后探活通过：绝不异步调用 openPaperInApp，区分“原卷检查正常”与“仅服务响应正常”
    openPaperInApp.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "重新打开" }));
    expect(openPaperInApp).toHaveBeenCalledTimes(1);
    probePaperDownload.mockResolvedValueOnce("verified");
    fireEvent.click(screen.getByRole("button", { name: "检查原卷状态" }));
    expect(await screen.findByText(/原卷检查正常，请再次点击上方「打开原始 PDF」/)).toBeTruthy();
    expect(openPaperInApp).toHaveBeenCalledTimes(1);

    probePaperDownload.mockResolvedValueOnce("unverified");
    fireEvent.click(screen.getByRole("button", { name: "检查原卷状态" }));
    expect(await screen.findByText(/服务响应正常（当前浏览器无法预检文件内容）/)).toBeTruthy();
    expect(screen.queryByText(/原卷检查正常/)).toBeNull();
  });

  test("微信内置浏览器直开已有真题库课程原卷时，反馈区展示刷真题按钮并带出刷题指令；题库拉取临时失败后可重试", async () => {
    setUserAgent("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) MicroMessenger/8.0.50");
    const mathPaper: PaperItem = {
      id: "math-bi-20250116-final",
      title: "2024-2025学年第一学期《高等数学BⅠ》期末试题及答案",
      course: "高等数学",
      academic_year: "2024-2025",
      exam_type: "final",
      exam_date: "2025-01-16",
      download_url: "/api/papers/math-bi-20250116-final/download",
    };
    fetchPapers.mockResolvedValue({ items: [mathPaper], total: 1 });
    // 首次拉取题库返回 degraded=true 缺项结果（200 降级），先展示已有题数但不锁死重试；再次进入试卷库自动补全
    fetchQuestionBankCourses
      .mockResolvedValueOnce({ courses: { 大学物理: 182 }, degraded: true })
      .mockResolvedValueOnce({ courses: { 大学物理: 182, 高等数学: 80 }, degraded: false });
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response("", { status: 200 }))));

    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "访客进入试卷库" }));
    expect(await screen.findByText("共 1 份试卷")).toBeTruthy();
    expect(await screen.findByText(/刷 182 道历年真题/)).toBeTruthy();
    expect(fetchQuestionBankCourses).toHaveBeenCalledTimes(1);

    // 离开再回到试卷库，上次降级未锁死，自动重试并补全到 262 道真题（含高数 80 道）
    fireEvent.click(screen.getByRole("button", { name: "登录" }));
    expect(await screen.findByRole("heading", { name: "登录学习工作区" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "访客进入试卷库" }));
    expect(await screen.findByText(/刷 262 道历年真题/)).toBeTruthy();
    expect(fetchQuestionBankCourses).toHaveBeenCalledTimes(2);

    // 微信直开高数原卷：不报已开始下载，但在直开反馈区展示刷真题入口并带出刷题指令
    fireEvent.click(screen.getByRole("button", { name: "打开原始 PDF" }));
    expect(screen.queryByText(/已开始下载/)).toBeNull();
    const wechatPracticeBtn = await screen.findByRole("button", { name: "免费注册，去刷这门课真题" });
    fireEvent.click(wechatPracticeBtn);
    expect(await screen.findByRole("heading", { name: "用邮箱注册" })).toBeTruthy();
    expect(window.location.search).toBe("?from=paper_download");
    expect(readPendingAiIntent()?.text).toBe(
      "正在看《2024-2025学年第一学期《高等数学BⅠ》期末试题及答案》，给我找一道高等数学历年真题先让我自己做",
    );
  });

  test("probePaperDownload 严格校验 5 字节 %PDF- 文件头，拒绝伪造正文与 HTML 页面并取消剩余流", async () => {
    const actualPapersApi = await vi.importActual<typeof import("./lib/papersApi")>("./lib/papersApi");
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("<html>login</html>", { status: 200, headers: { "Content-Type": "text/html" } })),
    );
    await expect(actualPapersApi.probePaperDownload(SAMPLE_PAPER)).rejects.toThrow("不是有效的 PDF");

    // 200 application/pdf 但正文为 "%not-a-pdf" 必须拦截
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("%not-a-pdf", { status: 200, headers: { "Content-Type": "application/pdf" } })),
    );
    await expect(actualPapersApi.probePaperDownload(SAMPLE_PAPER)).rejects.toThrow("校验未通过");

    // 206 application/pdf 且以 %PDF- 开头才返回 verified
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("%PDF-", { status: 206, headers: { "Content-Type": "application/pdf" } })),
    );
    await expect(actualPapersApi.probePaperDownload(SAMPLE_PAPER)).resolves.toBe("verified");

    // 无流式 reader 且代理忽略 Range 返回 200 整卷：不得调用 arrayBuffer()，需中止请求并返回 unverified
    const fullArrayBufferSpy = vi.fn(async () => new Uint8Array(1024 * 1024).buffer);
    let capturedSignal: AbortSignal | undefined;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: string, init?: RequestInit) => {
        capturedSignal = init?.signal ?? undefined;
        return {
          ok: true,
          status: 200,
          headers: new Headers({
            "Content-Type": "application/pdf",
            "Content-Length": String(1024 * 1024),
          }),
          body: null,
          arrayBuffer: fullArrayBufferSpy,
        } as unknown as Response;
      }),
    );
    await expect(actualPapersApi.probePaperDownload(SAMPLE_PAPER)).resolves.toBe("unverified");
    expect(fullArrayBufferSpy).not.toHaveBeenCalled();
    expect(capturedSignal?.aborted).toBe(true);

    // 无流式 reader 但响应明确限定在 bytes 0-4（206）：仍读取前 5 字节并拒绝伪正文
    const boundedArrayBufferSpy = vi.fn(async () => new TextEncoder().encode("%not-").buffer);
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => ({
        ok: true,
        status: 206,
        headers: new Headers({
          "Content-Type": "application/pdf",
          "Content-Range": "bytes 0-4/1048576",
        }),
        body: null,
        arrayBuffer: boundedArrayBufferSpy,
      }) as unknown as Response),
    );
    await expect(actualPapersApi.probePaperDownload(SAMPLE_PAPER)).rejects.toThrow("校验未通过");
    expect(boundedArrayBufferSpy).toHaveBeenCalledTimes(1);
  });

  test("聊天中同一份试卷出现在多个轮次时，微信兼容提示只跟随本次点击的那一张卡片", () => {
    const result = {
      type: "result" as const,
      kind: "found" as const,
      message: "找到 1 份试卷",
      filters: { course: "大学英语", exam_type: null },
      total: 1,
      items: [SAMPLE_PAPER],
    };
    const downloads = {
      "turn-2:eng-2023-2024-final": {
        phase: "in_app_opened" as const,
        inAppBrowser: "wechat" as const,
      },
    };
    const { container } = render(
      <div>
        <div data-testid="turn-1">
          <QueryResult
            result={result}
            downloads={downloads}
            cardKeyPrefix="turn-1"
            inAppBrowser="wechat"
            onDownload={vi.fn()}
          />
        </div>
        <div data-testid="turn-2">
          <QueryResult
            result={result}
            downloads={downloads}
            cardKeyPrefix="turn-2"
            inAppBrowser="wechat"
            onDownload={vi.fn()}
          />
        </div>
      </div>,
    );

    const turn1 = within(screen.getByTestId("turn-1"));
    const turn2 = within(screen.getByTestId("turn-2"));
    expect(turn1.queryByRole("button", { name: "复制试卷下载链接" })).toBeNull();
    expect(turn2.getByRole("button", { name: "复制试卷下载链接" })).toBeTruthy();
    expect(container.querySelectorAll(".paper-inapp-panel")).toHaveLength(1);
  });
});

describe("R012：屏蔽内部调度红条与防重复大红框", () => {
  test("ConversationTurn 隐藏内部 skipped 防重条；已有正文时隐藏 MODEL_RESPONSE_INVALID 生硬报错", () => {
    const turn = {
      request_id: "req-partial-1",
      seq: 1,
      kind: "dynamic" as const,
      query: "我要复习工程制图",
      status: "completed" as const,
      business_status: "partial" as const,
      started_at: "2026-12-21T10:36:37+08:00",
      finished_at: "2026-12-21T10:36:53+08:00",
      assistant_message: "## 一、考前重点梳理\n\n**1. 投影基础**",
      result: null,
      tutoring: null,
      error: null,
      composite_results: [
        {
          action: "introduce",
          status: "success" as const,
          message: "已确认复习科目为【工程制图】",
        },
        {
          action: "generate_exercise",
          status: "failed" as const,
          message: "模型返回的内容不符合约定，请重试。",
          details: { error_code: "MODEL_RESPONSE_INVALID", retryable: true },
        },
        {
          action: "generate_exercise",
          status: "failed" as const,
          message: "“生成练习”本轮已经处理过，未重复执行。",
          details: { skipped: true },
        },
      ],
    };

    const { rerender } = render(
      <ul>
        <ConversationTurn
          turn={turn}
          onDownload={vi.fn()}
          onRetry={vi.fn()}
          onFeedback={vi.fn()}
          onRecord={vi.fn()}
          onCorrect={vi.fn()}
          onSupplement={vi.fn()}
          onNew={vi.fn()}
          onIntentChoice={vi.fn()}
          onOpenRecord={vi.fn()}
          busy={false}
        />
      </ul>,
    );

    expect(screen.getByRole("heading", { name: "一、考前重点梳理" })).toBeTruthy();
    expect(screen.queryByText(/模型返回的内容不符合约定/)).toBeNull();
    expect(screen.queryByText(/本轮已经处理过/)).toBeNull();

    // 极端无正文兜底时，仍隐藏 skipped，并将 MODEL_RESPONSE_INVALID 转为温和提示
    rerender(
      <ul>
        <ConversationTurn
          turn={{ ...turn, assistant_message: null }}
          onDownload={vi.fn()}
          onRetry={vi.fn()}
          onFeedback={vi.fn()}
          onRecord={vi.fn()}
          onCorrect={vi.fn()}
          onSupplement={vi.fn()}
          onNew={vi.fn()}
          onIntentChoice={vi.fn()}
          onOpenRecord={vi.fn()}
          busy={false}
        />
      </ul>,
    );
    expect(screen.queryByText(/本轮已经处理过/)).toBeNull();
    expect(screen.queryByText(/模型返回的内容不符合约定/)).toBeNull();
    expect(screen.getByText(/本轮部分内容生成失败/)).toBeTruthy();
  });

  test("partial 轮次已有自然语言正文时，不在输入框上方重复弹出整篇大红框", async () => {
    const partialTurn = {
      request_id: "req-partial-ws",
      seq: 1,
      kind: "dynamic" as const,
      query: "我要复习工程制图",
      status: "completed" as const,
      business_status: "partial" as const,
      started_at: "2026-12-21T10:36:37+08:00",
      finished_at: "2026-12-21T10:36:53+08:00",
      assistant_message: "## 一、考前重点梳理\n\n三视图长对正、高平齐、宽相等。",
      result: null,
      tutoring: null,
      error: null,
      composite_results: [
        {
          action: "generate_exercise",
          status: "failed" as const,
          message: "模型返回的内容不符合约定，请重试。",
          details: { error_code: "MODEL_RESPONSE_INVALID" },
        },
      ],
    };

    let turns: Array<typeof partialTurn> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const path = url.split("?")[0];
        if (path === "/api/conversations" && (!init?.method || init.method === "GET")) {
          return Response.json({
            items: turns.length
              ? [
                  {
                    id: "conv-1",
                    title: "工程制图",
                    created_at: "2026-12-21T10:00:00+08:00",
                    updated_at: "2026-12-21T10:00:00+08:00",
                  },
                ]
              : [],
            total: turns.length ? 1 : 0,
          });
        }
        if (path === "/api/conversations" && init?.method === "POST") {
          return Response.json(
            {
              id: "conv-1",
              title: "新会话",
              created_at: "2026-12-21T10:00:00+08:00",
              updated_at: "2026-12-21T10:00:00+08:00",
            },
            { status: 201 },
          );
        }
        if (path === "/api/conversations/conv-1" && (!init?.method || init.method === "GET")) {
          return Response.json({
            conversation: {
              id: "conv-1",
              title: "工程制图",
              created_at: "2026-12-21T10:00:00+08:00",
              updated_at: "2026-12-21T10:00:00+08:00",
            },
            turns,
            active_problem: null,
            record: null,
          });
        }
        if (path === "/api/conversations/conv-1/materials") {
          return Response.json({ items: [], total: 0 });
        }
        if (path === "/api/conversations/conv-1/materials/progress") {
          return Response.json({ items: [] });
        }
        if (path === "/api/mistakes") {
          return Response.json({ items: [], total: 0 });
        }
        if (path === "/api/conversations/conv-1/turns" && init?.method === "POST") {
          const body = JSON.parse(String(init.body ?? "{}")) as { request_id?: string };
          const reqId = body.request_id ?? "req-partial-ws";
          const savedTurn = { ...partialTurn, request_id: reqId };
          turns = [savedTurn];
          const sse =
            `event: result\ndata: ${JSON.stringify({
              type: "result",
              conversation_id: "conv-1",
              request_id: reqId,
              kind: "dynamic",
              business_status: "partial",
              assistant_message: savedTurn.assistant_message,
              composite_results: savedTurn.composite_results,
              result: null,
            })}\n\n`;
          return new Response(sse, {
            status: 200,
            headers: { "Content-Type": "text/event-stream" },
          });
        }
        if (path === "/api/usage/today") {
          return Response.json({
            date: "2026-12-21",
            reset_at: "2099-01-01T00:00:00+08:00",
            requests: { limit: 50, used: 1, remaining: 49 },
            images: { limit: 20, used: 0, remaining: 20 },
            site_exhausted: false,
            active_turn: false,
          });
        }
        throw new Error(`Unexpected fetch: ${init?.method ?? "GET"} ${url}`);
      }),
    );

    render(<ConversationWorkspace downloads={{}} onDownload={vi.fn()} onOpenRecord={vi.fn()} />);
    const input = (await screen.findByRole("textbox", { name: "学习指令" })) as HTMLTextAreaElement;
    fireEvent.change(input, { target: { value: "我要复习工程制图" } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));

    expect(await screen.findByRole("heading", { name: "一、考前重点梳理" })).toBeTruthy();
    // 绝不在底部弹出红色 inline-alert 重复塞入整篇 Markdown
    expect(screen.queryByRole("alert")).toBeNull();
    // partial 轮次保留草稿行为保持不变
    expect(input.value).toBe("我要复习工程制图");
  });
});
