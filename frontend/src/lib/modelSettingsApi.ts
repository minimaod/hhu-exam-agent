/** 个人 API 与模型服务模式配置客户端。 */

import { apiFetch } from "./apiFetch.ts";

export type BillingMode = "platform" | "personal";

export type ModelSettingsView = {
  billing_mode: BillingMode;
  has_personal_key: boolean;
  key_hint: string | null;
  credential_version: number;
  key_updated_at: string | null;
  encryption_configured: boolean;
  active_turn: boolean;
  personal_daily_limit: number;
  verify_daily_limit: number;
  verify_used_today: number;
};

export class ModelSettingsApiError extends Error {
  status: number;
  code: string | null;

  constructor(message: string, status: number, code: string | null = null) {
    super(message);
    this.name = "ModelSettingsApiError";
    this.status = status;
    this.code = code;
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function parseSettings(payload: unknown): ModelSettingsView {
  if (!isRecord(payload)) {
    throw new ModelSettingsApiError("后端返回的模型服务配置格式不符合约定。", 500);
  }
  const mode = payload.billing_mode;
  if (
    (mode !== "platform" && mode !== "personal") ||
    typeof payload.has_personal_key !== "boolean" ||
    (payload.key_hint !== null && typeof payload.key_hint !== "string") ||
    typeof payload.credential_version !== "number" ||
    (payload.key_updated_at !== null && typeof payload.key_updated_at !== "string") ||
    typeof payload.encryption_configured !== "boolean" ||
    typeof payload.active_turn !== "boolean" ||
    typeof payload.personal_daily_limit !== "number" ||
    typeof payload.verify_daily_limit !== "number" ||
    typeof payload.verify_used_today !== "number"
  ) {
    throw new ModelSettingsApiError("后端返回的模型服务配置格式不符合约定。", 500);
  }
  return {
    billing_mode: mode,
    has_personal_key: payload.has_personal_key,
    key_hint: payload.key_hint,
    credential_version: payload.credential_version,
    key_updated_at: payload.key_updated_at,
    encryption_configured: payload.encryption_configured,
    active_turn: payload.active_turn,
    personal_daily_limit: payload.personal_daily_limit,
    verify_daily_limit: payload.verify_daily_limit,
    verify_used_today: payload.verify_used_today,
  };
}

async function handleResponse(response: Response, fallback: string): Promise<ModelSettingsView> {
  let payload: unknown = null;
  try {
    payload = await response.json();
  } catch {
    payload = null;
  }
  if (!response.ok) {
    const detail = isRecord(payload) && typeof payload.detail === "string" ? payload.detail : fallback;
    const code = isRecord(payload) && typeof payload.code === "string" ? payload.code : null;
    throw new ModelSettingsApiError(detail, response.status, code);
  }
  return parseSettings(payload);
}

export async function fetchModelSettings(signal?: AbortSignal): Promise<ModelSettingsView> {
  const response = await apiFetch("/api/model-settings", {
    method: "GET",
    headers: { Accept: "application/json" },
    cache: "no-store",
    signal,
  });
  return handleResponse(response, `读取模型服务配置失败（HTTP ${response.status}）。`);
}

export async function savePersonalApiKey(apiKey: string): Promise<ModelSettingsView> {
  const response = await apiFetch("/api/model-settings/personal-key", {
    method: "PUT",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify({ api_key: apiKey }),
  });
  return handleResponse(response, `保存个人 API Key 失败（HTTP ${response.status}）。`);
}

export async function updateBillingMode(mode: BillingMode): Promise<ModelSettingsView> {
  const response = await apiFetch("/api/model-settings/mode", {
    method: "PATCH",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify({ mode }),
  });
  return handleResponse(response, `切换模型模式失败（HTTP ${response.status}）。`);
}

export async function deletePersonalApiKey(): Promise<ModelSettingsView> {
  const response = await apiFetch("/api/model-settings/personal-key", {
    method: "DELETE",
    headers: { Accept: "application/json" },
  });
  return handleResponse(response, `删除个人 API Key 失败（HTTP ${response.status}）。`);
}
