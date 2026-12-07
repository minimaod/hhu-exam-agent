"""R005：24 个原生工具的能力表与按状态动态裁剪策略。

职责边界：
- 集中登记全部 24 个工具的分组、可用条件与状态依赖；
- 每次调度决策前根据当前 ReviewState 与已执行观察动态计算可用工具集合；
- 保留发现已有资料、查找试卷、查题、纯概念答疑等常驻入口；
- 仅用于缩小模型可见的工具集并稳定前缀；服务端安全门禁（归属、答案门禁、写入授权）
  仍在执行层独立校验，绝不依赖工具可见性替代鉴权。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

ToolGroup = Literal[
    "core_entry",
    "question_bank",
    "tutoring_flow",
    "exercise_flow",
    "memory_flow",
    "material_flow",
    "study_plan_flow",
]


@dataclass(frozen=True)
class ToolCapability:
    name: str
    group: ToolGroup
    always_available: bool
    requires: str


# 覆盖现有全部 24 个工具，顺序与 app/conversations/tools.py 的 TOOL_SPECS 一致。
TOOL_CAPABILITIES: tuple[ToolCapability, ...] = (
    ToolCapability("confirm_course", "core_entry", True, "始终开放：确认复习科目并介绍能力"),
    ToolCapability("query_papers", "core_entry", True, "始终开放：查询本地真实历年试卷目录"),
    ToolCapability("search_questions", "question_bank", True, "始终开放：按条件检索已审核真题"),
    ToolCapability("list_paper_questions", "question_bank", True, "始终开放：按试卷和题型浏览整卷题目"),
    ToolCapability("select_question", "question_bank", False, "依赖本会话已有展示题或本轮查题/列题结果"),
    ToolCapability("explain_problem", "tutoring_flow", True, "始终开放：讲解新题、当前题或核对真题答案"),
    ToolCapability("answer_followup", "tutoring_flow", False, "依赖当前原题、练习、选中真题或个人资料上下文"),
    ToolCapability("generate_exercise", "exercise_flow", True, "始终开放：基于原题变式或按考点自主出题"),
    ToolCapability("evaluate_exercise", "exercise_flow", False, "依赖当前存在待作答/待补充的 AI 练习题"),
    ToolCapability("reveal_solution", "exercise_flow", False, "依赖当前存在活跃的 AI 练习题"),
    ToolCapability("show_question_answer", "question_bank", False, "依赖当前已选中真题或本会话已展示真题"),
    ToolCapability("save_mistake", "tutoring_flow", False, "依赖当前存在原题、已选真题、活跃练习或本轮刚查/讲题"),
    ToolCapability("record_feedback", "tutoring_flow", True, "始终开放：记录学生自述理解"),
    ToolCapability("ask_user", "core_entry", True, "始终开放：向学生澄清或确认"),
    ToolCapability("review_learning_memory", "memory_flow", True, "始终开放：查看学习记忆与复习建议"),
    ToolCapability("correct_learning_memory", "memory_flow", False, "依赖已有学习记忆上下文或本轮已查询记忆"),
    ToolCapability("delete_learning_memory", "memory_flow", False, "依赖已有学习记忆上下文或本轮已查询记忆"),
    ToolCapability("view_workspace", "core_entry", True, "始终开放：只读查看当前工作区"),
    ToolCapability("view_question_detail", "question_bank", False, "依赖本会话已有展示题或选中真题"),
    ToolCapability("list_shown_questions", "question_bank", False, "依赖本会话已有展示题或本轮查题/列题结果"),
    ToolCapability("view_learning_summary", "memory_flow", True, "始终开放：只读查看学习摘要"),
    ToolCapability("list_conversation_materials", "material_flow", True, "始终开放：发现当前会话已关联的个人 PDF 资料"),
    ToolCapability("generate_material_artifact", "material_flow", False, "依赖当前会话已关联 PDF 资料或本轮发现资料"),
    ToolCapability("solve_uploaded_exam", "material_flow", False, "依赖当前会话已关联 PDF 资料或本轮发现资料"),
    ToolCapability("search_material_pages", "material_flow", False, "依赖当前会话已关联 PDF 资料或本轮发现资料：只读检索已缓存页"),
    ToolCapability("read_material_pages", "material_flow", False, "依赖当前会话已关联 PDF 资料或本轮发现资料：只读精读最多 3 个缓存页"),
    ToolCapability("get_course_exam_profile", "study_plan_flow", True, "始终开放：只读查询课程真实考情画像"),
    ToolCapability("propose_study_plan", "study_plan_flow", True, "始终开放：仅在学生明确要求制定/调整/重排冲刺计划时生成待确认提案卡"),
    ToolCapability("start_verification_question", "study_plan_flow", True, "始终开放：在冲刺计划单元内纠偏后换一道不同题独立验证"),
)

CAPABILITIES_BY_NAME: dict[str, ToolCapability] = {
    cap.name: cap for cap in TOOL_CAPABILITIES
}

_WORKBENCH_ONLY = frozenset({
    "generate_material_artifact",
    "solve_uploaded_exam",
    "search_material_pages",
    "read_material_pages",
})
_WORKBENCH_TOOLS = frozenset(CAPABILITIES_BY_NAME)
_LEARNING_TOOLS = _WORKBENCH_TOOLS - _WORKBENCH_ONLY


def fixed_tool_names(*, has_material: bool) -> frozenset[str]:
    """固定档位使用现有工具定义，序列化仍按 TOOL_SPECS 顺序。"""

    return _WORKBENCH_TOOLS if has_material else _LEARNING_TOOLS


def _succeeded_actions(observations: list[dict[str, Any]] | None) -> set[str]:
    result: set[str] = set()
    for obs in observations or []:
        if obs.get("status") == "success":
            action = str(obs.get("action") or "")
            if action:
                result.add(action)
    return result


def _material_discovered(observations: list[dict[str, Any]] | None) -> bool:
    for obs in observations or []:
        if obs.get("action") == "list_conversation_materials" and obs.get("status") == "success":
            details = obs.get("details") or {}
            if int(details.get("count") or 0) > 0:
                return True
    return False


def available_tool_names(state: dict[str, Any]) -> frozenset[str]:
    """根据当前会话工作区与本轮观察动态计算开放给模型的工具集合。"""

    allowed: set[str] = {
        cap.name for cap in TOOL_CAPABILITIES if cap.always_available
    }
    observations = state.get("observations") or []
    succeeded = _succeeded_actions(observations)

    workspace_text = str(state.get("workspace_text") or "")
    question_context = str(state.get("question_context") or "")
    memory_context = str(state.get("memory_context") or "")
    material_context = str(state.get("material_context") or "")

    has_problem = bool(state.get("active_problem_text")) or ("explain_problem" in succeeded)
    has_exercise = bool(state.get("active_exercise_statement")) or bool(
        state.get("active_exercise_status")
    ) or ("generate_exercise" in succeeded)
    has_shown_questions = (
        ("Q1" in workspace_text)
        or ("已展示" in workspace_text)
        or ("当前选中" in question_context)
        or ("当前选中" in workspace_text)
        or ("search_questions" in succeeded)
        or ("list_paper_questions" in succeeded)
        or ("select_question" in succeeded)
        or ("view_workspace" in succeeded)
    )
    has_memory = (
        bool(memory_context.strip())
        or ("review_memory" in succeeded)
        or ("view_learning_summary" in succeeded)
    )
    has_material = bool(material_context.strip()) or _material_discovered(observations)

    if has_shown_questions:
        allowed.update(
            {
                "select_question",
                "show_question_answer",
                "view_question_detail",
                "list_shown_questions",
            }
        )
    if has_exercise:
        allowed.update({"evaluate_exercise", "reveal_solution"})
    if has_problem or has_exercise or has_shown_questions or has_material:
        allowed.add("answer_followup")
    if has_problem or has_exercise or has_shown_questions:
        allowed.add("save_mistake")
    if has_memory:
        allowed.update({"correct_learning_memory", "delete_learning_memory"})
    if has_material:
        allowed.update({
            "generate_material_artifact",
            "solve_uploaded_exam",
            "search_material_pages",
            "read_material_pages",
        })

    return frozenset(allowed)


def tool_policy_summary() -> list[dict[str, Any]]:
    """导出能力表供诊断与评测脚本核对。"""

    return [
        {
            "name": cap.name,
            "group": cap.group,
            "always_available": cap.always_available,
            "requires": cap.requires,
        }
        for cap in TOOL_CAPABILITIES
    ]
