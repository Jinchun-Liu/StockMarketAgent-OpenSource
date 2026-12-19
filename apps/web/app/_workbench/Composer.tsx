"use client";

import { useEffect, useRef, useState } from "react";
import { api, ApiError, Dialog, type Bootstrap, type Schema } from "./shared";
import { canSearchWeb, defaultOptions, defaultOptionsFor, defaultScopeFor, depthLabels, isWebScope, layoutLabels, localConflict, message, optionsFrom, sourceLabels, version, webScope,
  type Method, type Options, type Request, type Template } from "./ComposerModel";
import { ComposerScope, ComposerTemplates, estimate, methodChoice } from "./ComposerScope";
import { ComposerReferences, directoryNotice, resolveInput, type Resolution } from "./ComposerReferences";
import { useComposerMaterials } from "./ComposerMaterials";
import { ComposerVoice } from "./ComposerVoice";
import { clearDraft, clearPending, pendingKey, readDraft, requestHash, writeDraft, type Draft } from "./ComposerStorage";
import "./Composer.css";

type Props = { bootstrap: Bootstrap; initial?: Request | undefined; seed?: string | undefined; onOpen: (id: string) => void };
type Panel = "scope" | "references" | "methods" | "templates" | null;
type Conflict = { request: Request; result: Schema["ResearchPreflightResultV3"] };
type Resolved = { query: string; at: string | null; result: Resolution };

function toLocal(iso?: string | null) {
  if (!iso || !Number.isFinite(Date.parse(iso))) return "";
  return new Date(Date.parse(iso) + 8 * 3600000).toISOString().slice(0, -1).replace(/\.000$/, "").replace(/(:\d\d):00$/, "$1");
}

function instrumentSubjects(result: Resolution, chosen: string[] | null) {
  return result.candidates.filter(item => item.kind === "instrument" && (!chosen || chosen.includes(item.ref)))
    .map(({ kind, ref, display_name }) => ({ ...version, kind, ref, display_name }));
}

export function Composer(props: Props) {
  return <ComposerBody key={props.seed ?? ""} {...props} />;
}

