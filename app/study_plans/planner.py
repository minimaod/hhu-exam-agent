"""R009 A：确定性冲刺排期与可解释优先级计算。

排序与排期规则：
1. 相对日期按北京时间（UTC+8）换算为具体 YYYY-MM-DD；
2. 优先级顺序：
   - 第 1 档：学生明确指定的必复习项（must_cover）；
   - 第 2 档：有重复独立失误证据（独立作答 >= 2 道不同题存在错答/部分错误）的考点；
     零记录或单次计算失误不会被写成长期薄弱；
   - 第 3 档：已审核真题的出现卷数（其次题数）；
   - 第 4 档：仅目录或无真题样本时，按已授权关联讲义、有效学习记忆或自报重点生成；
3. 按可用总时间切分主计划与待补清单（deferred_items），预计分钟为排期估算。
"""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.study_plans.errors import StudyPlanInvalidError
from app.study_plans.models import (
    MAX_DAILY_MINUTES,
    CourseExamProfileView,
    ExistingActivePlanImpact,
    PlanDraftItem,
    StudyPlanProposal,
)

BEIJING_TZ = timezone(timedelta(hours=8))
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def beijing_today(now: datetime | None = None) -> date:
    current = now if now is not None else datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(BEIJING_TZ).date()


def resolve_target_date(
    *,
    target_date: str | None = None,
    days_until_exam: int | None = None,
    now: datetime | None = None,
) -> tuple[str, int]:
    """按北京时间解析目标考试日期，返回 (YYYY-MM-DD, days_remaining>=1)。"""

    today = beijing_today(now)
    if target_date is not None and target_date.strip():
        raw = target_date.strip()
        if not _DATE_RE.match(raw):
            raise StudyPlanInvalidError("目标日期格式应为 YYYY-MM-DD。")
        try:
            parsed = date.fromisoformat(raw)
        except ValueError as exc:
            raise StudyPlanInvalidError("目标日期无效，请检查年月日。") from exc
        if parsed < today:
            raise StudyPlanInvalidError(
                f"目标日期（{raw}）早于今天（{today.isoformat()}，北京时间），请重新指定。"
            )
        delta = (parsed - today).days
        return parsed.isoformat(), max(1, delta)

    if days_until_exam is not None:
        if days_until_exam < 0:
            raise StudyPlanInvalidError("距离考试的天数不能为负数。")
        parsed = today + timedelta(days=int(days_until_exam))
        return parsed.isoformat(), max(1, int(days_until_exam))

    raise StudyPlanInvalidError("请提供目标考试日期或距离考试的天数。")


def _normalize_kp_key(text: str) -> str:
    return re.sub(r"\s+", "", text.strip()).lower()


def _stable_item_key(kp_slug: str | None, knowledge_point: str) -> str:
    if kp_slug:
        return f"kp:{kp_slug}"
    digest = hashlib.sha1(_normalize_kp_key(knowledge_point).encode("utf-8")).hexdigest()[:10]
    return f"topic:{digest}"


