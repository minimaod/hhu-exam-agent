"""试卷查询与下载接口。

接口层只做两件事：把外部参数规范成业务参数、把服务结果交给 FastAPI 输出。
目录故障（503）、试卷不可用（404）由 app/main.py 的异常处理器统一映射，
非法 exam_type 属于参数错误，在这里直接返回 422。
"""

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.analytics.service import enqueue_server_event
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


class _TrackedPaperFileResponse(FileResponse):
    """在 FileResponse 真实发出成功响应头后再记账，排除 416/失败、5 字节探活与非首段 Range。"""

    def __init__(
        self,
        *args: Any,
        on_confirmed_download: Callable[[], None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._on_confirmed_download = on_confirmed_download

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        callback = self._on_confirmed_download
        if callback is None:
            await super().__call__(scope, receive, send)
            return

        async def tracked_send(message: Any) -> None:
            if message.get("type") == "http.response.start":
                status = int(message.get("status") or 0)
                if status == 200:
                    callback()
                elif status == 206:
                    raw_headers = message.get("headers") or ()
                    content_range = ""
                    for k, v in raw_headers:
                        if k.lower() == b"content-range":
                            content_range = v.decode("latin-1", errors="ignore").strip().lower()
                            break
                    # 仅对从 0 字节开始且非 5 字节探活（bytes 0-4/...）的首段 206 计数
                    if content_range.startswith("bytes 0-") and not content_range.startswith("bytes 0-4/"):
                        callback()
            await send(message)

        await super().__call__(scope, receive, tracked_send)


@router.get(
    "/papers/{paper_id}/download",
    response_class=FileResponse,
    summary="下载原始试卷 PDF",
)
def download_paper(
    paper_id: str,
    request: Request,
    service: Annotated[PaperService, Depends(get_paper_service)],
    disposition: Annotated[
        str | None,
        Query(description="attachment（默认下载）或 inline（内联预览）"),
    ] = None,
) -> FileResponse:
    """按已登记的 ID 返回原始 PDF，默认作为附件下载，支持内联预览。"""

    mode = normalize_disposition(disposition)
    target = service.get_download(paper_id)
    store = getattr(request.app.state, "conversation_store", None)
    db_path = getattr(store, "db_path", None)
    store_ok = db_path is not None and getattr(store, "error", None) is None
    raw_range = (request.headers.get("range") or "").strip().lower()
    is_probe = raw_range == "bytes=0-4"
    visitor_id = request.headers.get("x-hhu-visitor-id") or request.cookies.get("hhu_vid")
    user_agent = request.headers.get("user-agent")

    def _record() -> None:
        if store_ok and not is_probe:
            enqueue_server_event(
                Path(db_path),
                event="paper_download",
                visitor_id=visitor_id,
                user_agent=user_agent,
                course=target.record.course,
                paper_id=target.record.id,
                mode=mode,
            )

    headers = {"X-Content-Type-Options": "nosniff"}
    if mode == "inline":
        headers["X-Frame-Options"] = "SAMEORIGIN"
    return _TrackedPaperFileResponse(
        path=target.path,
        media_type="application/pdf",
        filename=target.filename,
        content_disposition_type=mode,
        headers=headers,
        on_confirmed_download=_record if (store_ok and not is_probe) else None,
    )
