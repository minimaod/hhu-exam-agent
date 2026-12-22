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
        planned_batches=[["kc_1"], ["kc_2"]],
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

    # 1. 公式内含单反斜杠 \frac、\tfrac（含两侧空格及数字开头）、\boxed 和 \rightarrow 必须完整保住
    only_frac = r'{"summary": "计算 $2 + \tfrac{1}{2}$ 与 $ \tfrac{1}{2} $ 与 $\frac{1}{2} + \boxed{x} + \beta \rightarrow \theta + \nabla f$"}'
    parsed_frac = parse_json_object(only_frac)
    assert r"2 + \tfrac{1}{2}" in parsed_frac["summary"]
    assert r"\tfrac{1}{2}" in parsed_frac["summary"]
    assert r"\frac{1}{2}" in parsed_frac["summary"]
    assert r"\boxed{x}" in parsed_frac["summary"]
    assert r"\rightarrow" in parsed_frac["summary"]
    assert "\x0c" not in parsed_frac["summary"]
    assert "\x08" not in parsed_frac["summary"]
    assert "\t" not in parsed_frac["summary"]
    assert "\r" not in parsed_frac["summary"]

    # 2. 单字段与跨字段的价格美元符号 ($5 ... $6) 不误伤换行，且单个价格 "$5" 不会吞掉后面公式的 "$"
    cross_field = r'{"price": "$5", "note": "价格 $5\nu = 1，第二行\n价格 $6，公式 $\int \sin x dx$", "mixed": "价格 $5，公式 $2 + \tfrac{1}{2}$", "cost": "$6"}'
    parsed = parse_json_object(cross_field)
    assert "价格 $5\nu = 1" in parsed["note"]
    assert "第二行\n价格 $6" in parsed["note"]
    assert r"\int \sin x dx" in parsed["note"]
    assert r"2 + \tfrac{1}{2}" in parsed["mixed"]
    assert "\t" not in parsed["mixed"]

    # 3. 边界已双反斜杠正确转义 \\(...\\) 或起止混用 \\(...\)，内部命令 \tfrac/\boxed 漏转义时仍能保护
    for escaped_delim in (
        r'{"summary": "\\(\tfrac{1}{2} + \boxed{x}\\)"}',
        r'{"summary": "\\(\tfrac{1}{2} + \boxed{x}\)"}',
    ):
        parsed_delim = parse_json_object(escaped_delim)
        assert r"\tfrac{1}{2}" in parsed_delim["summary"]
        assert r"\boxed{x}" in parsed_delim["summary"]
        assert "\t" not in parsed_delim["summary"]
        assert "\x08" not in parsed_delim["summary"]