def extract_repeated_error_points(memory_view: Any | None) -> dict[str, dict[str, Any]]:
    """从真实 F009 LearningMemoryView/MemoryEntryView 中统计“重复独立失误”的考点。

    严格遵循 F009 真实契约（app/memory/models.py）：
    - 仅统计有效（validity == 'ok' 且 excluded == False）且非自述（kind != 'selfreport'）的条目；
    - 独立作答判错依据：entry.verdict == 'wrong_independent' 或 entry.first_verdict == 'wrong_independent'
      或存在未排除的 MemoryAttemptView(verdict='wrong_independent')；
    - 同一来源题（source.question_id / source.exercise_id / entry_id）多次作答去重为 1 道独立题；
    - 必须至少 2 道不同题存在有效独立错答才计为重复失误；零记录或单次失误绝不标为长期薄弱。
    """

    if memory_view is None:
        return {}
    entries = getattr(memory_view, "entries", None) or []
    buckets: dict[str, dict[str, Any]] = {}

    for entry in entries:
        if getattr(entry, "excluded", False):
            continue
        validity = str(getattr(entry, "validity", "ok") or "ok")
        if validity != "ok":
            continue
        kind = str(getattr(entry, "kind", "") or "")
        if kind == "selfreport":
            continue

        verdict = str(getattr(entry, "verdict", "") or "")
        first_verdict = str(getattr(entry, "first_verdict", "") or "")
        attempts = list(getattr(entry, "attempts", None) or [])
        has_wrong_attempt = any(
            not getattr(att, "excluded", False)
            and str(getattr(att, "verdict", "") or "") == "wrong_independent"
            for att in attempts
        )
        has_independent_error = (
            verdict == "wrong_independent"
            or first_verdict == "wrong_independent"
            or has_wrong_attempt
        )
        if not has_independent_error:
            continue

        source = getattr(entry, "source", None)
        source_dict = source if isinstance(source, dict) else {}
        entry_id = str(getattr(entry, "entry_id", "") or "")
        dedup_key = str(
            source_dict.get("question_id")
            or source_dict.get("exercise_id")
            or source_dict.get("root_problem_id")
            or entry_id
        )
        if not dedup_key:
            continue

        kps = list(getattr(entry, "knowledge_points", None) or [])
        kp_slugs = list(getattr(entry, "knowledge_point_slugs", None) or [])
        for idx, kp in enumerate(kps):
            name = str(kp or "").strip()
            if not name:
                continue
            slug = str(kp_slugs[idx]).strip() if idx < len(kp_slugs) and kp_slugs[idx] else None
            norm = _normalize_kp_key(name)
            bucket = buckets.setdefault(
                norm,
                {"name": name, "slug": slug, "wrong_sources": set(), "entry_ids": []},
            )
            if slug and not bucket["slug"]:
                bucket["slug"] = slug
            bucket["wrong_sources"].add(dedup_key)
            if entry_id and entry_id not in bucket["entry_ids"]:
                bucket["entry_ids"].append(entry_id)

    repeated: dict[str, dict[str, Any]] = {}
    for norm, info in buckets.items():
        count = len(info["wrong_sources"])
        if count >= 2:
            repeated[norm] = {
                "name": info["name"],
                "slug": info["slug"],
                "independent_error_count": count,
                "entry_ids": info["entry_ids"][:5],
            }
    return repeated


def _estimate_unit_minutes(
    *,
    tier: str,
    paper_count: int = 0,
    error_count: int = 0,
) -> int:
    """排期估算（分钟），清晰可解释，不冒充精确耗时。"""

    if tier == "repeated_error":
        return 60 if error_count >= 3 else 45
    if tier == "must_cover":
        return 45
    if paper_count >= 5:
        return 45
    if paper_count >= 2:
        return 35
    return 30


