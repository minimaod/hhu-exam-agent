"""R010 A1 可重跑混合负载压测与基线采集脚本（终稿）。

在 tmp/r010-a1/ 下为每轮运行创建独立空目录（绝不删除既有目录），启动真实本地
uvicorn TCP 服务，通过真实 HTTP/SSE 连接并发执行：
- 查真题目录（GET /api/papers）
- 试卷下载（GET /api/papers/{id}/download）
- 历史列表与详情（GET /api/conversations、GET /api/conversations/{id}）
- 流式聊天 SSE（POST /api/conversations/{id}/turns，测量首个非空 message_delta 耗时）
- 讲义生成（POST /api/materials/pdfs/{id}/artifacts，覆盖骨架+笔记+图谱）

指标口径：
- quota_acquire_total_ms：UsageGate.acquire_model_request 扣额调用总耗时；
- sqlite_write_lock_wait_ms：通过轻量 sqlite3.Connection 子类单独计量 BEGIN IMMEDIATE 获取写锁耗时；
- injected_quota_sleep_ms：可选的人工外层延迟注入（仅用于事件循环阻塞对照实验，不混入写锁指标）；
- max_concurrent_requests：发起中的并发请求峰值；
- max_concurrent_sse_streams：仅在收到 HTTP 200 SSE 响应头后计数的已建立流峰值；
- limiter_snapshot：修改后版本的双通道并发许可峰值与排空状态。

零外部网络请求、零真实模型调用、零写入真实学习库或真实资料目录。
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any, AsyncIterator
import uuid

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.append(str(PROJECT_ROOT))

import pymupdf as fitz  # PyMuPDF
import httpx
import uvicorn


# ---------------------------------------------------------------------------
# 统计工具
# ---------------------------------------------------------------------------


def percentile_ms(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(math.ceil(len(ordered) * pct)) - 1))
    return round(ordered[idx], 2)


def summarize_ms(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "p50": None, "p95": None, "max": None}
    return {
        "count": len(values),
        "p50": percentile_ms(values, 0.50),
        "p95": percentile_ms(values, 0.95),
        "max": round(max(values), 2),
    }


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _git_sha() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(PROJECT_ROOT),
            text=True,
            stderr=subprocess.DEVNULL,
        )
        return out.strip()
    except Exception:
        return "unknown"


# ---------------------------------------------------------------------------
# SQLite BEGIN IMMEDIATE 写锁等待计时连接子类（仅用于隔离压测）
# ---------------------------------------------------------------------------


def _make_lock_timing_connection_factory(samples: list[float]) -> type[sqlite3.Connection]:
    class _LockTimingConnection(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = ()) -> sqlite3.Cursor:
            normalized = " ".join(str(sql).strip().upper().split())
            if normalized == "BEGIN IMMEDIATE":
                t0 = time.perf_counter()
                try:
                    return super().execute(sql, parameters)
                finally:
                    samples.append((time.perf_counter() - t0) * 1000.0)
            return super().execute(sql, parameters)

    return _LockTimingConnection


# ---------------------------------------------------------------------------
# 合成隔离 PDF（不依赖真实个人资料）
# ---------------------------------------------------------------------------


def build_synthetic_pdf_bytes() -> bytes:
    doc = fitz.open()
    pages_text = [
        (
            "Chapter 1: Limits and Continuity (Calculus Review)\n\n"
            "1.1 Definition of Limit: For a function f(x), lim_{x->x0} f(x) = A means "
            "for every epsilon > 0 there exists delta > 0 such that 0 < |x - x0| < delta "
            "implies |f(x) - A| < epsilon. Key examples include sin(x)/x -> 1 as x -> 0 "
            "and (1 + 1/x)^x -> e as x -> infinity. Squeeze theorem is essential for "
            "proving convergence of bounded oscillations and piecewise expressions."
        ),
        (
            "1.2 Equivalent Infinitesimals and L'Hopital's Rule\n\n"
            "When x -> 0: sin(x) ~ x, tan(x) ~ x, ln(1+x) ~ x, e^x - 1 ~ x, "
            "1 - cos(x) ~ x^2 / 2, (1+x)^a - 1 ~ a*x. Caution: equivalent infinitesimal "
            "substitution applies directly to factors in products and quotients, not "
            "blindly to terms in sums or differences without checking remainder order. "
            "L'Hopital's rule applies to 0/0 and inf/inf indeterminate forms when the "
            "derivative ratio limit exists."
        ),
        (
            "1.3 Continuity and Discontinuity Classification\n\n"
            "A function f(x) is continuous at x0 if lim_{x->x0} f(x) = f(x0). "
            "First-kind discontinuities: removable (left limit equals right limit) and "
            "jump (left and right limits exist but differ). Second-kind discontinuities: "
            "infinite or oscillating. Intermediate Value Theorem and Zero Point Theorem "
            "guarantee roots for continuous functions on closed intervals [a, b]."
        ),
    ]
    for content in pages_text:
        page = doc.new_page(width=595, height=842)
        rect = fitz.Rect(50, 60, 545, 780)
        page.insert_textbox(rect, content, fontsize=12)
    data = doc.tobytes()
    doc.close()
    return data


# ---------------------------------------------------------------------------
# 本地确定性模型替身（替换 QuotaTransport._inner，零外网调用）
# ---------------------------------------------------------------------------


class _DelayedSSEStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes], first_delay_s: float, chunk_delay_s: float) -> None:
        self._chunks = chunks
        self._first_delay_s = first_delay_s
        self._chunk_delay_s = chunk_delay_s

    async def __aiter__(self) -> AsyncIterator[bytes]:
        if self._first_delay_s > 0:
            await asyncio.sleep(self._first_delay_s)
        for idx, chunk in enumerate(self._chunks):
            if idx > 0 and self._chunk_delay_s > 0:
                await asyncio.sleep(self._chunk_delay_s)
            yield chunk

    async def aclose(self) -> None:
        return None


class MockProviderTransport(httpx.AsyncBaseTransport):
    """确定性模拟 DeepSeek OpenAI-compatible Chat Completions 接口。"""

    def __init__(self, mode: str) -> None:
        self.mode = mode  # normal | slow | rate_limited
        self.total_calls = 0
        self.rate_limited_calls = 0
        self._counter = 0

    def _next_id(self) -> int:
        self._counter += 1
        return self._counter

    def _delays(self) -> tuple[float, float, float]:
        if self.mode == "slow":
            return (0.45, 0.25, 0.05)
        if self.mode == "rate_limited":
            return (0.08, 0.06, 0.02)
        return (0.06, 0.04, 0.015)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        call_no = self._next_id()
        self.total_calls += 1
        non_stream_delay, first_delay, chunk_delay = self._delays()

        if self.mode == "rate_limited" and call_no % 3 == 0:
            self.rate_limited_calls += 1
            await asyncio.sleep(0.02)
            return httpx.Response(
                status_code=429,
                headers={"content-type": "application/json"},
                json={
                    "error": {
                        "message": "Simulated upstream 429 rate limit",
                        "type": "rate_limit_error",
                    }
                },
                request=request,
            )

        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        is_stream = bool(body.get("stream"))
        messages = body.get("messages") or []
        tools = body.get("tools") or []

        if is_stream:
            pieces = [
                "这道高等数学极限题可以先检查未定式类型，",
                "再结合等价无穷小与夹逼准则分步化简，",
                "最后核对左右极限是否一致并给出结论。",
            ]
            chunks: list[bytes] = []
            for idx, piece in enumerate(pieces):
                payload = {
                    "id": f"chatcmpl-mock-{call_no}",
                    "object": "chat.completion.chunk",
                    "created": 1700000000,
                    "model": "deepseek-flash",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": piece}
                            if idx == 0
                            else {"content": piece},
                            "finish_reason": None,
                        }
                    ],
                }
                chunks.append(f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8"))
            end_payload = {
                "id": f"chatcmpl-mock-{call_no}",
                "object": "chat.completion.chunk",
                "created": 1700000000,
                "model": "deepseek-flash",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 165},
            }
            chunks.append(f"data: {json.dumps(end_payload, ensure_ascii=False)}\n\n".encode("utf-8"))
            chunks.append(b"data: [DONE]\n\n")
            return httpx.Response(
                status_code=200,
                headers={"content-type": "text/event-stream; charset=utf-8"},
                stream=_DelayedSSEStream(chunks, first_delay, chunk_delay),
                request=request,
            )

        await asyncio.sleep(non_stream_delay)
        system_text = "\n".join(
            str(m.get("content") or "") for m in messages if m.get("role") == "system"
        )
        user_text = "\n".join(
            str(m.get("content") or "") for m in messages if m.get("role") == "user"
        )
        has_tool_result = any(m.get("role") == "tool" for m in messages)

        if tools:
            if not has_tool_result:
                message_obj: dict[str, Any] = {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": f"call_mock_{call_no}",
                            "type": "function",
                            "function": {
                                "name": "confirm_course",
                                "arguments": json.dumps({"course": "高等数学"}, ensure_ascii=False),
                            },
                        }
                    ],
                }
                finish_reason = "tool_calls"
            else:
                message_obj = {
                    "role": "assistant",
                    "content": "课程已确认，可以开始整理复习思路。",
                }
                finish_reason = "stop"
            return self._json_completion(request, call_no, message_obj, finish_reason)

        if "课程知识架构师" in system_text:
            skeleton = {
                "title": "高等数学极限与连续复习",
                "chapters": [
                    {
                        "id": "ch1",
                        "label": "极限与连续核心",
                        "summary": "梳理极限定义、等价无穷小、洛必达法则与间断点分类。",
                        "kcs": [
                            {
                                "id": "kc1.1",
                                "label": "极限定义与等价无穷小",
                                "type": "concept",
                                "importance": "key",
                                "deps": [],
                                "is_hub": True,
                                "source_refs": ["1-2"],
                            },
                            {
                                "id": "kc1.2",
                                "label": "连续性与间断点分类",
                                "type": "procedure",
                                "importance": "key",
                                "deps": ["kc1.1"],
                                "is_hub": False,
                                "source_refs": ["3"],
                            },
                        ],
                    }
                ],
            }
            return self._json_completion(
                request,
                call_no,
                {"role": "assistant", "content": json.dumps(skeleton, ensure_ascii=False)},
                "stop",
            )

        if "切换为独立复习笔记审校员" in user_text or "revisions" in user_text:
            return self._json_completion(
                request,
                call_no,
                {"role": "assistant", "content": json.dumps({"revisions": []}, ensure_ascii=False)},
                "stop",
            )

        if "大学课程讲解设计师" in system_text or "独立复习笔记审校员" in system_text:
            html = (
                "<h2>极限与连续核心</h2>"
                '<h3 data-kc="kc1.1">极限定义与等价无穷小<span data-slides="1-2"></span></h3>'
                '<div class="tldr"><strong>核心结论：</strong>先判断未定式，再在乘除因子中使用等价无穷小。</div>'
                '<p><span class="kp">夹逼准则</span><span class="exp">适用于振荡或分段放缩求极限。</span></p>'
                "<blockquote>易错：加减项不能直接套用等价无穷小替换。</blockquote>"
                '<div class="checkpoint">求 $\\lim_{x\\to 0}\\frac{\\sin x}{x}$<details class="cp-answer"><summary>参考答案</summary>1</details></div>'
                '<h3 data-kc="kc1.2">连续性与间断点分类<span data-slides="3"></span></h3>'
                '<div class="tldr"><strong>核心结论：</strong>左右极限均存在为第一类间断点，否则为第二类。</div>'
                '<p><span class="kp">零点定理</span><span class="exp">闭区间连续且端点异号必存在零点。</span></p>'
                "<blockquote>易错：未核对区间端点连续性直接套用零点定理。</blockquote>"
                '<div class="checkpoint">可去间断点的判定条件是什么？<details class="cp-answer"><summary>参考答案</summary>左右极限存在且相等，但不等于该点函数值或无定义。</details></div>'
            )
            return self._json_completion(
                request,
                call_no,
                {"role": "assistant", "content": html},
                "stop",
            )

        return self._json_completion(
            request,
            call_no,
            {"role": "assistant", "content": json.dumps({"ok": True}, ensure_ascii=False)},
            "stop",
        )

    @staticmethod
    def _json_completion(
        request: httpx.Request,
        call_no: int,
        message_obj: dict[str, Any],
        finish_reason: str,
    ) -> httpx.Response:
        return httpx.Response(
            status_code=200,
            headers={"content-type": "application/json"},
            json={
                "id": f"chatcmpl-mock-{call_no}",
                "object": "chat.completion",
                "created": 1700000000,
                "model": "deepseek-flash",
                "choices": [
                    {
                        "index": 0,
                        "message": message_obj,
                        "finish_reason": finish_reason,
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 60, "total_tokens": 160},
            },
            request=request,
        )

    async def aclose(self) -> None:
        return None


# ---------------------------------------------------------------------------
# 指标收集器与事件循环延迟探针
# ---------------------------------------------------------------------------


@dataclass
class ScenarioMetrics:
    scenario: str
    latencies: dict[str, list[float]] = field(default_factory=lambda: {
        "papers_list": [],
        "papers_download": [],
        "history_list": [],
        "history_detail": [],
        "chat_sse_total": [],
        "material_generate": [],
    })
    status_counts: dict[str, Counter[str]] = field(default_factory=lambda: {
        "papers_list": Counter(),
        "papers_download": Counter(),
        "history_list": Counter(),
        "history_detail": Counter(),
        "chat_sse": Counter(),
        "material_generate": Counter(),
    })
    chat_first_delta_ms: list[float] = field(default_factory=list)
    chat_missing_first_delta_count: int = 0
    chat_terminal_events: Counter[str] = field(default_factory=Counter)
    model_errors: Counter[str] = field(default_factory=Counter)
    # 并发请求数峰值（发请求前递增）与真正已建立 SSE 流峰值（收到 200 SSE 响应头后递增）分开统计
    active_chat_requests: int = 0
    max_concurrent_chat_requests: int = 0
    active_sse_streams: int = 0
    max_concurrent_sse_streams: int = 0
    active_material_requests: int = 0
    max_concurrent_material_requests: int = 0
    # 扣额总耗时与 SQLite BEGIN IMMEDIATE 实际写锁等待分开统计
    quota_acquire_total_ms: list[float] = field(default_factory=list)
    sqlite_write_lock_wait_ms: list[float] = field(default_factory=list)
    event_loop_lag_ms: list[float] = field(default_factory=list)


async def _run_loop_lag_probe(stop_event: asyncio.Event, samples: list[float], interval_s: float = 0.01) -> None:
    loop = asyncio.get_running_loop()
    expected = loop.time() + interval_s
    while not stop_event.is_set():
        await asyncio.sleep(interval_s)
        now = loop.time()
        lag_ms = max(0.0, (now - expected) * 1000.0)
        samples.append(lag_ms)
        expected = now + interval_s


# ---------------------------------------------------------------------------
# 隔离场景执行器
# ---------------------------------------------------------------------------


@dataclass
class _AccountFixture:
    username: str
    cookie_header: str
    conversation_id: str
    material_id: str | None = None


async def _prepare_accounts(
    client: httpx.AsyncClient,
    auth_service: Any,
    *,
    count: int,
    material_account_count: int,
    pdf_bytes: bytes,
) -> list[_AccountFixture]:
    fixtures: list[_AccountFixture] = []
    for idx in range(count):
        username = f"r010_user_{idx}_{uuid.uuid4().hex[:6]}"
        password = f"Pass_{idx}_r010_secure!"
        _inv_id, invite_code = auth_service.create_invite(label=f"r010_{idx}")
        _user, issued = auth_service.register(
            invite_code=invite_code, username=username, password=password
        )
        cookie_header = f"{auth_service.settings.cookie_name}={issued.token}"
        headers = {"Cookie": cookie_header}
        resp = await client.post("/api/conversations", json={}, headers=headers)
        if resp.status_code != 201:
            raise RuntimeError(f"创建会话失败: {resp.status_code} {resp.text}")
        conv_id = resp.json()["id"]
        mat_id: str | None = None
        if idx < material_account_count:
            upload_resp = await client.post(
                "/api/materials/pdfs",
                files={"file": (f"calc_review_{idx}.pdf", pdf_bytes, "application/pdf")},
                headers=headers,
            )
            if upload_resp.status_code != 201:
                raise RuntimeError(f"上传合成 PDF 失败: {upload_resp.status_code} {upload_resp.text}")
            mat_id = upload_resp.json()["id"]
        fixtures.append(
            _AccountFixture(
                username=username,
                cookie_header=cookie_header,
                conversation_id=conv_id,
                material_id=mat_id,
            )
        )
    return fixtures


async def _run_scenario(
    *,
    mode: str,
    run_dir: Path,
    papers_root: Path | None,
    chat_workers: int,
    material_workers: int,
    light_rounds: int,
    inject_quota_sleep_ms: float,
    pg_dsn: str | None = None,
) -> dict[str, Any]:
    scenario_dir = run_dir / f"scenario_{mode}"
    scenario_dir.mkdir(parents=True, exist_ok=False)
    db_path = scenario_dir / "study.sqlite3"
    materials_dir = scenario_dir / "materials"
    attachments_dir = scenario_dir / "attachments"
    materials_dir.mkdir(parents=True, exist_ok=False)
    attachments_dir.mkdir(parents=True, exist_ok=False)
    isolated_env_file = scenario_dir / ".env.isolated.absent"
    isolated_qb_root = scenario_dir / "disabled_qb"

    # 清除宿主 shell 残留的应用变量（仅在内存暂存用于退出恢复，绝不读取或打印 .env 实值）
    managed_prefixes = ("HHU_", "DEEPSEEK_")
    managed_exact = ("CONTRIBUTION_STORAGE_DIR",)
    saved_env: dict[str, str | None] = {}
    cleared_count = 0
    for key in list(os.environ.keys()):
        if key.startswith(managed_prefixes) or key in managed_exact:
            saved_env[key] = os.environ.pop(key)
            cleared_count += 1

    controlled_env = {
        "HHU_STUDY_DB": str(db_path),
        "HHU_QB_ROOT": str(isolated_qb_root),
        "DEEPSEEK_API_KEY": "mock-r010-baseline-key",
        "DEEPSEEK_BASE_URL": "http://mock.deepseek.local/v1",
        "DEEPSEEK_MODEL": "deepseek-flash",
        "HHU_MODEL_DAILY_LIMIT": "5000",
        "HHU_SITE_DAILY_LIMIT": "50000",
        "HHU_IMAGE_DAILY_LIMIT": "500",
        "HHU_STANDARD_MODEL_DAILY_LIMIT": "5000",
        "HHU_COOKIE_SECURE": "false",
        "HHU_EMAIL_AUTH_ENABLED": "false",
        "HHU_R006_SHORT_TEACHING_REPLY": "false",
        "HHU_R006_SINGLE_CARD_HINT": "false",
        "HHU_R006_LIGHT_FOLLOWUP": "false",
        "HHU_R006_FIXED_TOOL_PROFILES": "false",
        "HHU_CHAT_MODEL_CONCURRENCY": "8",
        "HHU_MATERIAL_MODEL_CONCURRENCY": "2",
        "HHU_CHAT_MODEL_WAIT_SECONDS": "10",
        "HHU_MATERIAL_MODEL_WAIT_SECONDS": "15",
    }
    if pg_dsn:
        controlled_env["HHU_DATABASE_URL"] = pg_dsn
        controlled_env["HHU_DB_POOL_MIN_SIZE"] = "2"
        controlled_env["HHU_DB_POOL_MAX_SIZE"] = "20"
        controlled_env["HHU_DB_POOL_TIMEOUT_SECONDS"] = "5"
    for key, val in controlled_env.items():
        saved_env.setdefault(key, None)
        os.environ[key] = val

    import app.config as app_config_mod
    import app.images as app_images
    import app.materials.service as mat_service_mod
    import app.materials.storage as mat_storage_mod
    import app.papers.service as paper_service_mod
    from app.main import app as fastapi_app

    orig_env_file = app_config_mod.ENV_FILE
    orig_materials_root = mat_storage_mod.MATERIALS_ROOT
    orig_svc_materials_root = mat_service_mod.MATERIALS_ROOT
    orig_attachments_root = app_images.ATTACHMENTS_ROOT
    orig_svc_attachments_root = mat_service_mod.ATTACHMENTS_ROOT
    orig_papers_root = paper_service_mod.DEFAULT_PAPERS_ROOT

    # 强制切断 app.config._SettingsSource 对项目根目录 .env 的隐式回退
    app_config_mod.ENV_FILE = isolated_env_file
    mat_storage_mod.MATERIALS_ROOT = materials_dir
    mat_service_mod.MATERIALS_ROOT = materials_dir
    app_images.ATTACHMENTS_ROOT = attachments_dir
    mat_service_mod.ATTACHMENTS_ROOT = attachments_dir
    if papers_root is not None:
        paper_service_mod.DEFAULT_PAPERS_ROOT = papers_root

    metrics = ScenarioMetrics(scenario=mode)
    mock_provider = MockProviderTransport(mode=mode)
    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    config = uvicorn.Config(
        fastapi_app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        access_log=False,
    )
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    server_task = asyncio.create_task(server.serve())

    try:
        for _ in range(200):
            if server.started:
                break
            if server_task.done():
                raise RuntimeError("uvicorn 启动提前退出")
            await asyncio.sleep(0.02)
        if not server.started:
            raise RuntimeError("uvicorn 启动超时")

        model_client = getattr(fastapi_app.state, "model_http_client", None)
        if model_client is None:
            raise RuntimeError("app.state.model_http_client 未初始化")
        transport = getattr(model_client, "_transport", None)
        if transport is None or not hasattr(transport, "_inner"):
            raise RuntimeError("model_http_client 缺少 QuotaTransport._inner")
        orig_inner = transport._inner
        transport._inner = mock_provider

        usage_gate = fastapi_app.state.usage_gate
        orig_acquire = usage_gate.acquire_model_request
        orig_open = getattr(usage_gate, "_open", None)
        conn_factory = _make_lock_timing_connection_factory(metrics.sqlite_write_lock_wait_ms)

        def _instrumented_open() -> sqlite3.Connection:
            connection = sqlite3.connect(
                usage_gate._db_path, timeout=5.0, factory=conn_factory
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            return connection

        def _instrumented_acquire(*args: Any, **kwargs: Any) -> Any:
            t0 = time.perf_counter()
            if inject_quota_sleep_ms > 0:
                time.sleep(inject_quota_sleep_ms / 1000.0)
            try:
                return orig_acquire(*args, **kwargs)
            finally:
                metrics.quota_acquire_total_ms.append((time.perf_counter() - t0) * 1000.0)

        if not getattr(usage_gate, "_store", None) or not usage_gate._store.is_postgres:
            if orig_open is not None:
                usage_gate._open = _instrumented_open  # type: ignore[method-assign]
        usage_gate.acquire_model_request = _instrumented_acquire  # type: ignore[method-assign]

        pdf_bytes = build_synthetic_pdf_bytes()
        limits = httpx.Limits(max_connections=64, max_keepalive_connections=32)
        async with httpx.AsyncClient(
            base_url=base_url,
            timeout=60.0,
            limits=limits,
            trust_env=False,
            headers={"x-hhu-csrf": "1"},
        ) as client:
            papers_resp = await client.get("/api/papers")
            if papers_resp.status_code != 200:
                raise RuntimeError(f"试卷目录不可用: {papers_resp.status_code}")
            items = papers_resp.json().get("items") or []
            if not items:
                raise RuntimeError("试卷目录为空，无法执行下载压测")
            sample_paper_id = items[0]["id"]

            total_accounts = chat_workers + material_workers
            fixtures = await _prepare_accounts(
                client,
                fastapi_app.state.auth_service,
                count=total_accounts,
                material_account_count=material_workers,
                pdf_bytes=pdf_bytes,
            )
            material_fixtures = fixtures[:material_workers]
            chat_fixtures = fixtures[material_workers:]

            metrics.quota_acquire_total_ms.clear()
            metrics.sqlite_write_lock_wait_ms.clear()
            mock_provider.total_calls = 0
            mock_provider.rate_limited_calls = 0

            stop_probe = asyncio.Event()
            probe_task = asyncio.create_task(_run_loop_lag_probe(stop_probe, metrics.event_loop_lag_ms))
            scenario_t0 = time.perf_counter()

            async def run_material_task(fix: _AccountFixture, idx: int) -> None:
                metrics.active_material_requests += 1
                metrics.max_concurrent_material_requests = max(
                    metrics.max_concurrent_material_requests, metrics.active_material_requests
                )
                t0 = time.perf_counter()
                try:
                    resp = await client.post(
                        f"/api/materials/pdfs/{fix.material_id}/artifacts",
                        json={
                            "start_page": 1,
                            "end_page": 3,
                            "course_hint": f"高等数学-{mode}-{idx}",
                            "outputs": ["notes", "graph"],
                            "coverage_mode": "full",
                        },
                        headers={"Cookie": fix.cookie_header},
                    )
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    metrics.latencies["material_generate"].append(elapsed_ms)
                    metrics.status_counts["material_generate"][str(resp.status_code)] += 1
                    if resp.status_code == 200:
                        data = resp.json()
                        if data.get("status") == "failed":
                            code = str(data.get("notes_error_code") or data.get("error_code") or "MATERIAL_FAILED")
                            metrics.model_errors[code] += 1
                    elif resp.status_code == 429:
                        try:
                            code = str(resp.json().get("code") or "HTTP_429")
                        except Exception:
                            code = "HTTP_429"
                        metrics.model_errors[code] += 1
                    else:
                        metrics.model_errors[f"MATERIAL_HTTP_{resp.status_code}"] += 1
                except Exception as exc:
                    metrics.status_counts["material_generate"]["exception"] += 1
                    metrics.model_errors[f"MATERIAL_EXC_{type(exc).__name__}"] += 1
                finally:
                    metrics.active_material_requests -= 1

            async def run_chat_stream(fix: _AccountFixture, idx: int) -> None:
                metrics.active_chat_requests += 1
                metrics.max_concurrent_chat_requests = max(
                    metrics.max_concurrent_chat_requests, metrics.active_chat_requests
                )
                req_id = str(uuid.uuid4())
                t0 = time.perf_counter()
                first_delta_ms: float | None = None
                terminal_type = "none"
                sse_established = False
                try:
                    async with client.stream(
                        "POST",
                        f"/api/conversations/{fix.conversation_id}/turns",
                        json={
                            "request_id": req_id,
                            "kind": "auto",
                            "query": f"我要复习高等数学极限（并发流 {idx}）",
                        },
                        headers={"Cookie": fix.cookie_header},
                    ) as resp:
                        metrics.status_counts["chat_sse"][str(resp.status_code)] += 1
                        if resp.status_code != 200:
                            body_bytes = await resp.aread()
                            try:
                                code = str(json.loads(body_bytes.decode("utf-8")).get("code") or f"HTTP_{resp.status_code}")
                            except Exception:
                                code = f"HTTP_{resp.status_code}"
                            metrics.model_errors[code] += 1
                            metrics.chat_missing_first_delta_count += 1
                            metrics.latencies["chat_sse_total"].append((time.perf_counter() - t0) * 1000.0)
                            return

                        sse_established = True
                        metrics.active_sse_streams += 1
                        metrics.max_concurrent_sse_streams = max(
                            metrics.max_concurrent_sse_streams, metrics.active_sse_streams
                        )
                        try:
                            async for line in resp.aiter_lines():
                                if not line.startswith("data:"):
                                    continue
                                raw = line[5:].strip()
                                if not raw:
                                    continue
                                try:
                                    evt = json.loads(raw)
                                except ValueError:
                                    continue
                                etype = str(evt.get("type") or "")
                                if etype == "message_delta":
                                    delta_text = str(evt.get("delta") or "")
                                    if delta_text.strip() and first_delta_ms is None:
                                        first_delta_ms = (time.perf_counter() - t0) * 1000.0
                                elif etype == "error":
                                    terminal_type = "error"
                                    metrics.model_errors[str(evt.get("code") or "SSE_ERROR")] += 1
                                elif etype == "result":
                                    terminal_type = "result"
                        finally:
                            if sse_established:
                                metrics.active_sse_streams -= 1
                except Exception as exc:
                    metrics.status_counts["chat_sse"]["exception"] += 1
                    metrics.model_errors[f"CHAT_EXC_{type(exc).__name__}"] += 1
                finally:
                    metrics.active_chat_requests -= 1

                metrics.latencies["chat_sse_total"].append((time.perf_counter() - t0) * 1000.0)
                metrics.chat_terminal_events[terminal_type] += 1
                if first_delta_ms is not None:
                    metrics.chat_first_delta_ms.append(first_delta_ms)
                else:
                    metrics.chat_missing_first_delta_count += 1

            async def run_light_workload() -> None:
                await asyncio.sleep(0.03)
                for r in range(light_rounds):
                    fix = chat_fixtures[r % len(chat_fixtures)]
                    headers = {"Cookie": fix.cookie_header}

                    t0 = time.perf_counter()
                    r1 = await client.get("/api/papers", params={"course": "高等数学"})
                    metrics.latencies["papers_list"].append((time.perf_counter() - t0) * 1000.0)
                    metrics.status_counts["papers_list"][str(r1.status_code)] += 1

                    if r % 2 == 0:
                        t0 = time.perf_counter()
                        r_dl = await client.get(f"/api/papers/{sample_paper_id}/download")
                        metrics.latencies["papers_download"].append((time.perf_counter() - t0) * 1000.0)
                        metrics.status_counts["papers_download"][str(r_dl.status_code)] += 1

                    t0 = time.perf_counter()
                    r2 = await client.get("/api/conversations", headers=headers)
                    metrics.latencies["history_list"].append((time.perf_counter() - t0) * 1000.0)
                    metrics.status_counts["history_list"][str(r2.status_code)] += 1

                    t0 = time.perf_counter()
                    r3 = await client.get(f"/api/conversations/{fix.conversation_id}", headers=headers)
                    metrics.latencies["history_detail"].append((time.perf_counter() - t0) * 1000.0)
                    metrics.status_counts["history_detail"][str(r3.status_code)] += 1

                    await asyncio.sleep(0.02)

            tasks: list[asyncio.Task[Any]] = []
            for idx, fix in enumerate(material_fixtures):
                tasks.append(asyncio.create_task(run_material_task(fix, idx)))
            for idx, fix in enumerate(chat_fixtures):
                tasks.append(asyncio.create_task(run_chat_stream(fix, idx)))
            tasks.append(asyncio.create_task(run_light_workload()))

            await asyncio.gather(*tasks)
            wall_ms = round((time.perf_counter() - scenario_t0) * 1000.0, 2)
            stop_probe.set()
            await probe_task

            limiter = getattr(fastapi_app.state, "model_concurrency_limiter", None)
            limiter_snapshot = limiter.snapshot() if limiter is not None and hasattr(limiter, "snapshot") else None

            usage_gate._open = orig_open  # type: ignore[method-assign]
            usage_gate.acquire_model_request = orig_acquire  # type: ignore[method-assign]
            transport._inner = orig_inner

        return {
            "scenario": mode,
            "app_module_path": str(Path(sys.modules["app.main"].__file__ or "").resolve()),
            "isolation": {
                "env_file_isolated": True,
                "env_file_exists": isolated_env_file.exists(),
                "qb_root_isolated": True,
                "qb_runtime_ready": bool(getattr(getattr(fastapi_app.state, "question_runtime", None), "ready", False)),
                "cleared_host_app_env_count": cleared_count,
                "papers_root_readonly": True,
            },
            "wall_ms": wall_ms,
            "workload": {
                "chat_workers": chat_workers,
                "material_workers": material_workers,
                "light_rounds": light_rounds,
                "injected_quota_sleep_ms": inject_quota_sleep_ms,
            },
            "max_concurrent_requests": {
                "chat_requests": metrics.max_concurrent_chat_requests,
                "material_requests": metrics.max_concurrent_material_requests,
            },
            "max_concurrent_sse_streams": metrics.max_concurrent_sse_streams,
            "limiter_snapshot": limiter_snapshot,
            "requests_by_endpoint": {
                k: dict(v) for k, v in metrics.status_counts.items()
            },
            "latency_ms": {
                k: summarize_ms(v) for k, v in metrics.latencies.items()
            },
            "chat_first_delta_ms": {
                **summarize_ms(metrics.chat_first_delta_ms),
                "missing_first_delta_count": metrics.chat_missing_first_delta_count,
                "terminal_events": dict(metrics.chat_terminal_events),
            },
            "model_errors": dict(metrics.model_errors),
            "quota_acquire_total_ms": summarize_ms(metrics.quota_acquire_total_ms),
            "sqlite_write_lock_wait_ms": summarize_ms(metrics.sqlite_write_lock_wait_ms),
            "event_loop_lag_ms": summarize_ms(metrics.event_loop_lag_ms),
            "upstream_mock": {
                "total_physical_calls": mock_provider.total_calls,
                "simulated_429_calls": mock_provider.rate_limited_calls,
                "real_external_calls": 0,
            },
        }
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(server_task, timeout=10.0)
        except Exception:
            server_task.cancel()
        app_config_mod.ENV_FILE = orig_env_file
        mat_storage_mod.MATERIALS_ROOT = orig_materials_root
        mat_service_mod.MATERIALS_ROOT = orig_svc_materials_root
        app_images.ATTACHMENTS_ROOT = orig_attachments_root
        mat_service_mod.ATTACHMENTS_ROOT = orig_svc_attachments_root
        paper_service_mod.DEFAULT_PAPERS_ROOT = orig_papers_root
        for key, old_val in saved_env.items():
            if old_val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_val


async def _main_async(args: argparse.Namespace) -> tuple[dict[str, Any], Path]:
    base_dir = Path(args.base_dir).resolve()
    base_dir.mkdir(parents=True, exist_ok=True)
    # 始终新建一轮独立空目录，绝不删除既有目录。
    run_dir = Path(tempfile.mkdtemp(prefix=f"run-{args.label}-", dir=str(base_dir)))
    papers_root = Path(args.papers_root).resolve() if args.papers_root else None
    scenarios = [item.strip() for item in args.scenarios.split(",") if item.strip()]
    pg_admin_dsn = (args.pg_dsn or "").strip() or None
    results: list[dict[str, Any]] = []
    for mode in scenarios:
        scenario_pg_dsn: str | None = None
        temp_db_name: str | None = None
        if pg_admin_dsn:
            import psycopg
            from psycopg import sql
            from urllib.parse import urlparse, urlunparse

            temp_db_name = f"r010_load_{mode}_{uuid.uuid4().hex[:8]}"
            with psycopg.connect(pg_admin_dsn, autocommit=True) as admin_conn:
                admin_conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(temp_db_name)))
            parsed = urlparse(pg_admin_dsn)
            scenario_pg_dsn = urlunparse(parsed._replace(path=f"/{temp_db_name}"))
        try:
            res = await _run_scenario(
                mode=mode,
                run_dir=run_dir,
                papers_root=papers_root,
                chat_workers=args.chat_workers,
                material_workers=args.material_workers,
                light_rounds=args.light_rounds,
                inject_quota_sleep_ms=args.inject_quota_sleep_ms,
                pg_dsn=scenario_pg_dsn,
            )
            res["db_backend"] = "postgres" if scenario_pg_dsn else "sqlite"
            results.append(res)
        finally:
            if pg_admin_dsn and temp_db_name:
                import psycopg
                from psycopg import sql

                with psycopg.connect(pg_admin_dsn, autocommit=True) as admin_conn:
                    admin_conn.execute(
                        sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                            sql.Identifier(temp_db_name)
                        )
                    )

    report = {
        "label": args.label,
        "git_sha": _git_sha(),
        "run_dir": str(run_dir),
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "params": {
            "scenarios": scenarios,
            "chat_workers": args.chat_workers,
            "material_workers": args.material_workers,
            "light_rounds": args.light_rounds,
            "injected_quota_sleep_ms": args.inject_quota_sleep_ms,
        },
        "scenarios": results,
    }
    out_path = Path(args.output).resolve() if args.output else (run_dir / "report.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report, out_path


def _print_summary(report: dict[str, Any], out_path: Path) -> None:
    print(f"=== R010 A1 混合负载报告 ({report['label']}) git={report['git_sha']} ===")
    print(f"独立运行目录: {report['run_dir']} | 报告输出: {out_path}")
    for sc in report["scenarios"]:
        print(
            f"\n[{sc['scenario']}] wall={sc['wall_ms']}ms "
            f"req_peak(chat/mat)={sc['max_concurrent_requests']['chat_requests']}/{sc['max_concurrent_requests']['material_requests']} "
            f"sse_stream_peak={sc['max_concurrent_sse_streams']} "
            f"mock_calls={sc['upstream_mock']['total_physical_calls']}"
        )
        lat = sc["latency_ms"]
        print(
            "  P95(ms): "
            f"papers={lat['papers_list']['p95']} "
            f"download={lat['papers_download']['p95']} "
            f"hist_list={lat['history_list']['p95']} "
            f"hist_detail={lat['history_detail']['p95']} "
            f"chat_total={lat['chat_sse_total']['p95']} "
            f"material={lat['material_generate']['p95']}"
        )
        fd = sc["chat_first_delta_ms"]
        print(
            f"  Chat 首正文片段(ms): p50={fd['p50']} p95={fd['p95']} max={fd['max']} "
            f"observed={fd['count']} missing={fd['missing_first_delta_count']} terminal={fd['terminal_events']}"
        )
        qt = sc["quota_acquire_total_ms"]
        wl = sc["sqlite_write_lock_wait_ms"]
        lag = sc["event_loop_lag_ms"]
        print(
            f"  扣额总耗时(ms): count={qt['count']} p50={qt['p50']} p95={qt['p95']} max={qt['max']} | "
            f"SQLite写锁等待(BEGIN IMMEDIATE)(ms): count={wl['count']} p50={wl['p50']} p95={wl['p95']} max={wl['max']} | "
            f"EventLoopLag(ms): p95={lag['p95']} max={lag['max']}"
        )
        if sc["limiter_snapshot"] is not None:
            print(f"  许可峰值与排空快照: {sc['limiter_snapshot']}")
        print(f"  状态分布: {sc['requests_by_endpoint']}")
        print(f"  模型错误: {sc['model_errors']}")


def main() -> None:
    parser = argparse.ArgumentParser(description="R010 A1 隔离混合负载基线压测脚本")
    parser.add_argument("--label", default="baseline", help="本次运行标签（如 before-v2 / after-v2）")
    parser.add_argument("--scenarios", default="normal,slow,rate_limited", help="逗号分隔的场景列表")
    parser.add_argument("--chat-workers", type=int, default=6, help="并发流式聊天账号数")
    parser.add_argument("--material-workers", type=int, default=4, help="并发讲义生成账号数")
    parser.add_argument("--light-rounds", type=int, default=12, help="轻量接口循环轮数")
    parser.add_argument(
        "--inject-quota-sleep-ms",
        "--db-lock-inject-ms",
        dest="inject_quota_sleep_ms",
        type=float,
        default=0.0,
        help="可选：在扣额函数外层注入固定毫秒人工等待，仅用于事件循环阻塞对照实验（默认 0）",
    )
    parser.add_argument(
        "--base-dir",
        default=str(PROJECT_ROOT / "tmp" / "r010-a1"),
        help="隔离运行根目录，每轮在此新建独立空目录（默认 tmp/r010-a1）",
    )
    parser.add_argument(
        "--papers-root",
        default="",
        help="可选：只读试卷目录路径（用于从 git archive 快照复测基线时复用同一只读目录）",
    )
    parser.add_argument(
        "--pg-dsn",
        default="",
        help="可选：本地 loopback PostgreSQL 管理库 DSN（每场景自动建独立隔离库并在结束后删除）",
    )
    parser.add_argument("--output", default="", help="可选：自定义报告 JSON 输出路径（默认在新建的独立目录内）")
    args = parser.parse_args()
    report, out_path = asyncio.run(_main_async(args))
    _print_summary(report, out_path)


if __name__ == "__main__":
    main()
