import { webcrypto } from "node:crypto";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { pendingKey, writeDraft } from "./ComposerStorage";
import { Workbench } from "./Workbench";
import { stamp } from "./shared";

const reply = (data: unknown) => Response.json({ data });
const denied = (status: number) => Response.json({ detail: "unsafe-reflected-value" }, { status });
const expires = "2027-03-04T05:06:00Z";
const persona = {
  actor_id: "key:example", display_name: "研究一组", permissions: { enabled_plugin_ids: [] },
};
const bootstrap = {
  ...persona, mode: "offline_deterministic", budget: { caps: { per_task_limit: "10" } },
  presets: [], recent_unfinished: [], due_hypothesis_count: 0,
};
const bind = "进入";
const button = (name: string) => screen.getByRole("button", { name });
const click = (name: string) => fireEvent.click(button(name));
const edit = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });

beforeEach(() => {
  history.replaceState(null, "", "/");
  vi.stubGlobal("crypto", { getRandomValues: webcrypto.getRandomValues.bind(webcrypto) });
});

function backend(authenticated = false) {
  const state = { authenticated, loginError: 0, bootstrapError: 0 };
  const status = () => reply({
    auth_mode: "access_key", authenticated: state.authenticated,
    persona: state.authenticated ? persona : null, device_bound_until: state.authenticated ? expires : null,
  });
  const admin = vi.fn<(request: RequestInit) => Response>(() => reply({ keys: [] }));
  const fetcher = vi.fn(async (url: string, init: RequestInit) => {
    switch (url) {
      case "/api/v3/auth/status": return status();
      case "/api/v3/auth/login":
        if (state.loginError) return denied(state.loginError);
        state.authenticated = true;
        return status();
      case "/api/v3/auth/logout":
        state.authenticated = false;
        return status();
      case "/api/v3/auth/admin/keys": return admin(init);
      case "/api/v3/workbench-bootstrap": return state.bootstrapError ? denied(state.bootstrapError) : reply(bootstrap);
      default: return reply({ items: [] });
    }
  });
  vi.stubGlobal("fetch", fetcher);
  const calls = (path: string) => fetcher.mock.calls.filter(([url]) => url.endsWith(path)).map(([, init]) => init);
  return { state, calls, admin };
}

const actors = [persona.actor_id, "key:other"];
async function seedComposerStorage() {
  localStorage.setItem("sma:v3:device_id", "bound-device");
  for (const actor of actors) {
    writeDraft(actor, { text: "私有草稿", voicePending: false });
    await pendingKey(actor, "a".repeat(64), () => true);
  }
}

it.each(["signed-out status", "bootstrap 401"])(
  "purges every actor's drafts and pending digests but keeps the device id on %s", async (reason) => {
    const bootstrapDenied = reason === "bootstrap 401";
    const { state, calls } = backend(bootstrapDenied);
    state.bootstrapError = 401;
    await seedComposerStorage();
    render(<Workbench />);
    await screen.findByLabelText("访问密钥");
    expect(calls("/workbench-bootstrap")).toHaveLength(bootstrapDenied ? 1 : 0);
    for (const actor of actors) {
      expect(localStorage.getItem("sma:v3:draft:" + actor)).toBeNull();
      expect(localStorage.getItem("sma:v3:pending:" + actor)).toBeNull();
    }
    expect(localStorage.getItem("sma:v3:device_id")).toBe("bound-device");
  },
);

it("preserves drafts and pending digests across a transient bootstrap failure and retry", async () => {
  const { state } = backend(true);
  state.bootstrapError = 503;
  await seedComposerStorage();
  const saved = { ...localStorage };
  render(<Workbench />);
  await screen.findByRole("alert");
  expect({ ...localStorage }).toEqual(saved);
  state.bootstrapError = 0;
  click("重试");
  expect(await screen.findByLabelText("研究问题")).toHaveValue("私有草稿");
  expect({ ...localStorage }).toEqual(saved);
});

