"""R010 A1 定向测试：异步扣额非阻塞、双通道并发上限、四类取消窗口与物理记账口径。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
import threading
import time
from typing import AsyncIterator

import httpx
import pytest
from starlette.requests import Request

from app.config import (
    DEFAULT_CHAT_MODEL_CONCURRENCY,
    DEFAULT_CHAT_MODEL_WAIT_SECONDS,
    DEFAULT_MATERIAL_MODEL_CONCURRENCY,
    DEFAULT_MATERIAL_MODEL_WAIT_SECONDS,
    load_model_concurrency_config_state,
)
from app.conversations.repository import ConversationRepository
from app.main import handle_model_busy
from app.quota.concurrency import ModelConcurrencyLimiter
from app.quota.errors import ModelBusyError, ModelQuotaExceeded
from app.quota.gate import UsageGate, UsageLimits
from app.quota.transport import QuotaTransport, bind_actor, current_lane


def _init_db_with_user(db_path: Path, user_id: str = "u-r010-1") -> str:
    repo = ConversationRepository.for_maintenance(db_path)
    repo.initialize()
    import sqlite3

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO users (
                id, username, username_normalized, password_hash, created_at, disabled_at, account_tier
            ) VALUES (?, ?, ?, ?, ?, NULL, 'invited')
            """,
            (
                user_id,
                f"user_{user_id}",
                f"user_{user_id}",
                "dummy-hash",
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return user_id


class _ControlledAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes], gate: asyncio.Event | None = None) -> None:
        self._chunks = chunks
        self._gate = gate
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for idx, chunk in enumerate(self._chunks):
            if idx == 1 and self._gate is not None:
                await self._gate.wait()
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


class _ControllableTransport(httpx.AsyncBaseTransport):
    def __init__(
        self,
        *,
        hold_event: asyncio.Event | None = None,
        entered_event: asyncio.Event | None = None,
        stream_mode: bool = False,
        stream_gate: asyncio.Event | None = None,
    ) -> None:
        self.calls = 0
        self.hold_event = hold_event
        self.entered_event = entered_event
        self.stream_mode = stream_mode
        self.stream_gate = stream_gate

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.entered_event is not None:
            self.entered_event.set()
        if self.hold_event is not None:
            await self.hold_event.wait()
        if self.stream_mode:
            return httpx.Response(
                status_code=200,
                headers={"content-type": "text/event-stream"},
                stream=_ControlledAsyncStream([b"chunk-1", b"chunk-2"], gate=self.stream_gate),
                request=request,
            )
        return httpx.Response(
            status_code=200,
            json={"ok": True, "call": self.calls},
            request=request,
        )

    async def aclose(self) -> None:
        return None


def test_concurrency_config_defaults_and_validation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import app.config as cfg_mod

    monkeypatch.setattr(cfg_mod, "ENV_FILE", tmp_path / ".env.missing")
    for key in (
        "HHU_CHAT_MODEL_CONCURRENCY",
        "HHU_MATERIAL_MODEL_CONCURRENCY",
        "HHU_CHAT_MODEL_WAIT_SECONDS",
        "HHU_MATERIAL_MODEL_WAIT_SECONDS",
    ):
        monkeypatch.delenv(key, raising=False)

    default_state = load_model_concurrency_config_state()
    assert default_state.error is None
    assert default_state.chat_limit == DEFAULT_CHAT_MODEL_CONCURRENCY == 8
    assert default_state.material_limit == DEFAULT_MATERIAL_MODEL_CONCURRENCY == 2
    assert default_state.chat_wait_seconds == DEFAULT_CHAT_MODEL_WAIT_SECONDS == 10.0
    assert default_state.material_wait_seconds == DEFAULT_MATERIAL_MODEL_WAIT_SECONDS == 15.0

    monkeypatch.setenv("HHU_CHAT_MODEL_CONCURRENCY", "12")
    monkeypatch.setenv("HHU_MATERIAL_MODEL_CONCURRENCY", "3")
    monkeypatch.setenv("HHU_CHAT_MODEL_WAIT_SECONDS", "4.5")
    monkeypatch.setenv("HHU_MATERIAL_MODEL_WAIT_SECONDS", "0")
    custom = load_model_concurrency_config_state()
    assert custom.error is None
    assert (custom.chat_limit, custom.material_limit) == (12, 3)
    assert (custom.chat_wait_seconds, custom.material_wait_seconds) == (4.5, 0.0)

    monkeypatch.setenv("HHU_MATERIAL_MODEL_CONCURRENCY", "0")
    invalid = load_model_concurrency_config_state()
    assert invalid.error is not None and "正整数" in invalid.error


