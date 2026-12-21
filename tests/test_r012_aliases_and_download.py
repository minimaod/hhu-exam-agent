"""R012 后端契约与回归测试：扩展试卷别名、查卷后缀容错、内联预览下载与额度升级。"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import (
    DEFAULT_MODEL_DAILY_LIMIT,
    DEFAULT_SITE_DAILY_LIMIT,
    DEFAULT_STANDARD_MODEL_DAILY_LIMIT,
    UsageConfigState,
    load_usage_config_state,
)
from app.main import app
from app.papers.courses import detect_course, normalize_course, parse_paper_query
from tests.support import sample_record, write_catalog


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # 线上真实高频搜空词
        ("大英", "大学英语"),
        ("大英1", "大学英语"),
        ("大英Ⅱ", "大学英语"),
        ("大一英语", "大学英语"),
        ("大一上英语", "大学英语"),
        ("大学英语Ⅰ", "大学英语"),
        ("大学英语Ⅱ", "大学英语"),
        ("高数B", "高等数学"),
        ("高数b", "高等数学"),
        ("高数Ｂ", "高等数学"),
        ("高数BⅡ", "高等数学"),
        ("高数B2", "高等数学"),
        ("高数E", "高等数学"),
        ("高数e", "高等数学"),
        ("高等数学E", "高等数学"),
        ("微积分", "高等数学"),
        ("高数（上册）", "高等数学"),
        ("高等数学（下册）", "高等数学"),
        # 罗马数字与全角字符归一
        ("大学物理Ⅰ", "大学物理"),
        ("大学物理Ⅱ", "大学物理"),
        ("大学物理BⅠ", "大学物理"),
        ("大物2", "大学物理"),
        ("普物", "大学物理"),
        ("Ｃ语言", "C语言程序设计"),
        ("PY", "Python语言程序设计"),
        ("py", "Python语言程序设计"),
        ("Ｐｙｔｈｏｎ编程", "Python语言程序设计"),
        # 其余馆藏课程扩展别名
        ("概率论B", "概率论与数理统计"),
        ("工科概率论", "概率论与数理统计"),
        ("概率论与数理统计（Ａ，Ｂ）", "概率论与数理统计"),
        ("几代", "几何与线性代数"),
        ("线代2", "几何与线性代数"),
        ("复变与积分变换", "复变函数与积分变换"),
        ("离散数学A", "离散数学"),
        ("近现代史纲要", "中国近现代史纲要"),
        ("思法", "思想道德与法治"),
        ("马克思", "马克思主义基本原理"),
        ("河海转专业", "转专业"),
    ],
)
def test_r012_normalize_course_extended_aliases(raw: str, expected: str) -> None:
    assert normalize_course(raw) == expected


@pytest.mark.parametrize(
    "unknown",
    [
        "工程制图",
        "制图",
        "画法几何",
        "法理学",
        "化学",
        "大学化学",
        "操作系统",
        "几何与高等代数",
        "土力学",
        "自控",
        "给排水",
        "数字地形测量学",
        "高数期末",
        "大英真题",
    ],
)
def test_r012_normalize_course_keeps_exact_boundary(unknown: str) -> None:
    """normalize_course 保持精确查表，不剥离修饰词，也不把未入库课程错配给已有课程。"""

    result = normalize_course(unknown)
    assert result not in {
        "高等数学",
        "大学英语",
        "几何与线性代数",
        "概率论与数理统计",
        "大学物理",
        "Python语言程序设计",
    }


def test_r012_detect_course_avoids_ascii_short_alias_false_positives() -> None:
    assert detect_course("我要复习大英") == "大学英语"
    assert detect_course("高数b往年期末试卷") == "高等数学"
    assert detect_course("大学物理Ⅱ怎么复习") == "大学物理"
    # PY 和 C 禁止在自由文本做无边界子串匹配
    assert detect_course("numpy 和 copy 与 type 的区别") is None
    assert detect_course("happy birthday") is None
    assert detect_course("abc 怎么算") is None


@pytest.mark.parametrize(
    ("course", "exam_type", "expected_course", "expected_exam_type"),
    [
        ("高数期末", None, "高等数学", "final"),
        ("高数b往年期末试卷", None, "高等数学", "final"),
        ("大英真题", None, "大学英语", None),
        ("大英期中卷", None, "大学英语", "midterm"),
        ("线代期末复习资料", None, "几何与线性代数", "final"),
        ("高数期中期末", None, "高等数学", None),
        # 显式 exam_type 优先，不被后缀覆盖
        ("高数期末", "midterm", "高等数学", "midterm"),
        # 精确别名直接命中，不破坏“转专业考试”
        ("转专业考试", None, "转专业", None),
        # 未入库课程带后缀依然不匹配
        ("工程制图期末试卷", None, "工程制图期末试卷", None),
        ("大学化学真题", None, "大学化学真题", None),
    ],
)
def test_r012_parse_paper_query_suffix_handling(
    course: str,
    exam_type: str | None,
    expected_course: str,
    expected_exam_type: str | None,
) -> None:
    resolved_course, resolved_type = parse_paper_query(course, exam_type)  # type: ignore[arg-type]
    assert resolved_course == expected_course
    assert resolved_type == expected_exam_type


def test_r012_papers_api_aliases_and_suffix_filtering(real_client: TestClient) -> None:
    assert real_client.get("/api/papers", params={"course": "大英"}).json()["total"] == 5
    assert real_client.get("/api/papers", params={"course": "高数B"}).json()["total"] == 14
    assert real_client.get("/api/papers", params={"course": "高数e"}).json()["total"] == 14
    assert real_client.get("/api/papers", params={"course": "大学物理Ⅰ"}).json()["total"] == 13
    assert real_client.get("/api/papers", params={"course": "py"}).json()["total"] == 20

    # 高数期末自动收敛为期末卷，不混入期中卷
    math_final = real_client.get("/api/papers", params={"course": "高数期末"}).json()
    explicit_math_final = real_client.get(
        "/api/papers", params={"course": "高数", "exam_type": "final"}
    ).json()
    assert math_final["total"] == explicit_math_final["total"]
    assert math_final["total"] > 0
    assert all(item["exam_type"] == "final" for item in math_final["items"])

    # 未入库课程及带后缀写法均返回 0 份
    for missing in ("工程制图", "工程制图期末试卷", "法理学", "大学化学", "操作系统", "几何与高等代数"):
        payload = real_client.get("/api/papers", params={"course": missing}).json()
        assert payload == {"items": [], "total": 0}, missing


def test_r012_download_inline_disposition_headers_and_range(
    sample_root: Path, make_client
) -> None:
    pdf_bytes = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
    pdf_path = sample_root / "高数试卷" / "高数期末原卷.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(pdf_bytes)
    write_catalog(
        sample_root,
        [sample_record("math-sample", "final", "2025-01-16", "高数期末原卷.pdf")],
    )
    client = make_client(sample_root)

    # 缺省仍为 attachment + nosniff
    default_resp = client.get("/api/papers/math-sample/download")
    assert default_resp.status_code == 200
    assert default_resp.headers["content-disposition"].startswith("attachment")
    assert default_resp.headers["x-content-type-options"] == "nosniff"
    assert default_resp.content == pdf_bytes

    # inline 预览返回 inline + nosniff + SAMEORIGIN，保留中文原文件名
    inline_resp = client.get("/api/papers/math-sample/download", params={"disposition": "inline"})
    assert inline_resp.status_code == 200
    assert inline_resp.headers["content-disposition"].startswith("inline")
    assert "filename*=utf-8''" in inline_resp.headers["content-disposition"]
    assert inline_resp.headers["x-content-type-options"] == "nosniff"
    assert inline_resp.headers["x-frame-options"] == "SAMEORIGIN"
    assert inline_resp.content == pdf_bytes

    # Range 首字节轻量探活返回 206
    range_resp = client.get(
        "/api/papers/math-sample/download",
        params={"disposition": "inline"},
        headers={"Range": "bytes=0-0"},
    )
    assert range_resp.status_code == 206
    assert range_resp.content == b"%"

    # 非法 disposition 返回 422
    invalid_resp = client.get("/api/papers/math-sample/download", params={"disposition": "script"})
    assert invalid_resp.status_code == 422
    assert "attachment" in invalid_resp.json()["detail"]


def test_r012_empty_pdf_returns_404_for_both_attachment_and_inline(
    sample_root: Path, make_client
) -> None:
    empty_pdf = sample_root / "高数试卷" / "空卷.pdf"
    empty_pdf.parent.mkdir(parents=True, exist_ok=True)
    empty_pdf.write_bytes(b"")
    write_catalog(
        sample_root,
        [sample_record("empty-sample", "final", "2025-01-16", "空卷.pdf")],
    )
    client = make_client(sample_root)

    for params in ({}, {"disposition": "inline"}):
        resp = client.get("/api/papers/empty-sample/download", params=params)
        assert resp.status_code == 404
        assert "空" in resp.json()["detail"]


def test_r012_quota_defaults_and_auth_options_limit(
    monkeypatch: pytest.MonkeyPatch,
    anon_client: TestClient,
    tmp_path: Path,
) -> None:
    assert DEFAULT_STANDARD_MODEL_DAILY_LIMIT == 50
    assert DEFAULT_MODEL_DAILY_LIMIT == 50
    assert DEFAULT_SITE_DAILY_LIMIT == 1000

    for key in (
        "HHU_MODEL_DAILY_LIMIT",
        "HHU_SITE_DAILY_LIMIT",
        "HHU_STANDARD_MODEL_DAILY_LIMIT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr("app.config.ENV_FILE", tmp_path / "missing.env")
    cfg = load_usage_config_state()
    assert cfg.error is None
    assert cfg.model_requests == 50
    assert cfg.standard_model_requests == 50
    assert cfg.site_requests == 1000

    # /api/auth/options 透传公开体验额度，且配置故障时不阻断返回
    original_usage_config = app.state.usage_config
    try:
        app.state.usage_config = UsageConfigState(standard_model_requests=50)
        ok_resp = anon_client.get("/api/auth/options")
        assert ok_resp.status_code == 200
        assert ok_resp.json()["standard_daily_limit"] == 50

        app.state.usage_config = UsageConfigState(error="用量配置无效")
        broken_resp = anon_client.get("/api/auth/options")
        assert broken_resp.status_code == 200
        assert broken_resp.json()["standard_daily_limit"] is None
    finally:
        app.state.usage_config = original_usage_config


def test_r012_create_conversation_idempotent_by_owner_and_rejects_other_owner(
    study_db_path: Path,
) -> None:
    import uuid
    from fastapi.testclient import TestClient as FastAPITestClient
    from tests.f012_support import TEST_CSRF_HEADERS, create_invite, register

    client_key = str(uuid.uuid4())
    app.dependency_overrides.clear()
    with FastAPITestClient(app) as client_a, FastAPITestClient(app) as client_b:
        register(client_a, "r012_user_a", invite_code=create_invite(study_db_path))
        register(client_b, "r012_user_b", invite_code=create_invite(study_db_path))

        # 账号 A 用同一 client_conversation_id 重复提交（模拟响应丢包/刷新重试）只建 1 条会话
        first = client_a.post(
            "/api/conversations",
            headers=TEST_CSRF_HEADERS,
            json={"client_conversation_id": client_key},
        )
        second = client_a.post(
            "/api/conversations",
            headers=TEST_CSRF_HEADERS,
            json={"client_conversation_id": client_key},
        )
        assert first.status_code == 201
        assert second.status_code == 201
        assert first.json()["id"] == client_key
        assert second.json()["id"] == client_key
        assert client_a.get("/api/conversations").json()["total"] == 1

        # 账号 B 传相同 ID 被 409 拒绝，绝不越权复用或泄露账号 A 的会话
        conflict = client_b.post(
            "/api/conversations",
            headers=TEST_CSRF_HEADERS,
            json={"client_conversation_id": client_key},
        )
        assert conflict.status_code == 409
        assert client_b.get("/api/conversations").json()["total"] == 0

        # 非法 UUID 返回 422；空对象仍可正常创建新会话
        invalid = client_a.post(
            "/api/conversations",
            headers=TEST_CSRF_HEADERS,
            json={"client_conversation_id": "not-a-uuid"},
        )
        assert invalid.status_code == 422
        fresh = client_a.post("/api/conversations", headers=TEST_CSRF_HEADERS, json={})
        assert fresh.status_code == 201
        assert fresh.json()["id"] != client_key


def test_r012_dynamic_query_respects_all_exam_types_and_syncs_inferred_type(
    study_db_path: Path,
) -> None:
    from types import SimpleNamespace
    from app.conversations.protocol import ActionPlan
    from app.conversations.repository import ConversationRepository
    from app.conversations.service import ConversationService
    from app.conversations.turn_types import _DynamicContext
    from app.papers.repository import PaperRepository
    from app.papers.service import DEFAULT_PAPERS_ROOT, PaperService

    papers_service = PaperService(PaperRepository(DEFAULT_PAPERS_ROOT))
    assert parse_paper_query("高数期末", None, infer_exam_type=False) == ("高等数学", None)
    assert papers_service.list_papers(course="高数期末", exam_type=None, infer_exam_type=False).total == 14

    repo = ConversationRepository(study_db_path)
    repo.initialize()
    svc = ConversationService(
        repository=repo,
        make_query=lambda: None,  # type: ignore[arg-type]
        query_error=None,
        papers=papers_service,
    )
    prepared = SimpleNamespace(
        conversation_id="conv-1",
        request_id="req-1",
        input=SimpleNamespace(text="给我全部高数试卷"),
    )

    # all_exam_types=True 时，即便 course 带“期末”尾词，也不得覆盖“全部类型”
    ctx_all = _DynamicContext(conversation_id="conv-1")
    outcome_all = svc._dynamic_query(
        prepared,  # type: ignore[arg-type]
        ActionPlan(action="query_papers", parameters={"course": "高数期末", "all_exam_types": True}),
        ctx_all,
        lambda _stage, _msg: None,
    )
    assert outcome_all.status == "success"
    assert ctx_all.result is not None
    assert ctx_all.result.total == 14
    assert ctx_all.result.filters.exam_type is None
    assert outcome_all.details["exam_type"] is None

    # 未传 all_exam_types 且未传 exam_type 时，课程尾词推断出的 final 同步用于目录筛选与结果 filters
    ctx_final = _DynamicContext(conversation_id="conv-1")
    outcome_final = svc._dynamic_query(
        prepared,  # type: ignore[arg-type]
        ActionPlan(action="query_papers", parameters={"course": "高数期末"}),
        ctx_final,
        lambda _stage, _msg: None,
    )
    assert outcome_final.status == "success"
    assert ctx_final.result is not None
    assert ctx_final.result.total == 7
    assert ctx_final.result.filters.exam_type == "final"
    assert outcome_final.details["exam_type"] == "final"
    assert all(item.exam_type == "final" for item in ctx_final.result.items)


def test_r012_introduce_unlisted_course_guides_ppt_pdf_upload(
    study_db_path: Path,
) -> None:
    import asyncio
    from types import SimpleNamespace
    from app.conversations.protocol import ActionPlan
    from app.conversations.repository import ConversationRepository
    from app.conversations.service import ConversationService
    from app.conversations.turn_types import _DynamicContext
    from app.papers.repository import PaperRepository
    from app.papers.service import DEFAULT_PAPERS_ROOT, PaperService

    papers_service = PaperService(PaperRepository(DEFAULT_PAPERS_ROOT))
    repo = ConversationRepository(study_db_path)
    repo.initialize()
    svc = ConversationService(
        repository=repo,
        make_query=lambda: None,  # type: ignore[arg-type]
        query_error=None,
        papers=papers_service,
    )
    prepared = SimpleNamespace(
        conversation_id="conv-1",
        request_id="req-1",
        input=SimpleNamespace(text="我要复习工程制图"),
    )

    # 无真题且无馆藏原卷科目：主动引导把老师 PPT 导出为 PDF 上传生成笔记与测试题
    ctx_unlisted = _DynamicContext(conversation_id="conv-1")
    outcome_unlisted = asyncio.run(
        svc._run_dynamic_action(
            prepared,  # type: ignore[arg-type]
            ActionPlan(action="introduce", parameters={"course": "工程制图"}),
            {"confirmed_course": "工程制图"},
            ctx_unlisted,
            lambda _stage, _msg: None,
        )
    )
    assert outcome_unlisted.status == "success"
    assert outcome_unlisted.details["paper_count"] == 0
    assert "PPT 导出为 PDF" in outcome_unlisted.message
    assert "当前会话" in outcome_unlisted.message
    assert "生成章节笔记" in outcome_unlisted.message
    assert "生成章节测试" in outcome_unlisted.message
    assert "模拟测试题" in outcome_unlisted.message

    # 有馆藏原卷的高数不附无原卷上传引导
    ctx_listed = _DynamicContext(conversation_id="conv-1")
    outcome_listed = asyncio.run(
        svc._run_dynamic_action(
            prepared,  # type: ignore[arg-type]
            ActionPlan(action="introduce", parameters={"course": "高等数学"}),
            {"confirmed_course": "高等数学"},
            ctx_listed,
            lambda _stage, _msg: None,
        )
    )
    assert outcome_listed.status == "success"
    assert outcome_listed.details["paper_count"] == 14
    assert "PPT 导出为 PDF" not in outcome_listed.message


def test_r012_question_bank_courses_endpoint_public_and_fault_tolerant(
    anon_client: TestClient,
) -> None:
    from types import SimpleNamespace

    class _FakeRuntime:
        ready = True
        build_id = "r012-fake-build"

        def capability(self, course: str):
            mapping = {
                "高等数学": ("ready", 80),
                "Python语言程序设计": ("ready", 1152),
                "大学英语": ("catalog_only", 0),
            }
            status, approved = mapping.get(course, ("catalog_only", 0))
            return SimpleNamespace(status=status, approved=approved)

    class _BrokenRuntime:
        ready = True
        build_id = "r012-broken-build"

        def capability(self, course: str):
            raise RuntimeError("boom")

    original = getattr(app.state, "question_runtime", None)
    try:
        app.state.question_runtime = _FakeRuntime()
        ok = anon_client.get("/api/papers/question-bank")
        assert ok.status_code == 200
        assert ok.json() == {
            "courses": {"Python语言程序设计": 1152, "高等数学": 80},
            "degraded": False,
        }

        # 题库未初始化或异常时安全降级返回空表且显式标记 degraded=True，绝不返回 500
        app.state.question_runtime = None
        empty = anon_client.get("/api/papers/question-bank")
        assert empty.status_code == 200
        assert empty.json() == {"courses": {}, "degraded": True}

        app.state.question_runtime = _BrokenRuntime()
        degraded = anon_client.get("/api/papers/question-bank")
        assert degraded.status_code == 200
        assert degraded.json() == {"courses": {}, "degraded": True}

        # 某门课临时返回 status="error" 时返回已有课程且标记 degraded=True，不得写缓存；恢复后返回 degraded=False
        class _FlakyRuntime:
            ready = True
            build_id = "r012-flaky-build"

            def __init__(self) -> None:
                self.failed_once = False

            def capability(self, course: str):
                if course == "高等数学" and not self.failed_once:
                    self.failed_once = True
                    return SimpleNamespace(status="error", approved=0)
                if course == "高等数学":
                    return SimpleNamespace(status="ready", approved=80)
                if course == "大学物理":
                    return SimpleNamespace(status="ready", approved=182)
                return SimpleNamespace(status="catalog_only", approved=0)

        flaky = _FlakyRuntime()
        app.state.question_runtime = flaky
        first = anon_client.get("/api/papers/question-bank")
        assert first.status_code == 200
        assert first.json() == {"courses": {"大学物理": 182}, "degraded": True}
        recovered = anon_client.get("/api/papers/question-bank")
        assert recovered.status_code == 200
        assert recovered.json() == {
            "courses": {"大学物理": 182, "高等数学": 80},
            "degraded": False,
        }
    finally:
        app.state.question_runtime = original
