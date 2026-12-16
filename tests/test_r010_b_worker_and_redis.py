"""R010 B 阶段集成验收测试（真实 PostgreSQL 16 + 真实 Redis 7）：

覆盖：
1. 资料任务队列重复提交幂等复用、跨账号隔离、刷新找回进度；
2. 排队中取消 & 运行中通过心跳优雅取消；
3. Worker 异常退出租约回收 + Fencing Token 防旧覆盖 + 断点续跑（不重跑已完成页）；
4. Redis 跨进程并发限流与短时 RPM 限流、material 满载不影响 chat 通道、不白扣 PG 每日额度；
5. Redis 不可用时模型入口显式 503，健康检查/查卷/历史回看仍可用。
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse
import uuid

from fastapi.testclient import TestClient
import httpx
import pytest

from app.auth.passwords import hash_password
from app.config import MaterialConfigState, sanitize_database_url
from app.db.backend import DatabaseBackend
from app.db.pg_schema import initialize_pg_schema
from app.db.runtime import StoreHandle
from app.main import app
from app.materials.errors import MaterialNotFoundError
from app.materials.job_queue import (
    MaterialJobQueue,
    build_artifact_dedupe_key,
    build_ocr_dedupe_key,
)
from app.materials.models import MaterialOcrResponse
from app.materials.pdf_parser import ParsedPage
from app.materials.repository import MaterialRepository, OCR_PAGE_VERSION
from app.materials.worker import MaterialWorker
from app.quota.errors import ModelBusyError, ModelLimiterUnavailableError
from app.quota.gate import UsageGate, UsageLimits
from app.quota.redis_limiter import RedisModelLimiter
from app.quota.transport import QuotaTransport, bind_actor
from tests.f012_support import TEST_CSRF_HEADERS


def _require_pg_dsn() -> str:
    dsn = os.environ.get("HHU_TEST_PG_URL", "").strip()
    if not dsn:
        pytest.skip("未设置 HHU_TEST_PG_URL，跳过真实 PostgreSQL 集成测试")
    parsed = urlparse(dsn)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        pytest.fail(f"仅允许 loopback PG：{sanitize_database_url(dsn)}")
    return dsn


def _require_redis_url() -> str:
    url = os.environ.get("HHU_TEST_REDIS_URL", "").strip()
    if not url:
        pytest.skip("未设置 HHU_TEST_REDIS_URL，跳过真实 Redis 集成测试")
    parsed = urlparse(url)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        pytest.fail(f"仅允许 loopback Redis：{url}")
    return url


def _replace_dsn_dbname(dsn: str, new_db: str) -> str:
    parsed = urlparse(dsn)
    return urlunparse(parsed._replace(path=f"/{new_db}"))


@pytest.fixture()
def pg_store() -> Any:
    import psycopg
    from psycopg import sql

    admin_dsn = _require_pg_dsn()
    db_name = f"r010_b_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(admin_dsn, autocommit=True) as ac:
        ac.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
    case_dsn = _replace_dsn_dbname(admin_dsn, db_name)
    backend = DatabaseBackend(dsn=case_dsn, min_size=2, max_size=10, timeout=10.0)
    backend.open()
    try:
        with backend.transaction() as conn:
            initialize_pg_schema(conn)
        store = StoreHandle.for_postgres(backend)
        MaterialJobQueue(store).ensure_schema()
        yield store, case_dsn
    finally:
        backend.close()
        with psycopg.connect(admin_dsn, autocommit=True) as ac:
            ac.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name))
            )


def _seed_user_and_material(store: StoreHandle, owner_id: str, username: str) -> str:
    now = datetime.now(timezone.utc).isoformat()
    p = store.placeholder
    store.run_write_tx(
        lambda conn: conn.execute(
            f"INSERT INTO users (id, username, username_normalized, password_hash, created_at, account_tier) "
            f"VALUES ({p}, {p}, {p}, {p}, {p}, 'invited')",
            (owner_id, username, username.lower(), hash_password("TestPass#2026"), now),
        )
    )
    mat_repo = MaterialRepository(store, owner_id=owner_id)
    rec, _ = mat_repo.create_or_reuse_material(
        material_id=str(uuid.uuid4()),
        display_name="大学物理讲义.pdf",
        stored_name=f"{owner_id}.pdf",
        file_sha256=uuid.uuid4().hex * 2,
        size_bytes=4096,
        page_count=5,
        max_per_user=10,
    )
    return rec.id


# ---------------------------------------------------------------------------
# 一、资料任务队列：并发去重、跨账号隔离、取消、僵尸回收与 Fencing 防覆盖
# ---------------------------------------------------------------------------


def test_pg_job_queue_dedupe_cancel_lease_recovery_and_fencing(
    pg_store: tuple[StoreHandle, str],
) -> None:
    store, _ = pg_store
    mat_id = _seed_user_and_material(store, "u-b1", "stu_b1")
    _seed_user_and_material(store, "u-b2", "stu_b2")
    queue = MaterialJobQueue(store)

    dedupe = build_artifact_dedupe_key(
        material_id=mat_id, start_page=1, end_page=3, outputs=["notes", "graph"]
    )

    # 1. 6 线程并发重复点击：全部复用同一个 job_id，且精确只有 1 次 reused=False
    def _submit(_i: int) -> tuple[str, bool]:
        job, reused = queue.enqueue_or_reuse(
            owner_id="u-b1",
            material_id=mat_id,
            job_type="artifact_generate",
            dedupe_key=dedupe,
            payload={"start_page": 1, "end_page": 3, "outputs": ["notes", "graph"]},
        )
        return job.id, reused

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(_submit, range(6)))
    job_ids = {jid for jid, _ in outcomes}
    assert len(job_ids) == 1
    job_id = next(iter(job_ids))
    assert sum(1 for _, reused in outcomes if not reused) == 1

    # 跨账号查询返回 None、取消抛 404
    assert queue.get_job("u-b2", job_id) is None
    with pytest.raises(MaterialNotFoundError):
        queue.request_cancel("u-b2", job_id)

    # 2. Worker 1 领取任务并写入阶段进度，随后模拟异常退出（租约过期）
    claimed_1 = queue.claim_next(worker_id="worker-1", lease_ttl_seconds=30.0)
    assert claimed_1 is not None and claimed_1.id == job_id and claimed_1.attempt_count == 1
    assert claimed_1.lease_token is not None
    # 租约未过期时 Worker 2 领不到（SKIP LOCKED / 状态不满足）
    assert queue.claim_next(worker_id="worker-2", lease_ttl_seconds=30.0) is None

    # 模拟 Worker 1 断电，租约到期后被 Worker 2 回收并重新领取（获得全新 fencing token）
    queue.expire_lease_for_test(job_id)
    claimed_2 = queue.claim_next(worker_id="worker-2", lease_ttl_seconds=30.0)
    assert claimed_2 is not None and claimed_2.id == job_id and claimed_2.attempt_count == 2
    assert claimed_2.lease_token != claimed_1.lease_token

    # 3. 僵死复活的 Worker 1 试图写回进度或完成结果：全部被 fencing token 拒绝！
    assert (
        queue.update_progress(
            job_id=job_id,
            lease_token=claimed_1.lease_token,
            progress={"stage": "stale_from_w1"},
        )
        is False
    )
    assert (
        queue.complete_job(
            job_id=job_id,
            lease_token=claimed_1.lease_token,
            result={"from": "stale-worker-1"},
        )
        is False
    )
    hb1 = queue.heartbeat(job_id=job_id, lease_token=claimed_1.lease_token)
    assert hb1.alive is False

    # Worker 2 正常完成写回
    assert (
        queue.complete_job(
            job_id=job_id,
            lease_token=claimed_2.lease_token,
            result={"from": "worker-2", "ok": True},
        )
        is True
    )
    final_job = queue.get_job("u-b1", job_id)
    assert final_job is not None
    assert final_job.status == "completed"
    assert final_job.result == {"from": "worker-2", "ok": True}

    # 4. 排队中主动取消：立即置 cancelled，worker 不再领取
    ocr_job, _ = queue.enqueue_or_reuse(
        owner_id="u-b1",
        material_id=mat_id,
        job_type="pdf_ocr",
        dedupe_key=build_ocr_dedupe_key(material_id=mat_id, pages=[1, 2]),
        payload={"pages": [1, 2]},
    )
    cancelled = queue.request_cancel("u-b1", ocr_job.id)
    assert cancelled.status == "cancelled"
    assert queue.claim_next(worker_id="worker-2") is None


# ---------------------------------------------------------------------------
# 二、独立 Worker 断点续跑（模拟中断重启）与运行中心跳取消
# ---------------------------------------------------------------------------


def test_worker_checkpoint_resume_and_running_cancel(
    pg_store: tuple[StoreHandle, str],
) -> None:
    store, _ = pg_store
    mat_id = _seed_user_and_material(store, "u-w1", "stu_w1")
    queue = MaterialJobQueue(store)
    mat_repo = MaterialRepository(store, owner_id="u-w1")

    # 断点续跑演练：OCR 需识别第 1、2 页；第 1 次执行写完第 1 页缓存后模拟崩溃，
    # 租约过期后第 2 次 worker 接管只处理第 2 页（绝不重跑第 1 页！）
    ocr_calls: list[int] = []

    class _ResumableOcrService:
        def __init__(self, fail_on_page_2: bool) -> None:
            self._fail_on_page_2 = fail_on_page_2

        async def recognize_pages(
            self, material_id: str, pages: list[int], *, conversation_id: str | None = None
        ) -> MaterialOcrResponse:
            cached = mat_repo.get_cached_pages(material_id, min(pages), max(pages))
            recognized: list[int] = []
            reused: list[int] = []
            for pno in pages:
                if pno in cached and cached[pno].extracted_text.startswith("OCR_DONE:"):
                    reused.append(pno)
                    continue
                ocr_calls.append(pno)
                if pno == 2 and self._fail_on_page_2:
                    # 模拟进程意外崩溃（不调用 fail_job，直接让租约自然过期）
                    raise asyncio.CancelledError("模拟 worker-1 进程硬崩溃")
                mat_repo.save_parsed_pages(
                    material_id,
                    [
                        ParsedPage(
                            page_no=pno,
                            extracted_text=f"OCR_DONE:page-{pno}",
                            char_count=15,
                            scanned_suspect=False,
                            garbled_ratio=0.0,
                            formula_warning=False,
                        )
                    ],
                )
                recognized.append(pno)
            return MaterialOcrResponse(
                recognized_pages=recognized,
                excluded_pages=[],
                reused_pages=reused,
                skipped_pages=[],
                failures=[],
                readability=None,
            )

    job, _ = queue.enqueue_or_reuse(
        owner_id="u-w1",
        material_id=mat_id,
        job_type="pdf_ocr",
        dedupe_key=build_ocr_dedupe_key(material_id=mat_id, pages=[1, 2]),
        payload={"pages": [1, 2]},
    )

    worker_1 = MaterialWorker(
        store,
        worker_id="w-crash",
        service_factory=lambda _uid: _ResumableOcrService(fail_on_page_2=True),  # type: ignore[arg-type,return-value]
        lease_ttl_seconds=10.0,
        heartbeat_interval_seconds=5.0,
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(worker_1.run_once())

    # 确认第 1 页断点已落盘，任务仍为 running 等待租约过期回收
    mid_job = queue.get_job("u-w1", job.id)
    assert mid_job is not None and mid_job.status == "running"
    assert ocr_calls == [1, 2]

    # 过期回收后 Worker 2 接管续跑：第 1 页复用缓存，只识别第 2 页！
    queue.expire_lease_for_test(job.id)
    worker_2 = MaterialWorker(
        store,
        worker_id="w-resume",
        service_factory=lambda _uid: _ResumableOcrService(fail_on_page_2=False),  # type: ignore[arg-type,return-value]
        lease_ttl_seconds=10.0,
        heartbeat_interval_seconds=5.0,
    )
    done_job = asyncio.run(worker_2.run_once())
    assert done_job is not None and done_job.status == "completed"
    assert done_job.attempt_count == 2
    assert done_job.result is not None
    assert done_job.result["reused_pages"] == [1]
    assert done_job.result["recognized_pages"] == [2]
    assert ocr_calls == [1, 2, 2]  # 第 1 页从未重跑！

    # 运行中主动取消：心跳检测到 cancel_requested 后立即优雅取消
    cancel_job, _ = queue.enqueue_or_reuse(
        owner_id="u-w1",
        material_id=mat_id,
        job_type="pdf_ocr",
        dedupe_key=build_ocr_dedupe_key(material_id=mat_id, pages=[3, 4]),
        payload={"pages": [3, 4]},
    )

    class _SlowCancelService:
        async def recognize_pages(self, *_a: Any, **_kw: Any) -> MaterialOcrResponse:
            await asyncio.sleep(5.0)
            raise AssertionError("应当已被心跳取消")

    async def _run_and_cancel() -> None:
        w = MaterialWorker(
            store,
            worker_id="w-cancel",
            service_factory=lambda _uid: _SlowCancelService(),  # type: ignore[arg-type,return-value]
            lease_ttl_seconds=10.0,
            heartbeat_interval_seconds=0.08,
        )
        task = asyncio.create_task(w.run_once())
        await asyncio.sleep(0.12)
        queue.request_cancel("u-w1", cancel_job.id)
        finished = await asyncio.wait_for(task, timeout=3.0)
        assert finished is not None and finished.status == "cancelled"

    asyncio.run(_run_and_cancel())


# ---------------------------------------------------------------------------
# 三、FastAPI 队列入口（刷新找回进度）与 Redis 跨进程限流 / 降级
# ---------------------------------------------------------------------------


def test_redis_cross_process_limiter_isolation_quota_integrity_and_fail_closed(
    pg_store: tuple[StoreHandle, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pymupdf as fitz

    store, case_dsn = pg_store
    redis_url = _require_redis_url()
    mat_id = _seed_user_and_material(store, "u-r1", "stu_r1")
    mat_root = tmp_path / "materials"
    mat_root.mkdir()
    doc = fitz.open()
    for pno in range(1, 6):
        pg = doc.new_page()
        pg.insert_text(
            (72, 72),
            f"Page {pno}: University Physics Electrostatics and Gauss Law.\n"
            "Electric flux through a closed surface equals enclosed charge divided by epsilon_0.\n"
            "Detailed derivations and practice problems for Hohai University final examination review.\n",
            fontsize=11,
        )
    (mat_root / "u-r1.pdf").write_bytes(doc.tobytes())
    doc.close()
    monkeypatch.setattr("app.materials.storage.MATERIALS_ROOT", mat_root)
    monkeypatch.setattr("app.materials.service.MATERIALS_ROOT", mat_root)
    prefix = f"hhu:test:{uuid.uuid4().hex[:10]}"

    # 1. 两个独立限流器（模拟 API 进程 + 独立 worker 进程）共享同一真实 Redis 7
    async def _test_redis_lanes() -> None:
        api_limiter = RedisModelLimiter(
            redis_url=redis_url,
            chat_limit=2,
            material_limit=1,
            chat_wait_seconds=0.1,
            material_wait_seconds=0.1,
            chat_rpm=10,
            material_rpm=10,
            key_prefix=prefix,
        )
        worker_limiter = RedisModelLimiter(
            redis_url=redis_url,
            chat_limit=2,
            material_limit=1,
            chat_wait_seconds=0.1,
            material_wait_seconds=0.1,
            chat_rpm=10,
            material_rpm=10,
            key_prefix=prefix,
        )
        try:
            assert await api_limiter.ping() is True
            # worker 占满 material 通道 (1/1)
            mat_permit = await worker_limiter.acquire("material")
            try:
                # 另一个进程再申请 material 通道被拒
                with pytest.raises(ModelBusyError) as exc_mat:
                    await api_limiter.acquire("material")
                assert exc_mat.value.lane == "material"

                # 关键验收：material 占满时，普通聊天 chat 通道完全不受影响！
                chat_p1 = await api_limiter.acquire("chat")
                chat_p2 = await worker_limiter.acquire("chat")
                try:
                    # 两个进程合计已占 2/2 chat 槽位，第 3 个被跨进程限流拦截
                    with pytest.raises(ModelBusyError) as exc_chat:
                        await api_limiter.acquire("chat")
                    assert exc_chat.value.lane == "chat"
                finally:
                    await chat_p1.arelease()
                    await chat_p2.arelease()
            finally:
                await mat_permit.arelease()

            assert await api_limiter.current_in_flight("material") == 0
            assert await api_limiter.current_in_flight("chat") == 0

            # 短时 RPM 限流 + 不白扣 PostgreSQL 每日额度
            rpm_prefix = f"hhu:rpm:{uuid.uuid4().hex[:10]}"
            rpm_limiter = RedisModelLimiter(
                redis_url=redis_url,
                chat_limit=5,
                material_limit=5,
                chat_wait_seconds=0.05,
                material_wait_seconds=0.05,
                chat_rpm=2,
                material_rpm=2,
                rpm_window_seconds=60.0,
                key_prefix=rpm_prefix,
            )
            gate = UsageGate(
                store,
                limits=UsageLimits(model_requests=50, site_requests=100, images=10),
            )
            upstream_calls = {"n": 0}

            class _OkTransport(httpx.AsyncBaseTransport):
                async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                    upstream_calls["n"] += 1
                    return httpx.Response(200, json={"ok": True})

            transport = QuotaTransport(gate, inner=_OkTransport(), limiter=rpm_limiter)
            try:
                async with httpx.AsyncClient(transport=transport) as client:
                    with bind_actor("u-r1", lane="chat"):
                        assert (await client.post("http://mock.local/v1/chat")).status_code == 200
                        assert (await client.post("http://mock.local/v1/chat")).status_code == 200
                        with pytest.raises(ModelBusyError) as exc_rpm:
                            await client.post("http://mock.local/v1/chat")
                        assert exc_rpm.value.reason == "rate_limit"
                # 精确只扣了 2 次 PG 每日额度，被 RPM 拒绝的第 3 次零扣额！
                assert upstream_calls["n"] == 2
                assert gate.snapshot("u-r1")["requests"]["used"] == 2
            finally:
                await rpm_limiter.aclose()

            # Redis 不可用时显式抛 ModelLimiterUnavailableError，且绝不扣 PG 额度
            broken_limiter = RedisModelLimiter(
                redis_url="redis://127.0.0.1:1/0",
                chat_limit=5,
                material_limit=2,
                chat_wait_seconds=0.1,
                socket_timeout=0.3,
                key_prefix=prefix,
            )
            broken_transport = QuotaTransport(gate, inner=_OkTransport(), limiter=broken_limiter)
            try:
                async with httpx.AsyncClient(transport=broken_transport) as client:
                    with bind_actor("u-r1", lane="chat"):
                        with pytest.raises(ModelLimiterUnavailableError):
                            await client.post("http://mock.local/v1/chat")
                assert gate.snapshot("u-r1")["requests"]["used"] == 2
            finally:
                await broken_limiter.aclose()
        finally:
            await api_limiter.aclose()
            await worker_limiter.aclose()

    asyncio.run(_test_redis_lanes())

    # 2. FastAPI 开启 HHU_MATERIAL_WORKER_MODE=queue + HHU_REDIS_URL（即使指向不可达 Redis，轻量入口与任务登记仍可用）
    app.dependency_overrides.clear()
    monkeypatch.setenv("HHU_DATABASE_URL", case_dsn)
    monkeypatch.setenv("HHU_MATERIAL_WORKER_MODE", "queue")
    monkeypatch.setenv("HHU_REDIS_URL", "redis://127.0.0.1:1/0")
    monkeypatch.setenv("HHU_REDIS_SOCKET_TIMEOUT_SECONDS", "0.3")
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/papers").status_code in (200, 503)
        login_r = client.post(
            "/api/auth/login",
            json={"username": "stu_r1", "password": "TestPass#2026"},
            headers=TEST_CSRF_HEADERS,
        )
        assert login_r.status_code == 200
        assert client.get("/api/conversations").status_code == 200

        # 沿用原入口提交资料任务：入队并返回 job_id，刷新可通过 progress 和 jobs/{id} 找回！
        r1 = client.post(
            f"/api/materials/pdfs/{mat_id}/artifacts",
            json={"start_page": 1, "end_page": 3, "outputs": ["notes", "graph"]},
            headers=TEST_CSRF_HEADERS,
        )
        assert r1.status_code == 200, r1.text
        body1 = r1.json()
        assert body1["job_id"] and body1["job_status"] == "queued"

        # 重复提交复用同一个 job_id
        r2 = client.post(
            f"/api/materials/pdfs/{mat_id}/artifacts",
            json={"start_page": 1, "end_page": 3, "outputs": ["notes", "graph"]},
            headers=TEST_CSRF_HEADERS,
        )
        assert r2.status_code == 200
        assert r2.json()["job_id"] == body1["job_id"]

        # 模拟页面刷新找回进度
        prog_r = client.get(f"/api/materials/pdfs/{mat_id}/progress")
        assert prog_r.status_code == 200
        assert any(it["task_id"] == body1["job_id"] for it in prog_r.json())

        job_r = client.get(f"/api/materials/jobs/{body1['job_id']}")
        assert job_r.status_code == 200 and job_r.json()["status"] == "queued"

        cancel_r = client.post(
            f"/api/materials/jobs/{body1['job_id']}/cancel",
            headers=TEST_CSRF_HEADERS,
        )
        assert cancel_r.status_code == 200 and cancel_r.json()["status"] == "cancelled"


# ---------------------------------------------------------------------------
# 四、三轮复核：Redis 续租瞬断重试恢复、丢租约确定中止普通/流式请求与无 Redis 兼容
# ---------------------------------------------------------------------------


def test_redis_renew_transient_error_retries_and_recovers() -> None:
    """复现导师场景：第一次续租抛 ConnectionError、第二次成功 -> 循环不退出且许可持续有效。"""

    class _TransientFlakyRedis:
        def __init__(self) -> None:
            self.renew_calls = 0
            self.release_calls = 0

        async def eval(self, script: str, numkeys: int, *args: Any) -> Any:
            if "ZCARD" in script:
                return [1, "ok", 1]
            if "ZSCORE" in script:
                self.renew_calls += 1
                if self.renew_calls == 1:
                    raise ConnectionError("模拟 Redis 瞬断")
                return 1
            if "ZREM" in script:
                self.release_calls += 1
                return 1
            raise AssertionError("unexpected script")

    async def _run() -> None:
        fake = _TransientFlakyRedis()
        limiter = RedisModelLimiter(
            redis_url="redis://127.0.0.1:6379/0",
            chat_limit=2,
            material_limit=1,
            lease_ttl_seconds=0.45,
        )
        limiter._get_client = lambda: fake  # type: ignore[method-assign]

        permit = await limiter.acquire("chat")
        try:
            # 等待足够时间让第一次失败后在租约期内完成重试并成功续租
            await asyncio.sleep(0.45)
            assert fake.renew_calls >= 2
            assert permit.is_lost is False
            assert permit._renew_task is not None and not permit._renew_task.done()
        finally:
            await permit.arelease()
        assert fake.release_calls == 1

    asyncio.run(_run())


def test_redis_lease_lost_aborts_inflight_request_and_open_stream_without_double_charge() -> None:
    """确认丢租约（槽消失返回 0 或持续断连超期）后：
    1) 不延长已丢失的槽；
    2) 普通上游等待响应头期间立刻取消并抛 ModelLimiterUnavailableError，零重复扣额；
    3) 已返回响应头的流式读路径立刻关闭底层流并抛 ModelLimiterUnavailableError；
    4) 无 Redis（内存并发许可）普通与流式路径完全兼容。
    """
    import httpx
    from app.quota.concurrency import ModelConcurrencyLimiter
    from app.quota.transport import QuotaTransport, bind_actor

    class _CountingGate:
        def __init__(self) -> None:
            self.charges = 0

        def acquire_model_request(self, *_a: Any, **_kw: Any) -> None:
            self.charges += 1

    class _LoseLeaseRedis:
        def __init__(self, *, mode: str) -> None:
            self.mode = mode  # "missing" | "always_error"
            self.renew_calls = 0
            self.zadd_on_missing = False

        async def eval(self, script: str, numkeys: int, *args: Any) -> Any:
            if "ZCARD" in script:
                return [1, "ok", 1]
            if "ZSCORE" in script:
                self.renew_calls += 1
                if self.mode == "missing":
                    return 0
                raise ConnectionError("模拟 Redis 持续不可用")
            if "ZREM" in script:
                return 1
            raise AssertionError("unexpected script")

    async def _run() -> None:
        # ---- (a) 普通上游请求挂起等待响应头期间：持续断连超期 -> 取消在途请求、仅扣 1 次额 ----
        req_cancelled = False

        class _HangingTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                nonlocal req_cancelled
                try:
                    await asyncio.sleep(10.0)
                    return httpx.Response(200, text="late")
                except asyncio.CancelledError:
                    req_cancelled = True
                    raise

        gate_a = _CountingGate()
        fake_err = _LoseLeaseRedis(mode="always_error")
        limiter_a = RedisModelLimiter(
            redis_url="redis://127.0.0.1:6379/0",
            chat_limit=1,
            lease_ttl_seconds=0.35,
        )
        limiter_a._get_client = lambda: fake_err  # type: ignore[method-assign]
        transport_a = QuotaTransport(gate_a, _HangingTransport(), limiter=limiter_a)  # type: ignore[arg-type]

        with bind_actor("u-lost-a", lane="chat"):
            with pytest.raises(ModelLimiterUnavailableError):
                await transport_a.handle_async_request(httpx.Request("POST", "https://example.test/v1/chat"))

        assert req_cancelled is True
        assert gate_a.charges == 1  # 发送前只扣 1 次，绝不重复扣额
        assert fake_err.renew_calls >= 2  # 租约期内重试过，超期后停止

        # ---- (b) 已返回响应头的流式读路径：首块到达后槽消失 (返回 0) -> 关闭底层流并中止 ----
        stream_closed = False

        class _SlowStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"chunk-1"
                await asyncio.sleep(10.0)
                yield b"chunk-2"

            async def aclose(self) -> None:
                nonlocal stream_closed
                stream_closed = True

        class _StreamingTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                return httpx.Response(200, stream=_SlowStream())

        gate_b = _CountingGate()
        fake_missing = _LoseLeaseRedis(mode="missing")
        limiter_b = RedisModelLimiter(
            redis_url="redis://127.0.0.1:6379/0",
            chat_limit=1,
            lease_ttl_seconds=0.3,
        )
        limiter_b._get_client = lambda: fake_missing  # type: ignore[method-assign]
        transport_b = QuotaTransport(gate_b, _StreamingTransport(), limiter=limiter_b)  # type: ignore[arg-type]

        got_chunks: list[bytes] = []
        with bind_actor("u-lost-b", lane="chat"):
            resp = await transport_b.handle_async_request(httpx.Request("POST", "https://example.test/v1/stream"))
            with pytest.raises(ModelLimiterUnavailableError):
                async for chunk in resp.aiter_bytes():
                    got_chunks.append(chunk)

        assert got_chunks == [b"chunk-1"]
        assert stream_closed is True
        assert gate_b.charges == 1
        assert fake_missing.renew_calls == 1  # 返回 0 后立即停止，绝不继续延长已丢失的槽

        # ---- (c) 无 Redis 模式（进程内 ModelConcurrencyLimiter）完全兼容 ----
        class _FastStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"ok-1"
                yield b"ok-2"

            async def aclose(self) -> None:
                pass

        class _OkTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                return httpx.Response(200, stream=_FastStream())

        gate_c = _CountingGate()
        mem_limiter = ModelConcurrencyLimiter(chat_limit=2, material_limit=1)
        transport_c = QuotaTransport(gate_c, _OkTransport(), limiter=mem_limiter)  # type: ignore[arg-type]
        chunks_c: list[bytes] = []
        with bind_actor("u-mem-c", lane="chat"):
            resp_c = await transport_c.handle_async_request(httpx.Request("POST", "https://example.test/v1/ok"))
            async for chunk in resp_c.aiter_bytes():
                chunks_c.append(chunk)
        assert chunks_c == [b"ok-1", b"ok-2"]
        assert gate_c.charges == 1

    asyncio.run(_run())


def test_redis_slow_renew_exceeding_lease_ttl_marks_lost_and_aborts_inflight() -> None:
    """复现慢 Redis 挂起超租期场景：lease_ttl=0.6s、首次 renew 挂 2.5s -> 到期立刻判失租并中止在途。"""
    import time
    import httpx
    from app.quota.transport import QuotaTransport, bind_actor

    class _SlowEvalRedis:
        async def eval(self, script: str, numkeys: int, *args: Any) -> Any:
            if "ZCARD" in script:
                return [1, "ok", 1]
            if "ZSCORE" in script:
                await asyncio.sleep(2.5)
                return 1
            if "ZREM" in script:
                return 1
            raise AssertionError("unexpected script")

    class _CountingGate:
        def __init__(self) -> None:
            self.charges = 0

        def acquire_model_request(self, *_a: Any, **_kw: Any) -> None:
            self.charges += 1

    async def _run() -> None:
        req_cancelled = False

        class _SlowUpstream(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                nonlocal req_cancelled
                try:
                    await asyncio.sleep(5.0)
                    return httpx.Response(200, text="too-late")
                except asyncio.CancelledError:
                    req_cancelled = True
                    raise

        limiter = RedisModelLimiter(
            redis_url="redis://127.0.0.1:6379/0",
            chat_limit=1,
            lease_ttl_seconds=0.6,
        )
        limiter._get_client = lambda: _SlowEvalRedis()  # type: ignore[method-assign]
        gate = _CountingGate()
        transport = QuotaTransport(gate, _SlowUpstream(), limiter=limiter)  # type: ignore[arg-type]

        t0 = time.monotonic()
        with bind_actor("u-slow-renew", lane="chat"):
            with pytest.raises(ModelLimiterUnavailableError):
                await transport.handle_async_request(httpx.Request("POST", "https://example.test/v1/chat"))
        elapsed = time.monotonic() - t0

        assert req_cancelled is True
        assert gate.charges == 1
        # 必须在租期边界（~0.6s）附近及时超时判失租，绝不能等到 2.5s 的慢 eval 返回
        assert elapsed < 1.3, f"慢续租未能按剩余租期及时中止：elapsed={elapsed:.2f}s"

    asyncio.run(_run())


def test_redis_renew_lua_refuses_to_revive_expired_uncleaned_score() -> None:
    """真实 Redis 7 校验：已过期但尚未被 ZREMRANGEBYSCORE 清理的旧槽位绝不允许被续租复活。"""
    import time
    import redis.asyncio as aioredis
    from app.quota.redis_limiter import _RENEW_LUA

    redis_url = _require_redis_url()
    key = f"hhu:test:expired:{uuid.uuid4().hex[:10]}"
    token = "tok-expired-1"

    async def _run() -> None:
        client = aioredis.from_url(redis_url, decode_responses=True)
        try:
            now_ms = int(time.time() * 1000)
            expired_score = now_ms - 1500
            await client.zadd(key, {token: expired_score})
            # 试图用 _RENEW_LUA 续期已过期但尚未清理的槽位：必须返回 0 且分数绝不被延长！
            renewed = await client.eval(
                _RENEW_LUA,
                1,
                key,
                now_ms + 30000,
                token,
                60000,
                now_ms,
            )
            assert int(renewed or 0) == 0
            after_score = await client.zscore(key, token)
            assert after_score is not None and int(float(after_score)) == expired_score
        finally:
            await client.delete(key)
            await client.aclose()

    asyncio.run(_run())
