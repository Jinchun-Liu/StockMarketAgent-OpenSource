"use client";

import { useRef, useState } from "react";
import { auth, type KeyOperation, type KeySummary } from "./authApi";
import { ApiError, Dialog, message, stamp } from "./shared";

const policies = {
  rebind_on_key: "换设备输入密钥自动换绑旧设备",
  strict_lock: "严格锁定首台设备（换设备需管理员解绑）",
};
const actions = { revoke: "停用", activate: "启用", unbind_devices: "解绑设备", delete: "删除" };
type Action = keyof typeof actions;
type Run = (operation: KeyOperation) => Promise<void>;

function CreateKey({ run, busy }: { run: Run; busy: boolean }) {
  return <form className="stack wb-entry" onSubmit={event => {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    const days = fields.get("days");
    void run({
      action: "create",
      label: String(fields.get("label")).trim(),
      max_devices: Number(fields.get("limit")),
      device_policy: fields.get("policy") === "strict_lock" ? "strict_lock" : "rebind_on_key",
      expires_in_days: days ? Number(days) : null,
    });
  }}>
    <div className="wb-key-fields">
      <label>密钥名称<input name="label" required maxLength={256} pattern=".*\S.*" /></label>
      <label>设备上限<input name="limit" type="number" min={1} max={5} defaultValue={1} required /></label>
      <label>有效期<select name="days">
        <option value="">长期有效</option>
        {[7, 30, 90].map(days => <option key={days} value={days}>{days} 天</option>)}
      </select></label>
      <label>绑定策略<select name="policy">
        {Object.entries(policies).map(([value, text]) => <option key={value} value={value}>{text}</option>)}
      </select></label>
    </div>
    <div><button className="primary" disabled={busy}>创建新访问密钥</button></div>
  </form>;
}

function KeyRow({ item, busy, run, now }: { item: KeySummary; busy: boolean; run: Run; now: number }) {
  const [confirm, setConfirm] = useState<Action>();
  const expired = item.expires_at && Date.parse(item.expires_at) <= now;
  const available: Action[] = [item.status === "active" ? "revoke" : "activate", "unbind_devices", "delete"];
  return <>
    <tr>
      <th scope="row">{item.label}<small>{item.expires_at ? stamp(item.expires_at) + " 到期" : "长期有效"}</small></th>
      <td><code>{item.key_prefix}…</code></td>
      <td>{item.status === "revoked" ? "已停用" : expired ? "已过期" : "有效"}</td>
      <td>{item.bound_device_count} / {item.max_devices}</td>
      <td>{item.last_used_at ? stamp(item.last_used_at) : "暂无记录"}</td>
      <td><div className="row">
        {available.map(action => <button key={action} className={action === "delete" ? "wb-danger" : ""}
          disabled={busy || (action === "unbind_devices" && !item.bound_device_count)}
          onClick={() => setConfirm(action)}>{actions[action]}</button>)}
      </div></td>
    </tr>
    {confirm && <tr><td colSpan={6}>
      <div className="row">
        <span>确认对「{item.label}」执行{actions[confirm]}？{confirm === "delete" ? "删除后无法恢复。"
          : confirm === "activate" ? "持有此密钥的人可重新登录。" : "所有已绑定设备将退出登录。"}</span>
        <button disabled={busy} onClick={() => setConfirm(undefined)}>取消</button>
        <button disabled={busy} className={confirm === "activate" ? "primary" : "wb-danger"}
          onClick={() => {
            void run({ action: confirm, key_id: item.key_id });
            setConfirm(undefined);
          }}>确认{actions[confirm]}</button>
      </div>
    </td></tr>}
    {!!item.bound_devices.length && <tr><td colSpan={6}>
      <details>
        <summary>查看绑定设备 · {policies[item.device_policy]}</summary>
        {item.bound_devices.map((device, index) =>
          <dl className="wb-columns wb-device" key={device.bound_at + index}>
            <div><dt>设备名称</dt><dd>{device.device_name}</dd></div>
            <div><dt>绑定时间</dt><dd>{stamp(device.bound_at)}</dd></div>
            <div><dt>最近访问</dt><dd>{stamp(device.last_seen_at)}</dd></div>
            <div><dt>绑定到期</dt><dd>{stamp(device.expires_at)}</dd></div>
          </dl>)}
      </details>
    </td></tr>}
  </>;
}

