"use client";

import { useState } from "react";
import { ChartNoAxesCombined, Eye, EyeOff } from "lucide-react";
import { ApiError, message } from "./shared";
import { AdminKeysModal } from "./AdminKeysModal";

type LoginProps = { onLogin: (key: string, device: string) => Promise<void> };

function loginError(error: unknown) {
  if (error instanceof ApiError) {
    if (error.status === 401) return "访问密钥无效或已过期，请核对后重新输入。";
    if (error.status === 403)
      return "已达到设备绑定上限，请联系管理员解绑旧设备后重试。";
    if (error.status === 429) return "登录尝试过于频繁，请稍后重试。";
  }
  return message(error);
}

function deviceName() {
  const ua = navigator.userAgent;
  const system = /Windows/.test(ua) ? "Windows" : /Android/.test(ua) ? "Android"
    : /iPhone|iPad/.test(ua) ? "iOS" : /Mac/.test(ua) ? "macOS" : /Linux/.test(ua) ? "Linux" : "当前设备";
  const browser = /Edg/.test(ua) ? "Edge" : /Firefox|FxiOS/.test(ua) ? "Firefox"
    : /Chrome|CriOS/.test(ua) ? "Chrome" : /Safari/.test(ua) ? "Safari" : "浏览器";
  return system + " · " + browser;
}

export function AuthGate({ onLogin }: LoginProps) {
  const [admin, setAdmin] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [visible, setVisible] = useState(false);
  const [key, setKey] = useState("");
  const [device, setDevice] = useState(deviceName);
  return (
    <section className="wb-page wb-login stack">
      <div className="wb-login-head">
        <ChartNoAxesCombined size={24} strokeWidth={2} aria-hidden="true" />
        <h1>财经Agent</h1>
      </div>
      <form className="wb-login-form" autoComplete="off" onSubmit={async event => {
        event.preventDefault();
        if (pending) return;
        if (!key.trim() || !device.trim()) {
          setError("请输入访问密钥和设备名称。");
          return;
        }
        setError("");
        setVisible(false);
        setKey("");
        setPending(true);
        try {
          await onLogin(key.trim(), device.trim());
        } catch (err) {
          setError(loginError(err));
        } finally {
          setPending(false);
        }
      }}>
        <div className="wb-key-field">
          <label htmlFor="wb-access-key">访问密钥</label>
          <div className="wb-key-wrap">
            <input id="wb-access-key" required type={visible ? "text" : "password"} value={key}
              spellCheck={false} autoComplete="off" maxLength={256} disabled={pending}
              onChange={event => setKey(event.target.value)} />
            <button type="button" className="wb-key-toggle" disabled={pending} aria-controls="wb-access-key"
              aria-label={visible ? "隐藏" : "显示"} onClick={() => setVisible(!visible)}>
              {visible ? <EyeOff size={16} strokeWidth={1.75} aria-hidden="true" /> : <Eye size={16} strokeWidth={1.75} aria-hidden="true" />}
            </button>
          </div>
        </div>
        <label>设备名称
          <input required maxLength={80} value={device} onChange={event => setDevice(event.target.value)} disabled={pending} />
        </label>
        {error && <p role="alert">{error}</p>}
        <button disabled={pending} className="primary">{pending ? "验证中…" : "进入"}</button>
      </form>
      <footer>
        <button className="quiet" disabled={pending} onClick={() => {
          setVisible(false);
          setAdmin(true);
        }}>密钥管理</button>
      </footer>
      {admin && <AdminKeysModal onClose={() => setAdmin(false)} />}
    </section>
  );
}
