import { useState } from "react";
import { api, Dialog } from "./shared";
import { defaultOptions, depthLabels, layoutLabels, message, optionsFrom, sourceLabels, type Method, type Options, type Template, type Schema } from "./ComposerModel";

export type ChangeOptions = (patch: Partial<Options>) => void;

export function methodChoice(options: Options, id: string, action: string): Partial<Options> {
  const prefs = options.method_preferences;
  function change(list: string[] = [], include: boolean) {
    return [...list.filter(item => item !== id), ...(include ? [id] : [])];
  }
  return { method_preferences: {
    ...prefs, required: change(prefs.required, action === "required"), excluded: change(prefs.excluded, action === "excluded"),
  } };
}

export function estimate(cap: string, mode: Schema["WorkbenchBootstrapV3"]["mode"]) {
  return mode === "offline_deterministic" ? "外部费用 0" : "预计 0–" + cap + " 计费单位";
}

type ScopeProps = {
  bootstrap: Schema["WorkbenchBootstrapV3"];
  options: Options;
  change: ChangeOptions;
  methods: Method[];
  cutoff: string;
  setCutoff: (value: string) => void;
  cap: string;
  setCap: (value: string) => void;
  close: () => void;
  save: () => void;
  reset: () => void;
};

export function ComposerScope({ bootstrap, options, change, methods, cutoff, setCutoff, cap, setCap, close, save, reset }: ScopeProps) {
  const { output, depth, method_preferences: prefs, source_policy: policy, allowed_sources: allowed = [] } = options;
  const ceiling = bootstrap.budget.caps.per_task_limit;
  const [filter, setFilter] = useState("");
  return <Dialog title="范围与方法" onClose={close}>
    <div className="stack cq-scope">
      <label>研究深度
        <select value={depth} onChange={e => change({ depth: e.target.value as Options["depth"] })}>
          {Object.entries(depthLabels).map(([key, name]) => <option key={key} value={key}>{name}</option>)}
        </select>
      </label>
      <small>{({ quick: "优先使用已有证据", standard: "核查核心数字与主要反证", deep: "多轮交叉验证和同行比较" })[depth]} · {estimate(cap || ceiling, bootstrap.mode)}</small>
      <label>单次预算上限（最多 {ceiling} 计费单位）
        <input type="number" min="0" max={ceiling} step="any" placeholder={ceiling} value={cap} onChange={e => setCap(e.target.value)} />
      </label>
      <label>输出形式
        <select value={output.layout} onChange={e => change({ output: { ...output, layout: e.target.value as typeof output.layout } })}>
          {Object.entries(layoutLabels).map(([key, name]) => <option key={key} value={key}>{name}</option>)}
        </select>
      </label>
      <label>表达风格
        <select value={output.style} onChange={e => change({ output: { ...output, style: e.target.value as typeof output.style } })}>
          <option value="plain">通俗</option><option value="professional">专业</option>
        </select>
      </label>
      <label>信息截点（北京时间，留空为当前）
        <input type="datetime-local" value={cutoff} onChange={e => setCutoff(e.target.value)} />
      </label>
      <label>允许来源
        <select value={policy} onChange={e => change({ source_policy: e.target.value as Options["source_policy"], allowed_sources: [] })}>
          {Object.entries(sourceLabels).map(([key, name]) => <option key={key} value={key}>{name}</option>)}
        </select>
      </label>
      {policy === "custom" && <div className="row">
        {Object.entries({ "sec-edgar": "SEC 财报", "filings-disclosures": "补查行业公告", "material-reader": "已给资料", "governed-web": "受控网页", "financials-market": "财务与行情" }).map(([id, name]) => {
          const blocked = (id === "governed-web" && !bootstrap.permissions.allow_governed_web) ||
            !bootstrap.permissions.enabled_plugin_ids.some(item => item === (id === "sec-edgar" ? "filings-disclosures" : id));
          return <label key={id}><input type="checkbox" checked={allowed.includes(id)} disabled={blocked && !allowed.includes(id)}
            onChange={e => change({ allowed_sources: e.target.checked ? [...allowed, id] : allowed.filter(source => source !== id) })} />
            {name}{blocked ? "（未授权）" : ""}</label>;
        })}
      </div>}
      <label>研究方法<input type="search" placeholder="按名称筛选" value={filter} onChange={e => setFilter(e.target.value)} /></label>
      <label><input type="checkbox" checked={prefs.auto_enabled} onChange={e => change({ method_preferences: { ...prefs, auto_enabled: e.target.checked } })} />允许自动选择方法</label>
      {methods.filter(method => method.display_name.includes(filter)).map(method => {
        const id = method.method_id;
        return <label key={id} className="cq-method">{method.display_name}
          <select value={prefs.excluded?.includes(id) ? "excluded" : prefs.required?.includes(id) ? "required" : "auto"}
            onChange={e => change(methodChoice(options, id, e.target.value))}>
            <option value="auto">{prefs.auto_enabled ? "自动选择" : "未指定"}</option>
            <option value="required" disabled={method.tool_status !== "available"}>必须使用</option>
            <option value="excluded">本次禁用</option>
          </select>
        </label>;
      })}
      <div className="row"><button onClick={reset}>恢复默认值</button><button onClick={save}>另存为我的模板</button>
        <button className="primary" onClick={close}>完成</button></div>
    </div>
  </Dialog>;
}

