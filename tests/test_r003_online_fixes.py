"""R003 线上问题返修后端专项测试：
- 问题 2：PDF 同账号内容去重、并发上传、关联失败保护、成果复用与历史归组
- 问题 3：会话关联资料幂等（不重复插入回执）
- 问题 5：SSE 分层超时（普通轮次 vs 资料生成）与章节笔记分批保存/断点续跑
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import fitz
import pytest

from app.config import MaterialConfigState
from app.conversations.models import (
    TurnErrorEvent,
    TurnProgressEvent,
    TurnResultEvent,
)
from app.conversations.repository import ConversationRepository
from app.conversations.schema import initialize_database
from app.materials.errors import MaterialConflictError, MaterialNotFoundError
from app.materials.exampass_llm import DeepSeekExamPassGenerator, EXAMPASS_RULE_VERSION
from app.materials.repository import MaterialRepository
from app.materials.service import MaterialService
from app.querying.errors import QueryError
from app.streaming import SENTINEL, stream_events


def _make_pdf_bytes(text: str, *, pages: int = 2) -> bytes:
    doc = fitz.open()
    for idx in range(pages):
        page = doc.new_page()
        page.insert_text(
            (72, 72),
            f"Page {idx + 1}: {text}\n"
            "Detailed mathematical physics lecture notes content for readability check. "
            "u_tt = a^2 u_xx with initial conditions u(x,0)=phi(x), u_t(x,0)=psi(x). "
            "D'Alembert formula and method of characteristics.",
        )
    data = doc.tobytes()
    doc.close()
    return data


def _setup_user_and_conv(db_path: Path, owner_id: str, username: str) -> str:
    initialize_database(db_path)
    import sqlite3
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            INSERT OR IGNORE INTO users (id, username, username_normalized, password_hash, created_at)
            VALUES (?, ?, ?, 'hash', ?)
            """,
            (owner_id, username, username.lower(), now),
        )
        conn.commit()
    finally:
        conn.close()
    conv_repo = ConversationRepository(db_path, owner_id=owner_id)
    conv = conv_repo.create_conversation()
    return conv.id


def _make_service(
    db_path: Path,
    materials_root: Path,
    *,
    owner_id: str,
    generator: Any = None,
) -> MaterialService:
    repo = MaterialRepository(db_path, owner_id=owner_id)
    return MaterialService(
        repo,
        config=MaterialConfigState(),
        materials_root=materials_root,
        exampass_generator_factory=(lambda: generator) if generator is not None else None,
    )


class _CountingGenerator:
    """记录模型调用次数并支持按批次模拟失败/取消的假生成器。"""

    def __init__(
        self,
        *,
        fail_on_batch: int | None = None,
        cancel_on_batch: int | None = None,
    ) -> None:
        self.skeleton_calls = 0
        self.notes_batch_calls: list[int] = []
        self.fail_on_batch = fail_on_batch
        self.cancel_on_batch = cancel_on_batch

    async def generate_skeleton(self, **kwargs: Any) -> dict[str, Any]:
        self.skeleton_calls += 1
        return {
            "title": "数学物理方程第一章",
            "chapters": [
                {
                    "id": "ch1",
                    "label": "波动方程与达朗贝尔公式",
                    "kcs": [
                        {"id": f"kc1.{i}", "label": f"知识点 {i}", "importance": "key", "source_refs": ["P1"], "deps": []}
                        for i in range(1, 3)
                    ],
                },
                {
                    "id": "ch2",
                    "label": "热传导方程",
                    "kcs": [
                        {"id": f"kc2.{i}", "label": f"热传导 {i}", "importance": "key", "source_refs": ["P2"], "deps": ["kc1.1"]}
                        for i in range(1, 3)
                    ],
                },
                {
                    "id": "ch3",
                    "label": "拉普拉斯方程",
                    "kcs": [
                        {"id": f"kc3.{i}", "label": f"调和函数 {i}", "importance": "freq", "source_refs": ["P2"], "deps": ["kc2.1"]}
                        for i in range(1, 3)
                    ],
                },
            ],
        }

    async def generate_notes(
        self,
        *,
        skeleton: dict[str, Any],
        completed_batches: dict[int, str] | None = None,
        on_batch_complete: Any = None,
        on_progress: Any = None,
        **kwargs: Any,
    ) -> str:
        from app.materials.exampass_llm import build_notes_batches

        batches = build_notes_batches(skeleton)
        total = len(batches)
        saved = dict(completed_batches or {})
        parts: list[str] = []
        for idx, batch in enumerate(batches):
            if idx in saved and saved[idx].strip():
                parts.append(saved[idx])
                continue
            if on_progress is not None:
                on_progress("notes", f"生成章节笔记（第 {idx + 1}/{total} 批）", idx + 1, total)
            self.notes_batch_calls.append(idx)
            if on_progress is not None:
                on_progress("review", f"审校章节笔记（第 {idx + 1}/{total} 批）", idx + 1, total)
            if self.cancel_on_batch == idx:
                self.cancel_on_batch = None
                raise asyncio.CancelledError()
            if self.fail_on_batch == idx:
                self.fail_on_batch = None
                raise QueryError("MODEL_TIMEOUT", "模型响应超时")
            ch = batch["chapters"][0]
            kcs_html = "\n".join(
                f'<h3 data-kc="{kc["id"]}">{kc["label"]}</h3><p>内容 {kc["id"]}</p>'
                for kc in ch["kcs"]
            )
            part = f"<section><h2>{ch['label']}</h2>{kcs_html}</section>"
            parts.append(part)
            if on_batch_complete is not None:
                on_batch_complete(idx, part, total)
        return "\n".join(parts)


