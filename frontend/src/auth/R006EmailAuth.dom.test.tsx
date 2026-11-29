import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { afterEach, expect, test, vi } from "vitest";
import { AuthProvider, useAuth } from "./AuthContext";
import AuthPage, { type AuthMode } from "./AuthPage";
import UserMenu from "./UserMenu";

const email = "alice@example.test";
const password = "password123";
const code = "123456";
const user = { id: "u1", username: "alice", created_at: "2026-01-01", account_tier: "invited", email: null };

function mockServer(routes: Record<string, () => Response>, currentUser: typeof user | null = null) {
  const turnstile = {
    render: vi.fn((_host: unknown, options: { callback: (token: string) => void }) => {
      options.callback("valid-token");
      return "widget";
    }),
    reset: vi.fn(),
    remove: vi.fn(),
  };
  vi.stubGlobal("turnstile", turnstile);
  const fetch = vi.fn(async (path: string, init: RequestInit) => {
    if (path === "/api/me") return currentUser ? Response.json(currentUser) : new Response(null, { status: 401 });
    if (path === "/api/auth/options") {
      return Response.json({ email_auth_enabled: true, turnstile_site_key: "public-test", turnstile_region: "global" });
    }
    const handle = routes[path];
    if (!handle) throw new Error(`Unexpected path: ${path}`);
    expect(new Headers(init.headers).get("X-HHU-CSRF")).toBe("1");
    return handle();
  });
  vi.stubGlobal("fetch", fetch);
  return { fetch, turnstile };
}

function sent(fetch: ReturnType<typeof mockServer>["fetch"], path: string) {
  const request = fetch.mock.calls.find(([url]) => url === path)?.[1];
  expect(request?.method).toBe("POST");
  return JSON.parse(String(request?.body)) as unknown;
}

function fill(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}

function click(label: string) {
  fireEvent.click(screen.getByRole("button", { name: label }));
}

async function sendCode() {
  await waitFor(() => expect((screen.getByRole("button", { name: "发送验证码" }) as HTMLButtonElement).disabled).toBe(false));
  click("发送验证码");
}

function accepted() {
  return Response.json({ message: "已受理验证码请求。" }, { status: 202 });
}

function Account() {
  const { user } = useAuth();
  return user && <p>{user.username} · {user.account_tier}</p>;
}

function AuthFlow({ initialMode }: { initialMode: AuthMode }) {
  const [mode, switchMode] = useState(initialMode);
  return <AuthPage mode={mode} onSwitch={switchMode} />;
}

afterEach(() => vi.unstubAllGlobals());

test("邮箱为默认注册方式，可切换邀请码，以验证码注册标准档并更新登录状态", async () => {
  const { fetch, turnstile } = mockServer({
    "/api/auth/email/code": accepted,
    "/api/auth/email/register": () => Response.json({ ...user, email, account_tier: "standard" }, { status: 201 }),
  });
  render(<AuthProvider><AuthFlow initialMode="register" /><Account /></AuthProvider>);
  await screen.findByRole("heading", { name: "用邮箱注册" });
  click("使用邀请码注册");
  expect(screen.getByLabelText("邀请码")).toBeTruthy();
  click("使用邮箱注册");

  fill("邮箱", email);
  await sendCode();
  await screen.findByText("已受理验证码请求。");
  expect(turnstile.render).toHaveBeenCalledWith(expect.any(HTMLElement), expect.objectContaining({ action: "email-register" }));
  expect(turnstile.reset).toHaveBeenCalledWith("widget");
  expect(sent(fetch, "/api/auth/email/code")).toEqual({ email, purpose: "register", turnstile_token: "valid-token" });
  expect((screen.getByRole("button", { name: /秒后可重发/ }) as HTMLButtonElement).disabled).toBe(true);

  fill("邮箱验证码", code);
  fill("用户名", "alice");
  fill("密码", password);
  fill("确认密码", password);
  click("注册并进入");
  expect(await screen.findByText("alice · standard")).toBeTruthy();
  expect(sent(fetch, "/api/auth/email/register")).toEqual({ email, username: "alice", password, code });
});

