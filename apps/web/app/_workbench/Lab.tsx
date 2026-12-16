"use client";

import { useEffect, useRef, useState } from "react";
import { FileUp } from "lucide-react";
import { randomId } from "@/lib/random-id";
import { watchAccess } from "./access";
import { base64, materialLimit, selection, version, type Material, type Request, type Upload } from "./ComposerModel";
import { api, ApiError, Dialog, message, Pending, sessions, useResource, type Schema } from "./shared";
import { bindingQuery, preview, type AnalysisPageV3, type FinancePoint, type LabPreviewV3 } from "./financeTypes";
import { inspection, LabMapping, validateMapping } from "./LabMapping";
import { Gaps } from "./financePresentation";
import { LabResults } from "./LabResults";
import styles from "./Lab.module.css";

type Props = {
  subject?: { ref: string; display_name: string } | undefined;
  page?: AnalysisPageV3 | undefined;
  onPoint: (point: FinancePoint) => void;
  onCreated: (id: string, view: "market" | "lab") => void;
};

export function Lab({ subject, page, onPoint, onCreated }: Props) {
  return <div className={styles.flow}>
    <LabForm key={subject?.ref} subject={subject} onCreated={onCreated} />
    {page && page.status !== "unavailable" && <LabResults page={page} onPoint={onPoint} />}
  </div>;
}

function LabForm({ subject, onCreated }: Pick<Props, "subject" | "onCreated">) {
  const [cursor, setCursor] = useState("");
  const materials = useResource<Schema["MaterialListV3"]>("/materials?limit=100" + (cursor ? "&cursor=" + encodeURIComponent(cursor) : ""), true);
  if (materials.status && [401, 403, 404, 410].includes(materials.status)) return <Pending resource={materials}/>;
  return <MappingSession subject={subject} onCreated={onCreated} materials={materials} cursor={cursor} setCursor={setCursor}/>;
}