@pytest.mark.anyio
async def test_upload_dedup_across_entries_concurrent_and_isolation(tmp_path: Path) -> None:
    db_path = tmp_path / "study.db"
    materials_root = tmp_path / "materials"
    conv_a = _setup_user_and_conv(db_path, "user-a", "alice")
    _setup_user_and_conv(db_path, "user-b", "bob")

    pdf_v1 = _make_pdf_bytes("Wave equation chapter 1")
    pdf_v2 = _make_pdf_bytes("Heat equation chapter 2 different content")

    svc_a = _make_service(db_path, materials_root, owner_id="user-a")
    svc_b = _make_service(db_path, materials_root, owner_id="user-b")

    # 1. 两个入口上传同一文件（且改名）返回同一 material_id
    first = await svc_a.upload_pdf(filename="数理方程第一章.pdf", data=pdf_v1)
    second_conv = await svc_a.upload_pdf_for_conversation(
        conversation_id=conv_a,
        filename="重命名副本.pdf",
        data=pdf_v1,
    )
    assert second_conv.item.material.id == first.id
    assert second_conv.reused_material is True
    assert len(svc_a.list_materials().items) == 1

    # 2. 同名异内容分别保存
    diff_content = await svc_a.upload_pdf(filename="数理方程第一章.pdf", data=pdf_v2)
    assert diff_content.id != first.id
    assert len(svc_a.list_materials().items) == 2

    # 3. 不同账号上传相同文件分别保存（账号隔离）
    bob_mat = await svc_b.upload_pdf(filename="数理方程第一章.pdf", data=pdf_v1)
    assert bob_mat.id != first.id
    assert len(svc_b.list_materials().items) == 1

    # 4. 首次上传并发请求（改名并发上传同一 PDF）仍只建一条资料并返回同一 ID
    pdf_concurrent = _make_pdf_bytes("Concurrent upload test PDF")
    r1, r2, r3 = await asyncio.gather(
        svc_a.upload_pdf(filename="a.pdf", data=pdf_concurrent),
        svc_a.upload_pdf(filename="b.pdf", data=pdf_concurrent),
        svc_a.upload_pdf(filename="c.pdf", data=pdf_concurrent),
    )
    assert r1.id == r2.id == r3.id
    assert len(svc_a.list_materials().items) == 3


@pytest.mark.anyio
async def test_existing_material_preserved_when_conversation_attach_fails(tmp_path: Path) -> None:
    db_path = tmp_path / "study.db"
    materials_root = tmp_path / "materials"
    _setup_user_and_conv(db_path, "user-a", "alice")
    svc_a = _make_service(db_path, materials_root, owner_id="user-a")
    pdf_bytes = _make_pdf_bytes("Preserve on attach failure")

    existing = await svc_a.upload_pdf(filename="讲义.pdf", data=pdf_bytes)

    with pytest.raises(MaterialNotFoundError):
        await svc_a.upload_pdf_for_conversation(
            conversation_id="non-existent-conv-id",
            filename="讲义.pdf",
            data=pdf_bytes,
        )

    # 原资料未被误删，仍可读取详情与打开原件
    detail = svc_a.get_material_detail(existing.id)
    assert detail.material.id == existing.id
    pdf_path, _ = svc_a.get_pdf_file(existing.id)
    assert pdf_path.exists()


