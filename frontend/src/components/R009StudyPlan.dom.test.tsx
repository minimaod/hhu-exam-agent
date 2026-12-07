import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import PendingActionCard, { type PendingActionView } from "./PendingActionCard";
import StudyPlanPanel from "./StudyPlanPanel";
import type { StudyPlanView } from "../lib/studyPlansApi";

describe("R009 A 前端确认卡与冲刺计划面板", () => {
  it("支持在冲刺计划确认卡编辑目标日期、每日分钟和单元顺序后提交确认", async () => {
    const onConfirm = vi.fn().mockResolvedValue(undefined);
    const onCancel = vi.fn().mockResolvedValue(undefined);
    const action: PendingActionView = {
      id: "pa-plan-1",
      conversation_id: "conv-1",
      turn_request_id: "turn-1",
      action_type: "study_plan_create",
      status: "pending",
      title: "确认创建《高等数学》期末冲刺计划",
      consequence: "确认后将保存《高等数学》冲刺计划。",
      target_ref: "高等数学",
      target_version: "none",
      options: [
        {
          id: "kp:limit",
          label: "极限计算",
          description: "预计 45 分钟 · 在收录的 12 份期末卷中出现 7 份",
          meta: { estimated_minutes: 45, deferred: false },
        },
        {
          id: "kp:integral",
          label: "不定积分",
          description: "预计 35 分钟 · 在收录的 12 份期末卷中出现 5 份",
          meta: { estimated_minutes: 35, deferred: false },
        },
      ],
      defaults: {
        course: "高等数学",
        target_date: "2026-12-10",
        daily_minutes: 120,
        selected_item_keys: ["kp:limit", "kp:integral"],
      },
      editable_fields: ["target_date", "daily_minutes", "selected_item_keys"],
      meta: {
        basis_summary: "高等数学已审核题库覆盖 12 份期末卷。",
      },
      created_at: "2026-12-03T02:00:00+00:00",
    };

    const { rerender } = render(
      <PendingActionCard
        action={action}
        onConfirm={onConfirm}
        onCancel={onCancel}
      />,
    );

    expect(screen.getByTestId("study-plan-proposal-basis").textContent).toContain(
      "覆盖 12 份期末卷",
    );
    expect(screen.getByText("查看安排依据").closest("details")?.open).toBe(false);
    expect(screen.queryByTestId("pending-action-consequence")).toBeNull();

    const minutes = screen.getByLabelText("每日分钟");
    const save = screen.getByRole("button", { name: "保存计划" }) as HTMLButtonElement;
    fireEvent.change(minutes, { target: { value: "12090" } });
    expect(save.disabled).toBe(true);
    expect(screen.getByText(/1 到 1440 之间/)).toBeTruthy();
    expect(onConfirm).not.toHaveBeenCalled();
    fireEvent.change(minutes, {
      target: { value: "90" },
    });
    fireEvent.change(screen.getByLabelText("目标日期"), {
      target: { value: "2026-12-12" },
    });
    fireEvent.click(screen.getByLabelText("上移 不定积分"));
    fireEvent.click(save);

    await waitFor(() => {
      expect(onConfirm).toHaveBeenCalledWith("pa-plan-1", {
        target_date: "2026-12-12",
        daily_minutes: 90,
        selected_item_keys: ["kp:integral", "kp:limit"],
      });
    });
    const onStart = vi.fn();
    rerender(<PendingActionCard action={{ ...action, status: "confirmed", result: {
      course: "高等数学", target_date: "2026-12-12", daily_minutes: 90, plan: { counts: { total: 2 } },
    } }} onConfirm={onConfirm} onCancel={onCancel}
      planStart={{ label: "开始第 1 单元 · 极限计算", onStart }} />);
    expect(screen.getByText("目标 2026-12-12 · 每日 90 分钟 · 2 个单元")).toBeTruthy();
    expect(screen.queryByText(/每日 120 分钟/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /开始第 1 单元/ }));
    expect(onStart).toHaveBeenCalledOnce();
    const refresh = vi.fn().mockRejectedValue(new Error("计划已结束，请重新创建。"));
    rerender(<PendingActionCard action={{ ...action, status: "expired" }}
      onConfirm={onConfirm} onCancel={onCancel} onRefreshProposal={refresh} />);
    await waitFor(() => expect((screen.getByRole("button", { name: "刷新提案" }) as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(screen.getByRole("button", { name: "刷新提案" }));
    expect((await screen.findByRole("alert")).textContent).toContain("计划已结束");
  });

  it("计划默认显示进度和继续入口，展开后可开始其他单元、跳过或调整", () => {
    const onStartItem = vi.fn();
    const onProposeUpdate = vi.fn();
    const onProposeSkipItem = vi.fn();

    const plan: StudyPlanView = {
      id: "plan-1",
      course: "高等数学",
      exam_type: "final",
      target_date: "2026-12-10",
      daily_minutes: 120,
      status: "active",
      version: 1,
      counts: {
        total: 2,
        pending: 1,
        in_progress: 1,
        needs_review: 0,
        passed: 0,
        skipped: 0,
      },
      items: [
        {
          id: "item-1",
          plan_id: "plan-1",
          sort_order: 0,
          knowledge_point: "极限计算",
          kp_slug: "limit",
          estimated_minutes: 45,
          status: "in_progress",
          priority_reason: "在收录的 12 份期末卷中出现 7 份",
          evidence: {},
          active_question_id: "q1",
          created_at: "2026-12-03T02:00:00+00:00",
          updated_at: "2026-12-03T02:00:00+00:00",
        },
        {
          id: "item-2",
          plan_id: "plan-1",
          sort_order: 1,
          knowledge_point: "不定积分",
          kp_slug: "integral",
          estimated_minutes: 35,
          status: "pending",
          priority_reason: "在收录的 12 份期末卷中出现 5 份",
          evidence: {},
          created_at: "2026-12-03T02:00:00+00:00",
          updated_at: "2026-12-03T02:00:00+00:00",
        },
      ],
      deferred_items: [
        {
          item_key: "kp:series",
          knowledge_point: "无穷级数",
          estimated_minutes: 30,
          priority_tier: "exam_frequency",
          priority_reason: "出现 2 份",
        },
      ],
      profile_snapshot: {},
      created_at: "2026-12-03T02:00:00+00:00",
      updated_at: "2026-12-03T02:00:00+00:00",
    };

    render(
      <StudyPlanPanel
        plans={[plan]}
        notice="几何与线性代数当前仅有试卷目录，可结合讲义复习。"
        onStartItem={onStartItem}
        onProposeUpdate={onProposeUpdate}
        onProposeSkipItem={onProposeSkipItem}
      />,
    );

    expect(screen.getByTestId("study-plan-panel")).toBeTruthy();
    expect(screen.getByTestId("study-plan-notice").textContent).toContain(
      "仅有试卷目录",
    );
    expect(screen.queryByText(/待补单元/)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "继续 极限计算" }));
    expect(onStartItem).toHaveBeenCalledWith("plan-1", "item-1");

    fireEvent.click(screen.getByRole("button", { name: "查看计划" }));
    expect(screen.getByText(/待补单元/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /^开始 / }));
    expect(onStartItem).toHaveBeenCalledWith("plan-1", "item-2");
    expect(screen.queryByTestId("study-plan-items")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "查看计划" }));
    fireEvent.click(screen.getByRole("button", { name: "调整计划" }));
    expect(onProposeUpdate).toHaveBeenCalledWith(plan);

    fireEvent.click(screen.getByRole("button", { name: "查看计划" }));
    fireEvent.click(screen.getAllByRole("button", { name: "跳过" })[0]);
    expect(onProposeSkipItem).toHaveBeenCalledWith("plan-1", "item-1");
  });

  it("全反选所有单元时展示空计划提示并禁用确认按钮", () => {
    const action: PendingActionView = {
      id: "pa-empty",
      conversation_id: "conv-1",
      turn_request_id: "turn-empty",
      action_type: "study_plan_create",
      status: "pending",
      title: "确认创建《高等数学》冲刺计划",
      consequence: "确认后保存计划。",
      options: [
        {
          id: "kp:limit",
          label: "极限计算",
          description: "预计 45 分钟",
          meta: { estimated_minutes: 45, deferred: false },
        },
      ],
      defaults: {
        course: "高等数学",
        target_date: "2026-12-10",
        daily_minutes: 120,
        selected_item_keys: ["kp:limit"],
      },
      editable_fields: ["target_date", "daily_minutes", "selected_item_keys"],
      created_at: "2026-12-03T02:00:00+00:00",
    };
    render(
      <PendingActionCard action={action} onConfirm={vi.fn()} onCancel={vi.fn()} />,
    );
    const checkbox = screen.getByRole("checkbox");
    fireEvent.click(checkbox);
    expect(screen.getByTestId("study-plan-budget-preview").textContent).toContain(
      "请至少勾选 1 个复习单元",
    );
    expect(
      (screen.getByRole("button", { name: "保存计划" }) as HTMLButtonElement).disabled,
    ).toBe(true);
  });

  it("待复习单元可换题验证，展开后只有一个调整计划入口", () => {
    const onNext = vi.fn();
    const onUpdate = vi.fn();
    const plan: StudyPlanView = {
      id: "plan-b",
      course: "高等数学",
      exam_type: "final",
      target_date: "2026-12-10",
      daily_minutes: 120,
      status: "active",
      version: 2,
      counts: { total: 2, pending: 1, in_progress: 0, needs_review: 1, passed: 0, skipped: 0 },
      items: [
        {
          id: "item-b1",
          plan_id: "plan-b",
          sort_order: 0,
          knowledge_point: "极限计算",
          kp_slug: "math-limit",
          estimated_minutes: 40,
          status: "needs_review",
          priority_reason: "高频考点",
          evidence: {},
          active_source_kind: "generated_variant",
          verification_required: true,
          distinct_stuck_questions: 2,
          next_action_hint: "已在 2 道不同题卡住，建议调整或重排计划",
          created_at: "2026-12-03T02:00:00+00:00",
          updated_at: "2026-12-03T02:00:00+00:00",
        },
        {
          id: "item-b2",
          plan_id: "plan-b",
          sort_order: 1,
          knowledge_point: "导数应用",
          kp_slug: "math-deriv",
          estimated_minutes: 35,
          status: "pending",
          priority_reason: "高频考点",
          evidence: {},
          created_at: "2026-12-03T02:00:00+00:00",
          updated_at: "2026-12-03T02:00:00+00:00",
        },
      ],
      deferred_items: [],
      profile_snapshot: {},
      created_at: "2026-12-03T02:00:00+00:00",
      updated_at: "2026-12-03T02:00:00+00:00",
    };

    render(
      <StudyPlanPanel
        plans={[plan]}
        onStartItem={vi.fn()}
        onNextQuestion={onNext}
        onProposeUpdate={onUpdate}
        onProposeSkipItem={vi.fn()}
      />,
    );

    expect(screen.queryByText("生成变式")).toBeNull();
    expect(screen.queryByTestId("study-plan-hint-item-b1")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "换题验证 极限计算" }));
    expect(onNext).toHaveBeenCalledWith("plan-b", "item-b1");
    fireEvent.click(screen.getByRole("button", { name: "查看计划" }));
    fireEvent.click(screen.getByRole('button', { name: '调整计划' }));
    expect(onUpdate).toHaveBeenCalledWith(plan);
  });
});