function ComposerBody({ bootstrap, initial, seed, onOpen }: Props) {
  const actor = bootstrap.actor_id;
  const [draft] = useState(() => initial || seed ? undefined : readDraft(actor));
  const [question, setQuestion] = useState(initial?.question ?? seed ?? draft?.text ?? "");
  const [pendingVoiceConfirmation, setPendingVoiceConfirmation] = useState(Boolean(draft?.voicePending));
  const directory = bootstrap.permissions.enabled_plugin_ids.includes("instrument-directory");
  const canSearch = canSearchWeb(bootstrap);
  const baseScope = defaultScopeFor(bootstrap);
  const baseOptions = defaultOptionsFor(bootstrap);
  const [scopeTouched, setScopeTouched] = useState(Boolean(initial || draft?.options));
  const [rawOptions, setOptions] = useState<Options>(() => initial ? optionsFrom(initial) : draft?.options ?? baseOptions);
  const options: Options = !initial && !scopeTouched ? { ...rawOptions, ...baseScope } : rawOptions;
  const [at, setAt] = useState(initial?.as_of ?? draft?.as_of ?? null);
  const cutoff = toLocal(at);
  const [cap, setCap] = useState(initial?.budget_limit_units ?? draft?.budget_limit_units ?? "");
  const [panel, setPanel] = useState<Panel>(null);
  const [methods, setMethods] = useState<Method[]>([]);
  const [templates, setTemplates] = useState<Template[]>([]);
  const [templateId, setTemplateId] = useState(initial?.template_id ?? draft?.template_id ?? null);
  const [error, setError] = useState("");
  const [catalogError, setCatalogError] = useState("");
  const [busy, setBusy] = useState(false);
  const [recording, setRecording] = useState(false);
  const [resolved, setResolved] = useState<Resolved>();
  const [chosen, setChosen] = useState<string[] | null>(draft?.chosen ?? null);
  const [savedSubjects, setSavedSubjects] = useState(initial?.subjects ?? draft?.subjects);
  const [conflict, setConflict] = useState<Conflict>();
  const [highlights, setHighlights] = useState<Schema["TranscriptionHighlightV3"][]>([]);
  const textarea = useRef<HTMLTextAreaElement>(null);
  const composing = useRef(false);
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  const materials = useComposerMaterials(draft?.materials);
  const query = question.trim();
  const ceiling = bootstrap.budget.caps.per_task_limit;
  const preset = bootstrap.presets.find(item => item.preset_id === options.preset_id);
  const template = templates.find(item => item.template_id === templateId);
  const current = directory && resolved?.query === query && resolved.at === at ? resolved.result : undefined;
  const unavailable = !directory || Boolean(current?.disabled);
  const codeOnly = /^(?:(?:(?:XSHE|XSHG):)?\d{6}|(?:(?:XNAS|XNYS):)?(?:NVDA|AMD|INTC|AAPL|MSFT|GOOGL?|AMZN|META|TSLA|AVGO|ORCL|TSM))$/i.test(query);

  useEffect(() => {
    const input = textarea.current;
    if (input) {
      input.style.height = "auto";
      input.style.height = Math.max(112, input.scrollHeight) + "px";
    }
  }, [question]);

  const snapshot = JSON.stringify({
    text: question, voicePending: pendingVoiceConfirmation, options, chosen, as_of: at,
    budget_limit_units: cap, template_id: templateId, materials: materials.savedMaterials,
    subjects: savedSubjects?.length ? savedSubjects : current ? instrumentSubjects(current, chosen) : [],
  } satisfies Draft);
  const lastSaved = useRef(draft);
  const previous = useRef(initial ? "" : snapshot);
  useEffect(() => {
    if (snapshot === previous.current) return;
    previous.current = snapshot;
    lastSaved.current = writeDraft(actor, JSON.parse(snapshot));
  }, [actor, snapshot]);

  useEffect(() => {
    const fail = (err: unknown) => setCatalogError("方法或模板暂时不可用。" + message(err));
    api<Schema["MethodCatalogV3"]>("/methods").then(data => setMethods(data.items)).catch(fail);
    api<Schema["ResearchTemplatePageV3"]>("/templates?limit=100").then(data => setTemplates(data.items)).catch(fail);
  }, []);

  useEffect(() => {
    if (!query || !directory) return;
    let live = true;
    const timer = window.setTimeout(() => {
      resolveInput(query, at, directory).then(result => {
        if (live) setResolved({ query, at, result });
      }).catch(() => { /* On send, resolve the current value again and surface any error. */ });
    }, 280);
    return () => { live = false; window.clearTimeout(timer); };
  }, [query, at, directory]);

  function edit(value: string) {
    setQuestion(value);
    setChosen(null);
    setSavedSubjects(undefined);
    setError("");
  }

  function change(patch: Partial<Options>) {
    if ("source_policy" in patch || "allowed_sources" in patch) setScopeTouched(true);
    // The service unions persisted method rules. Explicit edits replace the template.
    setTemplateId(null);
    setOptions(prev => ({ ...(!initial && !scopeTouched ? { ...prev, ...baseScope } : prev), ...patch }));
    setError("");
  }

  function changeCutoff(value: string) {
    setTemplateId(null);
    if (value === cutoff) return;
    setSavedSubjects(undefined);
    setAt(value ? value + (value.length === 16 ? ":00" : "") + "+08:00" : null);
  }

  function apply(item: Template) {
    setScopeTouched(true);
    const next = optionsFrom(item);
    const prefs = next.method_preferences;
    const excluded = [...new Set([...(options.method_preferences.excluded ?? []), ...(prefs.excluded ?? [])])];
    setOptions({ ...next, method_preferences: {
      ...prefs, excluded, required: (prefs.required ?? []).filter(id => !excluded.includes(id)),
    } });
    setTemplateId(item.template_id);
    setPanel(null);
  }

  function choosePreset(item: Schema["PresetDefinitionV3"]) {
    const selecting = preset?.preset_id !== item.preset_id;
    change({ preset_id: selecting ? item.preset_id : null, output: selecting ? item.output : defaultOptions.output });
    setTemplateId(null);
    if (!query || query === preset?.default_question) edit(selecting ? item.default_question : "");
    textarea.current?.focus();
    if (!query || query === preset?.default_question) requestAnimationFrame(() => textarea.current?.setSelectionRange(0, 0));
  }

  async function create(request: Request) {
    if (request.source_policy === "attachments_only" && !request.material_refs?.length) {
      setError("仅附件研究需要先添加资料。");
      return;
    }
    const digest = await requestHash(request);
    if (!mounted.current) return;
    const key = await pendingKey(actor, digest, () => mounted.current);
    if (!key || !mounted.current) return;
    try {
      const data = await api<Schema["ResearchSessionAcceptedV3"]>("/research-sessions", "POST", request, key);
      await clearPending(actor, digest, key);
      clearDraft(actor, lastSaved.current);
      if (mounted.current) onOpen(data.session_id);
    } catch (err) {
      // A timeout or a server error may arrive after acceptance. Retain the original key.
      if (err instanceof ApiError && err.status >= 400 && err.status < 500 && ![408, 425, 429].includes(err.status)) {
        await clearPending(actor, digest, key);
      }
      throw err;
    }
  }

  async function send(option?: Schema["InputConflictOptionV3"]) {
    if (busy || recording || composing.current || !query || (!option && conflict)) return;
    setBusy(true);
    setError("");
    try {
      if (conflict && option) {
        const { request } = conflict;
        setConflict(undefined);
        await create({ ...request, template_id: request.source_policy === option.source_policy ? request.template_id ?? null : null,
          source_policy: option.source_policy, conflict_resolution: option.resolution,
          allowed_sources: option.source_policy === "custom" ? request.allowed_sources ?? [] : [] });
        return;
      }
      if (materials.issue) throw new Error(materials.issue);

      if (options.source_policy === "custom" && !options.allowed_sources?.length) throw new Error("请在范围与方法中至少选择一个来源。");
      if (cap && (!Number.isFinite(Number(cap)) || Number(cap) < 0 || Number(cap) > Number(ceiling))) {
        throw new Error("单次预算须在 0 至 " + ceiling + " 之间。");
      }
      const result = current ?? await resolveInput(query, at, directory);
      setResolved({ query, at, result });
      const candidates = result.candidates.filter(item => item.kind === "instrument");
      if (result.disabled && codeOnly && options.source_policy !== "attachments_only") throw new Error(directoryNotice);
      if (!result.disabled && !candidates.length && codeOnly) throw new Error("暂未识别证券代码，请核对或通过引用换选。");
      if (!chosen && result.needs_confirmation && candidates.length) {
        throw new Error("请点选要研究的公司，最多可同时选择三家。");
      }
      const subjects = !result.disabled && savedSubjects?.length ? savedSubjects : instrumentSubjects(result, chosen);
      if (subjects.length > 3 || (chosen && candidates.length && !subjects.length)) throw new Error("请选择 1 至 3 家公司。");
      const request: Request = {
        ...options, question: preset && !query.includes(preset.default_question) ? query + " · " + preset.default_question : query,
        subjects,
        material_refs: materials.refs, budget_limit_units: cap || null, template_id: templateId,
        execution_mode_preference: isWebScope(options) && canSearch ? "live_astra" : "auto", as_of: at,
      };
      const resultCheck = await api<Schema["ResearchPreflightResultV3"]>("/research-sessions/preflight", "POST", request);
      const confirmation = resultCheck.requires_confirmation ? resultCheck : localConflict(request);
      if (confirmation) setConflict({ request, result: confirmation });
      else await create(request);
    } catch (err) { setError(message(err)); }
    finally { setBusy(false); }
  }

  function insert(text: string) {
    edit([question, text].filter(Boolean).join(" "));
    setPanel(null);
    textarea.current?.focus();
  }

  const prefs = options.method_preferences;
  const hasAttachment = options.source_policy === "attachments_only";
  const labels = current?.candidates.filter(item => item.kind === "instrument") ?? [];
  return <section className="cq" aria-labelledby="cq-title">
    <h1 id="cq-title">你想弄清什么？</h1>
    <fieldset className="cq-input" disabled={busy}>
      <textarea aria-label="研究问题" ref={textarea} rows={3} value={question}
        placeholder="输入问题、股票代码、行业或公告链接，也可以直接说……"
        onCompositionStart={() => { composing.current = true; }}
        onCompositionEnd={() => { composing.current = false; }}
        onChange={event => {
          const value = event.target.value;
          const trigger = value.at(-1);
          if (!composing.current && value.length === question.length + 1 && (trigger === "@" || trigger === "/") &&
              (value.length === 1 || /\s/.test(value.at(-2) ?? "") || trigger === "@" || /[\u4e00-\u9fff]/.test(value.at(-2) ?? ""))) {
            edit(value.slice(0, -1)); setPanel(trigger === "@" ? "references" : "methods");
          } else edit(value);
        }}
        onKeyDown={event => {
          if (pendingVoiceConfirmation || event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing || composing.current ||
              event.nativeEvent.keyCode === 229 || window.matchMedia?.("(max-width: 767px), (pointer: coarse)").matches) return;
          event.preventDefault();
          void send();
        }} />
      {pendingVoiceConfirmation && <small role="status">请校对转写内容，点击发送后开始研究。</small>}
      {codeOnly && <div className="row">
        <button onClick={() => { change({ depth: "quick" }); edit(query + " 快速了解这家公司"); }}>快速了解</button>
        <button onClick={() => setPanel("scope")}>选研究方向</button>
      </div>}
      {labels.length > 0 && <div className="row" aria-label="研究对象">
        {labels.length > 1 && <small>可多选，最多三家</small>}
        {labels.map(item => {
          const selected = chosen?.includes(item.ref) ?? !current?.needs_confirmation;
          return <button key={item.ref} aria-pressed={selected} onClick={() => {
            const previous = chosen ?? (labels.length === 1 || !current?.needs_confirmation ? labels.map(label => label.ref) : []);
            setSavedSubjects(undefined);
            setChosen(labels.length === 1 ? [item.ref] : selected ? previous.filter(id => id !== item.ref) : [...previous, item.ref]);
            setError("");
          }}>{selected ? "✓ " : ""}{item.display_name} {item.ref.includes(":") ? item.ref : item.ticker}
            {item.data_authenticity === "synthetic_demo" && " · 合成示例"}</button>;
        })}
      </div>}
      {(highlights.length > 0 || !!current?.hints.length) && <div className="row">
        <small>请校对</small>
        {highlights.filter(item => question.includes(item.text)).map((item, i) => <span key={i}>
          <mark>{item.text}</mark>{item.alternatives?.map(alt => <button key={alt} onClick={() => edit(question.replace(item.text, alt))}>{alt}</button>)}
        </span>)}
        {current?.hints.map((hint, i) => <mark key={i}>{hint.resolved_period ? hint.original_text + " → " + hint.resolved_period : hint.unit}</mark>)}
      </div>}
      {materials.panel}
      <div className="row cq-tools">
        {materials.button}
        <button onClick={() => setPanel("references")}>＋ 引用</button>
        <button onClick={() => setPanel("scope")}>范围与方法</button>
        <button onClick={() => setPanel("methods")}>方法推荐</button>
        <span className="cq-spacer" />
        <ComposerVoice mode={bootstrap.mode} canExport={bootstrap.permissions.allow_external_model_export} setBusy={setRecording} insert={result => {
          setPendingVoiceConfirmation(true);
          setQuestion(prev => [prev, result.text].filter(Boolean).join("\n"));
          setChosen(null); setSavedSubjects(undefined); setHighlights(result.highlights); textarea.current?.focus();
        }} />
        <button className="primary cq-send" disabled={busy || recording || !query} onClick={() => send()}>
          {busy ? "提交中…" : "发送"} <span aria-hidden="true">↑</span>
        </button>
      </div>
    </fieldset>
    <fieldset className="cq-plan" disabled={busy}>
      <div role="group" aria-label="来源范围" className="row">
        <strong>来源</strong>
        <button aria-pressed={isWebScope(options)} onClick={() => change(webScope)}>官方财报 + 联网资讯</button>
        <button aria-pressed={options.source_policy === "official_disclosures_only"}
          onClick={() => change({ source_policy: "official_disclosures_only", allowed_sources: [] })}>仅官方披露</button>
        <button aria-pressed={hasAttachment}
          onClick={() => change({ source_policy: "attachments_only", allowed_sources: [] })}>仅上传材料</button>
      </div>
      {isWebScope(options) && <small>{at ? "指定历史截点时，实时搜索可能停用。" :
        canSearch ? "仅检索本次获准的 SEC 财报和公开资讯。" : <>联网检索需在线模式、网页插件和外发授权。<a href="#settings">查看权限</a></>}</small>}
      <div role="group" aria-label="深度选择" className="row">
        <strong>深度</strong>
        {(["quick", "standard", "deep"] as const).map(depth =>
          <button key={depth} aria-pressed={options.depth === depth} onClick={() => change({ depth })}>
            {depthLabels[depth].slice(0, 2)}
          </button>)}
      </div>
    </fieldset>
    <div className="row cq-meta">
      <button className="quiet" onClick={() => setPanel("scope")}>{depthLabels[options.depth]} · {layoutLabels[options.output.layout]} · {sourceLabels[options.source_policy]} ▾</button>
      <small>{estimate(cap || ceiling, bootstrap.mode)} · 上限 {cap || ceiling}</small>
      <span className="cq-spacer" />
      <label><input type="checkbox" checked={hasAttachment}
        onChange={e => change(e.target.checked ? { source_policy: "attachments_only", allowed_sources: [] } : baseScope)} />
        仅研究所给资料（仅附件）</label>
    </div>
    {(template || preset || prefs.required?.length || prefs.excluded?.length || cutoff) ? <div className="row">
      {template && <button onClick={() => { setScopeTouched(false); setTemplateId(null); setOptions(baseOptions); }}>{template.name} ×</button>}
      {preset && <small>{preset.preferred_result} · 建议采用{preset.suggested_methods.join("、")}</small>}
      {cutoff && <button onClick={() => changeCutoff("")}>{cutoff.replace("T", " ")} 北京时间 ×</button>}
      {[...prefs.required ?? [], ...prefs.excluded ?? []].map(id => <button key={id} onClick={() => change(methodChoice(options, id, "auto"))}>
        {prefs.excluded?.includes(id) ? "禁用" : "必用"} · {methods.find(item => item.method_id === id)?.display_name ?? id} ×
      </button>)}
      <button className="quiet" onClick={() => setPanel("templates")}>另存为我的模板</button>
    </div> : null}
    {template?.invalid_reasons?.length ? <p role="alert">模板选项已失效 · {template.invalid_reasons.join("、")}，请调整范围与方法。</p> : null}
    {error && <p role="alert">{error}</p>}
    {catalogError && <p role="status">{catalogError}</p>}
    <div className="row cq-presets" aria-label="研究预设">
      {bootstrap.presets.map(item => <button key={item.preset_id} aria-pressed={preset === item} onClick={() => choosePreset(item)}>{item.name}</button>)}
      <button onClick={() => setPanel("templates")}>我的模板</button>
    </div>
    {!query && <button className="quiet cq-example" onClick={() => insert("远川制造今年前三季度利润增长，经营现金净流量为什么减少？")}>
      试一试 · 远川制造今年前三季度利润增长，经营现金净流量为什么减少？ ↗
    </button>}
    {panel === "scope" && <ComposerScope {...{ bootstrap, options, change, methods, cutoff, cap }}
      setCutoff={changeCutoff}
      setCap={value => { setTemplateId(null); setCap(value); }}
      close={() => setPanel(null)} save={() => setPanel("templates")}
      reset={() => { setScopeTouched(false); setOptions(baseOptions); setCap(""); changeCutoff(""); }} />}
    {panel === "templates" && <ComposerTemplates items={templates} options={options} apply={apply} edit={template}
      update={rows => { setTemplates(rows); if (!rows.some(row => row.template_id === templateId)) setTemplateId(null); }} close={() => setPanel(null)} />}
    {(panel === "references" || panel === "methods") && <ComposerReferences mode={panel} asOf={at} directory={!unavailable}
      {...{ methods, templates, apply, insert }} attach={materials.attach}
      selectMethod={id => { change(methodChoice(options, id, "required")); setPanel(null); }} close={() => setPanel(null)} />}
    {conflict && <Dialog title="确认资料范围" onClose={() => setConflict(undefined)}>
      <p>{conflict.result.reason}</p>
      <div className="row">{conflict.result.options.map(option =>
        <button key={option.resolution} onClick={() => send(option)}>{option.label}</button>)}</div>
    </Dialog>}
  </section>;
}
