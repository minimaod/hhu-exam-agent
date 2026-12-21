"""试卷查询与下载接口。

接口层只做两件事：把外部参数规范成业务参数、把服务结果交给 FastAPI 输出。
目录故障（503）、试卷不可用（404）由 app/main.py 的异常处理器统一映射，
非法 exam_type 属于参数错误，在这里直接返回 422。
"""

import threading
from typing import Annotated, Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.papers.courses import ALIASES
from app.papers.models import ExamType, PaperListResponse
from app.papers.service import PaperService, get_paper_service

router = APIRouter(tags=["papers"])

VALID_EXAM_TYPES: frozenset[str] = frozenset({"midterm", "final", "other"})
VALID_DISPOSITIONS: frozenset[str] = frozenset({"attachment", "inline"})
DispositionMode = Literal["attachment", "inline"]

_CANONICAL_COURSES: tuple[str, ...] = tuple(sorted(set(ALIASES.values())))
_QB_CACHE_LOCK = threading.Lock()
_QB_CACHE_KEY: tuple[int, str | None] | None = None
_QB_CACHE_COURSES: dict[str, int] = {}


class QuestionBankCoursesResponse(BaseModel):
    """公开只读：当前进程内已审核就绪的真题库课程及题数。"""

    courses: dict[str, int]
    degraded: bool = False


def _read_question_bank_courses(request: Request) -> tuple[dict[str, int], bool]:
    """安全读取真题库已就绪课程及题数；题库未加载或部分故障时标记 degraded=True 且不缓存。"""

    global _QB_CACHE_KEY, _QB_CACHE_COURSES

    runtime = getattr(request.app.state, "question_runtime", None)
    if runtime is None or not getattr(runtime, "ready", False):
        return {}, True

    cache_key = (id(runtime), getattr(runtime, "build_id", None))
    with _QB_CACHE_LOCK:
        if _QB_CACHE_KEY == cache_key:
            return dict(_QB_CACHE_COURSES), False

    courses: dict[str, int] = {}
    had_error = False
    try:
        for course in _CANONICAL_COURSES:
            cap = runtime.capability(course)
            status = getattr(cap, "status", None)
            if status == "error":
                had_error = True
                continue
            approved = int(getattr(cap, "approved", 0) or 0)
            if status == "ready" and approved > 0:
                courses[course] = approved
    except Exception:
        return {}, True

    if not had_error:
        with _QB_CACHE_LOCK:
            _QB_CACHE_KEY = cache_key
            _QB_CACHE_COURSES = dict(courses)
    return courses, had_error


def normalize_disposition(raw: str | None) -> DispositionMode:
    """省略或空白默认为 attachment；其余只接受 attachment / inline，否则 422。"""

    if raw is None:
        return "attachment"

    text = raw.strip().lower()
    if not text:
        return "attachment"

    if text not in VALID_DISPOSITIONS:
        raise HTTPException(
            status_code=422,
            detail="disposition 只接受 attachment 或 inline；省略该参数默认为 attachment。",
        )

    return cast(DispositionMode, text)


def normalize_exam_type(raw: str | None) -> ExamType | None:
    """省略或空白表示“全部类型”；其余只接受 midterm / final / other，否则 422。"""

    if raw is None:
        return None

    text = raw.strip()
    if not text:
        return None

    if text not in VALID_EXAM_TYPES:
        raise HTTPException(
            status_code=422,
            detail="exam_type 只接受 midterm、final 或 other；省略该参数表示全部类型。",
        )

    return cast(ExamType, text)


@router.get("/papers", response_model=PaperListResponse, summary="查询已登记试卷")
def read_papers(
    service: Annotated[PaperService, Depends(get_paper_service)],
    course: Annotated[
        str | None,
        Query(description="课程名称或别名，例如 高数、高等数学、高等数学BⅠ"),
    ] = None,
    exam_type: Annotated[
        str | None,
        Query(description="midterm、final 或 other；省略或为空表示全部类型"),
    ] = None,
) -> PaperListResponse:
    """返回已登记试卷；没有命中时返回空列表，目录故障时返回 503。"""

    return service.list_papers(
        course=course,
        exam_type=normalize_exam_type(exam_type),
    )


@router.get(
    "/papers/question-bank",
    response_model=QuestionBankCoursesResponse,
    summary="查询已就绪真题库课程及题数",
)
def read_question_bank_courses(request: Request) -> QuestionBankCoursesResponse:
    """公开只读返回已审核真题库课程与题数，供试卷库精准引导体验刷真题。"""

    courses, degraded = _read_question_bank_courses(request)
    return QuestionBankCoursesResponse(courses=courses, degraded=degraded)


@router.get(
    "/papers/{paper_id}/download",
    response_class=FileResponse,
    summary="下载原始试卷 PDF",
)
def download_paper(
    paper_id: str,
    service: Annotated[PaperService, Depends(get_paper_service)],
    disposition: Annotated[
        str | None,
        Query(description="attachment（默认下载）或 inline（内联预览）"),
    ] = None,
) -> FileResponse:
    """按已登记的 ID 返回原始 PDF，默认作为附件下载，支持内联预览。"""

    mode = normalize_disposition(disposition)
    target = service.get_download(paper_id)
    headers = {"X-Content-Type-Options": "nosniff"}
    if mode == "inline":
        headers["X-Frame-Options"] = "SAMEORIGIN"
    return FileResponse(
        path=target.path,
        media_type="application/pdf",
        filename=target.filename,
        content_disposition_type=mode,
        headers=headers,
    )
