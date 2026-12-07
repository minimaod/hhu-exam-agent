"""F008：调度协议的基础数据类型。

单独抽出 ``ActionPlan``，是为了让“工具契约模块”（tools）和“有界循环模块”
（graph）都能引用它而不形成循环导入：

    protocol  ←  tools  ←  graph

``ActionPlan`` 是内部规范化动作，字段与 F006 的恢复检查点保持兼容；新增的
``tool_call_id`` / ``tool`` 只用于原生工具协议关联和日志，不参与去重判断。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

ActionType = Literal[
    "introduce",
    "query_papers",
    "explain_problem",
    "followup_problem",
    "generate_exercise",
    "evaluate_exercise",
    "reveal_solution",
    "record_mistake",
    "record_feedback",
    "search_questions",
    "list_paper_questions",
    "select_question",
    "view_question_answer",
    "clarify_or_reply",
    "review_memory",
    "correct_memory",
    "delete_memory",
    # F010 B：只读工作区工具，不改业务状态。
    "view_workspace",
    "view_question_detail",
    "list_shown_questions",
    "view_learning_summary",
    # F019 第三阶段：会话内个人资料查询与按需生成。
    "list_conversation_materials",
    "generate_material_artifact",
    "solve_uploaded_exam",
    # R008 B：个人讲义缓存只读检索与精读。
    "search_material_pages",
    "read_material_pages",
    # R009 A/B：课程考情画像、冲刺计划提案与换题独立验证。
    "get_course_exam_profile",
    "propose_study_plan",
    "start_verification_question",
]

ActionStatus = Literal["success", "failed", "clarification"]


class ActionPlan(BaseModel):
    """一个待执行的业务动作。

    - ``action``/``parameters`` 是 F006 以来稳定的内部契约，恢复检查点按此保存；
    - ``tool_call_id`` 只在原生工具协议里把结果回传给模型，不作为幂等键；
    - ``tool`` 保存模型实际请求的工具名，便于日志和失败诊断。
    """

    model_config = ConfigDict(extra="forbid")

    action: ActionType
    parameters: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(default="", max_length=200)
    tool_call_id: str | None = None
    tool: str | None = None