import { useCallback, useEffect, useRef, useState, type KeyboardEvent } from "react";
import hhuEmblem from "./assets/hhu-emblem.png";
import ConversationWorkspace from "./components/ConversationWorkspace";
import MistakeBook from "./components/MistakeBook";
import AdminConsole from "./components/AdminConsole";
import PaperCard from "./components/PaperCard";
import PaperFilters from "./components/PaperFilters";
import AuthPage, { type AuthMode } from "./auth/AuthPage";
import { AuthProvider, storageKeyFor, useAuth } from "./auth/AuthContext";
import UserMenu from "./auth/UserMenu";
import ContributeModal from "./components/ContributeModal";
import ModelSettingsModal from "./components/ModelSettingsModal";
import { listMistakeRecords } from "./lib/mistakesApi";
import { trackEvent, trackPageViewOnce } from "./lib/analytics";
import { fetchHealth, HealthCheckError } from "./lib/healthApi";
import {
  buildAuthPath,
  clearPendingAiIntent,
  clearPendingCatalogPaperIntent,
  consumePendingCatalogPaperIntent,
  makeClientConversationId,
  readAuthSourceFromLocation,
  readPaperIdFromLocation,
  readPendingAiIntent,
  readPendingCatalogPaperIntent,
  recordAuthEntryVisit,
  savePendingAiIntent,
  savePendingCatalogPaperIntent,
  type AuthEntrySource,
  type PendingCatalogPaperIntent,
} from "./lib/conversion";
import {
  copyTextToClipboard,
  detectInAppBrowser,
  downloadPaper,
  fetchPapers,
  fetchQuestionBankCourses,
  openPaperInApp,
  PapersApiError,
  probePaperDownload,
  type ExamTypeFilter,
  type PaperItem,
} from "./lib/papersApi";
import type { DownloadState, DownloadStates } from "./lib/display";

type View = "conversations" | "mistakes" | "papers" | "admin";
type PrivateView = Exclude<View, "papers" | "admin">;

const GUEST_ENTRY_KEY = "hhu-exam-review.guest-entry";
const PRIVATE_VIEW_PROMPTS: Record<PrivateView, string> = {
  conversations: "免费注册或登录后，即可向 AI 问考点、拍照讲题、刷真题，或上传课件 PDF 生成笔记与测试题。",
  mistakes: "登录后查看你的错题本。",
};

const PAPERS_PAGE_SIZE = 30;

const VIEWS = [
  { key: "conversations", label: "AI 复习", mobileBar: true },
  { key: "papers", label: "试卷库", mobileBar: true },
  { key: "mistakes", label: "错题本", mobileBar: true },
] as const;

const ICON_PATHS = {
  conversations: "M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z",
  papers: "M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z M14 2v6h6",
  mistakes: "M12 20h9 M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4z",
  account: "M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2 M16 7a4 4 0 1 1-8 0 4 4 0 0 1 8 0z",
  menu: "M3 6h18M3 12h18M3 18h18",
} as const;

function NavIcon({ name }: { name: keyof typeof ICON_PATHS }) {
  return (
    <svg aria-hidden="true" className="nav-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
      <path d={ICON_PATHS[name]} />
    </svg>
  );
}


type PapersState =
  | { phase: "loading" }
  | { phase: "ready"; items: PaperItem[]; total: number }
  | { phase: "error"; message: string };

type HealthState =
  | { phase: "checking" }
  | { phase: "ok" }
  | { phase: "error"; message: string };

type SubmittedQuery = {
  course: string;
  examType: ExamTypeFilter;
  seq: number;
};

const INITIAL_QUERY: SubmittedQuery = { course: "", examType: "all", seq: 0 };

export default function App() {
  return (
    <AuthProvider>
      <AppRoot />
    </AuthProvider>
  );
}

function AppRoot() {
  const { user } = useAuth();
  return <AppShell key={user?.id ?? "guest"} />;
}

function pathAuthMode(): AuthMode | null {
  if (window.location.pathname === "/register") {
    return "register";
  }
  if (window.location.pathname === "/login") {
    return "login";
  }
  if (window.location.pathname === "/reset-password") {
    return "reset-password";
  }
  return null;
}

function readAuthTarget(): PrivateView | null {
  const target: unknown = window.history.state?.hhuAuthTarget;
  if (target === "conversations" || target === "mistakes") {
    return target;
  }
  if (target === "materials" || target === "memory" || readAuthSourceFromLocation() === "papers_empty_material") {
    return "conversations";
  }
  return null;
}

function SiteFooterLinks() {
  return (
    <div className="flex flex-wrap justify-center gap-x-3 gap-y-1">
      <a className="site-filing-link" href="https://beian.miit.gov.cn/" target="_blank" rel="noreferrer">
        湘ICP备2026055716号-1
      </a>
      <a className="site-filing-link" href="/service-info.html">隐私说明</a>
    </div>
  );
}