type TemplatesProps = {
  options: Options;
  items: Template[];
  update: (rows: Template[]) => void;
  apply: (template: Template) => void;
  close: () => void;
  edit?: Template | undefined;
};

export function ComposerTemplates({ options, items, update, apply, close, edit }: TemplatesProps) {
  const [name, setName] = useState(edit?.name ?? "");
  const [current, setCurrent] = useState(edit);
  const [settings, setSettings] = useState(options);
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);

  async function mutate(remove?: Template) {
    setPending(true);
    setError("");
    try {
      if (remove) {
        await api("/templates/" + remove.template_id, "DELETE");
        update(items.filter(item => item.template_id !== remove.template_id));
        if (current === remove) { setCurrent(undefined); setName(""); }
      } else {
        const saved = await api<Template>(current ? "/templates/" + current.template_id : "/templates",
          current ? "PUT" : "POST", { ...settings, name: name.trim() });
        update([saved, ...items.filter(item => item.template_id !== saved.template_id)]);
        setCurrent(undefined);
        setName("");
      }
    } catch (err) { setError(message(err)); }
    finally { setPending(false); }
  }
  return <Dialog title="我的模板" onClose={close}>
    <div className="stack cq-scope">
      <small>仅保存方法、来源和输出设置。问题、语音、附件和账号授权不会复制。</small>
      <label>模板名称<input maxLength={256} value={name} onChange={e => setName(e.target.value)} /></label>
      <div className="row">
        <button disabled={pending || !name.trim()} onClick={() => mutate()} className="primary">{current ? "更新模板" : "保存为新模板"}</button>
        <button onClick={() => setSettings(defaultOptions)}>恢复内置默认值</button>
        <button onClick={() => setSettings(options)}>使用当前研究设置</button>
      </div>
      <small>{depthLabels[settings.depth]} · {sourceLabels[settings.source_policy]} · {layoutLabels[settings.output.layout]}</small>
      {error && <span role="alert">{error}</span>}
      {items.map(item => <div key={item.template_id} className="cq-panel">
        <b>{item.name}</b>
        {item.invalid_reasons?.length ? <span role="alert">选项失效 · {item.invalid_reasons.join("、")}</span> : null}
        <div className="row">
          <button onClick={() => apply(item)}>使用并编辑</button>
          <button onClick={() => { setCurrent(item); setName(item.name); setSettings(optionsFrom(item)); }}>重命名</button>
          <button onClick={() => { setCurrent(undefined); setName(item.name + " 副本"); setSettings(optionsFrom(item)); }}>复制</button>
          <button disabled={pending} onClick={() => mutate(item)}>删除</button>
        </div>
      </div>)}
    </div>
  </Dialog>;
}
