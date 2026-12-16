"use client";

import { useState, type ReactNode } from "react";
import { announce } from "./access";
import type { AuthStatus } from "./authApi";
import { AdminKeysModal } from "./AdminKeysModal";
import { api, message, Pending, stamp, useResource, type Bootstrap, type Schema } from "./shared";

type Props = {
  bootstrap: Bootstrap;
  onSwitch: (id: string) => void;
  refresh: () => void;
  status?: AuthStatus | undefined;
  onLogout?: () => void;
};
type Caps = Schema["BudgetTierCapsV3"];
type Plugin = Schema["PluginStatusV3"];
const version = { schema_version: "3.0" } as const;
const rights = {
  allow_raw_disclosure_text: "允许展示披露原文",
  allow_external_model_export: "允许向外部模型发送资料",
  allow_governed_web: "允许访问受控网页（联网检索）",
} as const;
const plugins: Record<Plugin["plugin_id"], string> = {
  "instrument-directory": "证券目录", "filings-disclosures": "公告与披露",
  "financials-market": "财务与行情", "material-reader": "资料解析",
  "governed-web": "受控网页", "calc-visualization": "计算与图表",
  "history-hypotheses": "历史与判断", "report-delivery": "报告交付",
};
const capNames = {
  per_task_limit: "单任务上限", daily_limit: "每日上限",
  monthly_limit: "每月上限", tracking_limit: "跟踪任务上限",
};

function useAction() {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  async function run(action: () => Promise<void>) {
    if (pending) return;
    setPending(true);
    setError("");
    try { await action(); }
    catch (e) { setError(message(e)); }
    finally { setPending(false); }
  }
  return { pending, run, notice: error ? <p role="alert">{error}</p> : pending ? <p role="status">正在保存…</p> : null };
}

function Setting({ label, children }: { label: string; children: ReactNode }) {
  return <div className="row wb-between"><span>{label}</span><strong>{children}</strong></div>;
}

function Account({ bootstrap, onSwitch, refresh, status, onLogout }: Props) {
  const local = !status || status.auth_mode === "local_workbench";
  const people = useResource<Schema["V3PersonaSummary"][]>(local ? "/session-personas" : null);
  const [admin, setAdmin] = useState(false);
  const action = useAction();
  return <>
    <section className="wb-entry stack">
      <h2>当前身份</h2>
      {!local ? <div className="row wb-between">
        <strong>{bootstrap.display_name}</strong>
        {status.auth_mode === "access_key" && <button onClick={onLogout}>退出当前设备</button>}
      </div> : !people.data ? <Pending resource={people} /> : people.data.length ?
        <label className="row wb-between">本地研究员
          <select aria-label="切换本地研究员" value={bootstrap.actor_id}
            onChange={e => onSwitch(e.target.value)}>
            {people.data.map(p => <option value={p.actor_id} key={p.actor_id}>{p.display_name} · {p.actor_id}</option>)}
          </select>
        </label> : <p>{bootstrap.display_name}</p>}
      {!!people.data?.length && <small>切换后将立即清空未发送的草稿和当前页面的研究内容。</small>}
      {status?.auth_mode === "access_key" && <>
        {status.device_bound_until && <p>此设备绑定至 {stamp(status.device_bound_until)}（上海时间）</p>}
        <div><button onClick={() => setAdmin(true)}>密钥与设备管理</button></div>
        {admin && <AdminKeysModal onClose={() => setAdmin(false)} />}
      </>}
    </section>
    <section className="wb-entry stack">
      <h2>数据与外发权限</h2>
      <small>撤销后，正在执行的研究、原文核查和导出都会按新权限收窄范围。</small>
      <small>联网资讯还需启用受控网页插件、允许模型外发，并在在线研究中选择联网来源。</small>
      {(Object.keys(rights) as (keyof typeof rights)[]).map(key =>
        <label key={key} className="row wb-between">{rights[key]}
          <input type="checkbox" checked={bootstrap.permissions[key]} disabled={action.pending}
            onChange={e => {
              const body: Schema["V3PermissionPatchRequest"] = { ...version, [key]: e.target.checked };
              void action.run(async () => {
                await api("/permissions", "PATCH", body);
                announce({kind:"rights"});
                refresh();
              });
            }} />
        </label>)}
      {action.notice}
    </section>
  </>;
}