it("binds on HTTP, restores the session, and reuses only the device id across logout and login", async () => {
  const { calls } = backend();
  localStorage.setItem("sma:v3:theme", "dark");
  vi.spyOn(navigator, "userAgent", "get").mockReturnValue("Windows NT 10.0 Chrome/124");
  const view = render(<Workbench />);
  await screen.findByRole("heading", { name: "财经Agent" });
  expect(screen.queryByText(/请输入授权访问密钥/)).toBeNull();
  expect(screen.queryByText(/管理员可见此名称/)).toBeNull();
  expect(calls("/workbench-bootstrap")).toHaveLength(0);
  const password = screen.getByLabelText("访问密钥");
  expect(password).toHaveAttribute("type", "password");
  click("显示");
  expect(password).toHaveAttribute("type", "text");
  click("隐藏");
  expect(screen.getByLabelText("设备名称")).toHaveValue("Windows · Chrome");
  edit("访问密钥", " example-login ");
  edit("设备名称", "办公电脑");
  click(bind);
  await screen.findByLabelText("研究问题");
  const id = localStorage.getItem("sma:v3:device_id");
  expect(id).toMatch(/^[a-f0-9-]{36}$/);
  const request = calls("/auth/login")[0]!;
  expect(request).toMatchObject({ method: "POST", credentials: "same-origin", cache: "no-store", redirect: "error" });
  expect(new Headers(request.headers).get("Idempotency-Key")).toBeTruthy();
  expect(JSON.parse(String(request.body))).toEqual({
    schema_version: "3.0", device_id: id, access_key: "example-login", device_name: "办公电脑",
  });
  expect(JSON.stringify(localStorage)).not.toContain("example-login");
  view.unmount();
  render(<Workbench />);
  await screen.findByLabelText("研究问题");
  expect(calls("/auth/login")).toHaveLength(1);
  edit("研究问题", "私有草稿");
  fireEvent.click(screen.getByText("设置与工具"));
  await screen.findByText("密钥与设备管理");
  expect(screen.getByText(/此设备绑定至/)).toHaveTextContent(stamp(expires));
  expect(screen.queryByLabelText("切换本地研究员")).toBeNull();
  expect(calls("/session-personas")).toHaveLength(0);
  click("退出当前设备");
  await screen.findByLabelText("访问密钥");
  expect(calls("/auth/logout")[0]?.method).toBe("POST");
  expect(localStorage.getItem("sma:v3:theme")).toBe("dark");
  expect(JSON.stringify(localStorage)).not.toContain("私有草稿");
  edit("访问密钥", "example-login");
  click(bind);
  expect(await screen.findByLabelText("研究问题")).toHaveValue("");
  expect(JSON.parse(String(calls("/auth/login")[1]?.body)).device_id).toBe(id);
});

it.each([[401, "密钥无效"], [403, "设备绑定上限"], [429, "过于频繁"]] as const)(
  "keeps a rejected %i login out of the workbench without reflecting submitted text", async (code, text) => {
    const { state, calls } = backend();
    state.loginError = code;
    render(<Workbench />);
    await screen.findByLabelText("访问密钥");
    edit("访问密钥", "unsafe-reflected-value");
    click(bind);
    expect(await screen.findByRole("alert")).toHaveTextContent(text);
    expect(screen.getByLabelText("访问密钥")).toHaveValue("");
    expect(document.body.textContent).not.toContain("unsafe-reflected-value");
    expect(calls("/workbench-bootstrap")).toHaveLength(0);
  },
);

it("locks on bootstrap denial and on remote revocation without retaining the previous draft", async () => {
  const { state } = backend(true);
  state.bootstrapError = 401;
  render(<Workbench />);
  await screen.findByLabelText("访问密钥");
  state.bootstrapError = 0;
  edit("访问密钥", "example-login");
  click(bind);
  await screen.findByLabelText("研究问题");
  edit("研究问题", "上个身份的草稿");
  state.authenticated = false;
  fireEvent(window, new Event("focus"));
  await screen.findByLabelText("访问密钥");
  expect(screen.queryByText(persona.display_name)).toBeNull();
  expect(screen.queryByLabelText("研究问题")).toBeNull();
  expect(JSON.stringify(localStorage)).not.toContain("上个身份");
});

