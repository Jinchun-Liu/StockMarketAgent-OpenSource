import type { components } from "../../lib/api/openapi.generated";
import { formatDisplayNumber } from "./MemoClaim";

type Schema = components["schemas"];
type Report = Schema["ReportVersionV3"];
type Trace = Schema["CalculationTraceV3"];

const scopeLabels: Record<string, string> = {
  consolidated: "合并口径",
  custom: "官方披露与联网资讯",
  authorized_all: "全部获授权来源",
  official_disclosures_only: "仅官方披露",
  attachments_only: "仅上传材料",
};

export function displayScope(scope: string) {
  return scopeLabels[scope] ?? scope;
}

export function financialValue(value: string) {
  if (/^[-+]?0(?:\.0+)?$/.test(value)) return "0.0";
  const clean = value.trim().replace(/,/g, "");
  if (/^[+−-]?\d+\.\d{3,}$/.test(clean)) return formatDisplayNumber(clean, { commas: false });
  return value;
}

function formula(trace: Trace) {
  const symbol = {
    add: "+", sum: "+", subtract: "−", percentage_point_change: "−",
    multiply: "×", convert: "×", divide: "÷", ratio: "÷", brier: "−",
  }[trace.operator];
  const values = trace.operands.map((value) => value.startsWith("-") ? `(${value})` : value);
  let terms = values.join(` ${symbol} `);
  if (trace.operator === "brier") terms = `(${terms})²`;
  if (trace.operator === "ratio" && trace.unit === "%") terms += " × 100";
  const fraction = trace.numerator != null && trace.denominator != null
    ? `${trace.numerator}/${trace.denominator}` : null;
  return `${terms} = ${trace.result == null ? fraction : financialValue(trace.result)} ${trace.unit}`;
}

export function Formula({ trace, onInspect }: { trace: Trace; onInspect: (id: string) => void }) {
  return <section className="rr-formula">
    <h3>计算明细</h3>
    <p>{trace.period} · {trace.scope}</p>
    <strong>{formula(trace)}</strong>
    <div className="rr-tools">{trace.operand_evidence_ids.map((id, i) =>
      <button key={i} onClick={() => onInspect(id)}>{trace.operands[i]} · {id}</button>
    )}</div>
  </section>;
}

export function Scores({ report }: { report: Report }) {
  const dimensions = report.quality_dimensions;
  if (!dimensions?.length) return null;
  const missing = dimensions.filter((d) => d.required && d.score == null);
  const total = missing.length ? null : report.total_score;
  return <section>
    <h2>质量评分</h2>
    <table className="rr-table">
      <thead><tr><th scope="col">维度</th><th scope="col">评分</th><th scope="col">说明</th></tr></thead>
      <tbody>
        {dimensions.map((d) => <tr key={d.dimension}>
          <th scope="row">{d.dimension}</th>
          <td>{d.score == null ? "未评分" : financialValue(d.score)}</td>
          <td>{d.unscored_reason ?? (d.required ? "必需" : "可选")}</td>
        </tr>)}
      </tbody>
      <tfoot><tr>
        <th scope="row">总分</th><td>{total == null ? "未评分" : financialValue(total)}</td>
        <td>{missing.length ? `缺少必需维度 · ${missing.map((d) => d.dimension).join("、")}` : total == null ? "报告未提供总分" : ""}</td>
      </tr></tfoot>
    </table>
  </section>;
}

export function SourceTable({ table }: { table: Schema["MergedTablePreviewV3"] }) {
  const cells = new Map(table.cells.map((c) => [`${c.row_idx}/${c.col_idx}`, c]));
  const indices = (key: "row_idx" | "col_idx") =>
    Array.from(new Set(table.cells.map((c) => c[key]))).sort((a, b) => a - b);
  const columns = indices("col_idx");
  return <div className="rr-scroll" role="region" aria-label="原表数据" tabIndex={0}>
    <table className="rr-table rr-source">
      <caption>{table.title} · 第 {table.first_page}–{table.last_page} 页 · 单位 {table.inherited_unit}</caption>
      <thead>{table.inherited_header_rows.map((row, i) =>
        <tr key={i}>{row.map((header, j) => <th key={j} scope="col">{header}</th>)}</tr>
      )}</thead>
      <tbody>{indices("row_idx").map((row) => <tr key={row}>
        {columns.map((col) => {
          const cell = cells.get(`${row}/${col}`);
          const selected = row === table.highlighted_row_idx && col === table.highlighted_col_idx;
          return <td key={col} title={cell ? `第 ${cell.page} 页` : undefined}>
            {selected ? <mark>{cell?.text}</mark> : cell?.text ?? "—"}
          </td>;
        })}
      </tr>)}</tbody>
    </table>
  </div>;
}

export function Methods({ items }: { items: Report["methods_ledger"] }) {
  const verified = items.filter((m) => m.verified);
  const others = items.filter((m) => !m.verified || m.failed_reason || m.skipped_reason);
  function receipt(m: typeof items[number]) {
    return <li key={m.method_id}>
      {m.method_id} · {m.version} · {m.verified ? "已核验" : m.invoked ? "已调用" : m.loaded ? "已加载" : "未采用"}
      {m.skipped_reason && <p>跳过原因 · {m.skipped_reason}</p>}
      {m.failed_reason && <p>失败原因 · {m.failed_reason}</p>}
      {!!m.tool_result_refs?.length && <p>工具结果 · {m.tool_result_refs.join("、")}</p>}
      {!!m.bound_refs?.length && <p>关联结论 · {m.bound_refs.join("、")}</p>}
    </li>;
  }
  return <details className="rr-methods">
    <summary>采用的方法 · {verified.length} 项已核验</summary>
    <ul>{verified.map(receipt)}</ul>
    {!!others.length && <details><summary>未核验、跳过与失败记录</summary><ul>{others.map(receipt)}</ul></details>}
  </details>;
}
