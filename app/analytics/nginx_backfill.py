"""R013：Nginx 历史访问日志一次性安全回填工具（冷启动历史数据补齐）。

设计约束：
1. 零 IP / UA 原文入库：使用当次进程随机生成的 32 字节一次性 HMAC 密钥，将 (IP, UA) 单向映射为
   `v_ng_<16位十六进制>` 匿名访客标识，进程结束后密钥即销毁，无法反推任何真实 IP；
2. 严格剔除扫描器与爬虫：仅保留非爬虫 UA 且实际加载过前端静态资源（`/assets/*`）或核心业务 API
   的真实浏览器访客；
3. 与线上 R013 保持同口径：搜索词严格走 `sanitize_search_query` 公开学科词表，以 `bytes <= 30`
   还原历史真实搜空态；下载排除 <= 5 字节探活，区分 `attachment` 与 `inline`，并按同访客+同试卷
   60 秒去重（折叠 Range 206 分段）；
4. 幂等可重跑：写入时在单事务内仅替换 `visitor_id LIKE 'v_ng_%'` 历史回填行，绝不触碰 `study.sqlite3`，
   也绝不覆盖 R013 上线后的实时埋点或 `eval_runs` 评测快照。
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import re
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from app.analytics.models import FROM_SOURCES
from app.analytics.repository import AnalyticsRepository, analytics_db_path_for
from app.analytics.service import (
    detect_client_type_from_ua,
    parse_iso_utc,
    sanitize_course_label,
    sanitize_search_query,
)
from app.papers.repository import PaperRepository
from app.papers.service import DEFAULT_PAPERS_ROOT
from app.quota.gate import beijing_day

_LOG_LINE_RE = re.compile(
    r'^(?P<ip>\S+) \S+ \S+ \[(?P<time>[^\]]+)\] '
    r'"(?P<method>[A-Z]+) (?P<target>\S+) [^"]+" '
    r'(?P<status>\d{3}) (?P<bytes>\d+) '
    r'"(?P<ref>[^"]*)" "(?P<ua>[^"]*)"'
)

_DOWNLOAD_PATH_RE = re.compile(r"^/api/papers/([^/]+)/download$")

_BOT_UA_RE = re.compile(
    r"bot|spider|crawl|slurp|mediapartners|facebookexternalhit|curl|wget|python|"
    r"httpx|requests|go-http-client|java/|libwww|scrapy|censys|zgrab|masscan|"
    r"nmap|nikto|sqlmap|headlesschrome|phantomjs|lighthouse|uptime|monitor|"
    r"check_http|dataprovider|ahrefs|semrush|mj12bot|dotbot|bingpreview|"
    r"bytespider|petalbot|yandex|baiduspider|sogou|360spider|duckduckbot|"
    r"applebot|gptbot|claudebot|anthropic|openai",
    re.IGNORECASE,
)

# 历史 R006/R012 下 `{"items":[],"total":0}` 固定 22 字节；留少量空白余量按 <= 30 字节判历史真实搜空
_ZERO_HIT_MAX_BYTES = 30
_DOWNLOAD_DEDUP_SECONDS = 60.0
_SEARCH_DEDUP_SECONDS = 60.0
_NGINX_TIME_FMT = "%d/%b/%Y:%H:%M:%S %z"


@dataclass(frozen=True)
class BackfillStats:
    lines_total: int
    lines_parsed: int
    real_visitors: int
    events_inserted: int
    page_views: int
    papers_views: int
    paper_searches: int
    zero_hit_searches: int
    paper_downloads: int
    paper_previews: int
    auth_opens: int
    register_successes: int
    earliest_date_bj: str | None
    latest_date_bj: str | None


def _parse_nginx_time(raw: str) -> datetime | None:
    try:
        return datetime.strptime(raw, _NGINX_TIME_FMT).astimezone(timezone.utc)
    except ValueError:
        return None


def _is_human_ua(ua: str) -> bool:
    return bool(ua and ua != "-" and not _BOT_UA_RE.search(ua))


def _is_real_browser_signal(method: str, path: str, status: int) -> bool:
    if status in (200, 304) and path.startswith("/assets/"):
        return True
    if method == "GET" and status in (200, 304, 401) and path in (
        "/api/papers",
        "/api/auth/options",
        "/api/me",
        "/api/usage/today",
        "/api/conversations",
    ):
        return True
    if method == "GET" and status in (200, 206) and _DOWNLOAD_PATH_RE.match(path):
        return True
    if method == "POST" and status in (200, 201) and path in (
        "/api/auth/register",
        "/api/auth/email/register",
        "/api/auth/login",
    ):
        return True
    return False


def _hash_visitor(secret_key: bytes, ip: str, ua: str) -> str:
    digest = hmac.new(
        secret_key, f"{ip}\x00{ua}".encode("utf-8", errors="ignore"), hashlib.sha256
    ).hexdigest()[:16]
    return f"v_ng_{digest}"


def _extract_from_source(qs: dict[str, list[str]]) -> str | None:
    raw = (qs.get("from") or [""])[0].strip()
    return raw if raw in FROM_SOURCES else None


def backfill_nginx_access_log(
    log_path: Path,
    study_db_path: Path,
    *,
    papers_root: Path = DEFAULT_PAPERS_ROOT,
    before_iso: str | None = None,
    salt: str | None = None,
) -> BackfillStats:
    """解析 Nginx access log 并幂等回填至同目录 `analytics.sqlite3`（绝不修改 `study.sqlite3`）。"""

    if not log_path.is_file():
        raise FileNotFoundError(f"找不到 Nginx 访问日志：{log_path}")

    cutoff_dt = parse_iso_utc(before_iso) if before_iso else None
    secret_key = (
        salt.encode("utf-8") if salt is not None else secrets.token_bytes(32)
    )

    papers_by_id: dict[str, str] = {}
    try:
        repo = PaperRepository(papers_root)
        papers_by_id = {item.id: item.course for item in repo.list_papers()}
    except Exception:
        papers_by_id = {}

    # 第一遍：识别真正渲染前端或触发核心业务接口的非爬虫浏览器集合
    lines_total = 0
    lines_parsed = 0
    real_visitor_ids: set[str] = set()

    with log_path.open("r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            lines_total += 1
            m = _LOG_LINE_RE.match(line)
            if not m:
                continue
            lines_parsed += 1
            ua = m.group("ua")
            if not _is_human_ua(ua):
                continue
            ts = _parse_nginx_time(m.group("time"))
            if ts is None or (cutoff_dt is not None and ts >= cutoff_dt):
                continue
            path = urlparse(m.group("target")).path
            status = int(m.group("status"))
            if _is_real_browser_signal(m.group("method"), path, status):
                real_visitor_ids.add(_hash_visitor(secret_key, m.group("ip"), ua))

    # 第二遍：提取同口径历史运营事件（内存去重后单事务落库）
    events: list[tuple[Any, ...]] = []
    seen_page_view: set[tuple[str, str]] = set()
    seen_papers_view: set[tuple[str, str]] = set()
    seen_auth_open: set[tuple[str, str, str | None]] = set()
    last_download_ts: dict[tuple[str, str, str], float] = {}
    last_search_ts: dict[tuple[str, str, bool], float] = {}

    cnt_page = 0
    cnt_papers = 0
    cnt_search = 0
    cnt_zero = 0
    cnt_dl = 0
    cnt_preview = 0
    cnt_auth = 0
    cnt_reg = 0
    earliest_date: str | None = None
    latest_date: str | None = None

    def _emit(
        *,
        ts: datetime,
        vid: str,
        source_kind: str,
        event: str,
        client_type: str,
        from_source: str | None = None,
        course: str | None = None,
        query_text: str | None = None,
        zero_hit: bool = False,
        paper_id: str | None = None,
        mode: str | None = None,
    ) -> None:
        nonlocal earliest_date, latest_date
        bj_d = beijing_day(ts).isoformat()
        if earliest_date is None or bj_d < earliest_date:
            earliest_date = bj_d
        if latest_date is None or bj_d > latest_date:
            latest_date = bj_d
        events.append(
            (
                ts.isoformat(),
                bj_d,
                vid,
                source_kind,
                event,
                client_type,
                from_source,
                course,
                query_text,
                1 if zero_hit else 0,
                paper_id,
                mode,
            )
        )

    with log_path.open("r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            m = _LOG_LINE_RE.match(line)
            if not m:
                continue
            ua = m.group("ua")
            if not _is_human_ua(ua):
                continue
            ts = _parse_nginx_time(m.group("time"))
            if ts is None or (cutoff_dt is not None and ts >= cutoff_dt):
                continue
            vid = _hash_visitor(secret_key, m.group("ip"), ua)
            if vid not in real_visitor_ids:
                continue

            method = m.group("method")
            target = m.group("target")
            status = int(m.group("status"))
            nbytes = int(m.group("bytes"))
            ref = m.group("ref")
            ctype = detect_client_type_from_ua(ua)
            bj_d = beijing_day(ts).isoformat()
            epoch = ts.timestamp()

            parsed_url = urlparse(target)
            path = parsed_url.path
            qs = parse_qs(parsed_url.query)

            # 1. 页面访问（每个真实浏览器每日首次进入记 1 次 page_view）
            if _is_real_browser_signal(method, path, status) or (
                method == "GET"
                and status in (200, 304)
                and path in ("/", "/papers", "/login", "/register")
            ):
                pv_key = (bj_d, vid)
                if pv_key not in seen_page_view:
                    seen_page_view.add(pv_key)
                    _emit(
                        ts=ts,
                        vid=vid,
                        source_kind="client",
                        event="page_view",
                        client_type=ctype,
                    )
                    cnt_page += 1

            # 2. 试卷库访问与搜索词（严格公开学科词表脱敏 + 历史真实搜空 bytes <= 30）
            if method == "GET" and path == "/api/papers" and status == 200:
                p_key = (bj_d, vid)
                if p_key not in seen_papers_view:
                    seen_papers_view.add(p_key)
                    _emit(
                        ts=ts,
                        vid=vid,
                        source_kind="client",
                        event="papers_view",
                        client_type=ctype,
                    )
                    cnt_papers += 1

                raw_course_list = qs.get("course")
                if raw_course_list:
                    raw_q = unquote(raw_course_list[0]).strip()
                    clean_q = sanitize_search_query(raw_q)
                    is_zero = nbytes <= _ZERO_HIT_MAX_BYTES
                    if clean_q:
                        s_key = (vid, clean_q, is_zero)
                        prev = last_search_ts.get(s_key)
                        if prev is None or (epoch - prev) >= _SEARCH_DEDUP_SECONDS:
                            last_search_ts[s_key] = epoch
                            _emit(
                                ts=ts,
                                vid=vid,
                                source_kind="client",
                                event="paper_search",
                                client_type=ctype,
                                course=clean_q,
                                query_text=clean_q,
                                zero_hit=is_zero,
                            )
                            cnt_search += 1
                            if is_zero:
                                cnt_zero += 1

            # 3. 试卷真实下载 / 内联预览（排除 <= 5 字节探活 + 60 秒同访客同试卷去重）
            dm = _DOWNLOAD_PATH_RE.match(path) if method == "GET" else None
            if dm and status in (200, 206) and nbytes > 5:
                pid = unquote(dm.group(1))[:80]
                disp = (qs.get("disposition") or [""])[0].strip().lower()
                dl_mode = "inline" if disp == "inline" else "attachment"
                d_key = (vid, pid, dl_mode)
                prev_dl = last_download_ts.get(d_key)
                if prev_dl is None or (epoch - prev_dl) >= _DOWNLOAD_DEDUP_SECONDS:
                    last_download_ts[d_key] = epoch
                    course_label = sanitize_course_label(papers_by_id.get(pid))
                    _emit(
                        ts=ts,
                        vid=vid,
                        source_kind="server",
                        event="paper_download",
                        client_type=ctype,
                        course=course_label,
                        paper_id=pid,
                        mode=dl_mode,
                    )
                    if dl_mode == "inline":
                        cnt_preview += 1
                    else:
                        cnt_dl += 1

            # 4. 打开登录/注册页（覆盖直接访问与 SPA 通过 Referer 发起的请求）
            auth_source: str | None = None
            is_auth_open = False
            if method == "GET" and path in ("/login", "/register") and status in (200, 304):
                is_auth_open = True
                auth_source = _extract_from_source(qs)
            elif ref and ("/login" in ref or "/register" in ref):
                ru = urlparse(ref)
                if ru.path in ("/login", "/register"):
                    is_auth_open = True
                    auth_source = _extract_from_source(parse_qs(ru.query))

            if is_auth_open:
                a_key = (bj_d, vid, auth_source)
                if a_key not in seen_auth_open:
                    seen_auth_open.add(a_key)
                    _emit(
                        ts=ts,
                        vid=vid,
                        source_kind="client",
                        event="auth_open",
                        client_type=ctype,
                        from_source=auth_source,
                    )
                    cnt_auth += 1

            # 5. 服务端注册成功（用于历史同浏览器注册转化率与入口归因）
            if (
                method == "POST"
                and path in ("/api/auth/register", "/api/auth/email/register")
                and status in (200, 201)
            ):
                reg_source = (
                    _extract_from_source(parse_qs(urlparse(ref).query))
                    if ref and ref != "-"
                    else None
                )
                _emit(
                    ts=ts,
                    vid=vid,
                    source_kind="server",
                    event="register_success",
                    client_type=ctype,
                    from_source=reg_source,
                )
                cnt_reg += 1

    # 单事务幂等落库：仅替换旧的历史回填行（v_ng_%），绝不触碰实时埋点或 eval_runs
    analytics_path = analytics_db_path_for(study_db_path)
    analytics_repo = AnalyticsRepository(analytics_path)
    analytics_repo.ensure_initialized()

    conn = sqlite3.connect(analytics_path, timeout=5.0, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM analytics_events WHERE visitor_id LIKE 'v_ng_%'")
        conn.executemany(
            """
            INSERT INTO analytics_events (
                created_at, event_date, visitor_id, source_kind, event,
                client_type, from_source, course, query_text, zero_hit,
                paper_id, mode
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            events,
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    return BackfillStats(
        lines_total=lines_total,
        lines_parsed=lines_parsed,
        real_visitors=len(real_visitor_ids),
        events_inserted=len(events),
        page_views=cnt_page,
        papers_views=cnt_papers,
        paper_searches=cnt_search,
        zero_hit_searches=cnt_zero,
        paper_downloads=cnt_dl,
        paper_previews=cnt_preview,
        auth_opens=cnt_auth,
        register_successes=cnt_reg,
        earliest_date_bj=earliest_date,
        latest_date_bj=latest_date,
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="从 Nginx 历史访问日志安全脱敏回填 R013 独立统计库 analytics.sqlite3"
    )
    parser.add_argument("--log", required=True, type=Path, help="Nginx access log 路径")
    parser.add_argument(
        "--study-db",
        required=True,
        type=Path,
        help="业务库 study.sqlite3 路径（仅用于定位同目录 analytics.sqlite3，不会写入 study.sqlite3）",
    )
    parser.add_argument(
        "--papers-root",
        type=Path,
        default=DEFAULT_PAPERS_ROOT,
        help="试卷目录根路径（用于将 paper_id 映射为标准课程名）",
    )
    parser.add_argument(
        "--before-iso",
        type=str,
        default=None,
        help="可选截止时间（ISO-8601 UTC/带时区），仅回填该时刻之前的日志，避免与实时埋点重叠",
    )
    args = parser.parse_args()
    stats = backfill_nginx_access_log(
        args.log,
        args.study_db,
        papers_root=args.papers_root,
        before_iso=args.before_iso,
    )
    print(
        f"回填完成：解析 {stats.lines_parsed}/{stats.lines_total} 行，"
        f"真实浏览器 {stats.real_visitors} 个，写入 {stats.events_inserted} 条事件"
        f"（日期 {stats.earliest_date_bj} ~ {stats.latest_date_bj}；"
        f"访问 {stats.page_views}、查卷 {stats.papers_views}、搜索 {stats.paper_searches}"
        f"（搜空 {stats.zero_hit_searches}）、附件下载 {stats.paper_downloads}、"
        f"预览 {stats.paper_previews}、认证页 {stats.auth_opens}、注册 {stats.register_successes}）。"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