@pytest.mark.anyio
async def test_async_quota_acquire_does_not_block_event_loop(tmp_path: Path) -> None:
    db_path = tmp_path / "study.sqlite3"
    uid = _init_db_with_user(db_path)
    gate = UsageGate(
        db_path,
        limits=UsageLimits(model_requests=10, site_requests=100, images=10),
    )
    orig_acquire = gate.acquire_model_request
    worker_thread_ids: list[int] = []

    def slow_acquire(*args, **kwargs):
        worker_thread_ids.append(threading.get_ident())
        time.sleep(0.18)
        return orig_acquire(*args, **kwargs)

    gate.acquire_model_request = slow_acquire  # type: ignore[method-assign]
    limiter = ModelConcurrencyLimiter(chat_limit=2, material_limit=1)
    inner = _ControllableTransport()
    transport = QuotaTransport(gate, inner=inner, limiter=limiter)
    req = httpx.Request("POST", "http://mock.local/v1/chat/completions")

    ticks = 0

    async def heartbeat() -> None:
        nonlocal ticks
        for _ in range(8):
            await asyncio.sleep(0.02)
            ticks += 1

    main_tid = threading.get_ident()
    with bind_actor(uid, request_id="r-nonblock", billing_source="platform", lane="chat"):
        resp, _ = await asyncio.gather(
            transport.handle_async_request(req),
            heartbeat(),
        )
    assert resp.status_code == 200
    assert ticks == 8
    assert worker_thread_ids and worker_thread_ids[0] != main_tid
    assert limiter.snapshot()["chat"]["in_flight"] == 0


