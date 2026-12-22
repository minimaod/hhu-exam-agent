"""R014 核心契约回归测试：默认模型识图、分批出题+批内审校、增量入库保作答与报错文案脱敏。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from app.conversations.repository import ConversationRepository
from app.materials.errors import MaterialConflictError
from app.materials.exampass_llm import DeepSeekExamPassGenerator
from app.materials.models import MaterialProgressItem, extract_skeleton_preview
from app.materials.pdf_parser import ParsedPage
from app.materials.repository import MaterialRepository
from app.materials.service import MaterialService, _friendly_stage_prefix
from app.querying.errors import QueryError


def _make_skeleton(kc_count: int = 6) -> dict[str, Any]:
    return {
        "title": "高等数学第一章测试讲义",
        "chapters": [
            {
                "label": "第一章 极限与连续",
                "kcs": [
                    {
                        "id": f"kc_{i}",
                        "label": f"考点 {i}",
                        "importance": "key" if i <= 2 else "freq",
                        "source_refs": [1],
                    }
                    for i in range(1, kc_count + 1)
                ],
            }
        ],
    }


def _sample_question(kc_id: str, idx: int) -> dict[str, Any]:
    return {
        "sort_order": idx,
        "kc_id": kc_id,
        "q_type": "choice",
        "stem": f"关于 {kc_id} 的第 {idx} 道测试题？",
        "options": ["选项 A", "选项 B", "选项 C", "选项 D"],
        "answer": 0,
        "explanation": f"{kc_id} 解析",
        "pitfall": "注意边界",
        "cognitive": "understand",
        "difficulty": "basic",
        "points": 5,
        "source_pages": [1],
    }


def _seed_material(tmp_path: Path) -> tuple[MaterialRepository, str, str]:
    db_path = tmp_path / "study.sqlite3"
    conv_repo = ConversationRepository(db_path)
    conv_repo.initialize()
    owner_id = "user-r014-a"
    with conv_repo._write() as conn:
        conn.execute(
            """
            INSERT INTO users (id, username, username_normalized, password_hash, created_at)
            VALUES (?, 'r014_user', 'r014_user', 'hash', '2026-12-22T00:00:00+00:00')
            """,
            (owner_id,),
        )
    mat_repo = MaterialRepository(db_path, owner_id=owner_id)
    rec = mat_repo.create_material(
        material_id="mat-r014-1",
        display_name="高数第一章.pdf",
        stored_name="m1.pdf",
        file_sha256="sha-r014-1",
        size_bytes=2048,
        page_count=2,
        max_per_user=20,
    )
    mat_repo.save_parsed_pages(
        rec.id,
        [
            ParsedPage(
                page_no=1,
                extracted_text="极限的定义与性质 " * 30,
                char_count=300,
                scanned_suspect=False,
                garbled_ratio=0.0,
                formula_warning=False,
            ),
            ParsedPage(
                page_no=2,
                extracted_text="连续函数与闭区间性质 " * 30,
                char_count=300,
                scanned_suspect=False,
                garbled_ratio=0.0,
                formula_warning=False,
            ),
        ],
    )
    return mat_repo, rec.id, owner_id


def test_batched_quiz_checkpoint_gate_preserves_attempts_and_blocks_unreviewed(tmp_path: Path) -> None:
    repo, mat_id, _ = _seed_material(tmp_path)
    acq = repo.acquire_artifact_generation(
        material_id=mat_id,
        file_sha256="sha-r014-1",
        start_page=1,
        end_page=2,
        rule_version="exampass-v1",
        coverage=None,
        course_hint="高等数学",
        default_title="高数第一章",
        outputs=("quiz",),
        conversation_id=None,
    )
    assert acq.generation_token is not None
    skeleton = _make_skeleton(6)
    assert repo.save_artifact_step_skeleton(
        artifact_id=acq.artifact_id,
        generation_token=acq.generation_token,
        title="高数第一章",
        skeleton=skeleton,
        graph_tree={"nodes": []},
        mark_graph_ready=False,
        next_step="quiz",
    )

    # 1. 未经批内审校直接写表（模拟旧 R013 遗留未审题）绝不开放作答，也不应进入详情
    assert repo.save_artifact_step_quiz(
        artifact_id=acq.artifact_id,
        generation_token=acq.generation_token,
        questions=[_sample_question("kc_legacy", 1)],
    )
    detail_before = repo.get_artifact_detail(acq.artifact_id)
    assert detail_before.questions == []
    assert detail_before.quiz_partial_ready is False
    assert len(detail_before.skeleton_preview) == 1
    assert detail_before.skeleton_preview[0].chapter == "第一章 极限与连续"

    # 2. 清理旧未审题后按 R014 正常初始化分批计划，写入第 1 批（已批内审校）
    ckpt = repo.init_artifact_quiz_plan(
        artifact_id=acq.artifact_id,
        generation_token=acq.generation_token,
        planned_kc_ids=["kc_1", "kc_2", "kc_3", "kc_4", "kc_5", "kc_6"],
        total_batches=2,
    )
    assert ckpt is not None
    ok, count1 = repo.append_artifact_quiz_batch(
        artifact_id=acq.artifact_id,
        generation_token=acq.generation_token,
        batch_index=0,
        kc_ids=["kc_1", "kc_2", "kc_3", "kc_4"],
        questions=[_sample_question(f"kc_{i}", i) for i in range(1, 5)],
    )
    assert ok is True and count1 == 4

    # 幂等重放第 0 批不重复插入
    ok_dup, count_dup = repo.append_artifact_quiz_batch(
        artifact_id=acq.artifact_id,
        generation_token=acq.generation_token,
        batch_index=0,
        kc_ids=["kc_1", "kc_2", "kc_3", "kc_4"],
        questions=[_sample_question(f"kc_{i}", i) for i in range(1, 5)],
    )
    assert ok_dup is True and count_dup == 4

    # 第 1 批审校入库后，虽然 quiz_status 仍是 generating，但 quiz_partial_ready=True 且可作答
    detail_partial = repo.get_artifact_detail(acq.artifact_id)
    assert detail_partial.quiz_status == "generating"
    assert detail_partial.quiz_partial_ready is True
    assert len(detail_partial.questions) == 4
    first_qid = detail_partial.questions[0].id
    qrow = repo.get_quiz_question_row(acq.artifact_id, first_qid)
    assert qrow["id"] == first_qid

    # 模拟学生在第 2 批还在生成时就提交了第 1 题作答
    repo.save_quiz_attempt(
        artifact_id=acq.artifact_id,
        question_id=first_qid,
        user_answer=0,
        is_correct=True,
        score=5.0,
        max_points=5.0,
        grading_status="auto_graded",
        feedback="正确",
    )

    # 写入第 2 批（生成器依然从 sort_order=1 编号，仓库必须自动延续最大 sort_order 且不删除第 1 批作答）
    ok2, count2 = repo.append_artifact_quiz_batch(
        artifact_id=acq.artifact_id,
        generation_token=acq.generation_token,
        batch_index=1,
        kc_ids=["kc_5", "kc_6"],
        questions=[_sample_question("kc_5", 1), _sample_question("kc_6", 2)],
    )
    assert ok2 is True and count2 == 6

    assert repo.complete_artifact_generation(
        artifact_id=acq.artifact_id,
        generation_token=acq.generation_token,
        coverage_warnings=[],
        questions_override=None,
        mark_outputs_ready=("quiz",),
    )

    detail_done = repo.get_artifact_detail(acq.artifact_id)
    assert detail_done.quiz_status == "ready"
    assert detail_done.quiz_partial_ready is False
    # 完成后严格只显示已审校名单里的 6 道题，旧未审题绝不混入，且仍不可作答
    assert len(detail_done.questions) == 6
    assert all(q.kc_id != "kc_legacy" for q in detail_done.questions)
    with repo._read() as conn:
        legacy_row = conn.execute(
            "SELECT id FROM material_quiz_questions WHERE artifact_id = ? AND kc_id = 'kc_legacy'",
            (acq.artifact_id,),
        ).fetchone()
    assert legacy_row is not None
    with pytest.raises(MaterialConflictError):
        repo.get_quiz_question_row(acq.artifact_id, str(legacy_row["id"]))

    # 第一题 ID 与作答记录完好无损
    first_after = next(q for q in detail_done.questions if q.id == first_qid)
    assert first_after.attempt is not None
    assert first_after.attempt.is_correct is True
    # 新增题目的 sort_order 严格递增，无重复
    orders = [q.sort_order for q in detail_done.questions]
    assert len(orders) == len(set(orders))
    assert orders == sorted(orders)


def test_r014_rollback_isolation_preserves_answered_questions(tmp_path: Path) -> None:
    """验证首批已作答 -> 模拟回滚到 R013 旧 rule_version 重试 -> 原 R014 题目、答案与作答记录完好无损。"""
    from app.materials.exampass_llm import EXAMPASS_RULE_VERSION

    assert EXAMPASS_RULE_VERSION != "exampass-v4"
    repo, mat_id, _ = _seed_material(tmp_path)
    acq_r014 = repo.acquire_artifact_generation(
        material_id=mat_id,
        file_sha256="sha-r014-1",
        start_page=1,
        end_page=2,
        rule_version=EXAMPASS_RULE_VERSION,
        coverage=None,
        course_hint="高等数学",
        default_title="高数第一章",
        outputs=("quiz",),
        conversation_id=None,
    )
    assert acq_r014.generation_token is not None
    assert repo.init_artifact_quiz_plan(
        artifact_id=acq_r014.artifact_id,
        generation_token=acq_r014.generation_token,
        planned_kc_ids=["kc_1", "kc_2"],
        total_batches=2,
    )
    ok, _ = repo.append_artifact_quiz_batch(
        artifact_id=acq_r014.artifact_id,
        generation_token=acq_r014.generation_token,
        batch_index=0,
        kc_ids=["kc_1"],
        questions=[_sample_question("kc_1", 1)],
    )
    assert ok is True
    first_qid = repo.get_artifact_detail(acq_r014.artifact_id).questions[0].id
    repo.save_quiz_attempt(
        artifact_id=acq_r014.artifact_id,
        question_id=first_qid,
        user_answer=0,
        is_correct=True,
        score=5.0,
        max_points=5.0,
        grading_status="auto_graded",
        feedback="正确",
    )
    # 模拟中断后回滚到 R013（旧 rule_version = "exampass-v4"）重新发起生成
    repo.fail_artifact_generation(
        artifact_id=acq_r014.artifact_id,
        generation_token=acq_r014.generation_token,
        failed_step="quiz",
        error_code="INTERRUPTED",
        error_message="模拟发布切换",
    )
    acq_r013 = repo.acquire_artifact_generation(
        material_id=mat_id,
        file_sha256="sha-r014-1",
        start_page=1,
        end_page=2,
        rule_version="exampass-v4",
        coverage=None,
        course_hint="高等数学",
        default_title="高数第一章",
        outputs=("quiz",),
        conversation_id=None,
    )
    assert acq_r013.artifact_id != acq_r014.artifact_id
    # R014 的已审校题目与作答记录丝毫不受 R013 新写入影响
    r014_after = repo.get_artifact_detail(acq_r014.artifact_id)
    assert len(r014_after.questions) == 1
    assert r014_after.questions[0].id == first_qid
    assert r014_after.questions[0].attempt is not None
    assert r014_after.questions[0].attempt.is_correct is True


def test_friendly_stage_prefix_hides_internal_english_tags() -> None:
    for step in ("skeleton", "notes", "quiz", "review", "graph", "ocr"):
        prefix = _friendly_stage_prefix(step)
        assert "[" not in prefix and "]" not in prefix
        assert step not in prefix


def test_extract_skeleton_preview_compact_output() -> None:
    preview = extract_skeleton_preview(_make_skeleton(10))
    assert len(preview) == 1
    assert preview[0].chapter == "第一章 极限与连续"
    assert len(preview[0].points) == 8


def test_parse_json_object_tolerates_latex_single_backslashes() -> None:
    from app.tutoring.prompts import parse_json_object

    raw = r'{"summary": "求 \int \sin x dx 与 \underline{极限}，已转义 \\frac{1}{2}，中文 \u4e2d\n换行"}'
    parsed = parse_json_object(raw)
    assert r"\int \sin x dx" in parsed["summary"]
    assert r"\underline{极限}" in parsed["summary"]
    assert r"\frac{1}{2}" in parsed["summary"]
    assert "中文 中\n换行" in parsed["summary"]
