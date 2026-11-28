import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import ModelSettingsModal from "./ModelSettingsModal";
import UsageNotice from "./UsageNotice";
import type { UsageSnapshot } from "../lib/usageApi";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  localStorage.clear();
});

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("ModelSettingsModal (F018)", () => {
  it("保存个人密钥后清空输入、不写 localStorage 且不自动切换模式，支持切换与删除", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch");
    fetchMock
      .mockResolvedValueOnce(
        jsonResponse({
          billing_mode: "platform",
          has_personal_key: false,
          key_hint: null,
          credential_version: 0,
          key_updated_at: null,
          encryption_configured: true,
          active_turn: false,
          personal_daily_limit: 300,
          verify_daily_limit: 10,
          verify_used_today: 0,
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          billing_mode: "platform",
          has_personal_key: true,
          key_hint: "sk-****7890",
          credential_version: 1,
          key_updated_at: "2026-11-27T06:00:00+00:00",
          encryption_configured: true,
          active_turn: false,
          personal_daily_limit: 300,
          verify_daily_limit: 10,
          verify_used_today: 1,
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          billing_mode: "personal",
          has_personal_key: true,
          key_hint: "sk-****7890",
          credential_version: 1,
          key_updated_at: "2026-11-27T06:00:00+00:00",
          encryption_configured: true,
          active_turn: false,
          personal_daily_limit: 300,
          verify_daily_limit: 10,
          verify_used_today: 1,
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          billing_mode: "personal",
          has_personal_key: false,
          key_hint: null,
          credential_version: 2,
          key_updated_at: null,
          encryption_configured: true,
          active_turn: false,
          personal_daily_limit: 300,
          verify_daily_limit: 10,
          verify_used_today: 1,
        }),
      );

    const onChanged = vi.fn();
    render(<ModelSettingsModal open onClose={() => {}} onChanged={onChanged} />);

    const input = await screen.findByLabelText("个人 DeepSeek API Key");
    fireEvent.change(input, { target: { value: "sk-my-secret-1234567890" } });
    fireEvent.click(screen.getByRole("button", { name: "验证并保存" }));

    await waitFor(() => {
      expect(screen.getByText(/已配置（sk-\*\*\*\*7890）/)).toBeTruthy();
    });
    expect((input as HTMLInputElement).value).toBe("");
    expect(JSON.stringify(localStorage)).not.toContain("sk-my-secret-1234567890");
    expect(screen.getByRole("button", { name: "平台体验额度" }).getAttribute("aria-pressed")).toBe("true");

    // 主动切换为个人 API
    fireEvent.click(screen.getByRole("button", { name: "个人 API" }));
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "个人 API" }).getAttribute("aria-pressed")).toBe("true");
    });

    // 删除密钥后保持个人模式但不静默回退
    fireEvent.click(screen.getByRole("button", { name: "删除密钥" }));
    await waitFor(() => {
      expect(screen.getByText(/不会自动切回平台体验额度/)).toBeTruthy();
    });
    expect(onChanged).toHaveBeenCalledTimes(3);
  });

  it("保存个人密钥失败时也立即清空输入框且不写入 localStorage", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch");
    fetchMock
      .mockResolvedValueOnce(
        jsonResponse({
          billing_mode: "platform",
          has_personal_key: false,
          key_hint: null,
          credential_version: 0,
          key_updated_at: null,
          encryption_configured: true,
          active_turn: false,
          personal_daily_limit: 300,
          verify_daily_limit: 10,
          verify_used_today: 0,
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse(
          { detail: "个人 DeepSeek API Key 无效或已失效，请检查后重试。", code: "PERSONAL_KEY_INVALID" },
          422,
        ),
      );

    render(<ModelSettingsModal open onClose={() => {}} />);
    const input = await screen.findByLabelText("个人 DeepSeek API Key");
    fireEvent.change(input, { target: { value: "sk-wrong-secret-000000" } });
    fireEvent.click(screen.getByRole("button", { name: "验证并保存" }));

    await waitFor(() => {
      expect(screen.getByRole("alert").textContent).toContain("无效或已失效");
    });
    expect((input as HTMLInputElement).value).toBe("");
    expect(JSON.stringify(localStorage)).not.toContain("sk-wrong-secret-000000");
  });
});

describe("UsageNotice 个人模式展示 (F018)", () => {
  it("个人模式展示本站调用次数且不受全站平台额度耗尽影响", () => {
    const usage: UsageSnapshot = {
      date: "2026-11-27",
      reset_at: "2026-11-28T00:00:00+08:00",
      billing_mode: "personal",
      has_personal_key: true,
      requests: { limit: 100, used: 100, remaining: 0 },
      personal_requests: { limit: 300, used: 7, remaining: 293 },
      site_exhausted: true,
      images: { limit: 10, used: 1, remaining: 9 },
      active_turn: false,
    };
    render(<UsageNotice usage={usage} />);
    expect(screen.getByText("个人 API")).toBeTruthy();
    expect(screen.getByText("7 次（非账单）")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("个人模式未配置密钥时提示前往配置", () => {
    const usage: UsageSnapshot = {
      date: "2026-11-27",
      reset_at: "2026-11-28T00:00:00+08:00",
      billing_mode: "personal",
      has_personal_key: false,
      requests: { limit: 100, used: 0, remaining: 100 },
      personal_requests: { limit: 300, used: 0, remaining: 300 },
      site_exhausted: false,
      images: { limit: 10, used: 0, remaining: 10 },
      active_turn: false,
    };
    const openSettings = vi.fn();
    render(<UsageNotice usage={usage} onOpenModelSettings={openSettings} />);
    expect(screen.getByRole("alert").textContent).toContain("尚未配置个人密钥");
    fireEvent.click(screen.getByRole("button", { name: "打开模型服务设置" }));
    expect(openSettings).toHaveBeenCalledTimes(1);
  });

  it("已配置个人密钥时点击切换直接调用接口切模式，点击密钥才打开设置弹窗", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      jsonResponse({
        billing_mode: "personal",
        has_personal_key: true,
        key_hint: "sk-****7890",
        credential_version: 1,
        key_updated_at: "2026-11-27T06:00:00+00:00",
        encryption_configured: true,
        active_turn: false,
        personal_daily_limit: 300,
        verify_daily_limit: 10,
        verify_used_today: 1,
      }),
    );
    const usage: UsageSnapshot = {
      date: "2026-11-27",
      reset_at: "2026-11-28T00:00:00+08:00",
      billing_mode: "platform",
      has_personal_key: true,
      requests: { limit: 10, used: 2, remaining: 8 },
      personal_requests: { limit: 300, used: 0, remaining: 300 },
      site_exhausted: false,
      images: { limit: 10, used: 0, remaining: 10 },
      active_turn: false,
    };
    const openSettings = vi.fn();
    const onUsageChanged = vi.fn();
    render(
      <UsageNotice
        usage={usage}
        onOpenModelSettings={openSettings}
        onUsageChanged={onUsageChanged}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "切换" }));
    await waitFor(() => {
      expect(onUsageChanged).toHaveBeenCalledTimes(1);
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(openSettings).toHaveBeenCalledTimes(0);

    fireEvent.click(screen.getByRole("button", { name: "密钥" }));
    expect(openSettings).toHaveBeenCalledTimes(1);
  });
});