@pytest.mark.anyio
async def test_material_lane_saturation_does_not_block_chat_and_busy_has_zero_quota_cost(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "study.sqlite3"
    uid = _init_db_with_user(db_path)
    gate = UsageGate(
        db_path,
        limits=UsageLimits(model_requests=20, site_requests=100, images=10),
    )
    limiter = ModelConcurrencyLimiter(
        chat_limit=2,
        material_limit=1,
        chat_wait_seconds=0.08,
        material_wait_seconds=0.08,
    )

    hold_mat = asyncio.Event()
    entered_mat = asyncio.Event()
    mat_inner = _ControllableTransport(hold_event=hold_mat, entered_event=entered_mat)
    chat_inner = _ControllableTransport()

    # 共享同一个 limiter，分别验证资料满载时聊天放行、第二个资料超时零扣额
    mat_transport = QuotaTransport(gate, inner=mat_inner, limiter=limiter)
    chat_transport = QuotaTransport(gate, inner=chat_inner, limiter=limiter)
    req = httpx.Request("POST", "http://mock.local/v1/chat/completions")

    async def run_first_material() -> httpx.Response:
        with bind_actor(uid, request_id="mat-1", lane="material"):
            assert current_lane() == "material"
            return await mat_transport.handle_async_request(req)

    first_mat = asyncio.create_task(run_first_material())
    await asyncio.wait_for(entered_mat.wait(), timeout=2.0)
    assert limiter.snapshot()["material"]["in_flight"] == 1

    # 资料通道已满，普通聊天通道仍可立即发起并完成
    with bind_actor(uid, request_id="chat-1", lane="chat"):
        chat_resp = await chat_transport.handle_async_request(req)
    assert chat_resp.status_code == 200
    assert chat_inner.calls == 1

    used_before_busy = gate.snapshot(uid)["requests"]["used"]

    # 第二个资料请求等待超时，应抛出 ModelBusyError 且零扣额、零发供应商
    with bind_actor(uid, request_id="mat-2", lane="material"):
        with pytest.raises(ModelBusyError) as exc_info:
            await mat_transport.handle_async_request(req)
    assert exc_info.value.code == "MODEL_RATE_LIMITED"
    assert exc_info.value.lane == "material"
    assert "查卷" in exc_info.value.message
    assert gate.snapshot(uid)["requests"]["used"] == used_before_busy
    assert mat_inner.calls == 1

    # 放行第一个资料请求后，许可归还，后续资料请求可正常执行
    hold_mat.set()
    resp1 = await first_mat
    assert resp1.status_code == 200
    assert limiter.snapshot()["material"]["in_flight"] == 0


@pytest.mark.anyio
async def test_cancel_while_queued_costs_zero_quota_and_releases_cleanly(tmp_path: Path) -> None:
    db_path = tmp_path / "study.sqlite3"
    uid = _init_db_with_user(db_path)
    gate = UsageGate(
        db_path,
        limits=UsageLimits(model_requests=10, site_requests=100, images=10),
    )
    limiter = ModelConcurrencyLimiter(
        chat_limit=1, material_limit=1, chat_wait_seconds=5.0, material_wait_seconds=5.0
    )
    hold = asyncio.Event()
    entered = asyncio.Event()
    inner = _ControllableTransport(hold_event=hold, entered_event=entered)
    transport = QuotaTransport(gate, inner=inner, limiter=limiter)
    req = httpx.Request("POST", "http://mock.local/v1/chat/completions")

    async def first() -> httpx.Response:
        with bind_actor(uid, request_id="c-1", lane="chat"):
            return await transport.handle_async_request(req)

    async def second() -> httpx.Response:
        with bind_actor(uid, request_id="c-2", lane="chat"):
            return await transport.handle_async_request(req)

    t1 = asyncio.create_task(first())
    await asyncio.wait_for(entered.wait(), timeout=2.0)

    t2 = asyncio.create_task(second())
    for _ in range(50):
        if limiter.snapshot()["chat"]["waiting"] == 1:
            break
        await asyncio.sleep(0.01)
    assert limiter.snapshot()["chat"]["waiting"] == 1

    t2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t2

    # 排队取消：零扣额，仅第一个请求扣了 1 次
    assert gate.snapshot(uid)["requests"]["used"] == 1
    assert inner.calls == 1
    assert limiter.snapshot()["chat"]["waiting"] == 0

    hold.set()
    await t1
    assert limiter.snapshot()["chat"]["in_flight"] == 0


@pytest.mark.anyio
async def test_cancel_during_in_thread_quota_tx_stops_upstream_and_releases_after_tx_ends(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "study.sqlite3"
    uid = _init_db_with_user(db_path)
    gate = UsageGate(
        db_path,
        limits=UsageLimits(model_requests=10, site_requests=100, images=10),
    )
    orig_acquire = gate.acquire_model_request
    tx_entered = threading.Event()
    tx_release = threading.Event()

    def blocked_acquire(*args, **kwargs):
        tx_entered.set()
        tx_release.wait(timeout=5.0)
        return orig_acquire(*args, **kwargs)

    gate.acquire_model_request = blocked_acquire  # type: ignore[method-assign]
    limiter = ModelConcurrencyLimiter(chat_limit=1, material_limit=1, chat_wait_seconds=0.5)
    inner = _ControllableTransport()
    transport = QuotaTransport(gate, inner=inner, limiter=limiter)
    req = httpx.Request("POST", "http://mock.local/v1/chat/completions")

    async def call_once() -> httpx.Response:
        with bind_actor(uid, request_id="tx-cancel", lane="chat"):
            return await transport.handle_async_request(req)

    task = asyncio.create_task(call_once())
    assert await asyncio.to_thread(tx_entered.wait, 2.0)

    # 线程内扣额事务已启动时取消协程：协程应立刻返回 CancelledError，不转发供应商
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert inner.calls == 0
    # 线程事务尚未结束时，许可尚未提前归还
    assert limiter.snapshot()["chat"]["in_flight"] == 1

    # 放行线程事务：已提交额度保持（=1），许可自动归还（in_flight=0），仍不发供应商
    tx_release.set()
    for _ in range(100):
        if limiter.snapshot()["chat"]["in_flight"] == 0:
            break
        await asyncio.sleep(0.01)

    assert limiter.snapshot()["chat"]["in_flight"] == 0
    assert inner.calls == 0
    assert gate.snapshot(uid)["requests"]["used"] == 1


@pytest.mark.anyio
async def test_stream_cancel_and_aclose_release_permit_and_retry_charges_each_physical_call(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "study.sqlite3"
    uid = _init_db_with_user(db_path)
    gate = UsageGate(
        db_path,
        limits=UsageLimits(model_requests=2, site_requests=100, images=10),
    )
    limiter = ModelConcurrencyLimiter(chat_limit=1, material_limit=1, chat_wait_seconds=0.1)
    stream_gate = asyncio.Event()
    inner = _ControllableTransport(stream_mode=True, stream_gate=stream_gate)
    transport = QuotaTransport(gate, inner=inner, limiter=limiter)
    req = httpx.Request("POST", "http://mock.local/v1/chat/completions")

    # 1. 流式响应在读取途中关闭（模拟客户端断开/取消），许可必须归还
    with bind_actor(uid, request_id="stream-1", lane="chat"):
        resp = await transport.handle_async_request(req)
        assert limiter.snapshot()["chat"]["in_flight"] == 1
        aiter = resp.aiter_bytes()
        first_chunk = await anext(aiter)
        assert first_chunk == b"chunk-1"
        await resp.aclose()
    assert limiter.snapshot()["chat"]["in_flight"] == 0

    # 2. 第二次物理请求（如 SDK 重试）独立记账；读完流后归还许可
    stream_gate.set()
    with bind_actor(uid, request_id="stream-1-retry", lane="chat"):
        resp2 = await transport.handle_async_request(req)
        body = await resp2.aread()
        assert body == b"chunk-1chunk-2"
    assert limiter.snapshot()["chat"]["in_flight"] == 0
    assert gate.snapshot(uid)["requests"]["used"] == 2
    assert inner.calls == 2

    # 3. 第 3 次物理请求触发每日限额：发送前拦截、供应商收不到请求且许可归还
    with bind_actor(uid, request_id="stream-3", lane="chat"):
        with pytest.raises(ModelQuotaExceeded):
            await transport.handle_async_request(req)
    assert inner.calls == 2
    assert limiter.snapshot()["chat"]["in_flight"] == 0


@pytest.mark.anyio
async def test_model_busy_error_maps_to_http_429_and_compatible_code() -> None:
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/materials/pdfs/test/artifacts",
        "headers": [],
    }
    request = Request(scope)
    resp = await handle_model_busy(request, ModelBusyError("material"))
    assert resp.status_code == 429
    import json

    payload = json.loads(resp.body.decode("utf-8"))
    assert payload["code"] == "MODEL_RATE_LIMITED"
    assert "资料生成" in payload["detail"]


@pytest.mark.anyio
async def test_query_papers_cancel_during_quota_precheck_releases_account_task_and_recovers(
    tmp_path: Path,
) -> None:
    """回归：/api/query 在异步额度预查阶段被取消时必须释放 LeaseRegistry 账号占用，后续可继续。"""

    from types import SimpleNamespace
    from app.api.query import QueryRequest, query_papers
    from app.auth.models import User
    from app.config import DeepSeekSettings, QueryConfigState
    from app.papers.models import PaperItem
    from app.querying.models import Understanding
    from app.querying.service import QueryService
    from app.quota.lease import LeaseRegistry

    entered = asyncio.Event()
    gate_block = asyncio.Event()
    should_block = [True]

    class _BlockingGate:
        async def ensure_available_async(
            self, owner_id: str, *, billing_source: str = "platform"
        ) -> None:
            if should_block[0]:
                entered.set()
                await gate_block.wait()

    lease_registry = LeaseRegistry()
    fake_app = SimpleNamespace(
        state=SimpleNamespace(
            lease_registry=lease_registry,
            model_settings_service=None,
            usage_config=SimpleNamespace(error=None),
            usage_gate=_BlockingGate(),
            model_http_client=None,
        )
    )
    req = Request(
        {"type": "http", "method": "POST", "path": "/api/query", "headers": [], "app": fake_app}
    )
    user = User(id="u-query-cancel", username="q_user", created_at=datetime.now(timezone.utc))
    cfg = QueryConfigState(
        settings=DeepSeekSettings(api_key="k", base_url="http://mock.local", model="deepseek-flash"),
        error=None,
    )

    class _FakePapers:
        def list_papers(self, course=None, exam_type=None) -> list[PaperItem]:
            return []

    async def _fake_understand(_query: str) -> Understanding:
        return Understanding(action="search", course="高等数学", exam_type=None, reason=None)

    q_svc = QueryService(understand=_fake_understand, papers=_FakePapers())  # type: ignore[arg-type]

    task = asyncio.create_task(
        query_papers(
            payload=QueryRequest(query="我要复习高数"),
            request=req,
            config=cfg,
            papers=_FakePapers(),  # type: ignore[arg-type]
            service=q_svc,
            user=user,
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    assert lease_registry.has_active_account_task(user.id) is True

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # 必须已释放账号占用
    assert lease_registry.has_active_account_task(user.id) is False

    # 下一次请求可继续完成，且响应流消费完毕后占用释放
    should_block[0] = False
    resp = await query_papers(
        payload=QueryRequest(query="我要复习高数"),
        request=req,
        config=cfg,
        papers=_FakePapers(),  # type: ignore[arg-type]
        service=q_svc,
        user=user,
    )
    chunks: list[bytes] = []
    async for chunk in resp.body_iterator:
        chunks.append(chunk if isinstance(chunk, bytes) else chunk.encode("utf-8"))
    assert chunks
    assert lease_registry.has_active_account_task(user.id) is False


@pytest.mark.anyio
async def test_correct_record_cancel_during_quota_precheck_releases_lease_and_recovers(
    tmp_path: Path,
) -> None:
    """回归：错题纠正入口在异步额度预查阶段被取消时必须释放数据库与内存租约，后续可继续。"""

    from types import SimpleNamespace
    import uuid
    from app.api.mistakes import CorrectionRequest, correct_record
    from app.auth.models import User
    from app.conversations.repository import NewProblem
    from app.conversations.service import ConversationService
    from app.mistakes.service import MistakeRecordService
    from app.quota.lease import LeaseRegistry
    from app.tutoring.models import Explanation, KnowledgePoint, Source, Step

    db_path = tmp_path / "study.sqlite3"
    uid = _init_db_with_user(db_path, "u-mistake-cancel")
    repo = ConversationRepository(db_path).scoped(uid)
    conv = repo.create_conversation()
    problem = repo.create_problem_version(
        conversation_id=conv.id,
        problem=NewProblem(
            statement_text="求 sin(x)/x 在 x->0 的极限",
            status="explained",
            clarity="clear",
            unclear_points=[],
            uncertainties=[],
            source=Source(type="none"),
            student_answer_text=None,
            solution_text=None,
            explanation=Explanation(
                knowledge_points=[KnowledgePoint(name="极限", explanation="重要极限")],
                steps=[Step(index=1, title="套用重要极限", content="结果为 1。")],
                final_answer="1",
            ),
        ),
        attachments=[],
    )
    records = MistakeRecordService(
        repo,
        papers=None,
        make_tutor=lambda: object(),  # type: ignore[arg-type,return-value]
        tutoring_error=None,
        attachments_root=tmp_path,
    )
    detail, _created, _needs = records.create_from_problem(
        conversation_id=conv.id,
        problem_id=problem.id,
        request_id=str(uuid.uuid4()),
    )

    entered = asyncio.Event()
    gate_block = asyncio.Event()
    should_block = [True]

    class _BlockingGate:
        async def ensure_available_async(
            self, owner_id: str, *, billing_source: str = "platform"
        ) -> None:
            if should_block[0]:
                entered.set()
                await gate_block.wait()

    lease_registry = LeaseRegistry()
    conv_service = ConversationService(
        repository=repo,
        make_query=None,
        query_error=None,
        records=records,
        lease_registry=lease_registry,
    )
    fake_app = SimpleNamespace(
        state=SimpleNamespace(
            usage_config=SimpleNamespace(error=None),
            usage_gate=_BlockingGate(),
        )
    )
    req = Request(
        {
            "type": "http",
            "method": "POST",
            "path": f"/api/mistake-records/{detail.id}/corrections",
            "headers": [],
            "app": fake_app,
        }
    )
    user = User(id=uid, username="m_user", created_at=datetime.now(timezone.utc))
    payload = CorrectionRequest(request_id=uuid.uuid4(), statement_text="求 tan(x)/x 在 x->0 的极限")

    task = asyncio.create_task(
        correct_record(
            record_id=uuid.UUID(detail.id),
            payload=payload,
            request=req,
            records=records,
            service=conv_service,
            user=user,
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    assert repo.has_active_lease() is True
    assert lease_registry.has_active_account_task(uid) is True

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # 取消后数据库租约与内存账号占用均须释放
    assert repo.has_active_lease() is False
    assert lease_registry.has_active_account_task(uid) is False

    # 下一次纠错准备与预查可正常通过（不再报 TURN_IN_PROGRESS）
    should_block[0] = False
    resp = await correct_record(
        record_id=uuid.UUID(detail.id),
        payload=CorrectionRequest(request_id=uuid.uuid4(), statement_text="求 (1-cos x)/x^2 极限"),
        request=req,
        records=records,
        service=conv_service,
        user=user,
    )
    assert resp.media_type == "text/event-stream"
    # 触发未消费流的关闭清理回调，确认租约归零
    if hasattr(resp, "_on_close") and callable(resp._on_close):
        resp._on_close()
    assert repo.has_active_lease() is False
    assert lease_registry.has_active_account_task(uid) is False


@pytest.mark.anyio
async def test_save_personal_key_runs_quota_in_thread_before_verify_and_preserves_limit_error(
    tmp_path: Path,
) -> None:
    """回归：save_personal_key 在工作线程先记账、不阻塞事件循环，再调 verifier；超限时零调 verifier。"""

    import os
    from app.config import PersonalApiConfigState
    from app.model_settings.repository import ModelSettingsRepository
    from app.model_settings.service import ModelSettingsService
    from app.security.crypto import ApiKeyCipher

    db_path = tmp_path / "study.sqlite3"
    uid = _init_db_with_user(db_path, "u-personal-verify")
    gate = UsageGate(
        db_path,
        limits=UsageLimits(
            model_requests=10,
            site_requests=100,
            images=10,
            personal_key_verifications=1,
        ),
    )
    events: list[str] = []
    worker_tids: list[int] = []
    orig_verify_acquire = gate.acquire_personal_key_verify

    def slow_verify_acquire(owner_id: str) -> None:
        worker_tids.append(threading.get_ident())
        events.append("quota_start")
        time.sleep(0.14)
        orig_verify_acquire(owner_id)
        events.append("quota_done")

    gate.acquire_personal_key_verify = slow_verify_acquire  # type: ignore[method-assign]

    class _FakeVerifier:
        def __init__(self) -> None:
            self.calls = 0

        async def verify(self, api_key: str, *, base_url: str) -> None:
            self.calls += 1
            events.append("verify_called")

    verifier = _FakeVerifier()
    cipher = ApiKeyCipher(primary_key_id="k1", keys={"k1": os.urandom(32)})
    svc = ModelSettingsService(
        ModelSettingsRepository(db_path),
        personal_config=PersonalApiConfigState(cipher=cipher),
        usage_gate=gate,
        verifier=verifier,  # type: ignore[arg-type]
    )

    ticks = 0

    async def heartbeat() -> None:
        nonlocal ticks
        for _ in range(6):
            await asyncio.sleep(0.02)
            ticks += 1

    main_tid = threading.get_ident()
    view, _ = await asyncio.gather(
        svc.save_personal_key(uid, "sk-r010-test-personal-key-123456"),
        heartbeat(),
    )
    assert view.has_personal_key is True
    assert ticks == 6
    assert worker_tids and worker_tids[0] != main_tid
    assert events == ["quota_start", "quota_done", "verify_called"]
    assert verifier.calls == 1

    # 第二次触达每日 1 次验证上限：直接抛 ModelQuotaExceeded 且零调用 verifier
    with pytest.raises(ModelQuotaExceeded) as exc_info:
        await svc.save_personal_key(uid, "sk-r010-test-personal-key-789012")
    assert exc_info.value.scope == "personal_key_verify"
    assert exc_info.value.code == "PERSONAL_KEY_VERIFY_QUOTA_EXCEEDED"
    assert verifier.calls == 1