@pytest.mark.anyio
async def test_legacy_duplicate_materials_grouped_and_artifact_reused_zero_calls(tmp_path: Path) -> None:
    db_path = tmp_path / "study.db"
    materials_root = tmp_path / "materials"
    conv_a = _setup_user_and_conv(db_path, "user-a", "alice")
    gen = _CountingGenerator()
    svc_a = _make_service(db_path, materials_root, owner_id="user-a", generator=gen)

    pdf_bytes = _make_pdf_bytes("Historical duplicate PDF")
    mat1 = await svc_a.upload_pdf(filename="历史副本1.pdf", data=pdf_bytes)
    art1 = await svc_a.generate_or_get_artifact(
        mat1.id,
        start_page=1,
        end_page=2,
        outputs=["notes"],
        conversation_id=conv_a,
    )
    assert art1.notes_status == "ready"
    initial_skeleton = gen.skeleton_calls
    initial_notes_calls = len(gen.notes_batch_calls)

    # 模拟历史上已存在的第二条同 SHA-256 资料记录
    import sqlite3
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).isoformat()
    dup_id = "dup-material-legacy-0001"
    from app.materials.storage import save_material_pdf

    stored_dup, sha_dup = save_material_pdf(materials_root, "user-a", dup_id, pdf_bytes)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO personal_materials (
                id, owner_id, display_name, stored_name, file_sha256,
                size_bytes, page_count, status, dedicated_conversation_id,
                created_at, updated_at
            ) VALUES (?, 'user-a', '历史副本2.pdf', ?, ?, ?, 2, 'active', NULL, ?, ?)
            """,
            (dup_id, stored_dup, sha_dup, len(pdf_bytes), now, now),
        )
        conn.commit()
    finally:
        conn.close()

    # 资料库按内容归组为 1 条，并保留旧成果可读
    library = svc_a.list_library()
    assert len(library) == 1
    assert dup_id in library[0].duplicate_material_ids or mat1.id in library[0].duplicate_material_ids
    assert any(a.id == art1.id for a in library[0].artifacts)

    # 对旧重复 ID 请求相同页段和输入版本的成果，直接复用旧成果，新增模型调用为 0
    reused = await svc_a.generate_or_get_artifact(
        dup_id,
        start_page=1,
        end_page=2,
        outputs=["notes"],
        conversation_id=conv_a,
    )
    assert reused.id == art1.id
    assert reused.reused is True
    assert gen.skeleton_calls == initial_skeleton
    assert len(gen.notes_batch_calls) == initial_notes_calls


@pytest.mark.anyio
async def test_attach_to_conversation_idempotent_status(tmp_path: Path) -> None:
    db_path = tmp_path / "study.db"
    materials_root = tmp_path / "materials"
    conv_a = _setup_user_and_conv(db_path, "user-a", "alice")
    svc_a = _make_service(db_path, materials_root, owner_id="user-a")
    mat = await svc_a.upload_pdf(filename="高数讲义.pdf", data=_make_pdf_bytes("Calculus"))

    item1, newly1 = svc_a.attach_to_conversation_with_status(
        conversation_id=conv_a, material_id=mat.id
    )
    item2, newly2 = svc_a.attach_to_conversation_with_status(
        conversation_id=conv_a, material_id=mat.id
    )
    assert item1.material.id == item2.material.id == mat.id
    assert newly1 is True
    assert newly2 is False


@pytest.mark.anyio
async def test_stream_events_stage_timeout_extends_material_generation_only() -> None:
    class _FakeRequest:
        async def is_disconnected(self) -> bool:
            return False

    req = _FakeRequest()
    normal_timeout = TurnErrorEvent(
        conversation_id="c1", request_id="r1", code="TUTORING_FAILED", message="普通超时"
    )
    material_timeout = TurnErrorEvent(
        conversation_id="c1", request_id="r1", code="TUTORING_FAILED", message="资料超时"
    )

    def _stage_timeout(ev: Any) -> tuple[float, float] | None:
        if isinstance(ev, TurnProgressEvent) and ev.stage == "generating_material":
            return (0.25, 0.8)
        return None

    # 1. 普通辅导不触发 generating_material，超过普通 0.12s 即超时
    async def _slow_normal(q: asyncio.Queue[object]) -> None:
        q.put_nowait(
            TurnProgressEvent(
                conversation_id="c1", request_id="r1", stage="scheduling", message="分析中"
            )
        )
        await asyncio.sleep(0.3)
        q.put_nowait(SENTINEL)

    events_normal = [
        ev
        async for ev in stream_events(
            _slow_normal,
            req,  # type: ignore[arg-type]
            timeout=0.12,
            timeout_event=normal_timeout,
            is_terminal=lambda e: isinstance(e, (TurnResultEvent, TurnErrorEvent)),
            stage_timeout=_stage_timeout,
            timeout_event_factory=lambda staged: material_timeout if staged else normal_timeout,
        )
    ]
    assert isinstance(events_normal[-1], TurnErrorEvent)
    assert events_normal[-1].message == "普通超时"

    # 2. 资料生成阶段总耗时 0.30s > 普通上限 0.12s，但有分批进度心跳，能够顺利完成
    async def _staged_material(q: asyncio.Queue[object]) -> None:
        for i in range(1, 4):
            q.put_nowait(
                TurnProgressEvent(
                    conversation_id="c1",
                    request_id="r1",
                    stage="generating_material",
                    message=f"审校第 {i}/3 批",
                )
            )
            await asyncio.sleep(0.09)
        q.put_nowait(
            TurnProgressEvent(
                conversation_id="c1",
                request_id="r1",
                stage="generating_material",
                message="全部批次完成",
            )
        )
        q.put_nowait(SENTINEL)

    events_mat = [
        ev
        async for ev in stream_events(
            _staged_material,
            req,  # type: ignore[arg-type]
            timeout=0.12,
            timeout_event=normal_timeout,
            is_terminal=lambda e: isinstance(e, (TurnResultEvent, TurnErrorEvent)),
            stage_timeout=_stage_timeout,
            timeout_event_factory=lambda staged: material_timeout if staged else normal_timeout,
        )
    ]
    assert not any(isinstance(ev, TurnErrorEvent) for ev in events_mat)
    assert events_mat[-1].message == "全部批次完成"

    # 3. 资料生成单批卡死超过 stage_timeout (0.15s) 仍会触发资料超时并取消
    cancelled = False

    async def _stuck_batch(q: asyncio.Queue[object]) -> None:
        nonlocal cancelled
        q.put_nowait(
            TurnProgressEvent(
                conversation_id="c1",
                request_id="r1",
                stage="generating_material",
                message="审校第 2/3 批",
            )
        )
        try:
            await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            cancelled = True
            raise

    events_stuck = [
        ev
        async for ev in stream_events(
            _stuck_batch,
            req,  # type: ignore[arg-type]
            timeout=0.12,
            timeout_event=normal_timeout,
            is_terminal=lambda e: isinstance(e, (TurnResultEvent, TurnErrorEvent)),
            stage_timeout=lambda ev: (0.15, 0.8)
            if isinstance(ev, TurnProgressEvent) and ev.stage == "generating_material"
            else None,
            timeout_event_factory=lambda staged: material_timeout if staged else normal_timeout,
        )
    ]
    assert isinstance(events_stuck[-1], TurnErrorEvent)
    assert events_stuck[-1].message == "资料超时"
    assert cancelled is True


@pytest.mark.anyio
async def test_notes_batch_checkpoint_resume_after_timeout_and_cancel(tmp_path: Path) -> None:
    db_path = tmp_path / "study.db"
    materials_root = tmp_path / "materials"
    conv_a = _setup_user_and_conv(db_path, "user-a", "alice")

    # 第一次在第 2 批（index=1）失败，验证第 1 批（index=0）已持久化，重试时不重复调用第 1 批
    gen = _CountingGenerator(fail_on_batch=1)
    svc = _make_service(db_path, materials_root, owner_id="user-a", generator=gen)
    mat = await svc.upload_pdf(filename="数理方程.pdf", data=_make_pdf_bytes("Math physics notes"))

    art_fail = await svc.generate_or_get_artifact(
        mat.id,
        start_page=1,
        end_page=2,
        outputs=["notes"],
        conversation_id=conv_a,
    )
    assert art_fail.notes_status == "failed"
    assert art_fail.notes_error_message is not None
    assert "第 2/3 批" in art_fail.notes_error_message
    assert "已保存 1 批" in art_fail.notes_error_message
    assert gen.skeleton_calls == 1
    assert gen.notes_batch_calls == [0, 1]

    # 第二次重试时模拟第 3 批（index=2）被用户取消
    gen.cancel_on_batch = 2
    with pytest.raises(asyncio.CancelledError):
        await svc.generate_or_get_artifact(
            mat.id,
            start_page=1,
            end_page=2,
            outputs=["notes"],
            conversation_id=conv_a,
        )
    # 跳过了骨架和第 1 批，只跑了第 2、3 批
    assert gen.skeleton_calls == 1
    assert gen.notes_batch_calls == [0, 1, 1, 2]

    # 第三次重试：前两批均已保存，只需执行第 3 批（index=2）
    art_done = await svc.generate_or_get_artifact(
        mat.id,
        start_page=1,
        end_page=2,
        outputs=["notes"],
        conversation_id=conv_a,
    )
    assert art_done.id == art_fail.id
    assert art_done.notes_status == "ready"
    assert gen.skeleton_calls == 1
    assert gen.notes_batch_calls == [0, 1, 1, 2, 2]
    assert art_done.notes_html is not None
    assert "kc1.1" in art_done.notes_html
    assert "kc2.1" in art_done.notes_html
    assert "kc3.1" in art_done.notes_html


@pytest.mark.anyio
async def test_skeleton_stage_failure_does_not_raise_unbound_local(tmp_path: Path) -> None:
    db_path = tmp_path / "study.db"
    materials_root = tmp_path / "materials"
    conv_a = _setup_user_and_conv(db_path, "user-a", "alice")

    class _FailingSkeletonGen:
        async def generate_skeleton(self, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("skeleton boom")

    svc = _make_service(db_path, materials_root, owner_id="user-a", generator=_FailingSkeletonGen())
    mat = await svc.upload_pdf(filename="数理方程.pdf", data=_make_pdf_bytes("Skeleton fail"))
    with pytest.raises(RuntimeError, match="skeleton boom"):
        await svc.generate_or_get_artifact(
            mat.id,
            start_page=1,
            end_page=2,
            outputs=["notes"],
            conversation_id=conv_a,
        )


@pytest.mark.anyio
async def test_legacy_duplicate_reuses_notes_even_when_second_has_graph_only_and_shows_generating_task(
    tmp_path: Path,
) -> None:
    """返修点 1：旧资料 A 已有笔记、旧资料 B 只有图谱，从 B 请求笔记必须直接复用 A（零调用）；
    同页段已有生成中任务时直接返回该任务供查看进度，不另发令牌。"""
    import sqlite3
    from datetime import datetime, timezone
    from app.materials.storage import save_material_pdf

    db_path = tmp_path / "study.db"
    materials_root = tmp_path / "materials"
    conv_a = _setup_user_and_conv(db_path, "user-a", "alice")
    gen = _CountingGenerator()
    svc = _make_service(db_path, materials_root, owner_id="user-a", generator=gen)

    pdf_bytes = _make_pdf_bytes("Duplicate PDF graph vs notes")
    mat_a = await svc.upload_pdf(filename="旧副本A.pdf", data=pdf_bytes)
    art_a = await svc.generate_or_get_artifact(
        mat_a.id, start_page=1, end_page=2, outputs=["notes"], conversation_id=conv_a
    )
    assert art_a.notes_status == "ready"
    calls_after_a = (gen.skeleton_calls, len(gen.notes_batch_calls))

    # 构造第二条同内容旧资料 B，并让 B 仅拥有 graph=ready、notes=none 的成果记录
    now = datetime.now(timezone.utc).isoformat()
    mat_b_id = "dup-legacy-mat-b-0001"
    stored_b, sha_b = save_material_pdf(materials_root, "user-a", mat_b_id, pdf_bytes)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO personal_materials (
                id, owner_id, display_name, stored_name, file_sha256,
                size_bytes, page_count, status, dedicated_conversation_id,
                created_at, updated_at
            ) VALUES (?, 'user-a', '旧副本B.pdf', ?, ?, ?, 2, 'active', NULL, ?, ?)
            """,
            (mat_b_id, stored_b, sha_b, len(pdf_bytes), now, now),
        )
        conn.execute(
            """
            INSERT INTO material_artifacts (
                id, owner_id, material_id, file_sha256, start_page, end_page,
                rule_version, course_hint, title, is_sample, status, current_step,
                requested_outputs_json, notes_status, quiz_status, graph_status,
                skeleton_json, graph_tree_json, coverage_warnings_json,
                created_at, updated_at
            ) VALUES (?, 'user-a', ?, ?, 1, 2, ?, '', '旧副本B', 0, 'ready', 'completed',
                      '["graph"]', 'none', 'none', 'ready', '{}', '{}', '[]', ?, ?)
            """,
            ("art-b-graph-only", mat_b_id, sha_b, art_a.rule_version, now, now),
        )
        conn.commit()
    finally:
        conn.close()

    # 从已有图谱的资料 B 请求 notes：必须直接复用资料 A 的笔记，新增模型调用为 0
    reused = await svc.generate_or_get_artifact(
        mat_b_id, start_page=1, end_page=2, outputs=["notes"], conversation_id=conv_a
    )
    assert reused.id == art_a.id
    assert reused.reused is True
    assert reused.notes_status == "ready"
    assert (gen.skeleton_calls, len(gen.notes_batch_calls)) == calls_after_a

    # 模拟同页段正在生成中：再次请求同一页段/输入版本直接返回该正在生成的任务，不申请新令牌
    repo = MaterialRepository(db_path, owner_id="user-a")
    acq1 = repo.acquire_artifact_generation(
        material_id=mat_a.id,
        file_sha256=sha_b,
        start_page=1,
        end_page=2,
        rule_version=art_a.rule_version,
        course_hint="物理",
        default_title="物理",
        outputs=["notes"],
        conversation_id=conv_a,
    )
    assert acq1.generation_token is not None
    acq2 = repo.acquire_artifact_generation(
        material_id=mat_b_id,
        file_sha256=sha_b,
        start_page=1,
        end_page=2,
        rule_version=art_a.rule_version,
        course_hint="物理",
        default_title="物理",
        outputs=["notes"],
        conversation_id=conv_a,
    )
    assert acq2.artifact_id == acq1.artifact_id
    assert acq2.status == "generating"
    assert acq2.reused is True
    assert acq2.generation_token is None


