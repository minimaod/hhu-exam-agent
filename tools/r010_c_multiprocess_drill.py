"""R010 C 阶段：双 FastAPI 独立进程 + 独立 Worker + 真 PG/Redis/Qdrant 同口径压测与故障演练。

执行范围（全隔离，零外网调用、零真实模型调用、零修改正式学习库与正式题库）：
1. 启动本地确定性 OpenAI 兼容模型替身服务（支持 normal / slow / rate_limited 三种模型场景）；
2. 创建隔离 PostgreSQL 临时库、独立 Redis 键前缀、独立 Qdrant 版本集合；
   - 若本机存在只读题库（data/local/question-bank），以只读方式发布到隔离测试 Qdrant 独立前缀集合，
     使 api-1 与 api-2 真实呈现 status=ready 且 vector_ready=true / bm25_ready=true；
3. 启动两个独立 FastAPI/uvicorn 进程（api-1 / api-2）与一个独立资料 worker 进程（worker-1）；
4. 复用与 A1 基线完全一致的并发口径（chat_workers=6, material_workers=4, light_rounds=12），
   依次在 normal、slow、rate_limited 三种模型场景下执行双进程混合负载；
5. 执行四项核心故障演练：
   - 运行中强杀并重启 api-1，验证 api-2 在途聊天零中断、节点恢复不误伤其他进程；
   - Redis 不可达时 fail-closed（聊天返回 MODEL_LIMITER_UNAVAILABLE 不扣额、/api/ready 报 degraded、查卷/历史仍 200）；
   - Qdrant 零停机重发保护、故障自动降级关键词查题（保留出处）、恢复后自动切回混合检索、v1->v2 切换与回退；
   - Worker 异常中断回收与成果接管：旧 worker 先创建 generating 成果并写入骨架断点后崩溃，
     新独立 worker-2 接管队列并轮换成果 generation_token，旧令牌写入被拒，成果最终变为 ready 且队列 completed。
6. 结果落盘到指定 JSON 路径（默认 tmp/r010-c/multiprocess-drill.json）。
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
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
import threading
import time
from typing import Any
from urllib.parse import urlparse, urlunparse
import uuid

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
import httpx
import psycopg
from psycopg import sql as pg_sql
import pymupdf as fitz
import redis
import uvicorn

from app.auth.service import AuthService
from app.config import AuthConfigState, MaterialConfigState
from app.conversations.repository import ConversationRepository
from app.db.backend import DatabaseBackend
from app.db.pg_schema import initialize_pg_schema
from app.db.runtime import StoreHandle
from app.materials.job_queue import MaterialJobQueue
from app.materials.repository import MaterialRepository
from app.materials.service import MaterialService
from app.question_bank.bm25 import Bm25Document, Bm25Index
from app.question_bank.config import SCHEMA_VERSION
from app.question_bank.models import SearchRequest
from app.question_bank.paths import BankPaths, atomic_write_json, read_current
from app.question_bank.service import QuestionBankService
from app.question_bank.textbuild import build_retrieval_text, make_fragments
from app.question_bank.tokenization import tokenize
from app.question_bank.vector_store import VectorStore, collection_name_for_build
from app.quota.lease import make_node_lease_token
from tools.question_bank import db as QDB
from tools.r010_qdrant_publish import publish_build_to_qdrant, switch_current_build


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _percentile_ms(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(math.ceil(len(ordered) * pct)) - 1))
    return round(ordered[idx], 2)


def _summarize_ms(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "p50": None, "p95": None, "max": None}
    return {
        "count": len(values),
        "p50": _percentile_ms(values, 0.50),
        "p95": _percentile_ms(values, 0.95),
        "max": round(max(values), 2),
    }


def _assert_loopback_url(url: str, label: str) -> str:
    parsed = urlparse(url)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError(f"{label} 仅允许指向本机 loopback：{url}")
    return url.rstrip("/")


def _replace_pg_dbname(dsn: str, dbname: str) -> str:
    parsed = urlparse(dsn)
    return urlunparse(parsed._replace(path=f"/{dbname}"))


def _build_synthetic_pdf_bytes(tag: str = "base") -> bytes:
    doc = fitz.open()
    for page_no, title in (
        (1, f"Higher Math ({tag}) Ch1: Limit and Equivalence"),
        (2, f"Higher Math ({tag}) Ch2: Continuity and Discontinuity"),
    ):
        page = doc.new_page()
        page.insert_text(
            (72, 72),
            f"Page {page_no} - {title}\n"
            "Key concepts: lim_{x->0} sin(x)/x = 1, L'Hopital rule, Squeeze theorem.\n"
            "Practice: compute limits and classify discontinuities carefully.\n",
            fontsize=12,
        )
    data = doc.tobytes()
    doc.close()
    return data


def _clean_subproc_env(extra: dict[str, str]) -> dict[str, str]:
    env = dict(os.environ)
    for key in list(env.keys()):
        upper = key.upper()
        if (
            upper.startswith("HHU_")
            or upper.startswith("DEEPSEEK_")
            or upper in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "CONTRIBUTION_STORAGE_DIR"}
        ):
            env.pop(key, None)
    env["NO_PROXY"] = "127.0.0.1,localhost,*"
    env["no_proxy"] = "127.0.0.1,localhost,*"
    env["PYTHONUTF8"] = "1"
    env.update(extra)
    return env


# ---------------------------------------------------------------------------
# 本地确定性 OpenAI 兼容模型替身 HTTP 服务（支持 normal / slow / rate_limited）
# ---------------------------------------------------------------------------


class _MockModelServer:
    def __init__(self) -> None:
        self.port = _find_free_port()
        self.mode = "normal"  # normal | slow | rate_limited
        self.chat_delay_seconds = 0.05
        self.material_delay_seconds = 0.04
        self.call_count = 0
        self._stream_seq = 0
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

        app = FastAPI()

        @app.post("/v1/chat/completions")
        async def chat_completions(request: Request):
            self.call_count += 1
            call_no = self.call_count
            payload = await request.json()
            messages = payload.get("messages") or []
            system_text = "\n".join(
                str(m.get("content") or "") for m in messages if m.get("role") == "system"
            )
            user_text = "\n".join(
                str(m.get("content") or "") for m in messages if m.get("role") == "user"
            )
            stream = bool(payload.get("stream"))
            if stream:
                self._stream_seq += 1
                if self.mode == "rate_limited" and self._stream_seq % 3 == 0:
                    return JSONResponse(
                        status_code=429,
                        headers={"Retry-After": "1"},
                        content={"error": {"message": "rate_limit_exceeded", "type": "rate_limit_error"}},
                    )
                delay = float(self.chat_delay_seconds)

                async def _gen():
                    if delay > 0:
                        await asyncio.sleep(delay * 0.5)
                    chunks = [
                        "已收到你的高数复习请求。",
                        "建议先按极限、连续、导数顺序梳理历年真题并完成核对。",
                    ]
                    for part in chunks:
                        body = {
                            "id": f"chatcmpl-r010c-{call_no}",
                            "object": "chat.completion.chunk",
                            "created": 1700000000,
                            "model": "deepseek-flash",
                            "choices": [
                                {"index": 0, "delta": {"role": "assistant", "content": part}, "finish_reason": None}
                            ],
                        }
                        yield f"data: {json.dumps(body, ensure_ascii=False)}\n\n".encode("utf-8")
                        if delay > 0:
                            await asyncio.sleep(delay * 0.5)
                    done_body = {
                        "id": f"chatcmpl-r010c-{call_no}",
                        "object": "chat.completion.chunk",
                        "created": 1700000000,
                        "model": "deepseek-flash",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 32, "completion_tokens": 24, "total_tokens": 56},
                    }
                    yield f"data: {json.dumps(done_body, ensure_ascii=False)}\n\n".encode("utf-8")
                    yield b"data: [DONE]\n\n"

                return StreamingResponse(_gen(), media_type="text/event-stream")

            if self.material_delay_seconds > 0:
                await asyncio.sleep(self.material_delay_seconds)

            if "课程知识架构师" in system_text:
                content = json.dumps(
                    {
                        "title": "高等数学极限与连续复习",
                        "chapters": [
                            {
                                "id": "ch1",
                                "label": "极限与连续核心",
                                "summary": "梳理极限定义、等价无穷小与间断点。",
                                "kcs": [
                                    {
                                        "id": "kc1.1",
                                        "label": "极限定义与等价无穷小",
                                        "type": "concept",
                                        "importance": "key",
                                        "deps": [],
                                        "is_hub": True,
                                        "source_refs": ["1"],
                                    },
                                    {
                                        "id": "kc1.2",
                                        "label": "连续性与间断点分类",
                                        "type": "procedure",
                                        "importance": "key",
                                        "deps": ["kc1.1"],
                                        "is_hub": False,
                                        "source_refs": ["2"],
                                    },
                                ],
                            }
                        ],
                    },
                    ensure_ascii=False,
                )
            elif "切换为独立复习笔记审校员" in user_text or "revisions" in user_text:
                content = json.dumps({"revisions": []}, ensure_ascii=False)
            elif "大学课程讲解设计师" in system_text or "独立复习笔记审校员" in system_text:
                content = (
                    "<h2>极限与连续核心</h2>"
                    '<h3 data-kc="kc1.1">极限定义与等价无穷小<span data-slides="1"></span></h3>'
                    '<div class="tldr"><strong>核心结论：</strong>先判断未定式再在乘除因子使用等价无穷小。</div>'
                    '<p><span class="kp">重要极限</span><span class="exp">lim sin(x)/x = 1。</span></p>'
                    "<blockquote>易错：加减项不能直接套用等价无穷小替换。</blockquote>"
                    '<div class="checkpoint">求极限<details class="cp-answer"><summary>参考答案</summary>1</details></div>'
                    '<h3 data-kc="kc1.2">连续性与间断点分类<span data-slides="2"></span></h3>'
                    '<div class="tldr"><strong>核心结论：</strong>左右极限存在为第一类间断点。</div>'
                    '<p><span class="kp">零点定理</span><span class="exp">闭区间连续且端点异号必存在零点。</span></p>'
                    "<blockquote>易错：未核对端点连续性。</blockquote>"
                    '<div class="checkpoint">判定条件？<details class="cp-answer"><summary>参考答案</summary>左右极限相等。</details></div>'
                )
            else:
                content = "课程已确认，可以开始复习。"

            return JSONResponse(
                status_code=200,
                content={
                    "id": f"chatcmpl-r010c-{call_no}",
                    "object": "chat.completion",
                    "created": 1700000000,
                    "model": "deepseek-flash",
                    "choices": [
                        {"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
                    ],
                    "usage": {"prompt_tokens": 30, "completion_tokens": 20, "total_tokens": 50},
                },
            )

        self._app = app

    def configure(self, mode: str) -> None:
        self.mode = mode
        self._stream_seq = 0
        if mode == "normal":
            self.chat_delay_seconds = 0.05
            self.material_delay_seconds = 0.04
        elif mode == "slow":
            self.chat_delay_seconds = 0.35
            self.material_delay_seconds = 0.25
        elif mode == "rate_limited":
            self.chat_delay_seconds = 0.05
            self.material_delay_seconds = 0.04
        else:
            raise ValueError(f"未知模式：{mode}")

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def start(self) -> None:
        config = uvicorn.Config(
            self._app,
            host="127.0.0.1",
            port=self.port,
            log_level="warning",
            access_log=False,
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if self._server.started:
                return
            time.sleep(0.05)
        raise RuntimeError("本地确定性模型替身启动超时")

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5.0)


# ---------------------------------------------------------------------------
# 迷你题库构建（隔离 Qdrant 故障/降级/版本切换演练用）
# ---------------------------------------------------------------------------


class _DeterministicEmbedder:
    def __init__(self, dim: int = 8) -> None:
        self.dim = dim
        self._fp = {"id": "stub-bge-drill", "dim": dim, "sha256": "stub-drill-sha256"}

    def fingerprint(self) -> dict[str, Any]:
        return dict(self._fp)

    def token_count_exact(self, text: str) -> int:
        return max(1, len(text) // 2)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self.embed_query(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        vec = [0.05] * self.dim
        if "极限" in text or "sin" in text:
            vec[0] = 1.0
        elif "导数" in text or "极值" in text:
            vec[1] = 1.0
        else:
            vec[2] = 1.0
        norm = sum(v * v for v in vec) ** 0.5
        return [v / norm for v in vec]


def _create_mini_bank_build(
    bank_root: Path,
    *,
    build_id: str,
    questions: list[dict[str, Any]],
    embedder: _DeterministicEmbedder,
) -> Path:
    paths = BankPaths(bank_root)
    build_dir = paths.build_dir(build_id)
    (build_dir / "bm25").mkdir(parents=True, exist_ok=True)
    (build_dir / "qdrant").mkdir(parents=True, exist_ok=True)
    paths.taxonomy_dir.mkdir(parents=True, exist_ok=True)
    paths.stopwords_file.parent.mkdir(parents=True, exist_ok=True)
    paths.stopwords_file.write_text("# stop\n的\n了\n", encoding="utf-8")
    (paths.taxonomy_dir / "knowledge-points-math.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "course": "高等数学",
                "knowledge_points": [
                    {
                        "slug": "limit",
                        "name": "极限计算",
                        "definition": "极限与等价无穷小",
                        "aliases": ["极限"],
                        "patterns": ["极限", "lim"],
                        "priority": 10,
                    },
                    {
                        "slug": "deriv",
                        "name": "导数应用",
                        "definition": "导数与极值",
                        "aliases": ["导数", "极值"],
                        "patterns": ["导数", "极值"],
                        "priority": 10,
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    paper_rec = {
        "paper_id": "paper-math-2025",
        "course": "高等数学",
        "title": "2025年高等数学期末真题",
        "academic_year": "2024-2025",
        "exam_type": "final",
        "pdf_rel_path": "高数试卷/2025期末.pdf",
        "pdf_sha256": "abc123" + "0" * 58,
        "physical_pages": 4,
    }
    conn = sqlite3.connect(build_dir / "questions.sqlite3")
    try:
        QDB.create_schema(conn)
        QDB.insert_paper(conn, paper_rec)
        conn.execute(
            "INSERT INTO knowledge_points(slug,name,definition,aliases_json,sort_order) VALUES(?,?,?,?,?)",
            ("limit", "极限计算", "极限与等价无穷小", "[]", 1),
        )
        conn.execute(
            "INSERT INTO knowledge_points(slug,name,definition,aliases_json,sort_order) VALUES(?,?,?,?,?)",
            ("deriv", "导数应用", "导数与极值", "[]", 2),
        )
        flat: list[dict[str, Any]] = []
        vec_frags: list[dict[str, Any]] = []
        vectors: list[list[float]] = []
        decisions: dict[str, Any] = {}
        if paths.reviews_file.is_file():
            decisions.update((json.loads(paths.reviews_file.read_text(encoding="utf-8")).get("decisions")) or {})
        for idx, q in enumerate(questions, start=1):
            qid = q["question_id"]
            rec = {
                "question_id": qid,
                "paper_id": "paper-math-2025",
                "course": "高等数学",
                "section": {"code": "一", "title": "一、计算题"},
                "number_label": str(idx),
                "question_type": "solve",
                "statement": q["stem_text"],
                "pages": {"statement": [1], "answer": [3]},
                "answer": {"state": "original", "text": q["answer"]},
            }
            label_rows = [{"slug": q["kp_slug"], "basis": "keyword", "rule_id": "drill", "status": "verified"}]
            QDB.insert_question(conn, rec, labels=label_rows, asset_map={})
            text = build_retrieval_text(rec, [q["kp_name"]])
            frags = make_fragments(text, embedder.token_count_exact)
            frag_dicts = [
                {
                    "fragment_id": f"{qid}#{f.fragment_id}",
                    "ordinal": f.ordinal,
                    "text": f.text,
                    "token_count": f.token_count,
                }
                for f in frags
            ]
            QDB.insert_fragments(conn, qid, text, frag_dicts)
            for item in frag_dicts:
                flat.append({"fragment_id": item["fragment_id"], "question_id": qid, "text": item["text"]})
                vec_frags.append(
                    {
                        "fragment_id": item["fragment_id"],
                        "payload": {
                            "fragment_id": item["fragment_id"],
                            "question_id": qid,
                            "paper_id": "paper-math-2025",
                            "course": "高等数学",
                            "question_type": "solve",
                            "exam_type": "final",
                            "searchable": True,
                            "kp_slugs": [q["kp_slug"]],
                        },
                    }
                )
                vectors.append(embedder.embed_query(q["stem_text"]))
            decisions[qid] = {
                "action": "approve",
                "content_sha256": QDB.content_sha256(rec),
                "labels_verified": [q["kp_slug"]],
                "visual": "sampled",
            }
        conn.commit()
    finally:
        conn.close()

    bm25 = Bm25Index.build(
        [Bm25Document(it["fragment_id"], it["question_id"], tuple(tokenize(it["text"]))) for it in flat],
        k1=1.5,
        b=0.75,
    )
    bm25.save(build_dir / "bm25" / "index.json")

    local_vs = VectorStore(build_dir / "qdrant", "question_fragments", embedder.dim)
    local_vs.open(require_collection=False)
    try:
        local_vs.create()
        local_vs.upsert(vec_frags, vectors)
    finally:
        local_vs.close()

    atomic_write_json(
        build_dir / "build.json",
        {
            "schema_version": SCHEMA_VERSION,
            "build_id": build_id,
            "index_version": build_id,
            "source_version": "sv-0000000000000001",
            "course": "高等数学",
            "courses": ["高等数学"],
            "kp_courses": {"limit": "高等数学", "deriv": "高等数学"},
            "collection": "question_fragments",
            "model": embedder.fingerprint(),
        },
    )
    atomic_write_json(paths.reviews_file, {"schema_version": 1, "decisions": decisions})
    return build_dir


# ---------------------------------------------------------------------------
# 子进程管理与 HTTP/SSE 辅助
# ---------------------------------------------------------------------------


def _spawn_api_process(port: int, env: dict[str, str], log_path: Path) -> subprocess.Popen[str]:
    log_fp = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=str(PROJECT_ROOT),
        env=env,
        stdout=log_fp,
        stderr=subprocess.STDOUT,
        text=True,
    )
    proc._drill_log_fp = log_fp  # type: ignore[attr-defined]
    return proc


def _spawn_worker_process(env: dict[str, str], log_path: Path) -> subprocess.Popen[str]:
    log_fp = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "app.materials.worker"],
        cwd=str(PROJECT_ROOT),
        env=env,
        stdout=log_fp,
        stderr=subprocess.STDOUT,
        text=True,
    )
    proc._drill_log_fp = log_fp  # type: ignore[attr-defined]
    return proc


def _stop_process(proc: subprocess.Popen[str] | None) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=4)
    finally:
        fp = getattr(proc, "_drill_log_fp", None)
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass


async def _wait_http_ready(base_url: str, *, expect_ready_status: int | None = 200, timeout: float = 35.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    async with httpx.AsyncClient(base_url=base_url, trust_env=False, timeout=5.0) as client:
        last_err: str | None = None
        while time.monotonic() < deadline:
            try:
                h = await client.get("/api/health")
                if h.status_code == 200:
                    r = await client.get("/api/ready")
                    if expect_ready_status is None or r.status_code == expect_ready_status:
                        return {"health": h.json(), "ready_status": r.status_code, "ready": r.json()}
                    last_err = f"/api/ready={r.status_code} {r.text[:200]}"
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
            await asyncio.sleep(0.25)
    raise RuntimeError(f"等待服务就绪超时 {base_url}: {last_err}")


async def _stream_chat_turn(
    client: httpx.AsyncClient,
    conv_id: str,
    headers: dict[str, str],
    message: str,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    first_delta_ms: float | None = None
    event_count = 0
    error_code: str | None = None
    error_detail: str | None = None
    try:
        async with client.stream(
            "POST",
            f"/api/conversations/{conv_id}/turns",
            json={"request_id": str(uuid.uuid4()), "kind": "auto", "query": message},
            headers=headers,
        ) as resp:
            status_code = resp.status_code
            if status_code != 200:
                raw = await resp.aread()
                try:
                    data = json.loads(raw.decode("utf-8", errors="replace"))
                    error_detail = str(data.get("detail") or data)
                except Exception:
                    error_detail = raw.decode("utf-8", errors="replace")[:200]
                return {
                    "status_code": status_code,
                    "total_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "first_delta_ms": None,
                    "event_count": 0,
                    "error_code": error_code,
                    "error_detail": error_detail,
                }
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data_raw = line[5:].strip()
                if not data_raw:
                    continue
                event_count += 1
                try:
                    ev = json.loads(data_raw)
                except ValueError:
                    continue
                etype = str(ev.get("type") or "")
                if etype == "message_delta" and first_delta_ms is None:
                    delta_text = str(ev.get("delta") or ev.get("text") or "")
                    if delta_text.strip():
                        first_delta_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                elif etype == "error":
                    error_code = str(ev.get("code") or "SSE_ERROR")
                    error_detail = str(ev.get("message") or "")
            return {
                "status_code": status_code,
                "total_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "first_delta_ms": first_delta_ms,
                "event_count": event_count,
                "error_code": error_code,
                "error_detail": error_detail,
            }
    except Exception as exc:
        return {
            "status_code": 0,
            "total_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "first_delta_ms": first_delta_ms,
            "event_count": event_count,
            "error_code": type(exc).__name__,
            "error_detail": str(exc),
        }


# ---------------------------------------------------------------------------
# 主演练编排
# ---------------------------------------------------------------------------


async def run_drill(
    *,
    pg_admin_dsn: str,
    redis_url: str,
    qdrant_url: str,
    output_path: Path,
) -> dict[str, Any]:
    _assert_loopback_url(pg_admin_dsn, "PostgreSQL")
    _assert_loopback_url(redis_url, "Redis")
    qdrant_url = _assert_loopback_url(qdrant_url, "Qdrant")

    run_id = uuid.uuid4().hex[:10]
    test_dbname = f"r010c_drill_{run_id}"
    redis_prefix = f"hhu:r010c:drill:{run_id}"
    qdrant_prefix_mini = f"hhu_r010c_mini_{run_id}"
    qdrant_prefix_real = f"hhu_r010c_real_{run_id}"
    build_v1 = "iv-0000000000000011"
    build_v2 = "iv-0000000000000012"
    col_v1 = collection_name_for_build(qdrant_prefix_mini, build_v1)
    col_v2 = collection_name_for_build(qdrant_prefix_mini, build_v2)

    real_qb_root = PROJECT_ROOT / "data" / "local" / "question-bank"
    real_qb_current = read_current(BankPaths(real_qb_root)) if real_qb_root.is_dir() else None
    real_qdrant_col: str | None = None

    # 创建隔离 PG 临时数据库
    with psycopg.connect(pg_admin_dsn, autocommit=True) as admin_conn:
        admin_conn.execute(pg_sql.SQL("CREATE DATABASE {}").format(pg_sql.Identifier(test_dbname)))
    test_pg_dsn = _replace_pg_dbname(pg_admin_dsn, test_dbname)

    tmp_ctx = tempfile.TemporaryDirectory(prefix="r010c_drill_")
    work_dir = Path(tmp_ctx.name)
    materials_dir = work_dir / "materials"
    attachments_dir = work_dir / "attachments"
    qbank_dir = work_dir / "qbank"
    logs_dir = work_dir / "logs"
    for p in (materials_dir, attachments_dir, qbank_dir, logs_dir):
        p.mkdir(parents=True, exist_ok=True)

    # 迷你题库（用于可控的降级/恢复/版本切换与零停机重发演练，不触碰正式题库）
    mini_catalog = work_dir / "mini_catalog.json"
    mini_catalog.write_text(
        json.dumps([{"id": "paper-math-2025", "course": "高等数学"}], ensure_ascii=False),
        encoding="utf-8",
    )
    embedder = _DeterministicEmbedder(dim=8)
    _create_mini_bank_build(
        qbank_dir,
        build_id=build_v1,
        questions=[
            {
                "question_id": "q-v1-limit",
                "stem_text": "求极限 lim x->0 sin(x)/x 的值",
                "kp_slug": "limit",
                "kp_name": "极限计算",
                "answer": "1",
            }
        ],
        embedder=embedder,
    )
    _create_mini_bank_build(
        qbank_dir,
        build_id=build_v2,
        questions=[
            {
                "question_id": "q-v2-deriv",
                "stem_text": "求函数导数 f(x) = x^3 + sin(x) 的极值",
                "kp_slug": "deriv",
                "kp_name": "导数应用",
                "answer": "f'(x)=3x^2+cos(x)",
            }
        ],
        embedder=embedder,
    )
    switch_current_build(qbank_dir, build_v1)

    mock_llm = _MockModelServer()
    mock_llm.start()

    api1_proc: subprocess.Popen[str] | None = None
    api2_proc: subprocess.Popen[str] | None = None
    worker_proc: subprocess.Popen[str] | None = None
    degraded_proc: subprocess.Popen[str] | None = None
    backend: DatabaseBackend | None = None

    try:
        # 1. 若本机存在只读题库，以只读方式发布其当前构建到测试 Qdrant 的独立集合，供双 API 进程真并发就绪使用
        real_pub_report: dict[str, Any] | None = None
        if real_qb_current is not None:
            real_build_id = str(real_qb_current["build_id"])
            real_qdrant_col = collection_name_for_build(qdrant_prefix_real, real_build_id)
            real_pub_report = publish_build_to_qdrant(
                bank_root=real_qb_root,
                qdrant_url=qdrant_url,
                build_id=real_build_id,
                collection_prefix=qdrant_prefix_real,
                timeout=30.0,
            )

        # 2. 初始化 PG v18 schema 并预置 10 个学生测试账号（6 路聊天 + 4 路资料，与 A1 基线同口径）
        with psycopg.connect(test_pg_dsn) as init_conn:
            initialize_pg_schema(init_conn)
            init_conn.commit()
        backend = DatabaseBackend(dsn=test_pg_dsn, min_size=1, max_size=6)
        backend.open()
        store_handle = StoreHandle.for_postgres(backend)
        MaterialJobQueue(store_handle).ensure_schema()

        auth_service = AuthService(store_handle, AuthConfigState(cookie_secure=False))
        accounts: list[dict[str, str]] = []
        for idx in range(10):
            _inv, code = auth_service.create_invite(label=f"drill_{idx}")
            user, issued = auth_service.register(
                invite_code=code,
                username=f"drill_u{idx}_{run_id[:4]}",
                password=f"DrillPass_{idx}_2026!",
            )
            accounts.append(
                {
                    "user_id": user.id,
                    "username": user.username,
                    "cookie": f"{auth_service.settings.cookie_name}={issued.token}",
                }
            )

        # 发布迷你题库 v1/v2 到真实测试 Qdrant
        pub_v1 = publish_build_to_qdrant(
            bank_root=qbank_dir,
            qdrant_url=qdrant_url,
            build_id=build_v1,
            collection_prefix=qdrant_prefix_mini,
        )
        pub_v2 = publish_build_to_qdrant(
            bank_root=qbank_dir,
            qdrant_url=qdrant_url,
            build_id=build_v2,
            collection_prefix=qdrant_prefix_mini,
        )

        # 3. 启动双独立 FastAPI 进程（api-1 / api-2）+ 独立资料 worker 进程
        p1 = _find_free_port()
        p2 = _find_free_port()
        url_api1 = f"http://127.0.0.1:{p1}"
        url_api2 = f"http://127.0.0.1:{p2}"

        base_env = {
            "HHU_DATABASE_URL": test_pg_dsn,
            "HHU_DB_POOL_MIN_SIZE": "2",
            "HHU_DB_POOL_MAX_SIZE": "10",
            "HHU_REDIS_URL": redis_url,
            "HHU_REDIS_KEY_PREFIX": redis_prefix,
            "HHU_MODEL_RPM_CHAT": "600",
            "HHU_MODEL_RPM_MATERIAL": "200",
            "HHU_CHAT_MODEL_CONCURRENCY": "8",
            "HHU_MATERIAL_MODEL_CONCURRENCY": "2",
            "HHU_MATERIAL_WORKER_MODE": "queue",
            "HHU_MATERIAL_JOB_POLL_INTERVAL_SECONDS": "0.1",
            "HHU_MATERIAL_JOB_HEARTBEAT_SECONDS": "1.0",
            "HHU_MATERIAL_JOB_LEASE_SECONDS": "8.0",
            "HHU_MATERIALS_ROOT": str(materials_dir),
            "HHU_ATTACHMENTS_ROOT": str(attachments_dir),
            "DEEPSEEK_API_KEY": "mock-r010c-key",
            "DEEPSEEK_BASE_URL": mock_llm.base_url,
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
        }
        if real_qb_current is not None:
            base_env["HHU_QB_ROOT"] = str(real_qb_root)
            base_env["HHU_QDRANT_URL"] = qdrant_url
            base_env["HHU_QDRANT_COLLECTION_PREFIX"] = qdrant_prefix_real
        else:
            base_env["HHU_QB_ROOT"] = str(work_dir / "disabled_qb")

        api1_env = _clean_subproc_env({**base_env, "HHU_NODE_ID": "api-1"})
        api2_env = _clean_subproc_env({**base_env, "HHU_NODE_ID": "api-2"})
        worker_env = _clean_subproc_env({**base_env, "HHU_NODE_ID": "worker-1"})

        api1_proc = _spawn_api_process(p1, api1_env, logs_dir / "api1.log")
        api2_proc = _spawn_api_process(p2, api2_env, logs_dir / "api2.log")
        worker_proc = _spawn_worker_process(worker_env, logs_dir / "worker1.log")

        ready_api1 = await _wait_http_ready(url_api1, expect_ready_status=200)
        ready_api2 = await _wait_http_ready(url_api2, expect_ready_status=200)
        assert ready_api1["ready"]["status"] == "ready", f"api-1 未达全就绪: {ready_api1['ready']}"
        assert ready_api2["ready"]["status"] == "ready", f"api-2 未达全就绪: {ready_api2['ready']}"
        if real_qb_current is not None:
            assert ready_api1["ready"]["question_bank"]["vector_ready"] is True
            assert ready_api1["ready"]["question_bank"]["bm25_ready"] is True
            assert ready_api2["ready"]["question_bank"]["vector_ready"] is True

        # ---------------------------------------------------------------
        # 演练 1：与 A1 基线完全同口径的三场景双进程混合负载（normal / slow / rate_limited）
        # 口径：每场景 chat_workers=6 + material_workers=4 + light_rounds=12
        # ---------------------------------------------------------------
        scenario_reports: dict[str, Any] = {}
        first_material_id: str | None = None

        async with (
            httpx.AsyncClient(base_url=url_api1, trust_env=False, timeout=25.0, headers={"x-hhu-csrf": "1"}) as c1,
            httpx.AsyncClient(base_url=url_api2, trust_env=False, timeout=25.0, headers={"x-hhu-csrf": "1"}) as c2,
        ):
            papers_probe = await c1.get("/api/papers")
            assert papers_probe.status_code == 200
            paper_items = papers_probe.json().get("items") or []
            sample_paper_id = paper_items[0]["id"] if paper_items else None

            for idx, acc in enumerate(accounts):
                headers = {"Cookie": acc["cookie"]}
                creator = c1 if idx % 2 == 0 else c2
                r_conv = await creator.post("/api/conversations", json={}, headers=headers)
                assert r_conv.status_code == 201
                acc["conversation_id"] = r_conv.json()["id"]

            for mode in ("normal", "slow", "rate_limited"):
                mock_llm.configure(mode)
                # 为本场景准备 4 份独立合成 PDF（保证 4 路资料任务真实入队执行、不因缓存命中跳过）
                mat_jobs_input: list[dict[str, Any]] = []
                for m_idx in range(4):
                    acc = accounts[6 + m_idx]
                    headers = {"Cookie": acc["cookie"]}
                    client = c1 if m_idx % 2 == 0 else c2
                    r_up = await client.post(
                        "/api/materials/pdfs",
                        files={"file": (f"drill_{mode}_{m_idx}.pdf", _build_synthetic_pdf_bytes(f"{mode}_{m_idx}"), "application/pdf")},
                        headers=headers,
                    )
                    assert r_up.status_code == 201
                    mid = r_up.json()["id"]
                    if first_material_id is None:
                        first_material_id = mid
                    mat_jobs_input.append({"acc": acc, "material_id": mid, "enqueue_client": client})

                light_stats: dict[str, list[float]] = {
                    "papers_list": [],
                    "papers_download": [],
                    "history_list": [],
                    "history_detail": [],
                }
                light_statuses: dict[str, Counter[str]] = {k: Counter() for k in light_stats}
                mat_enqueue_ms: list[float] = []
                mat_e2e_ms: list[float] = []
                mat_job_records: list[dict[str, Any]] = []

                async def _run_light_round(r_idx: int) -> None:
                    acc = accounts[r_idx % 6]
                    headers = {"Cookie": acc["cookie"]}
                    client = c1 if r_idx % 2 == 0 else c2
                    endpoints: list[tuple[str, str]] = [
                        ("papers_list", "/api/papers"),
                        ("history_list", "/api/conversations"),
                        ("history_detail", f"/api/conversations/{acc['conversation_id']}"),
                    ]
                    if sample_paper_id and r_idx % 2 == 0:
                        endpoints.insert(1, ("papers_download", f"/api/papers/{sample_paper_id}/download"))
                    for name, path in endpoints:
                        t0 = time.perf_counter()
                        resp = await client.get(path, headers=headers)
                        light_stats[name].append((time.perf_counter() - t0) * 1000.0)
                        light_statuses[name][str(resp.status_code)] += 1

                async def _run_chat_worker(idx: int) -> dict[str, Any]:
                    acc = accounts[idx]
                    headers = {"Cookie": acc["cookie"]}
                    client = c2 if idx % 2 == 0 else c1
                    return await _stream_chat_turn(
                        client,
                        acc["conversation_id"],
                        headers,
                        f"双进程 {mode} 场景第 {idx + 1} 路高等数学极限复习",
                    )

                async def _run_material_worker_flow(item: dict[str, Any]) -> None:
                    headers = {"Cookie": item["acc"]["cookie"]}
                    t0 = time.perf_counter()
                    r_enq = await item["enqueue_client"].post(
                        f"/api/materials/pdfs/{item['material_id']}/artifacts",
                        json={"start_page": 1, "end_page": 2, "outputs": ["notes", "graph"]},
                        headers=headers,
                    )
                    mat_enqueue_ms.append((time.perf_counter() - t0) * 1000.0)
                    assert r_enq.status_code in {200, 202}
                    enq_body = r_enq.json()
                    assert enq_body["id"] == "" and enq_body["job_id"]
                    job_id = enq_body["job_id"]
                    # 通过对端 API 进程查询队列进度与终态，验证跨进程可见
                    poll_client = c2 if item["enqueue_client"] is c1 else c1
                    deadline = time.monotonic() + 30.0
                    final_job = None
                    while time.monotonic() < deadline:
                        rj = await poll_client.get(f"/api/materials/jobs/{job_id}", headers=headers)
                        assert rj.status_code == 200
                        jb = rj.json()
                        if jb["status"] in {"completed", "failed", "cancelled"}:
                            final_job = jb
                            break
                        await asyncio.sleep(0.15)
                    assert final_job is not None and final_job["status"] == "completed", f"资料任务未完成: {final_job}"
                    mat_e2e_ms.append((time.perf_counter() - t0) * 1000.0)
                    mat_job_records.append(
                        {
                            "job_id": job_id,
                            "artifact_id": final_job["artifact_id"],
                            "status": final_job["status"],
                            "attempt_count": final_job["attempt_count"],
                        }
                    )

                t_sc0 = time.perf_counter()
                chat_tasks = [asyncio.create_task(_run_chat_worker(i)) for i in range(6)]
                mat_tasks = [asyncio.create_task(_run_material_worker_flow(it)) for it in mat_jobs_input]
                light_tasks = [asyncio.create_task(_run_light_round(i)) for i in range(12)]
                chat_results = await asyncio.gather(*chat_tasks)
                await asyncio.gather(*mat_tasks)
                await asyncio.gather(*light_tasks)
                sc_wall_ms = round((time.perf_counter() - t_sc0) * 1000.0, 2)

                chat_ok = sum(
                    1 for r in chat_results if r["status_code"] == 200 and not r["error_code"] and r["first_delta_ms"] is not None
                )
                model_errs = Counter(r["error_code"] for r in chat_results if r["error_code"])
                first_deltas = [r["first_delta_ms"] for r in chat_results if r["first_delta_ms"] is not None]
                chat_totals = [r["total_ms"] for r in chat_results]

                if mode in ("normal", "slow"):
                    assert chat_ok == 6, f"{mode} 场景聊天未 6/6 成功: {chat_results}"
                else:
                    assert model_errs.get("MODEL_RATE_LIMITED", 0) >= 1, f"rate_limited 场景未观察到 MODEL_RATE_LIMITED: {chat_results}"
                    assert chat_ok >= 4
                for ep_name, counts in light_statuses.items():
                    assert list(counts.keys()) == ["200"], f"{mode} 场景轻量接口 {ep_name} 出现非 200: {counts}"

                scenario_reports[mode] = {
                    "workload": {"chat_workers": 6, "material_workers": 4, "light_rounds": 12},
                    "wall_ms": sc_wall_ms,
                    "chat_total": 6,
                    "chat_succeeded": chat_ok,
                    "model_errors": dict(model_errs),
                    "chat_first_delta_ms": _summarize_ms(first_deltas),
                    "chat_total_ms": _summarize_ms(chat_totals),
                    "material_enqueue_ms": _summarize_ms(mat_enqueue_ms),
                    "material_e2e_ms": _summarize_ms(mat_e2e_ms),
                    "material_jobs_completed": len(mat_job_records),
                    "light_endpoints": {
                        name: {
                            "status_counts": dict(light_statuses[name]),
                            "latency_ms": _summarize_ms(light_stats[name]),
                        }
                        for name in light_stats
                    },
                }

            # ---------------------------------------------------------------
            # 演练 2：运行中强杀并重启 api-1（api-2 在途聊天零中断 + 节点归属精确恢复）
            # ---------------------------------------------------------------
            acc_api1 = accounts[6]
            acc_api2 = accounts[7]
            repo_api1 = ConversationRepository(store_handle, owner_id=acc_api1["user_id"])
            stale_req_id = str(uuid.uuid4())
            repo_api1.start_turn(
                acc_api1["conversation_id"],
                stale_req_id,
                "api-1 崩溃前遗留问题",
                lease_token=make_node_lease_token("api-1"),
            )

            mock_llm.configure("normal")
            mock_llm.chat_delay_seconds = 1.2
            api2_inflight_task = asyncio.create_task(
                _stream_chat_turn(
                    c2,
                    acc_api2["conversation_id"],
                    {"Cookie": acc_api2["cookie"]},
                    "api-1 重启期间我在 api-2 继续复习高数",
                )
            )
            await asyncio.sleep(0.25)

            t_restart0 = time.perf_counter()
            api1_proc.kill()
            api1_proc.wait(timeout=5)
            api1_proc = _spawn_api_process(p1, api1_env, logs_dir / "api1_restarted.log")

            api2_inflight_res = await api2_inflight_task
            ready_api1_after = await _wait_http_ready(url_api1, expect_ready_status=200)
            restart_recovery_ms = round((time.perf_counter() - t_restart0) * 1000.0, 2)
            mock_llm.configure("normal")

            stale_turn_after = repo_api1.find_turn(acc_api1["conversation_id"], stale_req_id)
            stale_lease_cleaned = not repo_api1.has_active_lease()
            assert api2_inflight_res["status_code"] == 200 and api2_inflight_res["error_code"] is None
            assert stale_turn_after is not None and stale_turn_after.status == "interrupted"
            assert stale_lease_cleaned is True
            assert ready_api1_after["ready"]["status"] == "ready"

            restart_drill = {
                "api2_inflight_status_code": api2_inflight_res["status_code"],
                "api2_inflight_error": api2_inflight_res["error_code"],
                "api2_inflight_total_ms": api2_inflight_res["total_ms"],
                "api1_stale_turn_status_after_restart": stale_turn_after.status,
                "api1_stale_lease_cleaned": stale_lease_cleaned,
                "api1_restart_to_ready_ms": restart_recovery_ms,
                "api1_ready_after_restart": ready_api1_after["ready"],
            }

        # ---------------------------------------------------------------
        # 演练 3：Redis 不可达 fail-closed（聊天返回 MODEL_LIMITER_UNAVAILABLE 不扣额）
        # ---------------------------------------------------------------
        p_deg = _find_free_port()
        dead_redis_port = _find_free_port()
        deg_env = _clean_subproc_env(
            {
                **base_env,
                "HHU_NODE_ID": "api-redis-down",
                "HHU_REDIS_URL": f"redis://127.0.0.1:{dead_redis_port}/0",
                "HHU_REDIS_SOCKET_TIMEOUT_SECONDS": "0.3",
            }
        )
        degraded_proc = _spawn_api_process(p_deg, deg_env, logs_dir / "api_redis_down.log")
        deg_base = f"http://127.0.0.1:{p_deg}"
        deg_ready_info = await _wait_http_ready(deg_base, expect_ready_status=200)
        async with httpx.AsyncClient(base_url=deg_base, trust_env=False, timeout=10.0, headers={"x-hhu-csrf": "1"}) as cd:
            h_u = {"Cookie": accounts[0]["cookie"]}
            r_papers_deg = await cd.get("/api/papers", headers=h_u)
            r_hist_deg = await cd.get("/api/conversations", headers=h_u)
            r_usage_before = await cd.get("/api/usage/today", headers=h_u)
            used_before = int(r_usage_before.json()["requests"]["used"])
            chat_deg = await _stream_chat_turn(
                cd, accounts[0]["conversation_id"], h_u, "Redis 故障时测试模型请求"
            )
            r_usage_after = await cd.get("/api/usage/today", headers=h_u)
            used_after = int(r_usage_after.json()["requests"]["used"])

        assert deg_ready_info["ready"]["status"] == "degraded"
        assert deg_ready_info["ready"]["redis"]["ready"] is False
        assert r_papers_deg.status_code == 200 and r_hist_deg.status_code == 200
        assert chat_deg["error_code"] == "MODEL_LIMITER_UNAVAILABLE"
        assert used_before == used_after

        redis_fail_drill = {
            "ready_http_status": deg_ready_info["ready_status"],
            "ready_status": deg_ready_info["ready"]["status"],
            "redis_check_ok": deg_ready_info["ready"]["redis"]["ready"],
            "papers_status_code": r_papers_deg.status_code,
            "history_status_code": r_hist_deg.status_code,
            "chat_error_code": chat_deg["error_code"],
            "chat_error_detail": chat_deg["error_detail"],
            "quota_used_before": used_before,
            "quota_used_after": used_after,
            "quota_unchanged": used_before == used_after,
        }
        _stop_process(degraded_proc)
        degraded_proc = None

        # ---------------------------------------------------------------
        # 演练 4：独立 Qdrant 并发查题 + 零停机重发保护 + 故障降级/恢复 + v1/v2 切换与回滚
        # ---------------------------------------------------------------
        svc_a = QuestionBankService(
            qbank_dir,
            embedder=embedder,
            catalog_path=mini_catalog,
            qdrant_url=qdrant_url,
            qdrant_collection_prefix=qdrant_prefix_mini,
            vector_recovery_interval_seconds=0.05,
        )
        svc_b = QuestionBankService(
            qbank_dir,
            embedder=embedder,
            catalog_path=mini_catalog,
            qdrant_url=qdrant_url,
            qdrant_collection_prefix=qdrant_prefix_mini,
            vector_recovery_interval_seconds=0.05,
        )
        try:
            with ThreadPoolExecutor(max_workers=4) as pool:
                conc_res = list(
                    pool.map(
                        lambda s: s.search(SearchRequest(course="高等数学", query="求极限 sin(x)/x")),
                        [svc_a, svc_b, svc_a, svc_b],
                    )
                )
            concurrent_hybrid_ok = all(
                (not r.degraded) and r.mode == "hybrid" and r.items and r.items[0].question_id == "q-v1-limit"
                for r in conc_res
            )
            assert concurrent_hybrid_ok

            # 零停机重发中途异常：原集合保持可服务
            republish_failed_safe = False
            try:
                publish_build_to_qdrant(
                    bank_root=qbank_dir,
                    qdrant_url=qdrant_url,
                    build_id=build_v1,
                    collection_prefix=qdrant_prefix_mini,
                    _before_switch_hook=lambda _s: (_ for _ in ()).throw(RuntimeError("injected")),
                )
            except RuntimeError:
                probe_after_fail = svc_a.search(SearchRequest(course="高等数学", query="求极限 sin(x)/x"))
                republish_failed_safe = (not probe_after_fail.degraded) and probe_after_fail.mode == "hybrid"
            assert republish_failed_safe

            # 删除远程 v1 集合模拟 Qdrant 故障 → 降级 BM25 关键词检索并保留出处
            admin_vs = VectorStore(None, col_v1, embedder.dim, url=qdrant_url)
            admin_vs.open(require_collection=False)
            try:
                admin_vs.delete_collection()
            finally:
                admin_vs.close()
            deg_q = svc_a.search(SearchRequest(course="高等数学", query="求极限"))
            assert deg_q.degraded and deg_q.mode == "keyword_only"

            # 重新发布 v1 集合 → 冷却后自动切回 hybrid
            publish_build_to_qdrant(
                bank_root=qbank_dir,
                qdrant_url=qdrant_url,
                build_id=build_v1,
                collection_prefix=qdrant_prefix_mini,
            )
            time.sleep(0.08)
            rec_q = svc_a.search(SearchRequest(course="高等数学", query="求极限 sin(x)/x"))
            assert (not rec_q.degraded) and rec_q.mode == "hybrid"
        finally:
            svc_a.close()
            svc_b.close()

        switch_current_build(qbank_dir, build_v2, qdrant_url=qdrant_url, collection_prefix=qdrant_prefix_mini)
        with QuestionBankService(
            qbank_dir,
            embedder=embedder,
            catalog_path=mini_catalog,
            qdrant_url=qdrant_url,
            qdrant_collection_prefix=qdrant_prefix_mini,
        ) as svc_v2:
            r_v2 = svc_v2.search(SearchRequest(course="高等数学", query="求函数导数"))

        switch_current_build(qbank_dir, build_v1, qdrant_url=qdrant_url, collection_prefix=qdrant_prefix_mini)
        with QuestionBankService(
            qbank_dir,
            embedder=embedder,
            catalog_path=mini_catalog,
            qdrant_url=qdrant_url,
            qdrant_collection_prefix=qdrant_prefix_mini,
        ) as svc_rb:
            r_rb = svc_rb.search(SearchRequest(course="高等数学", query="求极限"))

        qdrant_drill = {
            "real_qbank_published": bool(real_pub_report and real_pub_report["verified"]),
            "publish_v1_verified": pub_v1["verified"],
            "publish_v2_verified": pub_v2["verified"],
            "concurrent_hybrid_ok": concurrent_hybrid_ok,
            "republish_mid_failure_preserves_service": republish_failed_safe,
            "degraded_mode": deg_q.mode,
            "degraded_flag": deg_q.degraded,
            "degraded_preserves_paper_source": bool(
                deg_q.items and deg_q.items[0].paper.paper_id == "paper-math-2025"
            ),
            "auto_recovered_mode": rec_q.mode,
            "auto_recovered_degraded": rec_q.degraded,
            "switch_v2_question_id": r_v2.items[0].question_id if r_v2.items else None,
            "rollback_v1_question_id": r_rb.items[0].question_id if r_rb.items else None,
        }

        # ---------------------------------------------------------------
        # 演练 5：Worker 异常中断接管（旧 worker 先写入 generating 成果与骨架断点后崩溃
        #         → 新 worker-2 接管队列并轮换 generation_token → 旧令牌被拒、成果 ready）
        # ---------------------------------------------------------------
        _stop_process(worker_proc)
        worker_proc = None

        takeover_owner = accounts[0]["user_id"]
        takeover_svc = MaterialService(
            MaterialRepository(store_handle, owner_id=takeover_owner),
            config=MaterialConfigState(),
            materials_root=materials_dir,
            attachments_root=attachments_dir,
        )
        takeover_pdf = await takeover_svc.upload_pdf(
            filename="takeover_checkpoint.pdf",
            data=_build_synthetic_pdf_bytes("takeover_drill"),
        )
        queue = MaterialJobQueue(store_handle)
        stale_job, _ = queue.enqueue_or_reuse(
            owner_id=takeover_owner,
            material_id=takeover_pdf.id,
            job_type="artifact_generate",
            dedupe_key=f"drill-takeover-{run_id}",
            payload={"start_page": 1, "end_page": 2, "outputs": ["notes", "graph"]},
        )
        claimed_old = queue.claim_next(worker_id="crashed-worker", lease_ttl_seconds=5.0)
        assert claimed_old is not None and claimed_old.id == stale_job.id

        # 模拟旧 worker 已创建 generating 成果并写入骨架断点（持有 old_gen_token），随后进程被杀
        class _CrashAfterSkeleton:
            async def generate_skeleton(self, pages: list[Any], **kwargs: Any) -> dict[str, Any]:
                return {
                    "title": "崩溃前已保存骨架断点",
                    "chapters": [
                        {
                            "id": "ch1",
                            "label": "极限与连续核心",
                            "summary": "断点复用校验。",
                            "kcs": [
                                {
                                    "id": "kc1.1",
                                    "label": "极限定义与等价无穷小",
                                    "type": "concept",
                                    "importance": "key",
                                    "deps": [],
                                    "is_hub": True,
                                    "source_refs": ["1"],
                                },
                                {
                                    "id": "kc1.2",
                                    "label": "连续性与间断点分类",
                                    "type": "procedure",
                                    "importance": "key",
                                    "deps": ["kc1.1"],
                                    "is_hub": False,
                                    "source_refs": ["2"],
                                },
                            ],
                        }
                    ],
                }

            async def generate_notes(self, skeleton: dict[str, Any], pages: list[Any], **kwargs: Any) -> str:
                raise BaseException("simulated-worker-crash-after-skeleton")

        crashing_svc = MaterialService(
            MaterialRepository(store_handle, owner_id=takeover_owner),
            config=MaterialConfigState(),
            materials_root=materials_dir,
            attachments_root=attachments_dir,
            exampass_generator_factory=lambda settings=None: _CrashAfterSkeleton(),
        )
        try:
            await crashing_svc.generate_or_get_artifact(
                takeover_pdf.id, start_page=1, end_page=2, outputs=["notes", "graph"]
            )
        except BaseException:
            pass

        with store_handle.read_conn() as rconn:
            old_art = rconn.execute(
                "SELECT id, status, generation_token, skeleton_json FROM material_artifacts WHERE material_id = %s",
                (takeover_pdf.id,),
            ).fetchone()
        assert old_art is not None and old_art["status"] == "generating" and old_art["skeleton_json"]
        old_art_id = str(old_art["id"])
        old_gen_token = str(old_art["generation_token"])
        queue.expire_lease_for_test(stale_job.id)

        # 启动新独立 worker-2 进程自动接管过期任务和 generating 成果，轮换令牌并续跑至 ready
        worker2_env = _clean_subproc_env({**base_env, "HHU_NODE_ID": "worker-2"})
        worker_proc = _spawn_worker_process(worker2_env, logs_dir / "worker2.log")

        old_queue_hb_rejected = False
        reclaimed_job = None
        deadline = time.monotonic() + 25.0
        while time.monotonic() < deadline:
            cur_job = queue.get_job(takeover_owner, stale_job.id)
            if cur_job is not None and cur_job.lease_token != claimed_old.lease_token:
                hb_res = queue.heartbeat(
                    job_id=stale_job.id,
                    lease_token=claimed_old.lease_token or "",
                    lease_ttl_seconds=10.0,
                )
                old_queue_hb_rejected = not hb_res.alive
            if cur_job is not None and cur_job.status in {"completed", "failed", "cancelled"}:
                reclaimed_job = cur_job
                break
            await asyncio.sleep(0.2)

        assert reclaimed_job is not None and reclaimed_job.status == "completed"
        assert reclaimed_job.artifact_id == old_art_id
        takeover_repo = MaterialRepository(store_handle, owner_id=takeover_owner)
        final_art_detail = takeover_repo.get_artifact_detail(old_art_id)
        assert final_art_detail.status == "ready"
        old_artifact_token_rejected = not takeover_repo.save_artifact_step_skeleton(
            artifact_id=old_art_id,
            generation_token=old_gen_token,
            title="旧令牌试图篡改",
            skeleton={"title": "旧令牌试图篡改", "chapters": []},
            graph_tree={"title": "旧令牌试图篡改", "nodes": []},
        )
        assert old_artifact_token_rejected is True

        worker_reclaim_drill = {
            "job_id": stale_job.id,
            "artifact_id": old_art_id,
            "old_worker_left_artifact_generating_with_skeleton": True,
            "old_worker_attempts": claimed_old.attempt_count,
            "final_job_status": reclaimed_job.status,
            "final_artifact_status": final_art_detail.status,
            "final_attempts": reclaimed_job.attempt_count,
            "old_queue_fencing_token_rejected": old_queue_hb_rejected,
            "old_artifact_generation_token_rejected": old_artifact_token_rejected,
            "token_changed": reclaimed_job.lease_token != claimed_old.lease_token,
        }

        report = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "run_id": run_id,
            "aligned_with_a1_workload": True,
            "topology": {
                "api_processes": [
                    {"node_id": "api-1", "url": url_api1, "ready": ready_api1["ready"]},
                    {"node_id": "api-2", "url": url_api2, "ready": ready_api2["ready"]},
                ],
                "material_worker": {"node_id": "worker-1", "mode": "queue"},
                "database": "PostgreSQL 16 (isolated temp DB)",
                "redis": "Redis 7 (isolated prefix)",
                "qdrant": "Qdrant v1.16 (isolated versioned alias collections)",
                "model_backend": "local deterministic mock HTTP server (zero paid calls)",
            },
            "scenarios": scenario_reports,
            "fault_drills": {
                "api1_kill_and_restart": restart_drill,
                "redis_unavailable_fail_closed": redis_fail_drill,
                "qdrant_degrade_recover_and_version_switch": qdrant_drill,
                "worker_crash_artifact_takeover": worker_reclaim_drill,
            },
        }

        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return report

    finally:
        _stop_process(degraded_proc)
        _stop_process(worker_proc)
        _stop_process(api1_proc)
        _stop_process(api2_proc)
        mock_llm.stop()
        if backend is not None:
            backend.close()
        cleanup_cols = [col_v1, col_v2]
        if real_qdrant_col:
            cleanup_cols.append(real_qdrant_col)
        for col in cleanup_cols:
            vs = VectorStore(None, col, 8, url=qdrant_url)
            try:
                vs.open(require_collection=False)
                vs.delete_collection()
            except Exception:
                pass
            finally:
                vs.close()
        try:
            rc = redis.Redis.from_url(redis_url, decode_responses=True, socket_timeout=2.0)
            keys = list(rc.scan_iter(f"{redis_prefix}:*"))
            if keys:
                rc.delete(*keys)
            rc.close()
        except Exception:
            pass
        try:
            with psycopg.connect(pg_admin_dsn, autocommit=True) as admin_conn:
                admin_conn.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                    (test_dbname,),
                )
                admin_conn.execute(
                    pg_sql.SQL("DROP DATABASE IF EXISTS {}").format(pg_sql.Identifier(test_dbname))
                )
        except Exception:
            pass
        tmp_ctx.cleanup()


def main() -> int:
    parser = argparse.ArgumentParser(description="R010 C 阶段双进程同口径压测与故障演练")
    parser.add_argument("--pg-dsn", default=os.environ.get("HHU_TEST_PG_URL", ""))
    parser.add_argument("--redis-url", default=os.environ.get("HHU_TEST_REDIS_URL", ""))
    parser.add_argument("--qdrant-url", default=os.environ.get("HHU_TEST_QDRANT_URL", ""))
    parser.add_argument("--output", default="tmp/r010-c/multiprocess-drill.json")
    args = parser.parse_args()
    if not args.pg_dsn or not args.redis_url or not args.qdrant_url:
        raise SystemExit("必须提供 --pg-dsn、--redis-url 和 --qdrant-url")
    report = asyncio.run(
        run_drill(
            pg_admin_dsn=args.pg_dsn,
            redis_url=args.redis_url,
            qdrant_url=args.qdrant_url,
            output_path=Path(args.output),
        )
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