function MethodLibrary() {
  const methods = useResource<Schema["MethodCatalogV3"]>("/methods");
  const [query, setQuery] = useState("");
  if (!methods.data) return <Pending resource={methods} />;
  const visible = methods.data.items.filter(m => [m.display_name, m.purpose, m.method_id, ...m.legacy_skill_ids]
    .some(text => text.toLowerCase().includes(query.trim().toLowerCase())));
  return <>
    <label className="stack">查找研究方法
      <input type="search" value={query} onChange={e => setQuery(e.target.value)} placeholder="按名称、用途或技能编号搜索" />
    </label>
    {!visible.length && <p>没有匹配的方法，请换一个关键词。</p>}
    {visible.map(m => {
      const d = m.detail;
      return <details key={m.method_id} className="wb-entry">
        <summary>{m.display_name} · {m.version} · {{ available: "可用", unavailable: "工具不可用", blocked: "无权限" }[m.tool_status]}</summary>
        <p>{m.purpose}</p>
        <dl>
          {Object.entries({
            适用条件: d.applicable_when, 禁用条件: d.prohibited_when, 最少资料: d.minimum_evidence,
            可用工具: d.allowed_tools, 输出要求: d.output_requirements, 停止条件: d.stop_conditions,
            适用示例: [d.positive_example], 禁用示例: [d.negative_example], 对应技能: m.legacy_skill_ids,
          }).map(([label, values]) => <div key={label}><dt>{label}</dt><dd>{values.join("、") || "无"}</dd></div>)}
        </dl>
      </details>;
    })}
  </>;
}

function PluginLibrary({ refresh }: Pick<Props, "refresh">) {
  const catalog = useResource<Schema["PluginCatalogV3"]>("/plugins");
  const action = useAction();
  if (!catalog.data) return <Pending resource={catalog} />;
  return <>
    {action.notice}
    {catalog.data.items.map(p => <section className="wb-entry stack" key={p.plugin_id}>
      <label className="row wb-between"><strong>{plugins[p.plugin_id]}</strong>
        <input type="checkbox" checked={p.enabled} disabled={action.pending}
          onChange={e => {
            const body: Schema["PluginPatchRequestV3"] = { ...version, enabled: e.target.checked };
            void action.run(async () => {
              await api("/plugins/" + p.plugin_id, "PATCH", body);
              announce({kind:"rights"});
              refresh();
            });
          }} />
      </label>
      <span>{p.purpose}</span>
      <small>所需数据 · {p.required_data.join("、") || "无"}</small>
      <small>每次约 {p.reference_cost_units} 单位 · 最近调用{{ never: "暂无记录", succeeded: "成功", failed: "失败", blocked: "受限" }[p.last_call_status]}</small>
      {p.failure_reason && <p role="alert">{p.failure_reason}</p>}
    </section>)}
  </>;
}

function Budget({ refresh }: Pick<Props, "refresh">) {
  const resource = useResource<Schema["BudgetUsageSummaryV3"]>("/budgets");
  const action = useAction();
  const usage = resource.data;
  if (!usage) return <Pending resource={resource} />;
  return <form className="wb-entry stack" onSubmit={e => {
    e.preventDefault();
    const fields = new FormData(e.currentTarget);
    const caps: Caps = { ...usage.caps };
    for (const key of Object.keys(capNames) as (keyof typeof capNames)[]) caps[key] = String(fields.get(key));
    void action.run(async () => {
      await api("/budgets", "PUT", caps);
      refresh();
    });
  }}>
    <h2>费用预算</h2>
    <p>已结算 {usage.settled_units} · 在途预留 {usage.reserved_units} · 待核对 {usage.ambiguous_hold_units} 单位</p>
    <progress aria-label="预算使用比例" value={Number(usage.utilization_ratio)} max={1} />
    {usage.warning_80pct && <p role="alert">预算使用已达 80% 或以上，请检查剩余额度。</p>}
    {(Object.keys(capNames) as (keyof typeof capNames)[]).map(key =>
      <label className="row wb-between" key={key}>{capNames[key]}（单位）
        <input required name={key} inputMode="decimal" pattern="[0-9]+([.][0-9]+)?" title="请输入非负数"
          defaultValue={usage.caps[key]} />
      </label>)}
    {action.notice}
    <div><button className="primary" disabled={action.pending}>保存预算</button></div>
  </form>;
}

