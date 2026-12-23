"""R013：埋点清洗、有界限流、跨库统一北京时间窗口与管理员运营总览聚合。"""

from __future__ import annotations

import ctypes
import logging
import os
import platform
import re
import shutil
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any

from app.analytics.models import (
    ALLOWED_RANGE_DAYS,
    CLIENT_TYPES,
    FROM_SOURCES,
    VISITOR_ID_PATTERN,
    AdminOverviewResponse,
    AgentHealthBrief,
    AnalyticsEventInput,
    ClientBreakdownItem,
    DailyTrendPoint,
    FeatureUsageItem,
    FeatureUsageSummary,
    FromSourceItem,
    FunnelStep,
    OverviewSummary,
    QuotaTodaySnapshot,
    RankedCourseItem,
    RecentQueryItem,
    SystemHealthSnapshot,
    ZeroHitQueryItem,
)
from app.analytics.repository import (
    ANALYTICS_WRITE_QUEUE,
    AnalyticsRepository,
    analytics_db_path_for,
)
from app.config import UsageConfigState
from app.papers.courses import ALIASES, detect_course, parse_paper_query
from app.quota.gate import BEIJING, beijing_day

logger = logging.getLogger(__name__)

_PROCESS_STARTED_MONO = time.monotonic()

_VISITOR_ID_RE = re.compile(VISITOR_ID_PATTERN)
_SECRET_RE = re.compile(r"sk-[A-Za-z0-9_-]{8,}", re.IGNORECASE)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_LONG_DIGITS_RE = re.compile(r"(?<!\d)\d{6,}(?!\d)")
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|/(?:srv|home|etc|var|Users|tmp)/)\S+")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# 公开学科/课程受控词表（用于搜空榜，确保任何非学科自由文本或姓名绝不入库）
_PUBLIC_NON_CATALOG_SUBJECTS: dict[str, str] = {
    "工程制图": "工程制图",
    "制图": "工程制图",
    "水利工程制图": "水利工程制图",
    "机械制图": "机械制图",
    "画法几何": "画法几何",
    "法理学": "法理学",
    "大学化学": "大学化学",
    "化学": "大学化学",
    "无机化学": "无机化学",
    "分析化学": "分析化学",
    "有机化学": "有机化学",
    "物理化学": "物理化学",
    "操作系统": "操作系统",
    "OS": "操作系统",
    "几何与高等代数": "几何与高等代数",
    "高等代数": "高等代数",
    "数学分析": "数学分析",
    "土力学": "土力学",
    "材料力学": "材料力学",
    "理论力学": "理论力学",
    "结构力学": "结构力学",
    "水力学": "水力学",
    "流体力学": "流体力学",
    "工程力学": "工程力学",
    "自动控制原理": "自动控制原理",
    "自控": "自动控制原理",
    "给排水": "给排水",
    "电路": "电路",
    "电路原理": "电路",
    "模拟电子技术": "模拟电子技术",
    "模电": "模拟电子技术",
    "数字电子技术": "数字电子技术",
    "数电": "数字电子技术",
    "信号与系统": "信号与系统",
    "数据结构": "数据结构",
    "计算机网络": "计算机网络",
    "计网": "计算机网络",
    "计算机组成原理": "计算机组成原理",
    "计组": "计算机组成原理",
    "数据库": "数据库",
    "数据库原理": "数据库",
    "运筹学": "运筹学",
    "工程经济": "工程经济",
    "经济学": "经济学",
    "管理学": "管理学",
    "会计学": "会计学",
    "统计学": "统计学",
    "毛概": "毛概",
    "习概": "习概",
    "军事理论": "军事理论",
    "工程地质": "工程地质",
    "测量学": "测量学",
    "水文学": "水文学",
    "水工建筑物": "水工建筑物",
    "钢筋混凝土": "钢筋混凝土",
    "数值分析": "数值分析",
    "计算方法": "计算方法",
    "电磁场": "电磁场",
    "大学语文": "大学语文",
    "JAVA": "Java",
    "C++": "C++",
    "CPP": "C++",
}

_SEARCH_STRIP_SUFFIXES = (
    "历年真题", "往年真题", "期末试卷", "期中试卷", "期末真题", "期中真题",
    "考试试卷", "复习资料", "真题", "试卷", "试题", "卷子", "期末", "期中",
    "上册", "下册", "上", "下", "A", "B", "C", "I", "II", "III", "IV", "1", "2",
)

# 系统内置公开快捷开场白（不含任何用户私有内容）
_PUBLIC_PRESET_PROMPTS: frozenset[str] = frozenset(
    {
        "我要复习高数期末",
        "找一道 Python 循环真题",
        "帮我出 5 道期末复习模拟题",
        "什么是条件概率？",
        "来一道不定积分",
        "来一道不定积分真题",
    }
)

PRICE_CACHE_HIT_PER_M = 0.2
PRICE_CACHE_MISS_PER_M = 2.0
PRICE_OUTPUT_PER_M = 3.0