function AppShell() {
  const { phase, user, emailAuth, error: authError, retry } = useAuth();
  const inAppBrowser = detectInAppBrowser();
  const [view, setView] = useState<View>(() => {
    if (!user) return "papers";
    return (pathAuthMode() && readAuthTarget()) || "conversations";
  });
  const [authMode, setAuthMode] = useState<AuthMode | null>(pathAuthMode);
  const [authSource, setAuthSource] = useState<AuthEntrySource | null>(
    () => readAuthSourceFromLocation(),
  );
  const [pendingPromptText, setPendingPromptText] = useState<string | null>(
    () => readPendingAiIntent()?.text ?? null,
  );
  const [workspacePendingPrompt, setWorkspacePendingPrompt] = useState<{
    text: string;
    seq: number;
  } | null>(() => {
    if (!user) return null;
    const saved = readPendingAiIntent();
    return saved ? { text: saved.text, seq: 1 } : null;
  });
  const pendingSeqRef = useRef(workspacePendingPrompt ? 1 : 0);
  const [materialUploadHint, setMaterialUploadHint] = useState<{
    course: string;
    seq: number;
  } | null>(() => {
    if (!user) return null;
    if (readAuthSourceFromLocation() === "papers_empty_material") {
      return { course: "", seq: 1 };
    }
    return null;
  });
  const materialUploadSeqRef = useRef(materialUploadHint ? 1 : 0);
  const [pendingCatalogPaper, setPendingCatalogPaper] = useState<
    (PendingCatalogPaperIntent & { seq: number }) | null
  >(null);
  const catalogPaperSeqRef = useRef(0);
  const consumedCatalogOnAuthRef = useRef(false);
  const [inAppNoticeDismissed, setInAppNoticeDismissed] = useState(false);
  const [siteCopyState, setSiteCopyState] = useState<"idle" | "copied" | "fallback">("idle");
  const [guestEntry, setGuestEntry] = useState(() => {
    try {
      return sessionStorage.getItem(GUEST_ENTRY_KEY) === "yes";
    } catch {
      return false;
    }
  });
  const [guestTarget, setGuestTarget] = useState<PrivateView | null>(null);
  const [prefillDraft, setPrefillDraft] = useState<{
    conversationId: string;
    text: string;
    materialGuideId?: string;
    materialItemId?: string;
    materialArtifactId?: string;
    materialQuestionId?: string;
    materialKcId?: string;
    materialStudyMode?: "explain" | "exercise" | "evaluate";
  } | null>(null);
  const guestPromptRef = useRef<HTMLElement>(null);
  const paperTitleRef = useRef<HTMLHeadingElement>(null);
  const papersScrollRef = useRef<HTMLDivElement>(null);
  const [visiblePaperCount, setVisiblePaperCount] = useState(PAPERS_PAGE_SIZE);
  const focusArchive = useRef(false);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const drawerTrigger = useRef<HTMLButtonElement | null>(null);
  const drawerClose = useRef<HTMLButtonElement>(null);
  const [historyHost, setHistoryHost] = useState<HTMLDivElement | null>(null);
  const [createHost, setCreateHost] = useState<HTMLDivElement | null>(null);
  const [usageHost, setUsageHost] = useState<HTMLDivElement | null>(null);
  const [counts, setCounts] = useState<Partial<Record<View, number>>>({});
  const [learningRevision, setLearningRevision] = useState(0);
  const [swiss, setSwiss] = useState(() => {
    try {
      return localStorage.getItem("hhu-exam-review.theme") === "swiss";
    } catch {
      return false;
    }
  });
  const [selectedRecordId, setSelectedRecordId] = useState<string | null>(null);
  const [openConversationId, setOpenConversationId] = useState<string | null>(
    null,
  );
  const [contributeOpen, setContributeOpen] = useState(false);
  const [modelSettingsOpen, setModelSettingsOpen] = useState(false);
  const [usageRefreshKey, setUsageRefreshKey] = useState(0);

  const clearPendingPrompt = useCallback(() => {
    clearPendingAiIntent();
    setPendingPromptText(null);
    setWorkspacePendingPrompt(null);
  }, []);

  const openAuth = useCallback(
    (
      mode: AuthMode,
      nextView: PrivateView | null = null,
      source: AuthEntrySource | null = null,
      promptText?: string,
      paperId?: string | null,
    ) => {
      const effectiveSource = source ?? authSource;
      const effectivePaperId =
        paperId !== undefined
          ? paperId
          : (readPaperIdFromLocation() ?? readPendingCatalogPaperIntent()?.paperId ?? null);
      if (promptText !== undefined) {
        if (promptText.trim()) {
          savePendingAiIntent(promptText, effectiveSource);
          setPendingPromptText(promptText.trim());
        } else {
          clearPendingAiIntent();
          setPendingPromptText(null);
        }
      } else if (source === "nav_auth" || source === "guest_prompt") {
        // 普通菜单或非带题入口进入登录/注册，不继承旧流程残留的待问草稿与馆藏拆解意图。
        clearPendingAiIntent();
        clearPendingCatalogPaperIntent();
        setPendingPromptText(null);
      }
      setAuthSource(effectiveSource);
      setAuthMode(mode);
      setDrawerOpen(false);
      const nextUrl = buildAuthPath(
        mode,
        effectiveSource,
        effectivePaperId,
      );
      const effectiveTarget = nextView ?? readAuthTarget();
      window.history.pushState(
        effectiveTarget ? { hhuAuthTarget: effectiveTarget } : null,
        "",
        nextUrl,
      );
      recordAuthEntryVisit(mode, effectiveSource);
    },
    [authSource],
  );

  const handleCoverEnterAuth = useCallback(
    (mode: AuthMode, source: AuthEntrySource, promptText?: string) => {
      if (promptText !== undefined && promptText.trim()) {
        savePendingAiIntent(promptText, source);
        setPendingPromptText(promptText.trim());
      } else {
        // 封面无题入口进入登录/注册时清理历史残留草稿，避免带入已放弃的问题。
        clearPendingAiIntent();
        setPendingPromptText(null);
      }
      setAuthSource(source);
      setAuthMode(mode);
      const keepPaperId = readPaperIdFromLocation();
      const nextUrl = buildAuthPath(mode, source, keepPaperId);
      window.history.pushState({ hhuAuthTarget: "conversations" }, "", nextUrl);
      recordAuthEntryVisit(mode, source);
    },
    [],
  );

  const startAiReview = useCallback(
    (promptText: string, source: AuthEntrySource) => {
      const trimmed = promptText.trim();
      setGuestTarget(null);
      if (user) {
        if (trimmed) {
          pendingSeqRef.current += 1;
          setWorkspacePendingPrompt({ text: trimmed, seq: pendingSeqRef.current });
        }
        setView("conversations");
        return;
      }
      openAuth(
        emailAuth ? "register" : "login",
        "conversations",
        source,
        trimmed,
      );
    },
    [emailAuth, openAuth, user],
  );

  const openMaterialUpload = useCallback(
    (courseName = "", source: AuthEntrySource = "papers_empty_material") => {
      setGuestTarget(null);
      if (user) {
        materialUploadSeqRef.current += 1;
        setMaterialUploadHint({
          course: courseName.trim(),
          seq: materialUploadSeqRef.current,
        });
        setView("conversations");
        return;
      }
      openAuth(
        emailAuth ? "register" : "login",
        "conversations",
        source,
        "",
      );
    },
    [emailAuth, openAuth, user],
  );

  const handleAnalyzePaper = useCallback(
    (paper: PaperItem) => {
      setGuestTarget(null);
      const intent = savePendingCatalogPaperIntent({
        paperId: paper.id,
        paperTitle: paper.title,
        paperCourse: paper.course,
        autoStart: true,
      });
      if (!intent) return;
      if (user) {
        consumePendingCatalogPaperIntent();
        catalogPaperSeqRef.current += 1;
        setPendingCatalogPaper({ ...intent, seq: catalogPaperSeqRef.current });
        setView("conversations");
        return;
      }
      openAuth(
        emailAuth ? "register" : "login",
        "conversations",
        "paper_analyze",
        "",
        paper.id,
      );
    },
    [emailAuth, openAuth, user],
  );

  const continueAsGuest = () => {
    clearPendingPrompt();
    clearPendingCatalogPaperIntent();
    try {
      sessionStorage.setItem(GUEST_ENTRY_KEY, "yes");
    } catch {
      // 浏览器禁用会话存储时，仍可在当前页面浏览试卷。
    }
    focusArchive.current = true;
    setGuestEntry(true);
    setGuestTarget(null);
    setAuthMode(null);
    setAuthSource(null);
    setView("papers");
    window.history.replaceState(null, "", "/");
  };

  useEffect(() => {
    const onPop = () => {
      const nextMode = pathAuthMode();
      setAuthMode(nextMode);
      setAuthSource(readAuthSourceFromLocation());
      if (nextMode === null) {
        // 浏览器返回离开登录/注册流程时清理待问草稿与馆藏拆解意图，避免下次从普通入口登录时残留旧任务。
        clearPendingPrompt();
        clearPendingCatalogPaperIntent();
      }
    };
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, [clearPendingPrompt]);

  useEffect(() => {
    if (phase !== "authenticated" || !user) {
      consumedCatalogOnAuthRef.current = false;
      return;
    }
    if (consumedCatalogOnAuthRef.current) return;
    consumedCatalogOnAuthRef.current = true;
    const storedIntent = consumePendingCatalogPaperIntent();
    if (storedIntent) {
      catalogPaperSeqRef.current += 1;
      setPendingCatalogPaper({ ...storedIntent, seq: catalogPaperSeqRef.current });
      setView("conversations");
      return;
    }
    const urlPaperId = readPaperIdFromLocation();
    if (urlPaperId) {
      catalogPaperSeqRef.current += 1;
      setPendingCatalogPaper({
        paperId: urlPaperId,
        paperTitle: "",
        paperCourse: "",
        clientConversationId: makeClientConversationId(),
        createdAt: Date.now(),
        autoStart: false,
        seq: catalogPaperSeqRef.current,
      });
      setView("conversations");
      window.history.replaceState(null, "", "/");
    }
  }, [phase, user]);

  useEffect(() => {
    if (phase === "authenticated" && authMode) {
      // 账号切换会重挂 AppShell。新工作区先从登录历史读取目标，再清理 URL。
      window.history.replaceState(null, "", "/");
      setAuthMode(null);
      setAuthSource(null);
    }
  }, [authMode, phase]);

  useEffect(() => {
    if (focusArchive.current && paperTitleRef.current) {
      focusArchive.current = false;
      paperTitleRef.current.focus();
    }
  }, [authMode, guestEntry, view]);

  const showDrawer = (trigger: HTMLButtonElement) => {
    drawerTrigger.current = trigger;
    setDrawerOpen(true);
  };

  const closeDrawer = useCallback(() => {
    setDrawerOpen(false);
  }, []);

  useEffect(() => {
    if (!drawerOpen) {
      drawerTrigger.current?.focus();
      drawerTrigger.current = null;
      return;
    }
    drawerClose.current?.focus();
    const desktop = window.matchMedia?.("(min-width: 860px)");
    const resize = () => {
      if (desktop?.matches) setDrawerOpen(false);
    };
    desktop?.addEventListener("change", resize);
    return () => desktop?.removeEventListener("change", resize);
  }, [drawerOpen]);

  const handleDrawerKeys = (event: KeyboardEvent<HTMLElement>) => {
    if (!drawerOpen) return;
    if (event.key === "Escape") {
      event.preventDefault();
      closeDrawer();
    } else if (event.key === "Tab") {
      const focusable = event.currentTarget.querySelectorAll<HTMLElement>("button:not(:disabled), a[href]");
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last?.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first?.focus();
      }
    }
  };

  const toggleTheme = () => {
    setSwiss(!swiss);
    try {
      localStorage.setItem("hhu-exam-review.theme", swiss ? "archival" : "swiss");
    } catch {
      // 浏览器禁用本地存储时，当前页面内仍可切换主题。
    }
  };

  const handleNav = useCallback(
    (key: View) => {
      closeDrawer();
      if (key === "admin" && !user?.is_admin) {
        return;
      }
      if (key !== "papers" && key !== "admin" && !user) {
        setGuestTarget(key);
        const scroller = document.querySelector(".stage-scroll");
        if (scroller && typeof scroller.scrollTo === "function") {
          scroller.scrollTo({ top: 0, behavior: "smooth" });
        }
        return;
      }
      setGuestTarget(null);
      if (key === "mistakes") {
        setSelectedRecordId(null);
      }
      setView(key);
    },
    [closeDrawer, user],
  );

  useEffect(() => {
    if (guestTarget && !authMode) guestPromptRef.current?.focus();
  }, [authMode, guestTarget]);

  const [courseInput, setCourseInput] = useState("");
  const [examTypeInput, setExamTypeInput] = useState<ExamTypeFilter>("all");
  const [submitted, setSubmitted] = useState<SubmittedQuery>(INITIAL_QUERY);

  const [papersState, setPapersState] = useState<PapersState>({
    phase: "loading",
  });
  const [catalogCourses, setCatalogCourses] = useState<[string, number][]>([]);
  const [questionBankCourses, setQuestionBankCourses] = useState<Record<string, number>>({});
  const questionBankFetchedRef = useRef(false);
  const papersViewTrackedRef = useRef(false);
  const [downloads, setDownloads] = useState<DownloadStates>({});
  const downloadTimersRef = useRef<Record<string, number>>({});
  const downloadInFlightRef = useRef<Set<string>>(new Set());

  const [healthState, setHealthState] = useState<HealthState>({
    phase: "checking",
  });
  const [healthAttempt, setHealthAttempt] = useState(0);

  const setNavCount = useCallback((key: View, count: number) => {
    setCounts((current) => current[key] === count ? current : { ...current, [key]: count });
  }, []);
  const reportConversations = useCallback((count: number) => setNavCount("conversations", count), [setNavCount]);
  const reportMistakes = useCallback((count: number) => setNavCount("mistakes", count), [setNavCount]);
  const refreshLearningCounts = useCallback(() => setLearningRevision((value) => value + 1), []);

  useEffect(() => {
    if (!user) return;
    const controller = new AbortController();
    listMistakeRecords({ limit: 1, offset: 0 }, controller.signal)
      .then((payload) => {
        if (!controller.signal.aborted) reportMistakes(payload.total);
      })
      .catch(() => {});
    return () => controller.abort();
  }, [user, learningRevision, reportMistakes]);

  useEffect(() => {
    trackPageViewOnce();
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    setPapersState({ phase: "loading" });

    fetchPapers(
      { course: submitted.course, examType: submitted.examType },
      controller.signal,
    )
      .then((payload) => {
        if (controller.signal.aborted) return;
        if (!submitted.course && submitted.examType === "all") {
          const courses = new Map<string, number>();
          for (const paper of payload.items) courses.set(paper.course, (courses.get(paper.course) ?? 0) + 1);
          setCatalogCourses([...courses].sort((a, b) => b[1] - a[1]));
          setNavCount("papers", payload.total);
        } else if (submitted.seq > 0) {
          const matchedCourses = new Set(payload.items.map((item) => item.course));
          trackEvent("paper_search", {
            course: matchedCourses.size === 1 ? payload.items[0]?.course : undefined,
            query: submitted.course || undefined,
            zeroHit: payload.total === 0,
          });
        }
        setPapersState({
          phase: "ready",
          items: payload.items,
          total: payload.total,
        });
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) {
          return;
        }
        if (error instanceof DOMException && error.name === "AbortError") {
          return;
        }

        setPapersState({
          phase: "error",
          message:
            error instanceof PapersApiError
              ? error.message
              : "查询试卷时发生未知错误，请重试。",
        });
      });

    return () => controller.abort();
  }, [submitted, setNavCount]);

  useEffect(() => {
    const controller = new AbortController();
    setHealthState({ phase: "checking" });

    fetchHealth(controller.signal)
      .then(() => setHealthState({ phase: "ok" }))
      .catch((error: unknown) => {
        if (controller.signal.aborted) {
          return;
        }

        setHealthState({
          phase: "error",
          message:
            error instanceof HealthCheckError
              ? error.message
              : "检查时发生未知错误，请重试。",
        });
      });

    return () => controller.abort();
  }, [healthAttempt]);

  const submitQuery = useCallback(() => {
    setVisiblePaperCount(PAPERS_PAGE_SIZE);
    setSubmitted((current) => ({
      course: courseInput.trim(),
      examType: examTypeInput,
      seq: current.seq + 1,
    }));
  }, [courseInput, examTypeInput]);

  const selectCatalogCourse = (course: string) => {
    setCourseInput(course);
    setVisiblePaperCount(PAPERS_PAGE_SIZE);
    setSubmitted((current) => ({ course, examType: examTypeInput, seq: current.seq + 1 }));
  };

  const retryQuery = useCallback(() => {
    setSubmitted((current) => ({ ...current, seq: current.seq + 1 }));
  }, []);

  const setDownloadState = useCallback(
    (id: string, state: DownloadState | null) => {
      setDownloads((current) => {
        const next = { ...current };
        if (state === null) {
          delete next[id];
        } else {
          next[id] = state;
        }
        return next;
      });
    },
    [],
  );

  const handleDownload = useCallback(
    async (paper: PaperItem, cardKey?: string) => {
      const stateKey = cardKey ?? paper.id;
      if (inAppBrowser) {
        // 微信/QQ 内置浏览器在同步用户手势内打开真实同源链接，彻底避开静默失败的 Blob 下载。
        window.clearTimeout(downloadTimersRef.current[stateKey]);
        openPaperInApp(paper);
        setDownloadState(stateKey, {
          phase: "in_app_opened",
          inAppBrowser,
        });
        return;
      }

      // 同一份文件正在请求时忽略重复点击；不靠按钮禁用兜底。
      if (downloadInFlightRef.current.has(stateKey)) {
        return;
      }
      downloadInFlightRef.current.add(stateKey);
      window.clearTimeout(downloadTimersRef.current[stateKey]);
      setDownloadState(stateKey, { phase: "downloading" });

      try {
        await downloadPaper(paper);
        setDownloadState(stateKey, {
          phase: "triggered",
          message: "已开始下载，请在浏览器下载栏确认是否保存成功。",
        });
        downloadTimersRef.current[stateKey] = window.setTimeout(() => {
          setDownloadState(stateKey, null);
        }, 12_000);
      } catch (error: unknown) {
        setDownloadState(stateKey, {
          phase: "error",
          message:
            error instanceof PapersApiError
              ? error.message
              : "下载时发生未知错误，请重试。",
        });
      } finally {
        downloadInFlightRef.current.delete(stateKey);
      }
    },
    [inAppBrowser, setDownloadState],
  );

  const handleCheckDownload = useCallback(
    async (paper: PaperItem, cardKey?: string) => {
      const stateKey = cardKey ?? paper.id;
      if (downloadInFlightRef.current.has(stateKey)) {
        return;
      }
      downloadInFlightRef.current.add(stateKey);
      setDownloadState(stateKey, {
        phase: "checking",
        inAppBrowser: inAppBrowser ?? undefined,
      });
      try {
        const probeResult = await probePaperDownload(paper);
        // 探活是异步请求，不在此处异步打开新页（避免丢掉 WebKit 点击权限），
        // 改为在卡片内明确区分“已校验文件头”与“仅确认服务响应”，由用户下一次同步点击打开或复制直链。
        setDownloadState(stateKey, {
          phase: "in_app_opened",
          inAppBrowser: inAppBrowser ?? undefined,
          checkedOk: probeResult === "verified",
          probeResult,
        });
      } catch (error: unknown) {
        setDownloadState(stateKey, {
          phase: "error",
          message:
            error instanceof PapersApiError
              ? error.message
              : "检查原卷时发生未知错误，请稍后重试。",
        });
      } finally {
        downloadInFlightRef.current.delete(stateKey);
      }
    },
    [inAppBrowser, setDownloadState],
  );

  useEffect(
    () => () => {
      Object.values(downloadTimersRef.current).forEach((timer) =>
        window.clearTimeout(timer),
      );
    },
    [],
  );

  const openRecord = useCallback((recordId: string) => {
    setSelectedRecordId(recordId);
    setView("mistakes");
  }, []);

  const openConversationFromMemory = useCallback((conversationId: string) => {
    setOpenConversationId(conversationId);
    setView("conversations");
  }, []);

  const consumeConversationRequest = useCallback((id: string) => {
    setOpenConversationId((current) => (current === id ? null : current));
  }, []);

  const theme = swiss ? "swiss" : "archival";
  const firstVisit = !user && phase === "anonymous" && !guestEntry && authMode === null;
  const viewingArchive =
    phase !== "checking" && view === "papers" && !(!user && (authMode || firstVisit));

  useEffect(() => {
    if (viewingArchive && !papersViewTrackedRef.current) {
      papersViewTrackedRef.current = true;
      trackEvent("papers_view");
    }
  }, [viewingArchive]);

  useEffect(() => {
    if (!viewingArchive || questionBankFetchedRef.current) {
      return;
    }
    const controller = new AbortController();
    fetchQuestionBankCourses(controller.signal)
      .then((res) => {
        if (controller.signal.aborted || res === null) return;
        setQuestionBankCourses(res.courses);
        if (!res.degraded) {
          questionBankFetchedRef.current = true;
        }
      })
      .catch(() => {});
    return () => controller.abort();
  }, [viewingArchive]);

  if (phase === "checking" && !user) {
    return (
      <main className="entry-check" aria-busy="true">
        <p role="status">正在确认登录状态…</p>
      </main>
    );
  }

  if (!user && (authMode || firstVisit)) {
    const target = authMode ? readAuthTarget() : null;
    const targetHint =
      authSource === "papers_empty_material"
        ? "materials"
        : target === "conversations" &&
            (authSource === "papers_banner" ||
              authSource === "cover_cta" ||
              authSource === "papers_empty" ||
              authSource === "guest_prompt")
          ? "conversations"
          : null;
    const pendingCatalog = readPendingCatalogPaperIntent();
    const paperAnalyzeReason =
      authSource === "paper_analyze"
        ? pendingCatalog?.paperTitle
          ? `登录/注册后将自动为你导入《${pendingCatalog.paperTitle}》并拆解核心考点（免费体验）。`
          : "登录/注册后将自动为你导入并拆解刚才选中的历年试卷核心考点（免费体验）。"
        : undefined;
    return (
      <main className="entry-screen" data-theme={theme}>
        <AuthPage
          mode={authMode ?? "login"}
          startWithCover={firstVisit}
          reason={paperAnalyzeReason ?? (target ? PRIVATE_VIEW_PROMPTS[target] : undefined)}
          targetHint={targetHint}
          pendingPrompt={pendingPromptText}
          onClearPendingPrompt={clearPendingPrompt}
          onEnterAuth={handleCoverEnterAuth}
          onGuest={continueAsGuest}
          footer={<SiteFooterLinks />}
          onSwitch={(mode) => {
            setAuthMode(mode);
            const keepPaperId =
              readPaperIdFromLocation() ?? readPendingCatalogPaperIntent()?.paperId ?? null;
            window.history.replaceState(
              window.history.state,
              "",
              buildAuthPath(mode, authSource, keepPaperId),
            );
          }}
        />
      </main>
    );
  }

  const isLoading = papersState.phase === "loading";
  const currentView = view;
  const healthLabel = { checking: "检查服务…", ok: "服务正常", error: "服务异常" }[healthState.phase];

  return (
    <div className="workbench" data-theme={theme}>
      <header className="mobile-topbar" inert={drawerOpen}>
        <button type="button" className="icon-button" aria-label="打开会话与额度抽屉" aria-expanded={drawerOpen} aria-controls="workspace-rail" onClick={(event) => showDrawer(event.currentTarget)}>
          <NavIcon name="menu" />
        </button>
        <p>
          {healthState.phase === "error" && (
            <span className="health-dot" data-phase={healthState.phase} aria-hidden="true" />
          )}
          河海考试复习 ·{" "}
          {currentView === "admin"
            ? "管理看板"
            : VIEWS.find(({ key }) => key === currentView)?.label}
        </p>
      </header>

      {drawerOpen && <div className="drawer-mask" aria-hidden="true" onClick={closeDrawer} />}
      <aside
        id="workspace-rail"
        className="workspace-rail"
        data-open={drawerOpen}
        aria-label="学习工作台侧栏"
        role={drawerOpen ? "dialog" : undefined}
        aria-modal={drawerOpen || undefined}
        onKeyDown={handleDrawerKeys}
      >
        <div className="rail-brand">
          <img className="brand-emblem" src={hhuEmblem} alt="河海大学校徽" />
          <div>
            <p className="brand-title">河海考试复习</p>
            <p className="brand-subtitle">HHU EXAM AGENT</p>
          </div>
          {healthState.phase === "error" && (
            <span className="health-dot rail-health" data-phase={healthState.phase} title={healthLabel} aria-label={healthLabel} />
          )}
          <button ref={drawerClose} type="button" className="drawer-close icon-button" aria-label="关闭抽屉" onClick={closeDrawer}>×</button>
        </div>

        {user && <div ref={setCreateHost} />}
        {!user && (
          <button type="button" className="rail-create" aria-describedby="guest-access-note" onClick={() => handleNav("conversations")}>
            <span aria-hidden="true">＋ </span>开启 AI 复习
            <span className="guest-required" aria-hidden="true">需登录</span>
          </button>
        )}
        {!user && <span id="guest-access-note" className="sr-only">此功能需要登录或免费注册</span>}
        <nav className="rail-nav" aria-label="主导航">
          {VIEWS.map(({ key, label }) => (
            <button
              key={key}
              type="button"
              onClick={() => handleNav(key)}
              aria-current={currentView === key ? "page" : undefined}
              aria-describedby={!user && key !== "papers" ? "guest-access-note" : undefined}
            >
              <NavIcon name={key} />
              <span>{label}</span>
              {!user && key !== "papers" && <span className="guest-required" aria-hidden="true">需登录</span>}
              {counts[key] !== undefined && <span className="rail-count" aria-hidden="true">{counts[key]}</span>}
            </button>
          ))}
          {user?.is_admin && (
            <button
              type="button"
              onClick={() => {
                setView("admin");
                setDrawerOpen(false);
              }}
              aria-current={currentView === "admin" ? "page" : undefined}
              data-testid="nav-admin-diagnostics"
            >
              <span>运营与评测</span>
            </button>
          )}
        </nav>

        <div className="rail-history" ref={setHistoryHost} />
        <div className="rail-footer">
          {user && <div ref={setUsageHost} />}
          {user && (
            <button
              type="button"
              className="quiet-button w-full justify-center"
              onClick={() => {
                closeDrawer();
                setContributeOpen(true);
              }}
            >
              自愿贡献资料
            </button>
          )}
          {healthState.phase === "error" && (
            <div className="rail-service-error">
              <span title={healthState.message}>服务异常</span>
              <button type="button" className="quiet-button" onClick={() => setHealthAttempt((value) => value + 1)}>重试</button>
            </div>
          )}
          <button
            type="button"
            className="theme-switch"
            aria-pressed={swiss}
            title="点击在学术典藏与瑞士极简主题之间切换"
            onClick={toggleTheme}
          >
            <span>显示主题</span>
            <span className="theme-switch-pill">
              {swiss ? "瑞士极简" : "学术典藏"}
              <span className="theme-switch-arrow" aria-hidden="true">⇄</span>
            </span>
          </button>
          <UserMenu
            onLogin={() => openAuth("login", null, "nav_auth")}
            onRegister={() => openAuth("register", null, "nav_auth")}
          />
          <SiteFooterLinks />
        </div>
      </aside>

      <main className="main-stage" inert={drawerOpen}>
        {user && (
          <div className={currentView === "conversations" && phase !== "error" ? "h-full" : "hidden"} hidden={currentView !== "conversations" || phase === "error"}>
            <ConversationWorkspace
              active={currentView === "conversations" && phase !== "error"}
              downloads={downloads}
              inAppBrowser={inAppBrowser}
              onDownload={handleDownload}
              onCheckDownload={handleCheckDownload}
              onAnalyzePaper={handleAnalyzePaper}
              onOpenRecord={openRecord}
              openConversationId={openConversationId}
              onConversationOpened={consumeConversationRequest}
              storageKey={storageKeyFor(user.id)}
              rail={{ history: historyHost, create: createHost, usage: usageHost }}
              onNavigateToConversation={() => handleNav("conversations")}
              onCountChange={reportConversations}
              onLearningChanged={refreshLearningCounts}
              prefillDraft={prefillDraft}
              onPrefillConsumed={() => setPrefillDraft(null)}
              pendingPrompt={workspacePendingPrompt}
              onPendingPromptConsumed={clearPendingPrompt}
              materialUploadHint={materialUploadHint}
              onMaterialUploadHintConsumed={() => setMaterialUploadHint(null)}
              pendingCatalogPaper={pendingCatalogPaper}
              onPendingCatalogPaperConsumed={() => setPendingCatalogPaper(null)}
              onOpenPapers={() => handleNav("papers")}
              usageRefreshKey={usageRefreshKey}
              onOpenModelSettings={() => {
                closeDrawer();
                setModelSettingsOpen(true);
              }}
            />
          </div>
        )}

        {phase === "error" ? (
          <div className="page-frame">
            <div className="inline-alert">
              <p className="font-semibold">无法确认登录状态</p>
              <p>{authError ?? "请稍后再试。"}</p>
              <button type="button" className="quiet-button" onClick={retry}>重试</button>
            </div>
          </div>
        ) : (
          <>
            {view === "mistakes" && user && (
              <div className="stage-scroll">
                <MistakeBook
                  selectedId={selectedRecordId}
                  onSelectRecord={setSelectedRecordId}
                  onCountChange={reportMistakes}
                  onOpenConversation={openConversationFromMemory}
                />
              </div>
            )}
            {view === "admin" && user?.is_admin && (
              <div className="stage-scroll">
                <AdminConsole />
              </div>
            )}
            {view === "papers" && (() => {
              const trimmedCourse = submitted.course.trim();
              const isArchiveEmpty = papersState.phase === "ready" && papersState.total === 0;
              const hasExamSuffixInCourse = /(期中|期末)/.test(trimmedCourse);
              const isUnlistedCourseEmpty =
                isArchiveEmpty &&
                Boolean(trimmedCourse) &&
                submitted.examType === "all" &&
                !hasExamSuffixInCourse;
              const showGeneralAiBanner = !guestTarget && !isArchiveEmpty;
              const siteUrl = typeof window !== "undefined" ? window.location.href : "";
              const resetAllFilters = () => {
                setCourseInput("");
                setExamTypeInput("all");
                setVisiblePaperCount(PAPERS_PAGE_SIZE);
                setSubmitted((current) => ({ course: "", examType: "all", seq: current.seq + 1 }));
              };
              const resetExamTypeFilter = () => {
                const nextCourse = hasExamSuffixInCourse
                  ? trimmedCourse.replace(/(期中|期末)/g, "").trim()
                  : trimmedCourse;
                setCourseInput(nextCourse);
                setExamTypeInput("all");
                setVisiblePaperCount(PAPERS_PAGE_SIZE);
                setSubmitted((current) => ({
                  course: nextCourse,
                  examType: "all",
                  seq: current.seq + 1,
                }));
              };

              return (
              <div className="stage-scroll" ref={papersScrollRef}>
                <div className="page-frame archive-page">
                  <header className="page-heading">
                    <p className="eyebrow">历年真题馆藏 · 公开检索</p>
                    <h1 ref={paperTitleRef} tabIndex={-1}>河海大学历年试卷馆藏目录</h1>
                    <p>按课程和考试类型检索，下载馆藏原卷 PDF。</p>
                  </header>

                  {inAppBrowser && !inAppNoticeDismissed && (
                    <section className="inapp-notice" aria-label="内置浏览器下载提示">
                      <div className="inapp-notice-body">
                        <p>
                          当前在{inAppBrowser === "wechat" ? "微信" : "QQ"}内打开，内置浏览器常拦截 PDF 下载。建议点右上角「⋯」选择「在浏览器中打开」。
                        </p>
                        {siteCopyState === "fallback" && (
                          <div className="paper-copy-fallback">
                            <p>当前环境不支持一键复制，请长按全选下方网址到系统浏览器打开：</p>
                            <input
                              type="text"
                              readOnly
                              value={siteUrl}
                              aria-label="网站链接"
                              className="field-control paper-copy-input"
                              onFocus={(event) => event.currentTarget.select()}
                            />
                          </div>
                        )}
                      </div>
                      <div className="inapp-notice-actions">
                        <button
                          type="button"
                          className="quiet-button"
                          onClick={() => {
                            void copyTextToClipboard(siteUrl).then((ok) => {
                              setSiteCopyState(ok ? "copied" : "fallback");
                            });
                          }}
                        >
                          {siteCopyState === "copied" ? "已复制网站链接" : "复制网站链接"}
                        </button>
                        <button
                          type="button"
                          className="icon-button"
                          aria-label="关闭内置浏览器提示"
                          onClick={() => setInAppNoticeDismissed(true)}
                        >
                          ×
                        </button>
                      </div>
                    </section>
                  )}

                  {!user && guestTarget && (
                    <section
                      ref={guestPromptRef}
                      tabIndex={-1}
                      aria-labelledby="guest-prompt-heading"
                      className="guest-prompt"
                    >
                      <div>
                        <h2 id="guest-prompt-heading">{PRIVATE_VIEW_PROMPTS[guestTarget]}</h2>
                        <p>你仍可用访客身份查找和下载试卷。</p>
                      </div>
                      <div className="guest-prompt-actions">
                        {emailAuth ? (
                          <>
                            <button
                              type="button"
                              className="primary-button"
                              onClick={() => openAuth("register", guestTarget, "guest_prompt")}
                            >
                              免费注册
                            </button>
                            <button
                              type="button"
                              className="quiet-button"
                              onClick={() => openAuth("login", guestTarget, "guest_prompt")}
                            >
                              登录后继续
                            </button>
                          </>
                        ) : (
                          <button
                            type="button"
                            className="primary-button"
                            onClick={() => openAuth("login", guestTarget, "guest_prompt")}
                          >
                            登录后继续
                          </button>
                        )}
                        <button type="button" className="quiet-button" onClick={() => {
                          setGuestTarget(null);
                          paperTitleRef.current?.focus();
                        }}>继续浏览试卷库</button>
                      </div>
                    </section>
                  )}

                  {showGeneralAiBanner && (() => {
                    const matchedCourses =
                      papersState.phase === "ready"
                        ? Array.from(new Set(papersState.items.map((item) => item.course)))
                        : [];
                    const matchedSingleCourse =
                      Boolean(trimmedCourse) && matchedCourses.length === 1
                        ? matchedCourses[0]
                        : null;
                    const matchedBankCount = matchedSingleCourse
                      ? (questionBankCourses[matchedSingleCourse] ?? 0)
                      : 0;
                    const totalBankQuestions = Object.values(questionBankCourses).reduce(
                      (sum, count) => sum + count,
                      0,
                    );
                    const hasCourseBank = Boolean(matchedSingleCourse && matchedBankCount > 0);
                    return (
                      <section className="archive-ai-banner" aria-label="AI 复习入口">
                        <p>
                          {hasCourseBank
                            ? `「${matchedSingleCourse}」已收录 ${matchedBankCount} 道历年真题，${user ? "" : "免费邮箱注册后"}可按考点刷真题、逐题自测、看分步讲解并存错题。`
                            : trimmedCourse
                              ? `正在看「${trimmedCourse}」？${user ? "" : "免费邮箱注册后"}可用 AI 分步讲题、出练习或上传课件 PDF 生成笔记与测试题。`
                              : totalBankQuestions > 0
                                ? `下载试卷后有题不会？${user ? "" : "免费邮箱注册后"}可用 AI 拍照讲题、刷 ${totalBankQuestions} 道历年真题或上传课件 PDF 生成笔记与测试题。`
                                : `下载试卷后有题不会？${user ? "" : "免费邮箱注册后"}可用 AI 拍照讲题、刷真题或上传课件 PDF 生成笔记与测试题。`}
                        </p>
                        <button
                          type="button"
                          className="primary-button"
                          onClick={() =>
                            startAiReview(
                              hasCourseBank
                                ? `找一道${matchedSingleCourse}历年真题，先让我自己做`
                                : trimmedCourse
                                  ? `我要复习${trimmedCourse}`
                                  : "",
                              "papers_banner",
                            )
                          }
                        >
                          {hasCourseBank
                            ? user
                              ? `去刷「${matchedSingleCourse}」真题`
                              : emailAuth
                                ? `免费注册，去刷「${matchedSingleCourse}」真题`
                                : `登录后刷「${matchedSingleCourse}」真题`
                            : user
                              ? "去 AI 复习"
                              : emailAuth
                                ? "免费注册体验 AI"
                                : "登录后体验 AI"}
                        </button>
                      </section>
                    );
                  })()}

                  <section aria-labelledby="manual-heading">
                    <h2 id="manual-heading" className="sr-only">已登记的试卷</h2>
                    <PaperFilters
                      course={courseInput}
                      examType={examTypeInput}
                      loading={isLoading}
                      onCourseChange={setCourseInput}
                      onExamTypeChange={setExamTypeInput}
                      onSubmit={submitQuery}
                    />
                    {catalogCourses.length > 0 && (
                      <div className="course-pills" aria-label="按馆藏课程筛选">
                        <button type="button" aria-pressed={!submitted.course} onClick={() => selectCatalogCourse("")}>全部课程</button>
                        {catalogCourses.map(([course, count]) => (
                          <button key={course} type="button" aria-pressed={submitted.course === course} onClick={() => selectCatalogCourse(course)}>
                            {course} <span aria-hidden="true">{count}</span>
                          </button>
                        ))}
                      </div>
                    )}

                    <div className="archive-results" aria-live="polite">
                      {papersState.phase === "loading" && <p className="page-message">正在读取试卷目录…</p>}
                      {papersState.phase === "error" && (
                        <div className="inline-alert">
                          <p className="font-semibold">没能读取试卷列表</p>
                          <p>{papersState.message}</p>
                          <button type="button" className="quiet-button" onClick={retryQuery}>重试</button>
                        </div>
                      )}
                      {isUnlistedCourseEmpty && (
                        <div className="archive-empty-card">
                          <p className="archive-empty-title">暂未收录「{trimmedCourse}」的馆藏原卷</p>
                          <p className="archive-empty-desc">
                            当前收录 13 门公共基础课真题。没有真题的科目，可以把老师发的 PPT 导出为 PDF（或直接上传讲义 PDF）到 AI 复习会话里，上传后点击「生成章节笔记」或「生成章节测试」，即可生成复习笔记、知识图谱和模拟测试题。
                          </p>
                          <div className="archive-empty-actions">
                            <button
                              type="button"
                              className="primary-button"
                              onClick={() => openMaterialUpload(trimmedCourse, "papers_empty_material")}
                            >
                              {user
                                ? "上传课件（PPT 转 PDF）生成笔记与测试题"
                                : emailAuth
                                  ? "免费注册 / 登录，上传课件生成笔记与测试题"
                                  : "登录后上传课件生成笔记与测试题"}
                            </button>
                            <button
                              type="button"
                              className="quiet-button"
                              onClick={() =>
                                startAiReview(
                                  `我要复习${trimmedCourse}，目前没有历年原卷，请帮我梳理考前重点和复习路线`,
                                  "papers_empty",
                                )
                              }
                            >
                              {user
                                ? `先让 AI 梳理「${trimmedCourse}」重点`
                                : emailAuth
                                  ? `免费注册，让 AI 梳理「${trimmedCourse}」重点`
                                  : `登录后让 AI 梳理「${trimmedCourse}」重点`}
                            </button>
                            <button
                              type="button"
                              className="quiet-button"
                              onClick={resetAllFilters}
                            >
                              查看全部馆藏课程
                            </button>
                          </div>
                        </div>
                      )}
                      {isArchiveEmpty && !isUnlistedCourseEmpty && (
                        <div className="archive-empty-card">
                          <p className="archive-empty-title">当前筛选条件下没有匹配试卷</p>
                          <p className="archive-empty-desc">
                            可以切回“全部类型”或换一个课程关键词查看馆藏原卷。
                          </p>
                          <div className="archive-empty-actions">
                            {(submitted.examType !== "all" || hasExamSuffixInCourse) && (
                              <button
                                type="button"
                                className="primary-button"
                                onClick={resetExamTypeFilter}
                              >
                                查看全部类型
                              </button>
                            )}
                            <button
                              type="button"
                              className={submitted.examType !== "all" || hasExamSuffixInCourse ? "quiet-button" : "primary-button"}
                              onClick={() =>
                                startAiReview(
                                  trimmedCourse ? `我要复习${trimmedCourse}` : "",
                                  "papers_empty",
                                )
                              }
                            >
                              {user ? "去 AI 复习" : emailAuth ? "免费注册体验 AI" : "登录后体验 AI"}
                            </button>
                            {trimmedCourse && (
                              <button
                                type="button"
                                className="quiet-button"
                                onClick={resetAllFilters}
                              >
                                清空筛选
                              </button>
                            )}
                          </div>
                        </div>
                      )}
                      {papersState.phase === "ready" && papersState.total > 0 && (
                        <>
                          <div className="archive-result-meta">
                            <h3>共 {papersState.total} 份试卷</h3>
                            <p>按学年、考试日期从近到远排列</p>
                          </div>
                          <div className="paper-index-head" aria-hidden="true">
                            <span>学年</span><span>试卷题名 / 课程</span><span>考试类型</span><span>获取试卷</span>
                          </div>
                          <ul className="paper-index">
                            {papersState.items.slice(0, visiblePaperCount).map((paper) => {
                              const cardKey = `archive:${paper.id}`;
                              const hasPaperBank = (questionBankCourses[paper.course] ?? 0) > 0;
                              return (
                                <PaperCard
                                  key={paper.id}
                                  paper={paper}
                                  cardKey={cardKey}
                                  download={downloads[cardKey] ?? downloads[paper.id]}
                                  inAppBrowser={inAppBrowser}
                                  onDownload={handleDownload}
                                  onCheckDownload={handleCheckDownload}
                                  onAnalyzePaper={handleAnalyzePaper}
                                  onAskAi={(item) =>
                                    startAiReview(
                                      hasPaperBank
                                        ? `${inAppBrowser ? "正在看" : "刚下载了"}《${item.title}》，给我找一道${item.course}历年真题先让我自己做`
                                        : `我要复习${item.course}，${inAppBrowser ? "正在看" : "刚下载了"}《${item.title}》`,
                                      "paper_download",
                                    )
                                  }
                                  askAiLabel={
                                    hasPaperBank
                                      ? user
                                        ? "去刷这门课真题"
                                        : emailAuth
                                          ? "免费注册，去刷这门课真题"
                                          : "登录后刷这门课真题"
                                      : user
                                        ? "去 AI 复习这门课"
                                        : emailAuth
                                          ? "免费注册，用 AI 复习这门课"
                                          : "登录后用 AI 复习这门课"
                                  }
                                />
                              );
                            })}
                          </ul>
                          {(papersState.items.length > visiblePaperCount || visiblePaperCount > PAPERS_PAGE_SIZE) && (
                            <div className="archive-load-more">
                              <span className="archive-load-status">
                                已显示 {Math.min(visiblePaperCount, papersState.items.length)} / {papersState.items.length} 份
                              </span>
                              {papersState.items.length > visiblePaperCount && (
                                <button
                                  type="button"
                                  className="quiet-button"
                                  onClick={() => setVisiblePaperCount((count) => count + PAPERS_PAGE_SIZE)}
                                >
                                  加载更多（剩余 {papersState.items.length - visiblePaperCount} 份）
                                </button>
                              )}
                              {visiblePaperCount > PAPERS_PAGE_SIZE && (
                                <button
                                  type="button"
                                  className="quiet-button"
                                  onClick={() => papersScrollRef.current?.scrollTo({ top: 0, behavior: "smooth" })}
                                >
                                  回到顶部
                                </button>
                              )}
                            </div>
                          )}
                        </>
                      )}
                    </div>
                  </section>
                </div>
              </div>
              );
            })()}
          </>
        )}
      </main>

      <nav className="mobile-tabs" aria-label="移动端导航" inert={drawerOpen}>
        {VIEWS.filter(({ mobileBar }) => mobileBar).map(({ key, label }) => (
          <button
            key={key}
            type="button"
            aria-current={currentView === key ? "page" : undefined}
            aria-describedby={!user && key !== "papers" ? "guest-access-note" : undefined}
            onClick={() => handleNav(key)}
          >
            <NavIcon name={key} /><span>{label}</span>
          </button>
        ))}
        <button
          type="button"
          aria-expanded={user ? drawerOpen : undefined}
          aria-controls={user ? "workspace-rail" : undefined}
          onClick={(event) => user ? showDrawer(event.currentTarget) : openAuth("login", null, "nav_auth")}
        >
          <NavIcon name="account" /><span>我的</span>
        </button>
      </nav>
      {user && contributeOpen && (
        <ContributeModal onClose={() => setContributeOpen(false)} />
      )}
      {user && (
        <ModelSettingsModal
          open={modelSettingsOpen}
          onClose={() => setModelSettingsOpen(false)}
          onChanged={() => setUsageRefreshKey((k) => k + 1)}
        />
      )}
    </div>
  );
}