it("creates, copies once, inspects bound devices, unbinds and revokes through admin-only requests", async () => {
  const { admin, calls } = backend();
  const writeText = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal("navigator", { userAgent: navigator.userAgent, clipboard: { writeText } });
  const key = {
    key_id: "example-id", label: "研究二组", key_prefix: "prefix", max_devices: 2, device_policy: "strict_lock",
    status: "active", last_used_at: expires, expires_at: null, bound_device_count: 1,
    bound_devices: [{ device_name: "办公室电脑", bound_at: "2026-02-01T00:00:00Z",
      last_seen_at: "2026-02-02T01:20:00Z", expires_at: expires }],
  };
  admin.mockReturnValueOnce(denied(401)).mockReturnValueOnce(reply({ keys: [] }))
    .mockReturnValueOnce(reply({ keys: [key], issued_plaintext_key: "example-issued" }))
    .mockReturnValueOnce(reply({ keys: [{ ...key, bound_device_count: 0, bound_devices: [] }] }))
    .mockReturnValueOnce(reply({ keys: [{ ...key, status: "revoked", bound_device_count: 0, bound_devices: [] }] }));
  render(<Workbench />);
  await screen.findByLabelText("访问密钥");
  click("密钥管理");
  edit("管理员主密钥", "rejected");
  click("查看密钥列表");
  expect(await screen.findByRole("alert")).toHaveTextContent("管理员主密钥无效");
  edit("管理员主密钥", "example-admin");
  click("查看密钥列表");
  await screen.findByLabelText("密钥名称");
  expect(screen.getByLabelText("设备上限")).toHaveValue(1);
  expect(screen.getByLabelText("设备上限")).toHaveAttribute("max", "5");
  edit("密钥名称", key.label);
  edit("设备上限", "2");
  edit("绑定策略", "strict_lock");
  edit("有效期", "30");
  click("创建新访问密钥");
  await screen.findByText("example-issued");
  click("一键复制密钥");
  await screen.findByText("已复制");
  expect(writeText).toHaveBeenCalledWith("example-issued");
  expect(JSON.stringify([localStorage, sessionStorage])).not.toMatch(/example-admin|example-issued/);
  click("已保存，隐藏密钥");
  expect(screen.queryByText("example-issued")).toBeNull();
  fireEvent.click(screen.getByText(/查看绑定设备/));
  expect(screen.getByText("办公室电脑")).toBeVisible();
  expect(screen.getByText(stamp(key.bound_devices[0]!.last_seen_at))).toBeVisible();
  click("解绑设备");
  click("确认解绑设备");
  await screen.findByText("0 / 2");
  expect(screen.queryByText("办公室电脑")).toBeNull();
  click("停用");
  click("确认停用");
  await screen.findByText("已停用");
  const requests = calls("/auth/admin/keys").slice(1);
  expect(requests.map(init => JSON.parse(String(init.body)))).toMatchObject([
    { action: "list" },
    { action: "create", label: key.label, max_devices: 2, device_policy: "strict_lock", expires_in_days: 30 },
    { action: "unbind_devices", key_id: key.key_id }, { action: "revoke", key_id: key.key_id },
  ]);
  for (const request of requests) {
    expect(request.method).toBe("POST");
    expect(new Headers(request.headers).get("X-V3-Admin-Key")).toBe("example-admin");
    expect(request.body).not.toContain("example-admin");
  }
  expect(new Set(requests.map(r => new Headers(r.headers).get("Idempotency-Key"))).size).toBe(4);
  click("关闭");
  click("密钥管理");
  expect(screen.getByLabelText("管理员主密钥")).toHaveValue("");
  click("关闭");
  edit("访问密钥", "example-login");
  click(bind);
  await waitFor(() => expect(calls("/auth/login")).toHaveLength(1));
  expect(new Headers(calls("/auth/login")[0]!.headers).has("X-V3-Admin-Key")).toBe(false);
});