FROM_SOURCE_LABELS: dict[str, str] = {
    "cover_ask": "封面直接提问",
    "cover_cta": "封面注册/登录按钮",
    "papers_banner": "试卷库顶部 AI 引导条",
    "papers_empty": "搜空态 AI 梳理重点",
    "papers_empty_material": "搜空态上传课件生成笔记",
    "paper_download": "下载试卷后继续复习",
    "guest_prompt": "访客点击私有页提示",
    "nav_auth": "导航栏注册/登录",
}

CLIENT_TYPE_LABELS: dict[str, str] = {
    "desktop": "桌面浏览器",
    "mobile": "手机浏览器",
    "wechat": "微信内置",
    "qq": "QQ 内置",
    "other": "其他",
}


# ---------------------------------------------------------------------------
# 统一北京时间窗口计算
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TimeWindow:
    days: int
    now_utc: datetime
    today_bj: date
    start_date_bj: str | None
    end_date_bj: str
    start_utc_iso: str | None
    end_utc_iso: str
    trend_dates_bj: tuple[str, ...]


def compute_beijing_window(
    days: int, *, now_utc: datetime | None = None
) -> TimeWindow:
    if days not in ALLOWED_RANGE_DAYS:
        raise ValueError("days 仅支持 1（今日）、7（近 7 天）、30（近 30 天）或 0（全部累计）。")
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    today = beijing_day(now)
    end_bj_dt = datetime.combine(today + timedelta(days=1), dt_time.min, tzinfo=BEIJING)
    end_utc_iso = end_bj_dt.astimezone(timezone.utc).isoformat()
    if days == 0:
        return TimeWindow(
            days=0,
            now_utc=now,
            today_bj=today,
            start_date_bj=None,
            end_date_bj=today.isoformat(),
            start_utc_iso=None,
            end_utc_iso=end_utc_iso,
            trend_dates_bj=(),
        )
    start_day = today - timedelta(days=days - 1)
    start_bj_dt = datetime.combine(start_day, dt_time.min, tzinfo=BEIJING)
    start_utc_iso = start_bj_dt.astimezone(timezone.utc).isoformat()
    dates = tuple(
        (start_day + timedelta(days=offset)).isoformat() for offset in range(days)
    )
    return TimeWindow(
        days=days,
        now_utc=now,
        today_bj=today,
        start_date_bj=start_day.isoformat(),
        end_date_bj=today.isoformat(),
        start_utc_iso=start_utc_iso,
        end_utc_iso=end_utc_iso,
        trend_dates_bj=dates,
    )


def parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def utc_iso_to_beijing_date(raw: str | None) -> str | None:
    dt = parse_iso_utc(raw)
    if dt is None:
        return None
    return dt.astimezone(BEIJING).date().isoformat()


def sql_utc_window_clause(column: str, window: TimeWindow) -> tuple[str, list[Any]]:
    """使用整点 +00:00 边界做直接范围比较，兼顾 +00:00/微秒/Z 格式并可利用索引。"""

    if window.start_utc_iso is None:
        return f"{column} < ?", [window.end_utc_iso]
    return (
        f"{column} >= ? AND {column} < ?",
        [window.start_utc_iso, window.end_utc_iso],
    )


def estimate_cost_cny(
    cache_hit: int | None,
    cache_miss: int | None,
    output_tokens: int | None,
) -> float | None:
    if cache_hit is None and cache_miss is None and output_tokens is None:
        return None
    hit = cache_hit or 0
    miss = cache_miss or 0
    out = output_tokens or 0
    cost = (
        hit * PRICE_CACHE_HIT_PER_M
        + miss * PRICE_CACHE_MISS_PER_M
        + out * PRICE_OUTPUT_PER_M
    ) / 1_000_000.0
    return round(cost, 6)


# ---------------------------------------------------------------------------
# 严格脱敏与有界限流
# ---------------------------------------------------------------------------


