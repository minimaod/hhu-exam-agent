"""R010 B：独立资料处理 Worker（PDF OCR、讲义笔记、图谱与测验生成）。

可作为独立进程运行：
    uv run python -m app.materials.worker

核心协作机制：
1. 从 PostgreSQL / SQLite 的 ``material_jobs`` 队列原子领取待执行或租约已过期的任务；
2. 执行期间由后台心跳协程按期续租，并轮询学生主动取消信号；
3. 若检测到租约已被其他 worker 重新领取（fencing token 失效），立即中止当前协程且不写回终态，
   防止旧执行结果覆盖新任务结果；
4. 直接复用 ``MaterialService`` 的逐页 OCR 缓存（``personal_material_pages``）与逐节笔记断点
   （``notes_checkpoint``），worker 异常退出或重启后自动从已保存断点继续。
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
import logging
import os
from pathlib import Path
import signal
import socket
from typing import Any, Callable
import uuid

import httpx

from app.config import (
    MaterialConfigState,
    load_config_state,
    load_database_config_state,
    load_material_worker_config_state,
    load_model_concurrency_config_state,
    load_personal_api_config_state,
    load_redis_config_state,
    load_usage_config_state,
)
from app.conversations.repository import DEFAULT_DB_PATH
from app.db.backend import DatabaseBackend
from app.db.runtime import StoreHandle, coerce_store_handle
from app.materials.errors import MaterialCoverageRequiredError, MaterialError
from app.materials.job_queue import MaterialJobQueue, MaterialJobRecord
from app.materials.repository import MaterialRepository
from app.materials.service import MaterialService
from app.model_settings.repository import ModelSettingsRepository
from app.model_settings.service import ModelSettingsService
from app.quota.concurrency import ModelConcurrencyLimiter
from app.quota.errors import ModelBusyError, ModelQuotaExceeded
from app.quota.gate import UsageGate, UsageLimits
from app.quota.transport import QuotaTransport

logger = logging.getLogger(__name__)


class _LeaseLostError(Exception):
    """当前 worker 的租约已被新 worker 接管。"""


class _JobCancelledError(Exception):
    """收到学生主动取消信号。"""


ServiceFactory = Callable[[str], MaterialService]


class MaterialWorker:
    """消费 ``material_jobs`` 队列的独立资料执行器。"""

    def __init__(
        self,
        store: Path | StoreHandle,
        *,
        service_factory: ServiceFactory,
        worker_id: str | None = None,
        lease_ttl_seconds: float = 60.0,
        heartbeat_interval_seconds: float = 15.0,
        poll_interval_seconds: float = 0.5,
    ) -> None:
        self._store = coerce_store_handle(store)
        self._queue = MaterialJobQueue(self._store)
        self._service_factory = service_factory
        self._worker_id = worker_id or f"worker-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._lease_ttl_seconds = max(2.0, float(lease_ttl_seconds))
        self._heartbeat_interval_seconds = max(0.05, float(heartbeat_interval_seconds))
        self._poll_interval_seconds = max(0.05, float(poll_interval_seconds))

    @property
    def worker_id(self) -> str:
        return self._worker_id

    @property
    def queue(self) -> MaterialJobQueue:
        return self._queue

    async def run_once(self) -> MaterialJobRecord | None:
        """尝试领取并执行一条任务；队列为空返回 None。"""

        job = await asyncio.to_thread(
            self._queue.claim_next,
            worker_id=self._worker_id,
            lease_ttl_seconds=self._lease_ttl_seconds,
        )
        if job is None:
            return None
        await self._execute_claimed_job(job)
        return await asyncio.to_thread(self._queue.get_job_internal, job.id)

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        """持续轮询并消费任务队列，直到收到停止事件。"""

        stopper = stop_event or asyncio.Event()
        await asyncio.to_thread(self._queue.ensure_schema)
        logger.info("独立资料 worker 已启动：worker_id=%s", self._worker_id)
        while not stopper.is_set():
            try:
                processed = await self.run_once()
            except Exception:
                logger.exception("资料 worker 轮询异常，稍后重试")
                processed = None
            if processed is None:
                try:
                    await asyncio.wait_for(stopper.wait(), timeout=self._poll_interval_seconds)
                except asyncio.TimeoutError:
                    pass
        logger.info("独立资料 worker 已停止：worker_id=%s", self._worker_id)

    async def _execute_claimed_job(self, job: MaterialJobRecord) -> None:
        assert job.lease_token is not None
        lease_token = job.lease_token
        stop_hb = asyncio.Event()
        abort_reason: dict[str, str | None] = {"reason": None}

        exec_task = asyncio.create_task(self._dispatch_job(job, lease_token))

        async def _heartbeat_loop() -> None:
            while not stop_hb.is_set():
                try:
                    await asyncio.wait_for(
                        stop_hb.wait(), timeout=self._heartbeat_interval_seconds
                    )
                    return
                except asyncio.TimeoutError:
                    pass
                hb = await asyncio.to_thread(
                    self._queue.heartbeat,
                    job_id=job.id,
                    lease_token=lease_token,
                    lease_ttl_seconds=self._lease_ttl_seconds,
                )
                if not hb.alive:
                    abort_reason["reason"] = "lease_lost"
                    exec_task.cancel()
                    return
                if hb.cancel_requested:
                    abort_reason["reason"] = "cancelled"
                    exec_task.cancel()
                    return

        hb_task = asyncio.create_task(_heartbeat_loop())
        try:
            result_payload, artifact_id, publish_detail = await exec_task
            # 完成写回前再次经由 fencing token 与取消意图完成原子落库；
            # 仅在队列原子接受完成后、同一数据库事务提交前同步发布会话成果轮次，
            # 既杜绝取消/失租时提前向会话展示完成，又消除任务完成后刷新尚无成果的窗口。
            on_accepted = (
                (
                    lambda conn, latest_payload: self._publish_artifact_turns_in_tx(
                        conn,
                        job=job,
                        latest_payload=latest_payload,
                        detail=publish_detail,
                    )
                )
                if publish_detail is not None
                else None
            )
            committed = await asyncio.to_thread(
                self._queue.complete_job,
                job_id=job.id,
                lease_token=lease_token,
                result=result_payload,
                artifact_id=artifact_id,
                on_accepted=on_accepted,
            )
            if not committed:
                logger.warning(
                    "资料任务 %s 完成时租约已失效或已取消，已丢弃旧 worker 写回且未发布会话成果（worker=%s）",
                    job.id,
                    self._worker_id,
                )
        except asyncio.CancelledError:
            reason = abort_reason["reason"]
            if reason == "cancelled":
                await asyncio.to_thread(
                    self._queue.mark_cancelled, job_id=job.id, lease_token=lease_token
                )
            elif reason == "lease_lost":
                logger.warning(
                    "资料任务 %s 租约被接管，已中止旧 worker（worker=%s）",
                    job.id,
                    self._worker_id,
                )
            else:
                raise
        except _JobCancelledError:
            await asyncio.to_thread(
                self._queue.mark_cancelled, job_id=job.id, lease_token=lease_token
            )
        except _LeaseLostError:
            logger.warning(
                "资料任务 %s 执行中检测到租约失效（worker=%s）",
                job.id,
                self._worker_id,
            )
        except MaterialCoverageRequiredError as exc:
            await asyncio.to_thread(
                self._queue.fail_job,
                job_id=job.id,
                lease_token=lease_token,
                error_code="MATERIAL_COVERAGE_REQUIRED",
                error_message=str(exc),
            )
        except ModelQuotaExceeded as exc:
            await asyncio.to_thread(
                self._queue.fail_job,
                job_id=job.id,
                lease_token=lease_token,
                error_code=exc.code,
                error_message=exc.message,
            )
        except ModelBusyError as exc:
            await asyncio.to_thread(
                self._queue.fail_job,
                job_id=job.id,
                lease_token=lease_token,
                error_code=exc.code,
                error_message=exc.message,
            )
        except MaterialError as exc:
            await asyncio.to_thread(
                self._queue.fail_job,
                job_id=job.id,
                lease_token=lease_token,
                error_code=type(exc).__name__,
                error_message=str(exc),
            )
        except Exception as exc:
            logger.exception("资料任务 %s 执行异常", job.id)
            await asyncio.to_thread(
                self._queue.fail_job,
                job_id=job.id,
                lease_token=lease_token,
                error_code="WORKER_EXECUTION_ERROR",
                error_message=f"资料后台处理失败：{type(exc).__name__}",
            )
        finally:
            stop_hb.set()
            hb_task.cancel()
            with suppress(asyncio.CancelledError):
                await hb_task

    def _publish_artifact_turns_in_tx(
        self,
        conn: Any,
        *,
        job: MaterialJobRecord,
        latest_payload: dict[str, Any],
        detail: Any,
    ) -> None:
        """在 complete_job 同一写事务内复用 ConversationService 原子回写全部关联会话。

        - 稳定排序 conversation_ids，保证同账号多会话行/咨询锁加锁顺序一致；
        - 仅当目标会话已删除或不属于当前 owner（ConversationNotFoundError）时通过 SAVEPOINT 跳过；
        - 其他真实写回错误绝不吞掉，向上抛出以回滚整个 complete_job 事务，杜绝「任务已完成但会话缺成果」。
        """

        from app.conversations.repository import (
            ConversationNotFoundError,
            ConversationRepository,
        )
        from app.conversations.service import ConversationService

        payload = latest_payload or job.payload
        conv_set: set[str] = set()
        primary_conv = payload.get("conversation_id")
        if isinstance(primary_conv, str) and primary_conv.strip():
            conv_set.add(primary_conv.strip())
        for item in payload.get("conversation_ids") or []:
            if isinstance(item, str) and item.strip():
                conv_set.add(item.strip())
        if not conv_set:
            return

        target_conv_ids = sorted(conv_set)
        outputs = list(payload.get("outputs") or ["notes", "graph", "quiz"])
        conv_svc = ConversationService(
            ConversationRepository(self._store, owner_id=job.owner_id),
            make_query=None,
            query_error=None,
        )

        for idx, conv_id in enumerate(target_conv_ids):
            sp_name = f"sp_mat_turn_{idx}"
            conn.execute(f"SAVEPOINT {sp_name}")
            try:
                conv_svc.record_material_artifact_turn(
                    conv_id,
                    artifact=detail,
                    outputs=outputs,
                    conn=conn,
                )
            except ConversationNotFoundError:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                continue
            except Exception:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                raise
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")

    async def _dispatch_job(
        self, job: MaterialJobRecord, lease_token: str
    ) -> tuple[dict[str, Any], str | None, Any | None]:
        service = self._service_factory(job.owner_id)
        payload = job.payload

        if job.job_type == "artifact_generate":
            ok = await asyncio.to_thread(
                self._queue.update_progress,
                job_id=job.id,
                lease_token=lease_token,
                progress={
                    "stage": "generating",
                    "message": "后台 worker 正在生成讲义复习成果…",
                    "attempt": job.attempt_count,
                },
                artifact_id=job.artifact_id,
            )
            if not ok:
                raise _LeaseLostError()

            detail = await service.generate_or_get_artifact(
                job.material_id,
                start_page=int(payload["start_page"]),
                end_page=int(payload["end_page"]),
                course_hint=payload.get("course_hint"),
                outputs=list(payload.get("outputs") or ["notes", "graph", "quiz"]),
                conversation_id=payload.get("conversation_id"),
                coverage_mode=str(payload.get("coverage_mode") or "full"),
                takeover_generating=True,
            )
            if detail.status == "generating":
                raise MaterialError("资料成果仍处于生成中，尚未完成终态落盘。")
            if detail.status == "failed":
                raise MaterialError(detail.error_message or "资料成果生成失败，请稍后重试。")
            return detail.model_dump(mode="json"), detail.id, detail

        if job.job_type == "pdf_ocr":
            pages = [int(p) for p in (payload.get("pages") or [])]
            ok = await asyncio.to_thread(
                self._queue.update_progress,
                job_id=job.id,
                lease_token=lease_token,
                progress={
                    "stage": "ocr_running",
                    "message": f"后台 worker 正在识别扫描页（共 {len(pages)} 页）…",
                    "pages": pages,
                    "attempt": job.attempt_count,
                },
            )
            if not ok:
                raise _LeaseLostError()

            ocr_resp = await service.recognize_pages(
                job.material_id,
                pages,
                conversation_id=payload.get("conversation_id"),
            )
            return ocr_resp.model_dump(mode="json"), None, None

        raise MaterialError(f"不支持的资料任务类型：{job.job_type}")


def _build_standalone_worker() -> tuple[MaterialWorker, Callable[[], Any]]:
    """按启动快照构造独立 worker 进程依赖（PG/SQLite + Redis 限流 + QuotaTransport）。"""

    from app.materials.exam_solver import ExamSolver
    from app.materials.exampass_llm import DeepSeekExamPassGenerator
    from app.materials.llm import DeepSeekGuideGenerator
    from app.materials.ocr import MaterialOcr
    from app.tutoring.exercise_llm import DeepSeekExerciseAgent

    db_cfg = load_database_config_state()
    if db_cfg.error:
        raise RuntimeError(db_cfg.error)
    backend: DatabaseBackend | None = None
    if db_cfg.is_postgres:
        backend = DatabaseBackend.from_config(db_cfg)
        backend.open()
        store = StoreHandle.for_postgres(backend)
    else:
        raw_path = os.environ.get("HHU_STUDY_DB")
        db_path = Path(raw_path).expanduser() if raw_path else DEFAULT_DB_PATH
        store = StoreHandle.for_sqlite(db_path)

    query_cfg = load_config_state()
    usage_cfg = load_usage_config_state()
    conc_cfg = load_model_concurrency_config_state()
    redis_cfg = load_redis_config_state()
    personal_cfg = load_personal_api_config_state()
    worker_cfg = load_material_worker_config_state()
    mat_cfg = MaterialConfigState()

    usage_gate = UsageGate(
        store,
        limits=UsageLimits(
            model_requests=usage_cfg.model_requests,
            site_requests=usage_cfg.site_requests,
            images=usage_cfg.images,
            personal_model_requests=usage_cfg.personal_model_requests,
            personal_key_verifications=usage_cfg.personal_key_verifications,
            standard_model_requests=usage_cfg.standard_model_requests,
        ),
        unlimited_owner_id=usage_cfg.unlimited_owner_id,
    )

    limiter: Any
    if redis_cfg.is_enabled:
        from app.quota.redis_limiter import RedisModelLimiter

        limiter = RedisModelLimiter.from_configs(redis_cfg, conc_cfg)
    else:
        limiter = ModelConcurrencyLimiter(
            chat_limit=conc_cfg.chat_limit,
            material_limit=conc_cfg.material_limit,
            chat_wait_seconds=conc_cfg.chat_wait_seconds,
            material_wait_seconds=conc_cfg.material_wait_seconds,
        )

    http_client = httpx.AsyncClient(
        transport=QuotaTransport(usage_gate, limiter=limiter),
        timeout=None,
    )
    model_settings = ModelSettingsService(
        ModelSettingsRepository(store),
        personal_config=personal_cfg,
        usage_gate=usage_gate,
    )

    def _service_factory(owner_id: str) -> MaterialService:
        def _resolve_context():
            return model_settings.resolve_for_user(owner_id, platform_config=query_cfg)

        return MaterialService(
            MaterialRepository(store, owner_id=owner_id),
            config=mat_cfg,
            usage_gate=usage_gate,
            usage_error=usage_cfg.error,
            guide_generator_factory=lambda settings=None: DeepSeekGuideGenerator(
                settings or _resolve_context().settings, http_async_client=http_client
            ),
            exampass_generator_factory=lambda settings=None: DeepSeekExamPassGenerator(
                settings or _resolve_context().settings, http_async_client=http_client
            ),
            evaluator_factory=lambda settings=None: DeepSeekExerciseAgent(
                settings or _resolve_context().settings, http_async_client=http_client
            ),
            ocr_factory=lambda settings=None: MaterialOcr(
                settings or _resolve_context().settings, http_client=http_client
            ),
            exam_solver_factory=lambda settings=None: ExamSolver(
                settings or _resolve_context().settings, http_client=http_client
            ),
            resolve_model_context=_resolve_context,
        )

    worker = MaterialWorker(
        store,
        service_factory=_service_factory,
        lease_ttl_seconds=worker_cfg.lease_seconds,
        heartbeat_interval_seconds=worker_cfg.heartbeat_seconds,
        poll_interval_seconds=worker_cfg.poll_seconds,
    )

    async def _cleanup() -> None:
        await http_client.aclose()
        if hasattr(limiter, "aclose"):
            await limiter.aclose()
        if backend is not None:
            backend.close()

    return worker, _cleanup


async def _main_async() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    worker, cleanup = _build_standalone_worker()
    stop_event = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)

    try:
        await worker.run_forever(stop_event)
    finally:
        await cleanup()


if __name__ == "__main__":
    asyncio.run(_main_async())
