import { useEffect, useRef, useState } from "react";
import { sessionExpired } from "./access";
import { api, Dialog, Pending, useResource, type Schema } from "./shared";
import { compareReports, reconcileComparison, type ChangeRow } from "./ReaderComparison";
import { explain } from "./financePresentation";
import { cutoff } from "./ReaderEvidence";

type ToolProps = { base: string; version: number; onClose: () => void };
type ExportKind = Schema["ExportRequestV3"]["export_kind"];
type ExportResult = Schema["ExportResultV3"];

function exportReport(base: string, version: number, kind: ExportKind, preview: boolean) {
  return api<ExportResult>(base + "/exports", "POST", {
    schema_version: "3.0", report_version: version, export_kind: kind, preview_only: preview,
  } satisfies Schema["ExportRequestV3"]);
}

function ExportPreview({ base, version, kind }: Omit<ToolProps, "onClose"> & { kind: ExportKind }) {
  const [result, setResult] = useState<ExportResult>();
  const [error, setError] = useState("");
  const [attempt, retry] = useState(0);
  const [saving, setSaving] = useState(false);
  const downloadRequest = useRef<AbortController | null>(null);
  useEffect(() => {
    let current = true;
    exportReport(base, version, kind, true)
      .then((data) => { if (current) setResult(data); })
      .catch((e: Error) => { if (current) setError(e.message); });
    return () => { current = false; };
  }, [base, version, kind, attempt]);
  useEffect(() => () => downloadRequest.current?.abort(), []);

  async function download() {
    const controller = new AbortController();
    downloadRequest.current = controller;
    setSaving(true);
    setError("");
    try {
      const file = await exportReport(base, version, kind, false);
      if (!file.export_id) throw new Error("导出未完成，请重试。");
      const response = await fetch(`/api/v3${base}/exports/${encodeURIComponent(file.export_id)}/download`, {
        credentials: "include", cache: "no-store", signal: controller.signal,
      });
      if (response.status === 401 && !controller.signal.aborted) sessionExpired();
      if (!response.ok || !response.headers.get("content-type")?.startsWith("application/pdf")) {
        throw new Error("无法下载 PDF，请核对当前权限后重试。");
      }
      const blob = await response.blob();
      if (controller.signal.aborted) return;
      const link = document.createElement("a");
      link.href = URL.createObjectURL(blob);
      link.download = `财经Agent-研究报告-v${version}-${kind}.pdf`;
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(link.href), 30_000);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setSaving(false);
    }
  }

  return <>
    {error && <p role="alert">{error} <button onClick={() => {
      setResult(undefined); setError(""); retry(attempt + 1);
    }}>刷新预览</button></p>}
    {!error && !result && <p role="status">正在核对导出范围…</p>}
    {result && <>
      <p>{result.scope} · v{result.report_version} · A4 约 {result.estimated_pages} 页</p>
      <p>资料截止 {cutoff(result.as_of)}（上海）</p>
      <h3>脚注与证据附录</h3>
      <ol>{result.evidence_appendix.map((item, index) => <li key={index}>{item}</li>)}</ol>
      <button className="primary" disabled={saving || !!error} onClick={download}>{saving ? "正在生成…" : "生成并下载 PDF"}</button>
    </>}
  </>;
}

export function ExportDialog({ base, version, onClose }: ToolProps) {
  const [kind, choose] = useState<ExportKind>("one_page_pdf");
  return <Dialog title="导出预览" onClose={onClose}>
    <div className="rr-tools">
      <button aria-pressed={kind === "one_page_pdf"} onClick={() => choose("one_page_pdf")}>一页摘要 PDF</button>
      <button aria-pressed={kind === "full_report_pdf"} onClick={() => choose("full_report_pdf")}>完整报告 PDF</button>
    </div>
    <ExportPreview key={kind} base={base} version={version} kind={kind} />
  </Dialog>;
}

const diffKinds = {
  added_evidence: "新增依据", corrected_evidence: "更正依据", metric: "数字变化",
  judgment: "判断变化", unresolved: "尚未解决", incomparable: "不可比",
};

function Changes({ rows, original, revised }: { rows: ChangeRow[]; original: string; revised: string }) {
  if (!rows.length) return <p>两个版本之间没有记录到变化。</p>;
  return <div className="rr-scroll" role="region" aria-label="版本变化" tabIndex={0}>
    <table className="rr-table"><thead><tr>
      <th scope="col">变化</th><th scope="col">{original}</th><th scope="col">{revised}</th>
    </tr></thead>
      <tbody>{rows.map((item, index) => <tr key={index}>
        <th scope="row">{diffKinds[item.kind]} · {item.description}
          {item.incomparable_reason && <p>{explain(item.incomparable_reason)}</p>}
        </th>
        <td>{item.before ?? "—"}{!!item.original_ids?.length && <p><small>{item.original_ids.join("、")}</small></p>}</td>
        <td>{item.after ?? "—"}{!!item.evidence_ids?.length && <p><small>{item.evidence_ids.join("、")}</small></p>}</td>
      </tr>)}</tbody>
    </table>
  </div>;
}

type Report = Schema["ReportVersionV3"];
type Parent = { sessionId: string; version: number };

function ParentDifference({ parent, report }: { parent: Parent; report: Report }) {
  const resource = useResource<Report>(
    `/research-sessions/${encodeURIComponent(parent.sessionId)}/results/${parent.version}`, true
  );
  const original = resource.data;
  if (!original || resource.error) return <Pending resource={resource} />;
  if (original.session_id !== parent.sessionId || original.version !== parent.version) {
    return <p role="alert">父研究版本不匹配，无法比较。</p>;
  }
  return <Changes rows={compareReports(original, report)}
    original={`父研究 v${original.version} · 截止 ${cutoff(original.as_of)}（上海）`}
    revised={`本研究 v${report.version} · 截止 ${cutoff(report.as_of)}（上海）`} />;
}

function Difference({ base, start, report }: { base: string; start: number; report: Report }) {
  const end = report.version;
  const resource = useResource<Schema["ReportVersionComparisonV3"]>(
    `${base}/versions/compare?base=${start}&target=${end}`, true
  );
  const previous = useResource<Report>(`${base}/results/${start}`, true);
  const result = resource.data;
  if (!result || resource.error) return <Pending resource={resource} />;
  if (!previous.data || previous.error) return <Pending resource={previous} />;
  if (previous.data.version !== start || previous.data.session_id !== report.session_id ||
      result.base !== start || result.target !== end) return <p role="alert">报告版本不匹配，无法比较。</p>;
  return <Changes rows={reconcileComparison(previous.data, report, result.items)}
    original={`v${result.base}`} revised={`v${result.target}`} />;
}

export function CompareDialog({ base, version, onClose, parent, report }: ToolProps & {
  parent?: Parent | undefined;
  report: Report;
}) {
  const [start, choose] = useState(parent ? "parent" : String(version - 1));
  return <Dialog title="比较版本" onClose={onClose}>
    {version === 1 && !parent ? <p>目前只有首版报告。继续调查生成新版本后，可在这里核对变化。</p> : <>
      <label>对照版本 <select value={start} onChange={(e) => choose(e.target.value)}>
        {parent && <option value="parent">父研究版本 v{parent.version}</option>}
        {Array.from({ length: version - 1 }, (_, i) => <option key={i} value={i + 1}>v{i + 1}</option>)}
      </select></label>
      {start === "parent" && parent
        ? <ParentDifference parent={parent} report={report} />
        : <Difference key={start} base={base} start={Number(start)} report={report} />}
    </>}
  </Dialog>;
}