test("找回密码返回登录页，邮箱可直接登录", async () => {
  const { fetch, turnstile } = mockServer({
    "/api/auth/email/code": accepted,
    "/api/auth/password/reset": () => new Response(null, { status: 204 }),
    "/api/auth/login": () => Response.json({ ...user, email }),
  });
  render(<AuthProvider><AuthFlow initialMode="login" /><Account /></AuthProvider>);
  fireEvent.click(await screen.findByRole("button", { name: "忘记密码？" }));
  fill("邮箱", email);
  await sendCode();
  await screen.findByText("已受理验证码请求。");
  expect(turnstile.render).toHaveBeenCalledWith(expect.any(HTMLElement), expect.objectContaining({ action: "email-reset" }));
  expect(sent(fetch, "/api/auth/email/code")).toEqual({ email, purpose: "reset", turnstile_token: "valid-token" });
  fill("邮箱验证码", code);
  fill("新密码", password);
  fill("确认密码", password);
  click("重置密码");
  expect(await screen.findByText("密码已重置，请重新登录。")).toBeTruthy();
  expect(sent(fetch, "/api/auth/password/reset")).toEqual({ email, password, code });
  expect((screen.getByLabelText("用户名或邮箱") as HTMLInputElement).value).toBe(email);
  expect((screen.getByLabelText("密码") as HTMLInputElement).value).toBe("");
  fill("密码", password);
  click("登录");
  expect(await screen.findByText("alice · invited")).toBeTruthy();
  expect(sent(fetch, "/api/auth/login")).toEqual({ username: email, password });
});

test("老账号可从用户区补绑，输错密码仍登录，绑定后收起表单与入口", async () => {
  const bind = vi.fn()
    .mockImplementationOnce(() => Response.json({ detail: "当前密码错误。" }, { status: 401 }))
    .mockImplementationOnce(() => Response.json({ ...user, email }));
  const { fetch, turnstile } = mockServer({
    "/api/me/email/code": accepted,
    "/api/me/email": bind,
  }, user);
  render(<AuthProvider><UserMenu onLogin={vi.fn()} onRegister={vi.fn()} /><Account /></AuthProvider>);
  await screen.findByText("alice · invited");
  const toggle = await screen.findByRole("button", { name: "绑定邮箱" });
  expect(screen.queryByRole("form", { name: "绑定邮箱" })).toBeNull();
  fireEvent.click(toggle);
  expect(screen.getByRole("form", { name: "绑定邮箱" })).toBeTruthy();
  fill("邮箱", email);
  await sendCode();
  await screen.findByText("已受理验证码请求。");
  expect(turnstile.render).toHaveBeenCalledWith(expect.any(HTMLElement), expect.objectContaining({
    action: "email-bind",
    size: "compact",
  }));
  expect(sent(fetch, "/api/me/email/code")).toEqual({ email, turnstile_token: "valid-token" });
  fill("邮箱验证码", code);
  fill("当前密码", "incorrect-password");
  click("确认绑定");
  expect(await screen.findByText("当前密码错误。")).toBeTruthy();
  expect(screen.getByText("alice · invited")).toBeTruthy();
  fill("当前密码", password);
  click("确认绑定");
  expect(await screen.findByText("邮箱绑定成功。")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "绑定邮箱" })).toBeNull();
  expect(screen.queryByRole("form", { name: "绑定邮箱" })).toBeNull();
  expect(bind).toHaveBeenCalledTimes(2);
  const bindingCalls = fetch.mock.calls.filter(([url]) => url === "/api/me/email");
  const binding = bindingCalls[bindingCalls.length - 1]?.[1];
  expect(JSON.parse(String(binding?.body))).toEqual({ email, password, code });
});

test("发信被限速时显示服务端 Retry-After", async () => {
  mockServer({
    "/api/auth/email/code": () => Response.json({ detail: "发送过于频繁。" }, {
      status: 429, headers: { "Retry-After": "17" },
    }),
  });
  render(<AuthProvider><AuthFlow initialMode="register" /></AuthProvider>);
  await screen.findByLabelText("邮箱");
  fill("邮箱", email);
  await sendCode();
  expect(await screen.findByText("发送过于频繁。")).toBeTruthy();
  expect(screen.getByRole("button", { name: "17 秒后可重发" })).toBeTruthy();
});