function IssuedKey({ value, dismiss }: { value: string; dismiss: () => void }) {
  const [hint, setHint] = useState("");
  const plaintext = useRef<HTMLElement>(null);
  async function copy() {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(value);
      } else {
        const selection = window.getSelection();
        if (!selection || !plaintext.current) throw new Error();
        selection.selectAllChildren(plaintext.current);
        if (!document.execCommand?.("copy")) throw new Error();
        selection.removeAllRanges();
      }
      setHint("已复制");
    } catch {
      setHint("无法自动复制，请选中上方密钥手动复制。");
    }
  }
  return <div className="wb-issued stack">
    <strong role="status">新密钥仅显示一次，请立即保存。</strong>
    <code ref={plaintext}>{value}</code>
    <div className="row">
      <button onClick={copy}>一键复制密钥</button>
      <button className="primary" onClick={dismiss}>已保存，隐藏密钥</button>
    </div>
    {hint && <p role="status">{hint}</p>}
  </div>;
}

export function AdminKeysModal({ onClose }: { onClose: () => void }) {
  const [master, setMaster] = useState("");
  const [list, setList] = useState<{ keys: KeySummary[]; now: number }>();
  const [issued, setIssued] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function run(operation: KeyOperation) {
    if (busy || !master.trim()) return;
    setBusy(true);
    setError("");
    setIssued("");
    try {
      const result = await auth.admin(master.trim(), operation);
      setList({ keys: result.keys, now: Date.now() });
      if (operation.action === "create") {
        if (result.issued_plaintext_key) setIssued(result.issued_plaintext_key);
        else setError("未收到新密钥的明文，请先刷新列表核对创建结果。");
      }
    } catch (err) {
      if (err instanceof ApiError && [401, 403].includes(err.status)) {
        setMaster("");
        setList(undefined);
        setError("管理员主密钥无效，请重新输入。");
      } else if (err instanceof ApiError && err.status === 429) {
        setError("操作过于频繁，请稍后重试。");
      } else setError(message(err));
    } finally {
      setBusy(false);
    }
  }
  return <Dialog title="财经Agent · 密钥与设备管理" onClose={onClose}>
    <div className="stack wb-key-admin">
      {error && <p role="alert">{error}</p>}
      {busy && <p role="status">正在处理…</p>}
      {!list ? <form className="stack" autoComplete="off" onSubmit={event => {
        event.preventDefault();
        void run({ action: "list" });
      }}>
        <label>管理员主密钥<input type="password" required autoComplete="off" disabled={busy}
          value={master} onChange={event => setMaster(event.target.value)} /></label>
        <div><button className="primary" disabled={busy || !master.trim()}>查看密钥列表</button></div>
      </form> : <>
        {issued && <IssuedKey value={issued} dismiss={() => setIssued("")} />}
        <CreateKey busy={busy} run={run} />
        <div className="row wb-between">
          <h3>访问密钥（{list.keys.length}）</h3>
          <small>时间均为上海时间</small>
          <button disabled={busy} onClick={() => run({ action: "list" })}>刷新列表</button>
        </div>
        {!list.keys.length ? <p>暂无访问密钥。创建后可将密钥发给研究员。</p> :
          <div className="wb-key-list" role="region" aria-label="密钥列表" tabIndex={0}>
            <table>
              <thead><tr>{["名称", "前缀", "状态", "绑定设备", "最后活跃", "操作"].map(title =>
                <th scope="col" key={title}>{title}</th>)}</tr></thead>
              <tbody>{list.keys.map(item =>
                <KeyRow key={item.key_id} item={item} busy={busy} run={run} now={list.now} />)}</tbody>
            </table>
          </div>}
      </>}
    </div>
  </Dialog>;
}