def test_review_and_refine_retries_missing_patches_or_oob_index() -> None:
    class _StubGenerator(DeepSeekExamPassGenerator):
        def __init__(self, responses: list[str | Exception]) -> None:
            self._responses = list(responses)
            self.calls = 0

        async def _invoke(self, **kwargs: Any) -> str:
            self.calls += 1
            item = self._responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    questions = [_sample_question("kc_1", 1)]
    pages = [
        ParsedPage(
            page_no=1,
            extracted_text="极限定义与性质 " * 20,
            char_count=200,
            scanned_suspect=False,
            garbled_ratio=0.0,
            formula_warning=False,
        )
    ]
    # 1. 第一次 _invoke 截断直接抛 MODEL_RESPONSE_INVALID，第二次成功 -> 重试后通过
    gen_trunc = _StubGenerator([
        QueryError("MODEL_RESPONSE_INVALID", "truncated"),
        '{"patches": [], "coverage_warnings": []}',
    ])
    warnings, patched = asyncio.run(
        gen_trunc.review_and_refine(
            display_name="高数.pdf",
            start_page=1,
            end_page=1,
            skeleton=_make_skeleton(1),
            questions=questions,
            pages=pages,
            skip_uncovered_warning=True,
        )
    )
    assert gen_trunc.calls == 2
    assert len(patched) == 1 and warnings == []

    # 2. 选择题补丁把答案改成非法选项下标 99 -> 重试且仍非法时拒入库
    gen_bad_ans = _StubGenerator([
        '{"patches": [{"index": 0, "answer": 99}], "coverage_warnings": []}',
        '{"patches": [{"index": 0, "answer": 99}], "coverage_warnings": []}',
    ])
    with pytest.raises(QueryError):
        asyncio.run(
            gen_bad_ans.review_and_refine(
                display_name="高数.pdf",
                start_page=1,
                end_page=1,
                skeleton=_make_skeleton(1),
                questions=questions,
                pages=pages,
                skip_uncovered_warning=True,
            )
        )
    assert gen_bad_ans.calls == 2

    # 3. 两空填空题补丁只给 1 个空 -> 同样触发重试并拒入库
    fill_question = {
        "sort_order": 1,
        "kc_id": "kc_1",
        "q_type": "fill",
        "stem": "极限 ____ 与 ____",
        "options": [],
        "answer": ["1", "2"],
        "explanation": "解析",
        "pitfall": "",
        "cognitive": "understand",
        "difficulty": "basic",
        "points": 5,
        "source_pages": [1],
    }
    gen_bad_fill = _StubGenerator([
        '{"patches": [{"index": 0, "answer": ["1"]}], "coverage_warnings": []}',
        '{"patches": [{"index": 0, "answer": ["1"]}], "coverage_warnings": []}',
    ])
    with pytest.raises(QueryError):
        asyncio.run(
            gen_bad_fill.review_and_refine(
                display_name="高数.pdf",
                start_page=1,
                end_page=1,
                skeleton=_make_skeleton(1),
                questions=[fill_question],
                pages=pages,
                skip_uncovered_warning=True,
            )
        )
    assert gen_bad_fill.calls == 2

    # 4. 混合格式填空补丁 [["1"], "20"] 经规范化后与判分器一致，不会把 "20" 拆成 ["2", "0"]
    from app.materials.exampass_adapter import grade_objective_question

    gen_mixed_fill = _StubGenerator([
        '{"patches": [{"index": 0, "answer": [["1"], "20"]}], "coverage_warnings": []}',
    ])
    _, patched_fill = asyncio.run(
        gen_mixed_fill.review_and_refine(
            display_name="高数.pdf",
            start_page=1,
            end_page=1,
            skeleton=_make_skeleton(1),
            questions=[fill_question],
            pages=pages,
            skip_uncovered_warning=True,
        )
    )
    assert patched_fill[0]["answer"] == [["1"], ["20"]]
    _, ok_correct, ok_score, _ = grade_objective_question(
        q_type="fill",
        stem=fill_question["stem"],
        options=[],
        correct_answer=patched_fill[0]["answer"],
        user_answer=["1", "20"],
        max_points=5.0,
    )
    assert ok_correct is True and ok_score == 5.0
    _, bad_correct, bad_score, _ = grade_objective_question(
        q_type="fill",
        stem=fill_question["stem"],
        options=[],
        correct_answer=patched_fill[0]["answer"],
        user_answer=["1", "2"],
        max_points=5.0,
    )
    assert bad_correct is False and bad_score < 5.0

    # 5. 单空题扁平列表 ["汽化", "气化"] 表示同一空多个可接受答案，绝不截断
    single_fill = {
        **fill_question,
        "stem": "液态变为气态的过程称为 ____。",
        "answer": ["汽化"],
    }
    gen_single_multi = _StubGenerator([
        '{"patches": [{"index": 0, "answer": ["汽化", "气化"]}], "coverage_warnings": []}',
    ])
    _, patched_single = asyncio.run(
        gen_single_multi.review_and_refine(
            display_name="高数.pdf",
            start_page=1,
            end_page=1,
            skeleton=_make_skeleton(1),
            questions=[single_fill],
            pages=pages,
            skip_uncovered_warning=True,
        )
    )
    assert patched_single[0]["answer"] == [["汽化", "气化"]]
    _, ok_alt, alt_score, _ = grade_objective_question(
        q_type="fill",
        stem=single_fill["stem"],
        options=[],
        correct_answer=patched_single[0]["answer"],
        user_answer=["气化"],
        max_points=5.0,
    )
    assert ok_alt is True and alt_score == 5.0


