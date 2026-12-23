"use client";

import { randomId } from "@/lib/random-id";
import { Fragment, useEffect, useRef, useState, type ReactNode } from "react";
import { api, Dialog, type Schema } from "./shared";
import { changeBinding, summarySelection, type Selection } from "./ReaderBindings";
import { MemoClaim, Quantities } from "./MemoClaim";
import { useMemoVisuals } from "./MemoVisuals";
import { Chart } from "./Charts";
import { cutoff, EvidenceDrawer, type EvidenceTarget, type ReadingAnchor } from "./ReaderEvidence";
import { explain } from "./financePresentation";
import { useFinance } from "./FinanceContext";
import { CompareDialog, ExportDialog } from "./ReaderTools";
import { displayScope, financialValue, Methods, Scores } from "./ReaderValues";
import "./Reader.css";

type Report = Schema["ReportVersionV3"];
type Question = Schema["FollowUpQuestionRequestV3"];
type Answer = Schema["FollowUpQuestionResultV3"];
type Turn = { request: Question; result: Answer };
type SelectionRef = Schema["SelectionRefV3"];
type Props = {
  parent?: { sessionId: string; version: number } | undefined;
  report: Report;
  historical?: boolean;
  initialStyle?: "plain" | "professional" | undefined;
  extraActions?: ReactNode;
  onOpen: (id: string) => void;
  onTrack: (proposition: string, selectionRef?: SelectionRef) => void;
};

const directions = { up: "上升", down: "下降", flat: "持平", unknown: "方向未知" };
const completeness = { full: "完整", partial: "部分可用", insufficient_evidence: "资料不足" };
const authenticity = { synthetic_demo: "合成示例", dev_only_unverified: "DEV_ONLY", licensed_real: "正式授权" };
const actions = [
  ["explain", "解释一下"], ["view_evidence", "查看依据"], ["recalculate", "重新计算"],
  ["find_counter_evidence", "找反证"], ["suggest_hypothesis", "持续验证"],
] as const;
const schema_version = "3.0";

export function Reader(props: Props) {
  return <ReportBody key={JSON.stringify([props.historical, props.report.session_id, props.report.version, props.report.scope, props.report.as_of, props.report.subjects])} {...props} />;
}

