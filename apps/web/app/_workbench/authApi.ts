import { randomId } from "@/lib/random-id";
import { api, type Schema } from "./shared";

export type AuthStatus = Schema["AuthStatusV3"];
type AdminRequest = Schema["AdminKeyOperationRequestV3"];
export type KeyOperation = Pick<AdminRequest, "action" | "key_id" | "label" | "expires_in_days">
  & Partial<Pick<AdminRequest, "device_policy" | "max_devices">>;
type Result = Schema["AdminKeyOperationResultV3"];
export type KeySummary = Result["keys"][number];

function deviceId() {
  const name = "sma:v3:device_id";
  try {
    const saved = localStorage.getItem(name);
    if (saved?.trim() && saved.length <= 256) return saved;
    const id = randomId();
    localStorage.setItem(name, id);
    return id;
  } catch {
    throw new Error("请允许此浏览器使用本地存储，以便识别已绑定的设备。");
  }
}

const statusPath = "/auth/status";
export const auth = {
  statusPath,
  status: () => api<AuthStatus>(statusPath),
  async login(access_key: string, device_name: string) {
    const result = await api<AuthStatus>("/auth/login", "POST", {
      schema_version: "3.0", access_key, device_name, device_id: deviceId(),
    } satisfies Schema["AuthLoginRequestV3"]);
    if (!result?.authenticated) throw new Error("登录未完成，请重新输入密钥。");
  },
  logout: () => api<AuthStatus>("/auth/logout", "POST"),
  async admin(master: string, operation: KeyOperation) {
    const result = await api<Result>("/auth/admin/keys", "POST", {
      schema_version: "3.0", max_devices: 1, device_policy: "rebind_on_key", ...operation,
    } satisfies AdminRequest, undefined, { adminKey: master });
    if (!Array.isArray(result?.keys)) throw new Error("未收到密钥列表，请重试。");
    return result;
  },
};