def test_resume_artifact_id_rejects_mismatched_rule_version(tmp_path: Path) -> None:
    repo, mat_id, _owner_id = _seed_material(tmp_path)
    acq = repo.acquire_artifact_generation(
        material_id=mat_id,
        file_sha256="sha-r014-1",
        start_page=1,
        end_page=2,
        rule_version="exampass-v5:partial:1-2",
        coverage=None,
        course_hint="高等数学",
        default_title="高数第一章",
        outputs=("quiz",),
        conversation_id=None,
    )
    assert acq.generation_token is not None
    repo.fail_artifact_generation(
        artifact_id=acq.artifact_id,
        generation_token=acq.generation_token,
        failed_step="quiz",
        error_code="ERR",
        error_message="中断",
    )
    from app.config import MaterialConfigState

    service = MaterialService(
        repository=repo,
        config=MaterialConfigState(),
        materials_root=tmp_path / "materials",
        exampass_generator_factory=lambda: object(),  # type: ignore[arg-type, return-value]
    )
    with pytest.raises(MaterialConflictError):
        asyncio.run(
            service.generate_or_get_artifact(
                mat_id,
                start_page=1,
                end_page=2,
                outputs=["quiz"],
                coverage_mode="recognize",
                conversation_id=None,
                resume_artifact_id=acq.artifact_id,
            )
        )


def test_resume_artifact_id_locks_target_in_repo_even_when_other_ready_exists(tmp_path: Path) -> None:
    repo, mat_id, _owner_id = _seed_material(tmp_path)
    # 先有一份同版本、同页段、不同 course_hint 的 ready 成果
    other_id, _ = repo.upsert_ready_artifact(
        material_id=mat_id,
        file_sha256="sha-r014-1",
        start_page=1,
        end_page=2,
        rule_version="exampass-v5:same",
        course_hint="高数A",
        title="高数A",
        is_sample=False,
        skeleton=_make_skeleton(2),
        notes_html="<h2>高数A笔记</h2>",
        graph_tree={"label": "高数A", "children": []},
        coverage_warnings=[],
        questions=[_sample_question("kc_1", 1)],
    )
    # 再有一份部分失败的待补齐成果
    acq_fail = repo.acquire_artifact_generation(
        material_id=mat_id,
        file_sha256="sha-r014-1",
        start_page=1,
        end_page=2,
        rule_version="exampass-v5:same",
        coverage=None,
        course_hint="高数B",
        default_title="高数B",
        outputs=("quiz",),
        conversation_id=None,
    )
    assert acq_fail.artifact_id != other_id
    assert acq_fail.generation_token is not None
    repo.fail_artifact_generation(
        artifact_id=acq_fail.artifact_id,
        generation_token=acq_fail.generation_token,
        failed_step="quiz",
        error_code="ERR",
        error_message="中断",
    )
    # 指定 resume_artifact_id 续跑（即使传了别的 course_hint），必须严格锁定 acq_fail.artifact_id
    acq_resumed = repo.acquire_artifact_generation(
        material_id=mat_id,
        file_sha256="sha-r014-1",
        start_page=1,
        end_page=2,
        rule_version="exampass-v5:same",
        coverage=None,
        course_hint="高数A",
        default_title="高数B",
        outputs=("quiz",),
        conversation_id=None,
        resume_artifact_id=acq_fail.artifact_id,
    )
    assert acq_resumed.artifact_id == acq_fail.artifact_id
    assert acq_resumed.reused is False
    assert acq_resumed.generation_token is not None

    # 若另一份相容成果正在生成（generating），对原失败成果续跑必须报冲突而不是返回别的成果 ID
    repo.fail_artifact_generation(
        artifact_id=acq_fail.artifact_id,
        generation_token=acq_resumed.generation_token,
        failed_step="quiz",
        error_code="ERR",
        error_message="再次中断",
    )
    # 构造一份与原成果 course_hint="高数B" 课程完全相容（course_hint=""）但 ID 不同的进行中成果
    acq_other_running = repo.acquire_artifact_generation(
        material_id=mat_id,
        file_sha256="sha-r014-1",
        start_page=1,
        end_page=2,
        rule_version="exampass-v5:same",
        coverage=None,
        course_hint="",
        default_title="通用版本",
        outputs=("quiz",),
        conversation_id=None,
    )
    assert acq_other_running.artifact_id != acq_fail.artifact_id
    assert acq_other_running.generation_token is not None
    with pytest.raises(MaterialConflictError):
        repo.acquire_artifact_generation(
            material_id=mat_id,
            file_sha256="sha-r014-1",
            start_page=1,
            end_page=2,
            rule_version="exampass-v5:same",
            coverage=None,
            course_hint="高数B",
            default_title="高数B",
            outputs=("quiz",),
            conversation_id=None,
            resume_artifact_id=acq_fail.artifact_id,
        )