function StorageLedger() {
  const resource = useResource<Schema["StorageDeduplicationLedgerV3"]>("/storage-ledger");
  const ledger = resource.data;
  if (!ledger) return <Pending resource={resource} />;
  return <section className="wb-entry stack">
    <div className="row wb-between"><h2>存储去重账本</h2><button onClick={resource.reload}>刷新账本</button></div>
    <Setting label="逻辑存储">{ledger.logical_bytes.toLocaleString("zh-CN")} 字节</Setting>
    <Setting label="活动会话引用">{ledger.active_session_bindings}</Setting>
    <Setting label="规范原文修订">{ledger.canonical_disclosure_revisions}</Setting>
    <Setting label="规范向量">{ledger.canonical_vectors}</Setting>
    <Setting label="重复规范原文">{ledger.duplicate_canonical_copies}</Setting>
    <Setting label="同编码器重复向量">{ledger.duplicate_same_encoder_vectors}</Setting>
    <Setting label="去重率">{ledger.deduplication_ratio == null ? "暂无样本" : `${(Number(ledger.deduplication_ratio) * 100).toFixed(1)}%`}</Setting>
    <Setting label="待清理项目">{ledger.pending_purge_items}</Setting>
  </section>;
}

function Lessons() {
  const [cursor, setCursor] = useState("");
  const page = useResource<Schema["LessonPageV3"]>("/lessons" + (cursor ? "?cursor=" + encodeURIComponent(cursor) : ""));
  const action = useAction();
  if (!page.data) return <Pending resource={page} />;
  const next = page.data.next_cursor;
  return <>
    <p>经验通过独立保留集验证后，需手动启用才会用于新研究。</p>
    {action.notice}
    {!page.data.items.length && <p>目前还没有经验候选。完成判断复盘后再来查看。</p>}
    {page.data.items.map(item => {
      const evaluation = item.evaluation, enabled = item.status === "enabled";
      const path = "/lessons/" + encodeURIComponent(item.lesson_id);
      return <section className="wb-entry stack" key={item.lesson_id}>
        <strong>{item.recommendation}</strong>
        <small>{item.version} · {{ candidate: "候选", verified_disabled: "已验证，未启用", enabled: "已启用", revoked: "已撤销" }[item.status]}</small>
        <p>适用条件 · {item.trigger_condition}</p>
        {evaluation && <div>
          <strong>{evaluation.passed ? "验证通过" : "验证未通过"} · {evaluation.sample_size} 个样本</strong>
          <small>保留集 {evaluation.holdout_id} · {stamp(evaluation.evaluated_at)}</small>
          <p>重复错误 {evaluation.repeated_errors_before} → {evaluation.repeated_errors_after}</p>
          <p>证据支持率变化 {evaluation.evidence_support_delta} · 拒答率变化 {evaluation.refusal_rate_delta} · 费用变化 {evaluation.cost_delta_units} 单位</p>
        </div>}
        <div className="row">
          {!enabled && <button disabled={action.pending} onClick={() => action.run(async () => {
            await api(path + "/evaluate", "POST");
            page.reload();
          })}>保留集验证</button>}
          <button disabled={action.pending || (!enabled && !evaluation?.passed)} onClick={() => action.run(async () => {
            const body: Schema["LessonToggleRequestV3"] = { ...version, enabled: !enabled };
            await api(path + "/toggle", "POST", body);
            page.reload();
          })}>{enabled ? "撤销经验" : "启用经验"}</button>
        </div>
      </section>;
    })}
    <div className="row">
      {cursor && <button onClick={() => setCursor("")}>返回首页</button>}
      {next && <button onClick={() => setCursor(next)}>下一页</button>}
    </div>
  </>;
}

const tabs = ["身份与权限", "方法库", "插件管理", "经验候选", "预算与存储"] as const;
export function Settings(props: Props) {
  const [tab, setTab] = useState<typeof tabs[number]>("身份与权限");
  return <section className="wb-page stack">
    <h1>设置与工具</h1>
    <div className="row" role="group" aria-label="设置分类">
      {tabs.map(item => <button key={item} aria-pressed={item === tab}
        onClick={() => setTab(item)}>{item}</button>)}
    </div>
    {tab === "身份与权限" && <Account {...props} />}
    {tab === "方法库" && <MethodLibrary />}
    {tab === "插件管理" && <PluginLibrary refresh={props.refresh} />}
    {tab === "经验候选" && <Lessons />}
    {tab === "预算与存储" && <><Budget refresh={props.refresh} /><StorageLedger /></>}
  </section>;
}