function ReportBody({ report, historical, initialStyle, extraActions, parent, onOpen, onTrack }: Props) {
  const finance = useFinance();
  const base = `/research-sessions/${encodeURIComponent(report.session_id)}`;
  const summary = report.summary_30s;
  const [professional, setProfessional] = useState(initialStyle === "professional");
  const visuals = useMemoVisuals(report, professional);
  const [colored, setColored] = useState(false);
  const [selection, select] = useState<Selection>();
  const [target, setTarget] = useState<EvidenceTarget>();
  const [tool, setTool] = useState<"compare" | "export">();
  const [mode, setMode] = useState<Question["mode"]>("grounded_qa");
  const [text, setText] = useState("");
  const [turns, setTurns] = useState<Turn[]>([]);
  const [sources, setSources] = useState("");
  const [pendingPreview, setPreview] = useState<Turn>();
  const question: Question = {
    schema_version, mode, question: text.trim(), report_version: report.version, selection_ref: selection?.ref ?? null,
    ...(mode === "continue_investigation" && sources.trim()
      ? { additional_sources: [...new Set(sources.split(/[，,、\n]/).map((s) => s.trim()).filter(Boolean))] } : {}),
  };
  const preview = pendingPreview && JSON.stringify(question) === JSON.stringify(pendingPreview.request)
    ? pendingPreview : undefined;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const followup = useRef<HTMLTextAreaElement>(null);
  const active = useRef(false);
  const heading = useRef<HTMLElement>(null);
  const pendingKeys = useRef(new Map<string, string>());
  useEffect(() => {
    active.current = true;
    return () => { active.current = false; };
  }, []);

  useEffect(() => {
    function readSelection() {
      const range = window.getSelection();
      if (!range?.toString().trim() || !heading.current?.contains(range.anchorNode)) return;
      if (range.anchorNode?.parentElement?.closest(".rr-metrics")) return;
      select(summarySelection(report, range.toString()));
    }
    document.addEventListener("selectionchange", readSelection);
    return () => document.removeEventListener("selectionchange", readSelection);
  }, [report]);

  function inspect(item: Selection, anchor: ReadingAnchor, first?: string) {
    select(item);
    const calculation = report.calculations.find((c) => c.calculation_id === item.calculation_id);
    const ids = new Set([...(first ? [first] : []), ...item.evidence_ids ?? [], ...calculation?.operand_evidence_ids ?? []]);
    if (ids.size || calculation) setTarget({ anchor, ids: [...ids], calculation });
  }

  async function ask(request: Question) {
    if (busy || !request.question.trim() || (historical && request.mode !== "grounded_qa")) return;
    setBusy(true);
    setError("");
    try {
      // A failed response can hide a successful, billable investigation.
      const body = JSON.stringify(request);
      const key = pendingKeys.current.get(body) ?? randomId();
      pendingKeys.current.set(body, key);
      const result = await api<Answer>(base + "/questions", "POST", request, key);
      pendingKeys.current.delete(body);
      if (!active.current) return;
      if (request.mode === "continue_investigation") {
        if (result.accepted) {
          setPreview(undefined);
          onOpen(result.accepted.session_id);
        } else {
          const next = { ...request };
          delete next.confirmed_budget_units;
          setPreview({ request: next, result });
        }
      } else {
        setTurns((existing) => [...existing, { request, result }]);
        if (!request.quick_action) setText("");
        if (request.quick_action === "suggest_hypothesis") {
          onTrack(result.answer, request.selection_ref ?? undefined);
        }
      }
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const tools = { base, version: report.version, onClose: () => setTool(undefined) };
  const last = turns.at(-1);
  const ratioChange = report.calculations.find((c) => c.operator === "percentage_point_change");
  return <article className="rr-reader" aria-label="研究报告" data-financial={colored}>
    <header ref={heading} onMouseUp={(e) => {
      if ((e.target as Element).closest(".rr-metrics,button")) return;
      const selected = window.getSelection()?.toString().trim();
      if (selected) select(summarySelection(report, selected));
    }}>
      {historical && <div className="rr-tools rr-controls">
        <a href="#history">← 历史</a>
        <button className="primary" onClick={() => onOpen(report.session_id)}>打开最新研究会话</button>
      </div>}
      <div className="rr-topbar rr-controls">
        {!!report.sections_full.length && <div className="rr-style" role="group" aria-label="阅读模式">
          <button aria-pressed={!professional} onClick={() => setProfessional(false)}>通俗解读</button>
          <button aria-pressed={professional} onClick={() => setProfessional(true)}>专业投研</button>
        </div>}
        <div className="rr-topbar-right">
          <span className="rr-meta-inline">
            <span>{historical ? `历史只读版本 v${report.version}` : `报告 v${report.version}`}</span>
            {" · "}
            {completeness[report.completeness_status]}
            {" · "}
            {report.model_mode === "offline_deterministic" ? "离线演示" : "GPT-6.3 Astra"}
            {" · "}
            {authenticity[report.data_authenticity]}
          </span>
          <div className="rr-tools">
            {extraActions}
            {visuals.toggle}
            <button className="quiet" onClick={() => setTool("compare")}>比较版本</button>
            <button className="quiet" onClick={() => setTool("export")}>导出<span aria-hidden="true"> PDF</span></button>
            <button className="quiet" aria-pressed={colored} onClick={() => setColored(!colored)}>红涨绿跌</button>
          </div>
        </div>
      </div>
      <div className="rr-callout">
        <h1>{historical ? report.title : summary.headline}</h1>
        {historical && summary.headline !== report.title && <p><strong>{summary.headline}</strong></p>}
        <div className="rr-judgment">
          <div>
            <p className="rr-answer"><Quantities text={summary.core_answer} /></p>
          </div>
          <div className="rr-risk">
            <strong>反证与风险边界</strong>
            <p><Quantities text={summary.counter_evidence_or_gap} /></p>
          </div>
        </div>
        <p className="rr-meta">
          {historical && (report.subjects?.map(subject => subject.display_name).join("、") || "未指定标的") + " · "}
          {displayScope(report.scope)} · 截止 {cutoff(report.as_of)}（上海）
        </p>
      </div>
    </header>
    {visuals.snapshot}
    {!visuals.hasSnapshot && (!!summary.metrics.length || ratioChange?.result != null) && <div className="rr-reader-column">
      {!!summary.metrics.length && <div className="rr-metrics">
        {summary.metrics.slice(0, 3).map((metric) => {
          const value = financialValue(metric.value);
          return <button key={metric.metric_id} data-direction={metric.direction} onClick={(event) =>
            inspect({ ...metric, ref: { schema_version, metric_id: metric.metric_id } }, event.currentTarget)}>
            <span>{metric.label}</span>
            <strong>{metric.direction === "up" && !/^[+-]/.test(value) && value !== "0.0" ? "+" : ""}{value}<small>{metric.unit}</small></strong>
            <span>{metric.direction === "unknown" ? metric.period : `${metric.period} · ${directions[metric.direction]}`}</span>
          </button>;
        })}
      </div>}
      {ratioChange?.result != null && <button className="quiet rr-change" onClick={(event) => {
        select(undefined);
        setTarget({ anchor: event.currentTarget, ids: ratioChange.operand_evidence_ids, calculation: ratioChange });
      }}>{ratioChange.period} · {displayScope(ratioChange.scope)} · 变动 {financialValue(ratioChange.result)} {ratioChange.unit}</button>}
    </div>}
    {!!report.sections_full.length && <>
      <nav className="rr-tools rr-reader-column" aria-label="报告目录">
        {report.sections_full.map((section) => <button key={section.anchor} className="quiet"
          onClick={() => document.getElementById("report-" + section.anchor)?.focus()}>{section.title}</button>)}
      </nav>
      {report.sections_full.map((section, index) => <Fragment key={section.anchor}>
        <section className="rr-reader-column rr-section">
          <h2 tabIndex={-1} id={"report-" + section.anchor}>{section.title}</h2>
          <ul>
            {(professional ? section.professional_blocks : section.plain_blocks).map(claim => {
              const item = { ...claim, label: claim.text, ref: { schema_version, claim_id: claim.claim_id } as const };
              return <MemoClaim key={claim.claim_id} claim={claim}
                selected={selection?.ref.claim_id === claim.claim_id}
                onSelect={() => select(item)}
                onTrack={() => onTrack(claim.text, item.ref)}
                inspect={(anchor, id) => inspect(item, anchor, id)} />;
            })}
          </ul>
        </section>
        {visuals.after(section, index)}
      </Fragment>)}
    </>}
    {visuals.tail}
    {!!report.charts_3m.length && <details className="rr-reader-column rr-legacy" open={!finance}>
      <summary>关键图表与复算明细</summary>
      {report.charts_3m.slice(0, 3).map((chart) =>
        <Chart key={chart.chart_id} chart={chart} financialColors={colored}
          onChangeSelect={(change, anchor) => {
            const binding = changeBinding(report, change);
            select(binding.selection);
            setTarget({ anchor, ids: change.evidence_ids, calculation: binding.trace, localFormula: binding.localFormula });
          }}
          onSelect={(point, anchor) => inspect({ ...point, ref: { schema_version, chart_point_id: point.chart_point_id } }, anchor)} />)}
    </details>}
    <div className="rr-reader-column">
      <Scores report={report} />
      {!!report.gaps?.length && <section><h2>尚待核实</h2><ul>{report.gaps.map((gap, i) => <li key={i}>{explain(gap)}</li>)}</ul></section>}
      <Methods items={report.methods_ledger} />
    </div>
    <section className="rr-reader-column">
      <h2>下一步验证</h2>
      <p>{summary.next_step}</p>
      <button onClick={() => onTrack(selection?.label ?? summary.next_step, selection?.ref)}>跟踪这一判断</button>
    </section>
    <section aria-label="追问">
      <h2>追问</h2>
      <div aria-live="polite">
        {busy && <p role="status">正在核对问题与证据…</p>}
        {turns.map(({ request, result }, i) => <div key={i}>
          <strong>{request.question}</strong>
          <p>{result.answer}</p>
          <div className="rr-tools">
            {result.evidence_ids.map((id) => <button key={id} onClick={(e) =>
              setTarget({ ids: [id], anchor: e.currentTarget })}>核查 {id}</button>)}
            {!historical && result.suggested_investigation && <button onClick={() => {
              setMode("continue_investigation"); setText(result.suggested_investigation!); followup.current?.focus();
            }}>继续调查 · {result.suggested_investigation}</button>}
          </div>
        </div>)}
      </div>
      <form className="rr-follow" onSubmit={(event) => {
        event.preventDefault();
        void ask(question);
      }}>
        <div className="rr-tools">
          <button type="button" disabled={busy} aria-pressed={mode === "grounded_qa"} onClick={() => setMode("grounded_qa")}>依据当前报告回答</button>
          {!historical && <button type="button" disabled={busy} aria-pressed={mode === "continue_investigation"} onClick={() => setMode("continue_investigation")}>继续调查</button>}
        </div>
        <p className="rr-meta">{mode === "grounded_qa" ? "仅使用本版报告的证据，不调用外部工具。" : "先预览新增范围与费用。扩大来源将发起派生研究，保留原报告。"}</p>
        {mode === "continue_investigation" && report.scope !== "attachments_only" &&
          <label>补充来源（可选）
            <input disabled={busy} value={sources} placeholder="填写已授权来源标识，用逗号分隔"
              onChange={(e) => { setPreview(undefined); setSources(e.target.value); }} />
          </label>}
        <textarea ref={followup} aria-label="追问内容" rows={3} disabled={busy} value={text}
          onChange={(e) => { setPreview(undefined); setText(e.target.value); }} placeholder="还想核实什么？" />
        <button className="primary" disabled={busy || !text.trim()}>{mode === "grounded_qa" ? "发送追问" : "预览调查范围"}</button>
      </form>
    </section>
    {error && !preview && !selection && <p role="alert">{error}</p>}
    {selection && <aside className="rr-actions" aria-label="选中内容操作">
      <div className="rr-tools"><span>{selection.label}</span><button className="quiet" onClick={() => select(undefined)}>取消选择</button></div>
      <div className="rr-tools">{actions.map(([action, label]) => <button key={action} disabled={busy}
        onClick={(e) => {
          if (action === "view_evidence") inspect(selection, e.currentTarget);
          void ask({ schema_version, mode: "grounded_qa", question: label, quick_action: action,
            report_version: report.version, selection_ref: selection.ref });
        }}>{label}</button>)}</div>
      {error && !preview && <p role="alert">{error}</p>}
      {last?.request.quick_action && last.request.selection_ref === selection.ref && <p role="status">{last.result.answer}</p>}
    </aside>}
    {target && <EvidenceDrawer base={base} version={report.version} target={target} onClose={() => setTarget(undefined)} />}
    {tool === "compare" && <CompareDialog {...tools} parent={parent} report={report} />}
    {tool === "export" && <ExportDialog {...tools} />}
    {preview && <Dialog title="确认继续调查" onClose={() => { if (!busy) setPreview(undefined); }}>
      <p>{preview.result.answer}</p>
      <p>调查问题 · {preview.request.question}</p>
      <h3>新增范围与沿用限制</h3>
      {!!preview.result.additional_scope?.length
        ? <ul>{preview.result.additional_scope.map((entry, index) => <li key={index}>{entry}</li>)}</ul>
        : <p>本次预览未返回调查范围，请重新预览。</p>}
      <p>原报告范围 · {report.scope}，截止 {cutoff(report.as_of)}（上海）</p>
      <p>预计费用 · {preview.result.estimated_budget_units ?? "尚未估算"}</p>
      {error && <p role="alert">{error}</p>}
      <button disabled={busy} onClick={() => { setPreview(undefined); followup.current?.focus(); }}>修改问题或来源</button>
      <button className="primary" disabled={busy || !preview.result.additional_scope?.length || preview.result.estimated_budget_units == null}
        onClick={() => void ask({ ...preview.request, confirmed_budget_units: preview.result.estimated_budget_units ?? null })}>确认继续调查</button>
    </Dialog>}
  </article>;
}