function MappingSession({subject, onCreated, materials, cursor, setCursor}: Pick<Props,"subject"|"onCreated"> & {
  materials: ReturnType<typeof useResource<Schema["MaterialListV3"]>>;
  cursor: string;
  setCursor: (cursor: string) => void;
}) {
  const [selected, setSelected] = useState<Material>();
  const [inspected, setInspected] = useState<AnalysisPageV3>();
  const [mapping, setMapping] = useState(inspection);
  const [result, setResult] = useState<AnalysisPageV3>();
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [sourcePolicy, setSourcePolicy] = useState<"authorized_all" | "attachments_only">(
    subject ? "authorized_all" : "attachments_only",
  );
  const [conflict, setConflict] = useState<Schema["ResearchPreflightResultV3"]>();
  const [question, setQuestion] = useState("请根据上传数据分析主要趋势、风险与需要进一步核验的问题。");
  const generation = useRef(0);
  const retry = useRef<{ signature: string; key: string } | null>(null);
  useEffect(() => {
    const stop = watchAccess(change => {
      if (change.kind === "deleted") return;
      generation.current++;
      setConflict(undefined);
      setSelected(undefined);
      setInspected(undefined);
      setResult(undefined);
      setMapping(inspection);
      setBusy("");
      setError("访问权限已变更，请重新选择资料。");
    });
    return () => { generation.current = -1; stop(); };
  }, []);

  function keyFor(value: unknown) {
    const signature = JSON.stringify(value);
    if (retry.current?.signature !== signature) retry.current = { signature, key: randomId() };
    return retry.current.key;
  }

  async function run(label: string, work: (current: () => boolean) => Promise<void>) {
    if (busy) return;
    const token = ++generation.current;
    const current = () => token === generation.current;
    setConflict(undefined);
    setBusy(label);
    setError("");
    try { await work(current); }
    catch (err) {
      if (!current()) return;
      if (err instanceof ApiError && [401, 403, 404, 410].includes(err.status)) {
        setSelected(undefined);
        setInspected(undefined);
        setResult(undefined);
        materials.reload();
      }
      setError(message(err));
    } finally {
      if (current()) setBusy("");
    }
  }

  function update(value: LabPreviewV3) {
    setConflict(undefined);
    setMapping(value);
    setResult(undefined);
    setError("");
  }

  function inspect(source: File | Material, tableId: string | null = null) {
    void run("正在读取工作表…", async current => {
      setInspected(undefined);
      setSelected(undefined);
      update(inspection);
      let material: Material;
      if (source instanceof File) {
        const kind = source.name.split(".").pop()?.toLowerCase();
        if (kind !== "csv" && kind !== "xlsx" && kind !== "pdf") throw new Error("请上传 CSV、XLSX 或文本 PDF。");
        if (!source.size) throw new Error("文件为空，请重新选择。");
        const issue = materialLimit([source.size]);
        if (issue) throw new Error(issue);
        const body: Upload = { ...version, kind, filename: source.name, selection: selection(kind, ""), content_base64: await base64(source) };
        if (!current()) return;
        material = await api<Material>("/materials", "POST", body, randomId());
        if (!current()) return;
        materials.reload();
      } else if (source.status === "pending") {
        material = await api<Material>("/materials/" + encodeURIComponent(source.material_id));
        if (!current()) return;
        materials.reload();
      } else material = source;
      setSelected(material);
      if (material.status === "failed") throw new Error(material.error || "解析失败，请检查文件格式。");
      if (material.status === "pending") throw new Error("材料正在解析，请稍后重新读取。");
      const input = { ...inspection, table_id: tableId };
      const data = await preview(material.material_id, input, keyFor([material.material_id, input]));
      if (!current()) return;
      setInspected(data);
      update({
        ...input, mode: "confirm", columns: data.columns, subject_ref: subject?.ref ?? null,
        table_id: tableId ?? data.tables[0] ?? null,
      });
    });
  }

  function confirm() {
    if (!selected) return;
    void run("正在核验映射并计算统计量…", async current => {
      const issue = validateMapping(mapping);
      if (issue) throw new Error(issue);
      const data = await preview(selected.material_id, mapping, keyFor([selected.material_id, mapping]));
      if (current()) setResult(data);
    });
  }

  function create(option?: Schema["InputConflictOptionV3"]) {
    if (!result?.lab_binding_id || !selected || (option && !conflict?.options.includes(option))) return;
    const query = bindingQuery(result.lab_binding_id);
    const ref = mapping.subject_ref;
    const request: Request = {
      ...version, question: question.trim(), depth: "deep", allowed_sources: [],
      source_policy: option?.source_policy ?? sourcePolicy,
      ...(option && { conflict_resolution: option.resolution }),
      execution_mode_preference: "auto", material_refs: [selected.material_id], as_of: null,
      subjects: ref ? [{ ...version, kind: "instrument", ref, display_name: subject?.display_name ?? ref }] : [],
    };
    void run(option ? "正在创建研究…" : "正在预检材料与研究权限…", async current => {
      if (!option) {
        const check = await api<Schema["ResearchPreflightResultV3"]>(sessions + "/preflight" + query, "POST", request);
        if (!current()) return;
        if (check.requires_confirmation) {
          if (!check.options?.length) throw new Error((check.reason ?? "研究范围冲突。") + " 请调整研究问题或来源后重试。");
          setConflict(check);
          return;
        }
      }
      const accepted = await api<Schema["ResearchSessionAcceptedV3"]>(sessions + query, "POST", request, keyFor([query, request]));
      if (current()) onCreated(accepted.session_id, result.market || mapping.columns.some(column => column.role === "open") ? "market" : "lab");
    });
  }

  const available = materials.data?.items.filter(item => ["csv", "xlsx", "pdf"].includes(item.kind)) ?? [];
  return <section className={styles.panel} aria-label="材料分析">
    <h2>导入与分析{subject && " · " + subject.display_name + " " + subject.ref}</h2>
    <fieldset disabled={!!busy} className={styles.flow}>
      <div className={styles.drop} onDragOver={e => e.preventDefault()} onDrop={e => {
        e.preventDefault();
        if (busy) return;
        const files = e.dataTransfer.files;
        if (files.length !== 1 || !files[0]) return setError("请一次导入一份材料。");
        inspect(files[0]);
      }}>
        <label><FileUp size={20} aria-hidden /> 选择或拖入 CSV、XLSX、文本 PDF
          <input type="file" accept=".csv,.xlsx,.pdf" onChange={e => {
            const file = e.target.files?.[0];
            e.target.value = "";
            if (file) inspect(file);
          }} />
        </label>
        <small>每次分析一份文件，最大 20 MiB。</small>
      </div>
      <div className={styles.controls}>
        <label>已上传材料<select value="" onChange={e => {
          const material = available.find(item => item.material_id === e.target.value);
          if (material) inspect(material);
        }}>
          <option value="">选择已有文件</option>
          {available.map(item => <option key={item.material_id} value={item.material_id}>{item.display_name}</option>)}
        </select></label>
        {materials.data?.next_cursor && <button onClick={() => setCursor(materials.data?.next_cursor ?? "")}>下一页材料</button>}
        {cursor && <button onClick={() => setCursor("")}>返回材料首页</button>}
        {materials.error && <button onClick={materials.reload}>{materials.error} · 重试</button>}
      </div>
      {selected && <p>当前文件　<strong>{selected.display_name}</strong>
        {!inspected && <button onClick={() => inspect(selected)}>重新读取</button>}
      </p>}
      {inspected && selected && <>
        <label>工作表<select value={mapping.table_id ?? ""} onChange={e => inspect(selected, e.target.value)}>
          {inspected.tables.map(id => <option key={id}>{id}</option>)}
        </select></label>
        <Gaps gaps={inspected.gaps}/>
        {selected.skipped_ranges?.map(range => <p key={range}>已排除 {range}</p>)}
        {mapping.columns.length > 0 && <>
          <LabMapping mapping={mapping} locked={!!subject} update={update} />
          <button className="primary" onClick={confirm}>确认映射并预览</button>
        </>}
      </>}
      {result && <LabResults key={result.lab_binding_id} page={result} />}
      {result?.lab_binding_id && result.status !== "unavailable" && <>
        {subject ? <label>研究来源<select value={sourcePolicy} onChange={e => {
          setConflict(undefined);
          setSourcePolicy(e.target.value === "authorized_all" ? "authorized_all" : "attachments_only");
        }}>
          <option value="authorized_all">结合获准官方披露与上传材料</option>
          <option value="attachments_only">仅使用上传材料</option>
        </select></label> : <p>研究来源 · 仅使用上传材料</p>}
        <label>研究问题<textarea value={question} onChange={e => {
          setConflict(undefined);
          setQuestion(e.target.value);
        }} /></label>
        <button className="primary" disabled={!question.trim() || !!conflict} onClick={() => create()}>绑定此数据并发起深度研究</button>
      </>}
    </fieldset>
    {conflict && <Dialog title="确认资料范围" onClose={() => setConflict(undefined)}>
      <p>{conflict.reason}</p>
      <div className="row">{conflict.options.map(option =>
        <button key={option.resolution} onClick={() => create(option)}>{option.label}</button>)}</div>
    </Dialog>}
    {busy && <p role="status">{busy}</p>}
    {error && <p role="alert">{error}</p>}
  </section>;
}