def sanitize_visitor_id(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    return cleaned if _VISITOR_ID_RE.fullmatch(cleaned) else None


def detect_client_type_from_ua(user_agent: str | None) -> str:
    ua = user_agent or ""
    if re.search(r"MicroMessenger", ua, re.IGNORECASE):
        return "wechat"
    if re.search(r"\bQQ/\d", ua, re.IGNORECASE):
        return "qq"
    if re.search(r"Mobile|Android|iPhone|iPad|iPod|HarmonyOS", ua, re.IGNORECASE):
        return "mobile"
    if ua.strip():
        return "desktop"
    return "other"


def _has_sensitive_pattern(text: str) -> bool:
    return bool(
        _SECRET_RE.search(text)
        or _EMAIL_RE.search(text)
        or _PHONE_RE.search(text)
        or _LONG_DIGITS_RE.search(text)
        or _URL_RE.search(text)
        or _PATH_RE.search(text)
    )


def sanitize_course_label(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = _CTRL_RE.sub("", raw).replace("\r", " ").replace("\n", " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned or _has_sensitive_pattern(cleaned):
        return None
    return cleaned[:60]


def _normalize_subject_token(text: str) -> str:
    trans = str.maketrans(
        {
            "Ⅰ": "I",
            "Ⅱ": "II",
            "Ⅲ": "III",
            "Ⅳ": "IV",
            "ⅰ": "I",
            "ⅱ": "II",
            "ⅲ": "III",
            "ⅳ": "IV",
            "（": "(",
            "）": ")",
        }
    )
    cleaned = _CTRL_RE.sub("", text).translate(trans)
    cleaned = re.sub(r"\s+", "", cleaned).upper()
    return cleaned


_PUBLIC_SUBJECT_LOOKUP: dict[str, str] = {}
for _k, _v in _PUBLIC_NON_CATALOG_SUBJECTS.items():
    _PUBLIC_SUBJECT_LOOKUP[_normalize_subject_token(_k)] = _v
for _k, _v in ALIASES.items():
    _PUBLIC_SUBJECT_LOOKUP[_normalize_subject_token(_k)] = _v
    _PUBLIC_SUBJECT_LOOKUP[_normalize_subject_token(_v)] = _v


def sanitize_search_query(raw: str | None) -> str | None:
    """入库前严格匹配公开课程/学科词表；任何非学科自由文本（如姓名、题干）一律丢弃。"""

    if not raw or "\n" in raw or "\r" in raw:
        return None
    cleaned = _CTRL_RE.sub("", raw).strip()
    if not cleaned or len(cleaned) > 24 or _has_sensitive_pattern(cleaned):
        return None

    # 1. 尝试直接匹配公开学科词表（含馆藏 13 门课别名 + 常见非馆藏公开课）
    key = _normalize_subject_token(cleaned)
    if key in _PUBLIC_SUBJECT_LOOKUP:
        return _PUBLIC_SUBJECT_LOOKUP[key]

    # 2. 尝试用 R012 查卷解析器匹配馆藏课程
    parsed_course, _ = parse_paper_query(cleaned, None)
    if parsed_course and _normalize_subject_token(parsed_course) in _PUBLIC_SUBJECT_LOOKUP:
        return _PUBLIC_SUBJECT_LOOKUP[_normalize_subject_token(parsed_course)]

    # 3. 剥离常见公开修饰后缀后再次查公开学科词表
    trimmed = key
    for _ in range(2):
        changed = False
        for suf in _SEARCH_STRIP_SUFFIXES:
            s_key = _normalize_subject_token(suf)
            if trimmed.endswith(s_key) and len(trimmed) > len(s_key):
                trimmed = trimmed[: -len(s_key)]
                changed = True
                break
        if trimmed in _PUBLIC_SUBJECT_LOOKUP:
            return _PUBLIC_SUBJECT_LOOKUP[trimmed]
        if not changed:
            break
    return None


def sanitize_recent_query(raw: str | None, *, scenario_tag: str | None = None) -> str:
    """返回前严格白名单摘要：仅输出可确认公开的模板或课程意向，其余统一用受控占位。"""

    if not raw:
        return "（无文本输入）"
    text = _CTRL_RE.sub("", raw).strip()
    if not text:
        return "（无文本输入）"
    single = re.sub(r"\s+", " ", text)
    if single in _PUBLIC_PRESET_PROMPTS:
        return single
    # 若不含多行/敏感模式，且识别到明确公开课程名，仅返回结构化公开意向摘要（不回显自由文本）
    if "\n" not in text and "\r" not in text and not _has_sensitive_pattern(single):
        course = detect_course(single)
        if course:
            return f"询问「{course}」复习与题目（约 {len(single)} 字）"
    scenario_cn = {
        "concept_qa": "概念答疑",
        "question_retrieval": "真题检索",
        "tutoring_diagnosis": "解题诊断",
        "material_review": "课件资料复习",
        "paper_lookup": "试卷查找",
        "learning_memory": "学习记忆",
    }.get(scenario_tag or "", "复习对话")
    return f"[已脱敏：{scenario_cn}提问，约 {len(single)} 字]"


class BoundedRateLimiter:
    """有界内存滑动窗口限流器，防止随机 visitor_id 撑爆内存。"""

    def __init__(
        self,
        *,
        max_buckets: int = 4096,
        window_seconds: float = 60.0,
        max_per_window: int = 60,
    ) -> None:
        self._max_buckets = max_buckets
        self._window_seconds = window_seconds
        self._max_per_window = max_per_window
        self._buckets: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = threading.Lock()

    def allow(self, key: str, *, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else now
        cutoff = ts - self._window_seconds
        with self._lock:
            dq = self._buckets.get(key)
            if dq is None:
                if len(self._buckets) >= self._max_buckets:
                    self._buckets.popitem(last=False)
                dq = deque()
                self._buckets[key] = dq
            else:
                self._buckets.move_to_end(key)
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= self._max_per_window:
                return False
            dq.append(ts)
            return True

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


ANALYTICS_RATE_LIMITER = BoundedRateLimiter(
    max_buckets=4096, window_seconds=60.0, max_per_window=60
)


def enqueue_client_event(
    study_db_path: Path,
    payload: AnalyticsEventInput,
    *,
    limiter: BoundedRateLimiter | None = None,
    now_utc: datetime | None = None,
) -> bool:
    """校验限流与脱敏后非阻塞入队落盘，不阻塞事件循环。"""

    active_limiter = limiter or ANALYTICS_RATE_LIMITER
    if not active_limiter.allow(f"v:{payload.visitor_id}"):
        return False
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    event_kwargs = {
        "created_at": now.isoformat(),
        "event_date": beijing_day(now).isoformat(),
        "visitor_id": payload.visitor_id,
        "source_kind": "client",
        "event": payload.event,
        "client_type": payload.client_type if payload.client_type in CLIENT_TYPES else "other",
        "from_source": payload.from_source if payload.from_source in FROM_SOURCES else None,
        "course": sanitize_search_query(payload.course),
        "query_text": sanitize_search_query(payload.query),
        "zero_hit": bool(payload.zero_hit),
        "paper_id": None,
        "mode": None,
    }
    return ANALYTICS_WRITE_QUEUE.enqueue(
        analytics_db_path_for(study_db_path), event_kwargs
    )


def enqueue_server_event(
    study_db_path: Path | None,
    *,
    event: str,
    visitor_id: str | None = None,
    user_agent: str | None = None,
    course: str | None = None,
    paper_id: str | None = None,
    mode: str | None = None,
    from_source: str | None = None,
    now_utc: datetime | None = None,
) -> bool:
    """服务端权威业务事件非阻塞入队（下载去重在事务落盘时确认，无访客 ID 不合并去重）。"""

    if study_db_path is None:
        return False
    try:
        safe_vid = sanitize_visitor_id(visitor_id) or "srv:anonymous"
        safe_mode = mode if mode in {"attachment", "inline"} else None
        now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        event_kwargs = {
            "created_at": now.isoformat(),
            "event_date": beijing_day(now).isoformat(),
            "visitor_id": safe_vid,
            "source_kind": "server",
            "event": event,
            "client_type": detect_client_type_from_ua(user_agent),
            "from_source": from_source if from_source in FROM_SOURCES else None,
            "course": sanitize_course_label(course),
            "query_text": None,
            "zero_hit": False,
            "paper_id": paper_id[:80] if paper_id else None,
            "mode": safe_mode,
        }
        return ANALYTICS_WRITE_QUEUE.enqueue(
            analytics_db_path_for(study_db_path), event_kwargs
        )
    except Exception:
        logger.debug("入队服务端统计事件失败（不影响主业务）", exc_info=True)
        return False


# ---------------------------------------------------------------------------
# 跨平台安全系统健康快照
# ---------------------------------------------------------------------------


def _read_memory_stats() -> tuple[float | None, int | None]:
    try:
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            vals: dict[str, int] = {}
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                parts = line.split(":")
                if len(parts) != 2:
                    continue
                key = parts[0].strip()
                num = parts[1].strip().split()[0]
                if num.isdigit():
                    vals[key] = int(num)
            total_kb = vals.get("MemTotal")
            avail_kb = vals.get("MemAvailable", vals.get("MemFree"))
            if total_kb and total_kb > 0 and avail_kb is not None:
                used_pct = round((1.0 - avail_kb / total_kb) * 100.0, 1)
                return used_pct, int(avail_kb // 1024)
    except Exception:
        pass

    if os.name == "nt":
        try:
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                total = stat.ullTotalPhys
                avail = stat.ullAvailPhys
                if total > 0:
                    used_pct = round((1.0 - avail / total) * 100.0, 1)
                    return used_pct, int(avail // (1024 * 1024))
        except Exception:
            pass
    return None, None


def collect_system_health(study_db_path: Path) -> SystemHealthSnapshot:
    disk_used_pct: float | None = None
    disk_free_gb: float | None = None
    try:
        usage = shutil.disk_usage(study_db_path.parent)
        if usage.total > 0:
            disk_used_pct = round((usage.used / usage.total) * 100.0, 1)
            disk_free_gb = round(usage.free / (1024 ** 3), 2)
    except Exception:
        pass

    mem_used_pct, mem_available_mb = _read_memory_stats()
    analytics_path = analytics_db_path_for(study_db_path)

    def _file_mb(path: Path) -> float | None:
        try:
            return round(path.stat().st_size / (1024 * 1024), 2) if path.is_file() else None
        except OSError:
            return None

    return SystemHealthSnapshot(
        disk_used_pct=disk_used_pct,
        disk_free_gb=disk_free_gb,
        mem_used_pct=mem_used_pct,
        mem_available_mb=mem_available_mb,
        uptime_seconds=max(0, int(time.monotonic() - _PROCESS_STARTED_MONO)),
        study_db_size_mb=_file_mb(study_db_path),
        analytics_db_size_mb=_file_mb(analytics_path),
        platform=platform.system(),
    )


# ---------------------------------------------------------------------------
# study.sqlite3 只读打开与 SQL 下推运营总览聚合
# ---------------------------------------------------------------------------


def open_study_readonly(study_db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(
        f"file:{Path(study_db_path).as_posix()}?mode=ro",
        uri=True,
        timeout=5.0,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA query_only = ON")
    return conn


def _percentile(values: list[int], pct: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * pct))))
    return ordered[idx]


def _ratio(num: int, denom: int) -> float | None:
    if denom <= 0:
        return None
    return round(num / denom, 4)


def build_admin_overview(
    study_db_path: Path,
    *,
    days: int = 7,
    usage_config: UsageConfigState | None = None,
    now_utc: datetime | None = None,
) -> AdminOverviewResponse:
    """只读聚合 study.sqlite3（SQL 层窗口过滤）与 analytics.sqlite3。"""

    ANALYTICS_WRITE_QUEUE.flush(timeout=1.0)
    window = compute_beijing_window(days, now_utc=now_utc)
    analytics_repo = AnalyticsRepository(analytics_db_path_for(study_db_path))
    analytics_data = analytics_repo.aggregate_analytics(
        start_date_bj=window.start_date_bj,
        end_date_bj=window.end_date_bj,
    )
    latest_evals = analytics_repo.latest_eval_runs(limit=1)
    latest_eval = latest_evals[0] if latest_evals else None

    cfg = usage_config or UsageConfigState()
    unlimited_owner = cfg.unlimited_owner_id

    daily_regs: dict[str, int] = {}
    daily_turns: dict[str, int] = {}

    registered_new = 0
    registered_total = 0
    registered_standard_new = 0
    registered_invited_new = 0
    registered_standard_total = 0
    registered_invited_total = 0
    new_registered_ids: set[str] = set()
    new_registered_ai_users = 0

    ai_active_users = 0
    ai_turns_total = 0
    ai_turns_completed = 0
    ai_turns_failed = 0

    materials_uploaded_new = 0
    materials_uploaded_total = 0
    artifacts_ready_total = 0
    active_owners: set[str] = set()
    material_owners: set[str] = set()
    material_actions_new = 0
    practice_owners: set[str] = set()
    practice_actions_new = 0
    mistake_owners: set[str] = set()
    mistake_actions_new = 0

    site_used_today = 0
    personal_used_today = 0
    admin_exempt_used_today = 0

    recent_queries: list[RecentQueryItem] = []

    trace_total_window = 0
    trace_completed_window = 0
    trace_deltas: list[int] = []
    trace_hit_vals: list[int] = []
    trace_miss_vals: list[int] = []
    trace_out_vals: list[int] = []
    bad_cases_window = 0
    bad_cases_total = 0

    conn = open_study_readonly(study_db_path)
    try:
        # 1. 累计用户按档位 SQL 聚合
        for row in conn.execute(
            "SELECT COALESCE(account_tier, 'invited') AS tier, COUNT(*) AS cnt "
            "FROM users GROUP BY tier"
        ).fetchall():
            cnt = int(row["cnt"])
            registered_total += cnt
            if row["tier"] == "standard":
                registered_standard_total += cnt
            else:
                registered_invited_total += cnt

        # 窗口内新注册用户（SQL 层过滤，绝不扫全历史）
        u_where, u_params = sql_utc_window_clause("created_at", window)
        for row in conn.execute(
            f"SELECT id, created_at, COALESCE(account_tier, 'invited') AS tier "
            f"FROM users WHERE {u_where}",
            u_params,
        ).fetchall():
            uid = str(row["id"])
            new_registered_ids.add(uid)
            registered_new += 1
            if row["tier"] == "standard":
                registered_standard_new += 1
            else:
                registered_invited_new += 1
            bj_d = utc_iso_to_beijing_date(row["created_at"])
            if bj_d:
                daily_regs[bj_d] = daily_regs.get(bj_d, 0) + 1

        # 2. 窗口内对话轮次（SQL 层按窗口过滤）
        t_where, t_params = sql_utc_window_clause("ct.started_at", window)
        active_owners: set[str] = set()
        for row in conn.execute(
            f"""
            SELECT ct.status, ct.started_at, c.owner_id
            FROM conversation_turns ct
            JOIN conversations c ON c.id = ct.conversation_id
            WHERE {t_where}
            """,
            t_params,
        ).fetchall():
            oid = str(row["owner_id"])
            active_owners.add(oid)
            ai_turns_total += 1
            status = str(row["status"])
            if status == "completed":
                ai_turns_completed += 1
            elif status in ("failed", "interrupted"):
                ai_turns_failed += 1
            bj_d = utc_iso_to_beijing_date(row["started_at"])
            if bj_d:
                daily_turns[bj_d] = daily_turns.get(bj_d, 0) + 1

        ai_active_users = len(active_owners)
        # 严格同批新注册首聊队列：仅计算窗口内新注册用户里已发起 AI 对话的人数，转化率恒 <= 100%
        new_registered_ai_users = len(new_registered_ids & active_owners)

        # 3. 个人资料、产物、刷题与错题本（SQL 标量/去重聚合）
        materials_uploaded_total = int(
            conn.execute(
                "SELECT COUNT(*) FROM personal_materials WHERE status = 'active'"
            ).fetchone()[0]
        )
        m_where, m_params = sql_utc_window_clause("created_at", window)
        for row in conn.execute(
            f"SELECT owner_id, COUNT(*) AS cnt FROM personal_materials "
            f"WHERE status = 'active' AND {m_where} GROUP BY owner_id",
            m_params,
        ).fetchall():
            material_owners.add(str(row["owner_id"]))
            cnt = int(row["cnt"])
            materials_uploaded_new += cnt
            material_actions_new += cnt

        artifacts_ready_total = int(
            conn.execute(
                "SELECT COUNT(*) FROM material_artifacts WHERE status = 'ready'"
            ).fetchone()[0]
        )
        a_where, a_params = sql_utc_window_clause("created_at", window)
        for row in conn.execute(
            f"SELECT owner_id, COUNT(*) AS cnt FROM material_artifacts "
            f"WHERE COALESCE(is_sample, 0) = 0 AND {a_where} GROUP BY owner_id",
            a_params,
        ).fetchall():
            material_owners.add(str(row["owner_id"]))
            material_actions_new += int(row["cnt"])

        ea_where, ea_params = sql_utc_window_clause("ea.created_at", window)
        for row in conn.execute(
            f"""
            SELECT c.owner_id, COUNT(*) AS cnt
            FROM exercise_attempts ea
            JOIN exercises e ON e.id = ea.exercise_id
            JOIN conversations c ON c.id = e.conversation_id
            WHERE {ea_where}
            GROUP BY c.owner_id
            """,
            ea_params,
        ).fetchall():
            practice_owners.add(str(row["owner_id"]))
            practice_actions_new += int(row["cnt"])

        mq_where, mq_params = sql_utc_window_clause("created_at", window)
        for row in conn.execute(
            f"SELECT owner_id, COUNT(*) AS cnt FROM material_quiz_attempts "
            f"WHERE {mq_where} GROUP BY owner_id",
            mq_params,
        ).fetchall():
            practice_owners.add(str(row["owner_id"]))
            practice_actions_new += int(row["cnt"])

        mr_where, mr_params = sql_utc_window_clause("mr.created_at", window)
        for row in conn.execute(
            f"""
            SELECT c.owner_id, COUNT(*) AS cnt
            FROM mistake_records mr
            JOIN conversations c ON c.id = mr.conversation_id
            WHERE {mr_where}
            GROUP BY c.owner_id
            """,
            mr_params,
        ).fetchall():
            mistake_owners.add(str(row["owner_id"]))
            mistake_actions_new += int(row["cnt"])

        # 4. 今日全站额度（SQL 仅查今日）
        today_str = window.today_bj.isoformat()
        for row in conn.execute(
            """
            SELECT owner_id, billing_source, COUNT(*) AS cnt
            FROM model_usage_events
            WHERE kind = 'model_request' AND usage_date = ?
            GROUP BY owner_id, billing_source
            """,
            (today_str,),
        ).fetchall():
            cnt = int(row["cnt"])
            src = str(row["billing_source"] or "platform")
            oid = str(row["owner_id"])
            if src == "personal":
                personal_used_today += cnt
            elif unlimited_owner and oid == unlimited_owner:
                admin_exempt_used_today += cnt
            else:
                site_used_today += cnt

        # 5. 窗口内 Trace 概览（SQL 下推窗口过滤 + 标量累计 Bad Case）
        bad_cases_total = int(
            conn.execute(
                "SELECT COUNT(*) FROM turn_traces WHERE is_bad_case = 1"
            ).fetchone()[0]
        )
        tr_where, tr_params = sql_utc_window_clause("started_at", window)
        for row in conn.execute(
            f"""
            SELECT status, first_delta_ms, output_tokens,
                   cache_hit_tokens, cache_miss_tokens, is_bad_case
            FROM turn_traces
            WHERE {tr_where}
            """,
            tr_params,
        ).fetchall():
            trace_total_window += 1
            if row["status"] == "completed":
                trace_completed_window += 1
            if bool(row["is_bad_case"]):
                bad_cases_window += 1
            if row["first_delta_ms"] is not None:
                trace_deltas.append(int(row["first_delta_ms"]))
            if row["cache_hit_tokens"] is not None:
                trace_hit_vals.append(int(row["cache_hit_tokens"]))
            if row["cache_miss_tokens"] is not None:
                trace_miss_vals.append(int(row["cache_miss_tokens"]))
            if row["output_tokens"] is not None:
                trace_out_vals.append(int(row["output_tokens"]))

        # 6. 最近 10 条提问单独 LIMIT 10 SQL 查询（不扫全历史）
        recent_rows = conn.execute(
            """
            SELECT ct.conversation_id, ct.request_id, ct.query, ct.status,
                   ct.started_at, c.owner_id,
                   COALESCE(u.account_tier, 'invited') AS account_tier,
                   (
                       SELECT COUNT(*) FROM users u2
                       WHERE u2.created_at < u.created_at
                          OR (u2.created_at = u.created_at AND u2.id <= u.id)
                   ) AS user_rank,
                   (
                       SELECT tt.scenario_tag FROM turn_traces tt
                       WHERE tt.conversation_id = ct.conversation_id
                         AND tt.request_id = ct.request_id
                       ORDER BY tt.attempt_no DESC LIMIT 1
                   ) AS trace_scenario,
                   EXISTS(
                       SELECT 1 FROM turn_traces tt
                       WHERE tt.conversation_id = ct.conversation_id
                         AND tt.request_id = ct.request_id
                   ) AS has_trace
            FROM conversation_turns ct
            JOIN conversations c ON c.id = ct.conversation_id
            JOIN users u ON u.id = c.owner_id
            WHERE TRIM(COALESCE(ct.query, '')) <> ''
            ORDER BY ct.started_at DESC
            LIMIT 10
            """
        ).fetchall()
        for row in recent_rows:
            tier = str(row["account_tier"])
            rank = int(row["user_rank"] or 0)
            recent_queries.append(
                RecentQueryItem(
                    user_code=f"U{rank:02d}" if rank > 0 else "U??",
                    account_tier="公开注册" if tier == "standard" else "特邀",
                    created_at=str(row["started_at"]),
                    scenario_tag=row["trace_scenario"],
                    status=str(row["status"]),
                    query_excerpt=sanitize_recent_query(
                        row["query"], scenario_tag=row["trace_scenario"]
                    ),
                    conversation_id=str(row["conversation_id"]),
                    request_id=str(row["request_id"]),
                    has_trace=bool(row["has_trace"]),
                )
            )
    finally:
        conn.close()

    # 拼装按日趋势
    trend_note: str | None = None
    if window.days == 0:
        all_dates = sorted(
            set(analytics_data["daily_uv"].keys())
            | set(analytics_data["daily_downloads"].keys())
            | set(daily_regs.keys())
            | set(daily_turns.keys())
        )
        if len(all_dates) > 60:
            trend_dates = all_dates[-60:]
            trend_note = "全部累计趋势默认展示最近 60 天"
        else:
            trend_dates = all_dates
    else:
        trend_dates = list(window.trend_dates_bj)

    daily_trend = [
        DailyTrendPoint(
            date=d,
            uv=analytics_data["daily_uv"].get(d, 0),
            downloads=analytics_data["daily_downloads"].get(d, 0),
            registrations=daily_regs.get(d, 0),
            ai_turns=daily_turns.get(d, 0),
        )
        for d in trend_dates
    ]

    v_uv = analytics_data["visitor_uv"]
    p_uv = analytics_data["papers_uv"]
    dp_uv = analytics_data["download_and_preview_uv"]
    dl_cnt = analytics_data["download_count"]
    preview_cnt = analytics_data["preview_count"]
    dp_cnt = dl_cnt + preview_cnt
    a_uv = analytics_data["auth_open_uv"]

    feature_active_owners = active_owners | material_owners | practice_owners | mistake_owners
    feature_active_total = len(feature_active_owners)
    new_registered_feature_users = len(new_registered_ids & feature_active_owners)

    feature_usage = FeatureUsageSummary(
        active_users=feature_active_total,
        items=[
            FeatureUsageItem(
                key="ai_chat",
                label="AI 对话复习",
                users=len(active_owners),
                actions=ai_turns_total,
                action_unit="轮",
            ),
            FeatureUsageItem(
                key="material_review",
                label="真题速通与课件拆解",
                users=len(material_owners),
                actions=material_actions_new,
                action_unit="次",
            ),
            FeatureUsageItem(
                key="practice_quiz",
                label="刷题与章节测验",
                users=len(practice_owners),
                actions=practice_actions_new,
                action_unit="次",
            ),
            FeatureUsageItem(
                key="mistake_book",
                label="错题本沉淀",
                users=len(mistake_owners),
                actions=mistake_actions_new,
                action_unit="条",
            ),
        ],
    )

    dl_note = f"直接下载 {dl_cnt} 次 · 内置预览 {preview_cnt} 次"
    reg_from_auth_uv = analytics_data["registered_from_auth_uv"]
    reg_note = (
        f"同浏览器追踪注册 {reg_from_auth_uv} 人"
        if a_uv > 0
        else ("不含历史老用户" if window.days > 0 else None)
    )
    funnel = [
        FunnelStep(
            key="visit",
            label="访问网站",
            count=v_uv,
            unit="浏览器",
            segment="visitor",
        ),
        FunnelStep(
            key="papers",
            label="进入试卷库",
            count=p_uv,
            unit="浏览器",
            segment="visitor",
            conversion_from_prev=_ratio(p_uv, v_uv),
        ),
        FunnelStep(
            key="download",
            label="下载/预览试卷",
            count=dp_uv,
            unit="浏览器",
            segment="visitor",
            conversion_from_prev=_ratio(dp_uv, p_uv),
            note=dl_note,
        ),
        FunnelStep(
            key="registered",
            label="本窗口新注册",
            count=registered_new,
            unit="人数",
            segment="activation",
            conversion_from_prev=None,
            note=reg_note,
        ),
        FunnelStep(
            key="feature_active",
            label="使用任一站内核心功能",
            count=new_registered_feature_users,
            unit="人数",
            segment="activation",
            conversion_from_prev=_ratio(new_registered_feature_users, registered_new),
            note=f"窗口内总功能使用 {feature_active_total} 人（含老用户）",
        ),
        FunnelStep(
            key="ai_active",
            label="发起 AI 对话",
            count=new_registered_ai_users,
            unit="人数",
            segment="activation",
            conversion_from_prev=_ratio(
                new_registered_ai_users, new_registered_feature_users
            ),
            note=f"窗口内总 AI 活跃 {ai_active_users} 人（含老用户）",
        ),
    ]

    from_sources = [
        FromSourceItem(
            source=item["source"],
            label=FROM_SOURCE_LABELS.get(item["source"], item["source"]),
            clicks=item["clicks"],
            uv=item["uv"],
            registrations=item["registrations"],
        )
        for item in analytics_data["from_sources"]
    ]

    total_client_uv = sum(item["uv"] for item in analytics_data["client_breakdown"])
    client_breakdown = [
        ClientBreakdownItem(
            client_type=item["client_type"] if item["client_type"] in CLIENT_TYPES else "other",  # type: ignore[arg-type]
            label=CLIENT_TYPE_LABELS.get(item["client_type"], "其他"),
            uv=item["uv"],
            share=round(item["uv"] / total_client_uv, 4) if total_client_uv > 0 else 0.0,
        )
        for item in analytics_data["client_breakdown"]
    ]

    hit_sum = sum(trace_hit_vals) if trace_hit_vals else None
    miss_sum = sum(trace_miss_vals) if trace_miss_vals else None
    out_sum = sum(trace_out_vals) if trace_out_vals else None
    cache_hit_rate = (
        round(hit_sum / (hit_sum + miss_sum), 4)
        if hit_sum is not None and miss_sum is not None and (hit_sum + miss_sum) > 0
        else None
    )

    agent_brief = AgentHealthBrief(
        total_turns=trace_total_window,
        success_rate=_ratio(trace_completed_window, trace_total_window),
        p50_first_delta_ms=_percentile(trace_deltas, 0.5),
        cache_hit_rate=cache_hit_rate,
        estimated_cost_cny=estimate_cost_cny(hit_sum, miss_sum, out_sum),
        bad_cases_window=bad_cases_window,
        bad_cases_total=bad_cases_total,
        latest_eval_suite=latest_eval.suite if latest_eval else None,
        latest_eval_status=latest_eval.status if latest_eval else None,
        latest_eval_passed=latest_eval.passed_cases if latest_eval else None,
        latest_eval_total=latest_eval.total_cases if latest_eval else None,
        latest_eval_at=latest_eval.created_at if latest_eval else None,
    )

    return AdminOverviewResponse(
        range_days=window.days,
        generated_at=window.now_utc.isoformat(),
        window_start_date=window.start_date_bj,
        window_end_date=window.end_date_bj,
        analytics_since=analytics_data["analytics_since"],
        trend_note=trend_note,
        summary=OverviewSummary(
            visitor_uv=v_uv,
            papers_uv=p_uv,
            download_uv=analytics_data["download_uv"],
            download_count=dl_cnt,
            preview_count=preview_cnt,
            download_and_preview_uv=dp_uv,
            download_and_preview_count=dp_cnt,
            auth_open_uv=a_uv,
            registered_new=registered_new,
            registered_total=registered_total,
            registered_standard_new=registered_standard_new,
            registered_invited_new=registered_invited_new,
            registered_standard_total=registered_standard_total,
            registered_invited_total=registered_invited_total,
            new_registered_ai_users=new_registered_ai_users,
            ai_active_users=ai_active_users,
            ai_turns_total=ai_turns_total,
            ai_turns_completed=ai_turns_completed,
            ai_turns_failed=ai_turns_failed,
            materials_uploaded_new=materials_uploaded_new,
            materials_uploaded_total=materials_uploaded_total,
            artifacts_ready_total=artifacts_ready_total,
            feature_usage=feature_usage,
            quota_today=QuotaTodaySnapshot(
                usage_date=today_str,
                site_used=site_used_today,
                site_limit=cfg.site_requests,
                personal_used=personal_used_today,
                admin_exempt_used=admin_exempt_used_today,
                standard_user_limit=cfg.standard_model_requests,
                invited_user_limit=cfg.model_requests,
            ),
        ),
        funnel=funnel,
        from_sources=from_sources,
        daily_trend=daily_trend,
        top_downloaded_courses=[
            RankedCourseItem(**item)
            for item in analytics_data["top_downloaded_courses"]
        ],
        top_zero_hit_queries=[
            ZeroHitQueryItem(**item)
            for item in analytics_data["top_zero_hit_queries"]
        ],
        client_breakdown=client_breakdown,
        system_health=collect_system_health(study_db_path),
        recent_queries=recent_queries,
        agent_health_brief=agent_brief,
    )