@pytest.mark.anyio
async def test_notes_split_subbatch_saves_checkpoint_and_skips_completed_half_on_retry(
    tmp_path: Path,
) -> None:
    """返修点 2：原批次截断拆成两半，前半审校成功、后半失败；重试时绝不再调用前半。"""
    import json
    import httpx
    from app.config import DeepSeekSettings

    db_path = tmp_path / "study.db"
    materials_root = tmp_path / "materials"
    conv_a = _setup_user_and_conv(db_path, "user-a", "alice")

    skeleton = {
        "title": "拆分断点测试",
        "chapters": [
            {
                "id": "ch1",
                "label": "波动方程",
                "kcs": [
                    {"id": f"kc.{i}", "label": f"知识点 {i}", "importance": "key", "source_refs": ["1"], "deps": []}
                    for i in range(1, 5)
                ],
            }
        ],
    }
    recorded_calls: list[tuple[str, list[str]]] = []
    fail_second_half_once = True

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal fail_second_half_once
        messages = json.loads(request.content)["messages"]
        prompt = messages[1]["content"]
        draft_marker = "\n\n请只为下方知识骨架切片中的章节与知识组件生成笔记 HTML 片段（跳过未列出的其他知识点）：\n"
        if len(messages) == 4 and draft_marker in prompt:
            stage = "review"
            _, batch_json = prompt.split(draft_marker, 1)
            batch = json.loads(batch_json)
        elif "\n\n本批知识骨架：\n" in prompt:
            stage = "review"
            _, rest = prompt.split("\n\n本批知识骨架：\n", 1)
            batch = json.loads(rest.split("\n\n<untrusted_notes_draft>\n", 1)[0])
        elif draft_marker in prompt:
            stage = "draft"
            _, batch_json = prompt.split(draft_marker, 1)
            batch = json.loads(batch_json)
        else:
            # 骨架请求
            return httpx.Response(
                200,
                json={
                    "id": "sk",
                    "object": "chat.completion",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": json.dumps(skeleton, ensure_ascii=False)}, "finish_reason": "stop"}],
                },
            )
        ids = [kc["id"] for kc in batch["chapters"][0]["kcs"]]
        recorded_calls.append((stage, ids))
        # 完整 4 个 KC 首次撰写触发截断，强制拆成 [kc.1, kc.2] 和 [kc.3, kc.4]
        if stage == "draft" and len(ids) == 4:
            return httpx.Response(
                200,
                json={
                    "id": "trunc",
                    "object": "chat.completion",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "<p>截断</p>"}, "finish_reason": "length"}],
                },
            )
        # 后半 [kc.3, kc.4] 首次审校失败
        if stage == "review" and ids == ["kc.3", "kc.4"] and fail_second_half_once:
            fail_second_half_once = False
            return httpx.Response(500, json={"error": {"message": "second half timeout"}})
        html = "".join(f'<h3 data-kc="{k}">{k}</h3><p>内容 {k}</p>' for k in ids)
        reply_content = json.dumps({"revisions": []}, ensure_ascii=False) if stage == "review" else html
        return httpx.Response(
            200,
            json={
                "id": "ok",
                "object": "chat.completion",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": reply_content}, "finish_reason": "stop"}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        gen = DeepSeekExamPassGenerator(
            DeepSeekSettings("test-key", "https://mock.deepseek.local", "deepseek-chat"),
            http_async_client=client,
        )
        svc = _make_service(db_path, materials_root, owner_id="user-a", generator=gen)
        mat = await svc.upload_pdf(filename="拆批测试.pdf", data=_make_pdf_bytes("Split subbatch test"))

        first = await svc.generate_or_get_artifact(
            mat.id, start_page=1, end_page=2, outputs=["notes"], conversation_id=conv_a
        )
        assert first.notes_status == "failed"
        calls_before_retry = list(recorded_calls)
        assert ("review", ["kc.1", "kc.2"]) in calls_before_retry

        # 重试：前半 [kc.1, kc.2] 已经落库，绝不重复调用，只跑后半 [kc.3, kc.4]
        recorded_calls.clear()
        second = await svc.generate_or_get_artifact(
            mat.id, start_page=1, end_page=2, outputs=["notes"], conversation_id=conv_a
        )
        assert second.id == first.id
        assert second.notes_status == "ready"
        assert recorded_calls == [("draft", ["kc.3", "kc.4"]), ("review", ["kc.3", "kc.4"])]
        assert second.notes_html is not None
        for i in range(1, 5):
            assert f'data-kc="kc.{i}"' in second.notes_html


@pytest.mark.anyio
async def test_material_button_generate_supports_stage_timeout_stop_and_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """返修点 3：资料卡按钮生成接口支持阶段无进度超时、注册到停止入口可主动取消、以及断点续跑。"""
    import httpx
    from app.conversations import repository as conv_repo_mod
    from app.main import app
    from app.materials import service as mat_svc_mod, storage as mat_storage
    from tests.f012_support import TEST_CSRF_HEADERS, create_invite, register

    db_path = tmp_path / "study.db"
    mat_root = tmp_path / "materials"
    att_root = tmp_path / "attachments"
    mat_root.mkdir(parents=True, exist_ok=True)
    att_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HHU_STUDY_DB", str(db_path))
    monkeypatch.setattr(conv_repo_mod, "DEFAULT_DB_PATH", db_path)
    monkeypatch.setattr(mat_storage, "MATERIALS_ROOT", mat_root)
    monkeypatch.setattr(mat_svc_mod, "MATERIALS_ROOT", mat_root)
    monkeypatch.setattr(mat_svc_mod, "ATTACHMENTS_ROOT", att_root)
    monkeypatch.setattr("app.api.conversations._MATERIAL_STAGE_TIMEOUT_SECONDS", 1.8)
    monkeypatch.setattr("app.api.conversations._MATERIAL_TOTAL_TIMEOUT_SECONDS", 15.0)

    class _SlowBatchGenerator(_CountingGenerator):
        def __init__(self) -> None:
            super().__init__()
            self.block_batch: int | None = 1
            self.entered_block = asyncio.Event()

        async def generate_notes(
            self,
            *,
            skeleton: dict[str, Any],
            completed_batches: dict[int, str] | None = None,
            on_batch_complete: Any = None,
            on_progress: Any = None,
            **kwargs: Any,
        ) -> str:
            from app.materials.exampass_llm import build_notes_batches

            batches = build_notes_batches(skeleton)
            total = len(batches)
            saved = dict(completed_batches or {})
            parts: list[str] = []
            for idx, batch in enumerate(batches):
                if idx in saved and saved[idx].strip():
                    parts.append(saved[idx])
                    continue
                if on_progress is not None:
                    on_progress("notes", f"生成章节笔记（第 {idx + 1}/{total} 批）", idx + 1, total)
                self.notes_batch_calls.append(idx)
                if self.block_batch == idx:
                    self.entered_block.set()
                    await asyncio.sleep(5.0)
                ch = batch["chapters"][0]
                part = f"<section><h2>{ch['label']}</h2><h3 data-kc=\"{ch['kcs'][0]['id']}\">{ch['kcs'][0]['label']}</h3></section>"
                parts.append(part)
                if on_batch_complete is not None:
                    on_batch_complete(idx, part, total)
            return "\n".join(parts)

    slow_gen = _SlowBatchGenerator()
    orig_factory = mat_svc_mod.MaterialService.__init__

    def _patched_init(self: Any, *args: Any, **kwargs: Any) -> None:
        kwargs["exampass_generator_factory"] = lambda: slow_gen
        orig_factory(self, *args, **kwargs)

    monkeypatch.setattr(mat_svc_mod.MaterialService, "__init__", _patched_init)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 注册并登录
            inv = create_invite(db_path)
            reg = await client.post(
                "/api/auth/register",
                json={"username": "btn_tester", "password": "Password123!", "invite_code": inv},
                headers=TEST_CSRF_HEADERS,
            )
            assert reg.status_code == 201, reg.text
            cid = (await client.post("/api/conversations", json={}, headers=TEST_CSRF_HEADERS)).json()["id"]
            up = await client.post(
                f"/api/conversations/{cid}/materials/upload",
                files={"file": ("数理方程.pdf", _make_pdf_bytes("Button test"), "application/pdf")},
                headers=TEST_CSRF_HEADERS,
            )
            assert up.status_code == 201, up.text
            mid = up.json()["item"]["material"]["id"]

            # 1. 第 1 批完成、第 2 批阻塞超过 stage_timeout (0.35s) -> 返回 504 且第 1 批已落库
            res_timeout = await client.post(
                f"/api/conversations/{cid}/materials/{mid}/generate",
                json={"outputs": ["notes"], "start_page": 1, "end_page": 2},
                headers=TEST_CSRF_HEADERS,
            )
            assert res_timeout.status_code == 504
            assert slow_gen.notes_batch_calls == [0, 1]

            # 2. 放宽超时后再次点按钮重试，并在第 2 批阻塞时通过统一停止入口主动取消
            monkeypatch.setattr("app.api.conversations._MATERIAL_STAGE_TIMEOUT_SECONDS", 10.0)
            slow_gen.entered_block.clear()
            slow_gen.block_batch = 1

            gen_task = asyncio.create_task(
                client.post(
                    f"/api/conversations/{cid}/materials/{mid}/generate",
                    json={"outputs": ["notes"], "start_page": 1, "end_page": 2},
                    headers=TEST_CSRF_HEADERS,
                )
            )
            await asyncio.wait_for(slow_gen.entered_block.wait(), timeout=3.0)
            prog = (await client.get(f"/api/conversations/{cid}/materials/progress")).json()
            stop_req_id = prog["chat_turn_request_id"]
            assert stop_req_id is not None
            stop_resp = await client.post(
                f"/api/conversations/{cid}/turns/{stop_req_id}/stop-material",
                headers=TEST_CSRF_HEADERS,
            )
            assert stop_resp.status_code == 204
            res_stopped = await gen_task
            assert res_stopped.status_code == 409
            assert "已停止" in res_stopped.json()["detail"]

            # 3. 解除阻塞再次点击重试：跳过骨架与第 1 批，只跑第 2、3 批并成功完成
            slow_gen.block_batch = None
            res_ok = await client.post(
                f"/api/conversations/{cid}/materials/{mid}/generate",
                json={"outputs": ["notes"], "start_page": 1, "end_page": 2},
                headers=TEST_CSRF_HEADERS,
            )
            assert res_ok.status_code == 200, res_ok.text
            assert res_ok.json()["artifact"]["notes_status"] == "ready"
            assert slow_gen.skeleton_calls == 1
            # 第 1 批（0）仅在首次执行过 1 次，两次重试均未重复执行第 1 批
            assert slow_gen.notes_batch_calls.count(0) == 1


@pytest.mark.anyio
async def test_generating_quiz_returns_ready_notes_and_checks_output_coverage(
    tmp_path: Path,
) -> None:
    """复审补修 1：正在生成测试时，请求已有笔记直接返回已完成笔记；
    请求未覆盖产物（如尚未生成的图谱）报冲突；请求正在生成的测试返回进行中任务。"""
    db_path = tmp_path / "study.db"
    materials_root = tmp_path / "materials"
    conv_a = _setup_user_and_conv(db_path, "user-a", "alice")
    gen = _CountingGenerator()
    svc = _make_service(db_path, materials_root, owner_id="user-a", generator=gen)

    mat = await svc.upload_pdf(filename="数理方程.pdf", data=_make_pdf_bytes("Notes ready then quiz generating"))
    art_notes = await svc.generate_or_get_artifact(
        mat.id, start_page=1, end_page=2, outputs=["notes"], conversation_id=conv_a
    )
    assert art_notes.notes_status == "ready"
    repo = MaterialRepository(db_path, owner_id="user-a")

    # 开启同一页段的 quiz 生成（此时 notes=ready, quiz=generating, graph=none）
    acq_quiz = repo.acquire_artifact_generation(
        material_id=mat.id,
        file_sha256=mat.file_sha256,
        start_page=1,
        end_page=2,
        rule_version=art_notes.rule_version,
        course_hint="",
        default_title="数理方程",
        outputs=["quiz"],
        conversation_id=conv_a,
    )
    assert acq_quiz.generation_token is not None
    assert acq_quiz.quiz_status == "generating"

    # 1. 请求已有笔记 -> 直接返回已完成笔记（status="ready", reused=True），而不是返回正在生成的测试任务
    acq_notes = repo.acquire_artifact_generation(
        material_id=mat.id,
        file_sha256=mat.file_sha256,
        start_page=1,
        end_page=2,
        rule_version=art_notes.rule_version,
        course_hint="",
        default_title="数理方程",
        outputs=["notes"],
        conversation_id=conv_a,
    )
    assert acq_notes.artifact_id == art_notes.id
    assert acq_notes.status == "ready"
    assert acq_notes.reused is True
    assert acq_notes.generation_token is None

    # 2. 请求未覆盖的成果类型（graph=none）-> 必须报冲突，不能误返回测试任务
    with pytest.raises(MaterialConflictError):
        repo.acquire_artifact_generation(
            material_id=mat.id,
            file_sha256=mat.file_sha256,
            start_page=1,
            end_page=2,
            rule_version=art_notes.rule_version,
            course_hint="",
            default_title="数理方程",
            outputs=["graph"],
            conversation_id=conv_a,
        )

    # 3. 请求正在生成的测试 -> 返回该进行中任务供查看进度
    acq_running_quiz = repo.acquire_artifact_generation(
        material_id=mat.id,
        file_sha256=mat.file_sha256,
        start_page=1,
        end_page=2,
        rule_version=art_notes.rule_version,
        course_hint="",
        default_title="数理方程",
        outputs=["quiz"],
        conversation_id=conv_a,
    )
    assert acq_running_quiz.artifact_id == acq_quiz.artifact_id
    assert acq_running_quiz.status == "generating"
    assert acq_running_quiz.reused is True
    assert acq_running_quiz.generation_token is None


@pytest.mark.anyio
async def test_chat_material_outcome_reports_in_progress_instead_of_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """复审补修 2：会话收到 status='generating' 的已有任务时，应展示正在生成中而非 GENERATE_FAILED。"""
    from app.conversations.graph import ActionPlan
    from app.conversations.review_loop import ReviewLoopMixin
    from app.conversations.turn_types import _DynamicContext

    db_path = tmp_path / "study.db"
    materials_root = tmp_path / "materials"
    conv_a = _setup_user_and_conv(db_path, "user-a", "alice")
    svc = _make_service(db_path, materials_root, owner_id="user-a")
    mat = await svc.upload_pdf(filename="数理方程.pdf", data=_make_pdf_bytes("In progress outcome"))
    svc.attach_to_conversation(conversation_id=conv_a, material_id=mat.id)

    # 手动构造正在生成中的 artifact（notes_status='generating'）
    repo = MaterialRepository(db_path, owner_id="user-a")
    mat_rec = repo.get_material(mat.id)
    pages = await svc._ensure_pages_parsed(mat.id, mat_rec.stored_name, 1, 2)
    from app.materials.coverage import bind_inputs
    rule_ver, cov, _ = bind_inputs(EXAMPASS_RULE_VERSION, pages)
    repo.acquire_artifact_generation(
        material_id=mat.id,
        file_sha256=mat.file_sha256,
        start_page=1,
        end_page=2,
        rule_version=rule_ver,
        coverage=cov,
        course_hint="",
        default_title="数理方程",
        outputs=["notes"],
        conversation_id=conv_a,
    )

    class _DummyLoop(ReviewLoopMixin):
        def _material_service_instance(self) -> MaterialService:
            return svc

    prepared = MagicMock()
    prepared.conversation_id = conv_a
    from types import SimpleNamespace
    ctx = SimpleNamespace(recovery={}, confirmed_course=None)
    action = ActionPlan(
        action="generate_material_artifact",
        parameters={"material_id": mat.id, "outputs": ["notes"], "start_page": 1, "end_page": 2},
    )
    outcome = await _DummyLoop()._generate_material_artifact_outcome(
        prepared, action, ctx, lambda _s, _m: None  # type: ignore[arg-type]
    )
    assert outcome.status == "clarification" and outcome.details["pending_confirmation"]
    from uuid import UUID, uuid4
    from fastapi import HTTPException
    from app.api.conversations import confirm_pending_action
    from app.conversations.pending_actions import PendingActionConfirmRequest, PendingActionService
    loop = _DummyLoop()
    loop._repository = ConversationRepository(db_path, owner_id="user-a")
    prepared.request_id = str(uuid4())
    loop._maybe_create_pending_action(prepared, action, outcome, ctx)
    card_id = outcome.details["pending_action_id"]
    monkeypatch.setattr("app.api.conversations._material_service", lambda *_: svc)
    with pytest.raises(HTTPException) as running:
        await confirm_pending_action(UUID(conv_a), UUID(card_id), PendingActionConfirmRequest(idempotency_key="running"),
                                     None, SimpleNamespace(id="user-a"), SimpleNamespace(service=loop))
    assert running.value.status_code == 409
    assert running.value.detail["code"] == "MATERIAL_IN_PROGRESS"
    assert PendingActionService(db_path).get_for_owner("user-a", conv_a, card_id).status == "pending"


@pytest.mark.anyio
async def test_material_button_outer_request_cancellation_cleans_up_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """复审补修 3：取消资料卡生成的外层请求协程后，后台 worker 必须一并被取消清理，不能继续运行或脱管。"""
    from types import SimpleNamespace
    from uuid import UUID
    from app.api.conversations import (
        ConversationMaterialGenerateRequest,
        _material_turn_tasks,
        generate_conversation_material_artifact,
    )
    from app.auth.models import User
    from app.conversations import repository as conv_repo_mod
    from app.conversations.service import ConversationService, ConversationStoreState
    from app.materials import service as mat_svc_mod, storage as mat_storage
    from datetime import datetime, timezone

    db_path = tmp_path / "study.db"
    mat_root = tmp_path / "materials"
    mat_root.mkdir(parents=True, exist_ok=True)
    conv_id = _setup_user_and_conv(db_path, "user-a", "alice")
    monkeypatch.setattr(conv_repo_mod, "DEFAULT_DB_PATH", db_path)
    monkeypatch.setattr(mat_storage, "MATERIALS_ROOT", mat_root)
    monkeypatch.setattr(mat_svc_mod, "MATERIALS_ROOT", mat_root)

    worker_started = asyncio.Event()
    worker_cancelled = asyncio.Event()

    class _BlockingGen(_CountingGenerator):
        async def generate_notes(self, **kwargs: Any) -> str:
            worker_started.set()
            try:
                await asyncio.sleep(30.0)
            except asyncio.CancelledError:
                worker_cancelled.set()
                raise
            return ""

    blocking_gen = _BlockingGen()
    mat_svc = _make_service(db_path, mat_root, owner_id="user-a", generator=blocking_gen)
    mat = await mat_svc.upload_pdf(filename="数理方程.pdf", data=_make_pdf_bytes("Outer cancel test"))
    mat_svc.attach_to_conversation(conversation_id=conv_id, material_id=mat.id)

    monkeypatch.setattr("app.api.conversations._material_service", lambda req, usr: mat_svc)

    app_state = SimpleNamespace(material_turn_tasks={})
    fake_request = SimpleNamespace(app=SimpleNamespace(state=app_state))
    fake_user = User(id="user-a", username="alice", created_at=datetime.now(timezone.utc))
    conv_svc = ConversationService(
        ConversationRepository(db_path, owner_id="user-a"),
        make_query=None,  # type: ignore[arg-type]
        query_error=None,
    )
    store_state = SimpleNamespace(service=conv_svc, error=None)

    outer_task = asyncio.create_task(
        generate_conversation_material_artifact(
            conversation_id=UUID(conv_id),
            material_id=UUID(mat.id),
            body=ConversationMaterialGenerateRequest(outputs=["notes"], start_page=1, end_page=2),
            request=fake_request,  # type: ignore[arg-type]
            user=fake_user,
            state=store_state,
        )
    )
    await asyncio.wait_for(worker_started.wait(), timeout=5.0)
    assert len(_material_turn_tasks(fake_request)) == 1  # type: ignore[arg-type]

    # 取消外层请求协程
    outer_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await outer_task

    # 验证后台 worker 已被取消清理且任务登记已清空
    assert worker_cancelled.is_set() is True
    assert len(_material_turn_tasks(fake_request)) == 0  # type: ignore[arg-type]



