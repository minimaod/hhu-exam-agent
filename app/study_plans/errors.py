"""R009：冲刺计划领域异常。"""

from __future__ import annotations


class StudyPlanError(Exception):
    """冲刺计划基础异常。"""


class StudyPlanNotFoundError(StudyPlanError):
    """计划或单元不存在（或不属于当前账号）。"""


class StudyPlanConflictError(StudyPlanError):
    """计划版本冲突或同课活跃计划冲突。"""


class StudyPlanInvalidError(StudyPlanError):
    """计划参数或状态流转不合法。"""


class StudyPlanStorageError(StudyPlanError):
    """冲刺计划底层存储不可用。"""
