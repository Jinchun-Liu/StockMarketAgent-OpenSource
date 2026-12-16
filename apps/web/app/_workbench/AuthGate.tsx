"use client";

import { useState } from "react";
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
      <h1>StockMarketAgent 研究工作台</h1>
      <p>请输入授权访问密钥。验证通过后将自动绑定当前设备，后续无需重复登录。</p>
      <form className="stack wb-entry" autoComplete="off" onSubmit={async event => {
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
        <div className="wb-key-input">
          <label htmlFor="wb-access-key">访问密钥</label>
          <input id="wb-access-key" required type={visible ? "text" : "password"} value={key}
            spellCheck={false} autoComplete="off" maxLength={256} disabled={pending}
            onChange={event => setKey(event.target.value)} />
          <button type="button" disabled={pending} aria-controls="wb-access-key"
            onClick={() => setVisible(!visible)}>{visible ? "隐藏" : "显示"}</button>
        </div>
        <label>设备名称
          <input required maxLength={80} value={device} onChange={event => setDevice(event.target.value)} disabled={pending}
            aria-describedby="wb-device-hint" />
        </label>
        <small id="wb-device-hint">管理员可见此名称。为不同设备取名，方便以后识别。</small>
        {error && <p role="alert">{error}</p>}
        <button disabled={pending} className="primary">{pending ? "正在验证…" : "验证并绑定当前设备"}</button>
      </form>
      <footer><button className="quiet" disabled={pending} onClick={() => {
        setVisible(false);
        setAdmin(true);
      }}>管理员创建与管理密钥</button></footer>
      {admin && <AdminKeysModal onClose={() => setAdmin(false)} />}
    </section>
  );
}