def build_study_plan_proposal(
    *,
    course: str,
    exam_type: str | None,
    target_date: str,
    days_remaining: int,
    daily_minutes: int,
    exam_profile: CourseExamProfileView,
    must_cover: list[str] | None = None,
    memory_view: Any | None = None,
    material_topics: list[dict[str, Any]] | None = None,
    existing_active_plan: ExistingActivePlanImpact | None = None,
    selected_item_keys: list[str] | None = None,
) -> StudyPlanProposal:
    """按可解释优先级构建冲刺提案与待补清单。"""

    if type(daily_minutes) is not int or not 1 <= daily_minutes <= MAX_DAILY_MINUTES:
        raise StudyPlanInvalidError(f"每日学习时间请输入 1 到 {MAX_DAILY_MINUTES} 之间的整数分钟。")

    repeated_errors = extract_repeated_error_points(memory_view)
    profile_by_norm: dict[str, Any] = {}
    for kp in exam_profile.knowledge_points:
        profile_by_norm[_normalize_kp_key(kp.name)] = kp
        profile_by_norm[_normalize_kp_key(kp.slug)] = kp

    candidates: list[PlanDraftItem] = []
    seen_norms: set[str] = set()

    # 1. 学生明确指定的必复习项优先
    for raw_topic in must_cover or []:
        topic = str(raw_topic or "").strip()
        if not topic:
            continue
        norm = _normalize_kp_key(topic)
        if norm in seen_norms:
            continue
        seen_norms.add(norm)
        matched_kp = profile_by_norm.get(norm)
        err_info = repeated_errors.get(norm)
        reason_parts = ["学生指定的必复习重点"]
        evidence: dict[str, Any] = {"source": "must_cover"}
        if err_info:
            reason_parts.append(
                f"另有 {err_info['independent_error_count']} 道独立作答失误记录"
            )
            evidence["memory_entry_ids"] = err_info["entry_ids"]
            evidence["independent_error_count"] = err_info["independent_error_count"]
        if matched_kp:
            reason_parts.append(matched_kp.statement)
            evidence["kp_slug"] = matched_kp.slug
            evidence["paper_count"] = matched_kp.paper_count
            evidence["question_count"] = matched_kp.question_count
        candidates.append(
            PlanDraftItem(
                item_key=_stable_item_key(matched_kp.slug if matched_kp else None, matched_kp.name if matched_kp else topic),
                knowledge_point=matched_kp.name if matched_kp else topic,
                kp_slug=matched_kp.slug if matched_kp else None,
                estimated_minutes=_estimate_unit_minutes(
                    tier="must_cover",
                    paper_count=matched_kp.paper_count if matched_kp else 0,
                    error_count=err_info["independent_error_count"] if err_info else 0,
                ),
                priority_tier="must_cover",
                priority_reason="；".join(reason_parts),
                evidence=evidence,
            )
        )

    # 2. 有重复独立失误证据的考点
    sorted_errors = sorted(
        repeated_errors.items(),
        key=lambda pair: (
            -int(pair[1]["independent_error_count"]),
            -(profile_by_norm[pair[0]].paper_count if pair[0] in profile_by_norm else 0),
            pair[1]["name"],
        ),
    )
    for norm, err_info in sorted_errors:
        if norm in seen_norms:
            continue
        seen_norms.add(norm)
        matched_kp = profile_by_norm.get(norm)
        reason_parts = [
            f"有效学习记忆中有 {err_info['independent_error_count']} 道不同题的独立作答失误"
        ]
        evidence = {
            "source": "memory_repeated_error",
            "independent_error_count": err_info["independent_error_count"],
            "memory_entry_ids": err_info["entry_ids"],
        }
        if matched_kp:
            reason_parts.append(matched_kp.statement)
            evidence["kp_slug"] = matched_kp.slug
            evidence["paper_count"] = matched_kp.paper_count
            evidence["question_count"] = matched_kp.question_count
        candidates.append(
            PlanDraftItem(
                item_key=_stable_item_key(matched_kp.slug if matched_kp else None, matched_kp.name if matched_kp else err_info["name"]),
                knowledge_point=matched_kp.name if matched_kp else err_info["name"],
                kp_slug=matched_kp.slug if matched_kp else None,
                estimated_minutes=_estimate_unit_minutes(
                    tier="repeated_error",
                    paper_count=matched_kp.paper_count if matched_kp else 0,
                    error_count=err_info["independent_error_count"],
                ),
                priority_tier="repeated_error",
                priority_reason="；".join(reason_parts),
                evidence=evidence,
            )
        )

    # 3. 已审核真题按出现卷数排序
    for kp in exam_profile.knowledge_points:
        norm = _normalize_kp_key(kp.name)
        if norm in seen_norms:
            continue
        seen_norms.add(norm)
        candidates.append(
            PlanDraftItem(
                item_key=_stable_item_key(kp.slug, kp.name),
                knowledge_point=kp.name,
                kp_slug=kp.slug,
                estimated_minutes=_estimate_unit_minutes(
                    tier="exam_frequency", paper_count=kp.paper_count
                ),
                priority_tier="exam_frequency",
                priority_reason=kp.statement,
                evidence={
                    "source": "exam_profile",
                    "kp_slug": kp.slug,
                    "paper_count": kp.paper_count,
                    "question_count": kp.question_count,
                    "build_id": exam_profile.build_id,
                },
            )
        )

    # 4. 仅目录或无真题知识点时：依次使用已授权关联讲义、其他有效记忆考点
    for mat in material_topics or []:
        title = str(mat.get("title") or "").strip()
        if not title:
            continue
        norm = _normalize_kp_key(title)
        if norm in seen_norms:
            continue
        seen_norms.add(norm)
        candidates.append(
            PlanDraftItem(
                item_key=_stable_item_key(None, title),
                knowledge_point=title,
                kp_slug=None,
                estimated_minutes=40,
                priority_tier="material_or_self",
                priority_reason=str(mat.get("reason") or f"依据已关联讲义《{title}》安排复习"),
                evidence={
                    "source": "conversation_material",
                    "material_id": mat.get("material_id"),
                    "page_count": mat.get("page_count"),
                },
            )
        )

    if not candidates and memory_view is not None:
        for entry in getattr(memory_view, "entries", None) or []:
            for kp in getattr(entry, "knowledge_points", None) or []:
                name = str(kp or "").strip()
                if not name:
                    continue
                norm = _normalize_kp_key(name)
                if norm in seen_norms:
                    continue
                seen_norms.add(norm)
                candidates.append(
                    PlanDraftItem(
                        item_key=_stable_item_key(None, name),
                        knowledge_point=name,
                        kp_slug=None,
                        estimated_minutes=35,
                        priority_tier="material_or_self",
                        priority_reason="依据当前有效学习记忆涉及的考点安排复习",
                        evidence={"source": "learning_memory"},
                    )
                )

    if not candidates:
        raise StudyPlanInvalidError(
            f"{course} 当前既没有已验证真题考点，也没有已关联讲义或自报重点；"
            "请先上传关联讲义或直接告诉我你想重点复习的章节/考点。"
        )

    # 若用户通过确认卡手动指定了单元顺序/勾选集合，按用户选择重排
    if selected_item_keys:
        by_key = {item.item_key: item for item in candidates}
        ordered: list[PlanDraftItem] = []
        used: set[str] = set()
        for key in selected_item_keys:
            if key in by_key and key not in used:
                ordered.append(by_key[key])
                used.add(key)
        if not ordered:
            raise StudyPlanInvalidError("至少保留一个有效的复习单元。")
        remaining = [item for item in candidates if item.item_key not in used]
        candidates = ordered + remaining

    total_budget = max(1, int(days_remaining) * int(daily_minutes))
    scheduled: list[PlanDraftItem] = []
    deferred: list[PlanDraftItem] = []
    used_minutes = 0

    for item in candidates:
        if selected_item_keys is not None and item.item_key not in selected_item_keys:
            deferred.append(item)
            continue
        if used_minutes + item.estimated_minutes <= total_budget:
            scheduled.append(item)
            used_minutes += item.estimated_minutes
        else:
            deferred.append(item)

    basis_parts = [exam_profile.message] if exam_profile.message else []
    if exam_profile.low_kp_coverage and exam_profile.question_count > 0:
        basis_parts.append(
            f"已验证知识点覆盖 {exam_profile.verified_kp_question_count}/{exam_profile.question_count} 题"
        )
    if repeated_errors:
        basis_parts.append(f"结合 {len(repeated_errors)} 个重复独立失误考点优先排入")
    if not scheduled and deferred:
        min_needed = min(it.estimated_minutes for it in deferred)
        basis_parts.append(
            f"当前总可用时间（{total_budget} 分钟）不足以排入任一单元（最短需约 {min_needed} 分钟），"
            "已全部列入待补清单；请延长目标日期或增加每日学习时间后再确认"
        )
    elif deferred:
        basis_parts.append(f"另有 {len(deferred)} 个单元超出当前总时间，已列入待补清单")

    return StudyPlanProposal(
        course=course,
        exam_type=exam_type,  # type: ignore[arg-type]
        target_date=target_date,
        days_remaining=days_remaining,
        daily_minutes=daily_minutes,
        total_budget_minutes=total_budget,
        scheduled_minutes=used_minutes,
        items=scheduled,
        deferred_items=deferred,
        exam_profile=exam_profile,
        existing_active_plan=existing_active_plan,
        basis_summary="；".join(part for part in basis_parts if part),
    )
