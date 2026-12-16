import type { LabColumnV3, LabPreviewV3 } from "./financeTypes";
import styles from "./Lab.module.css";

export const inspection: LabPreviewV3 = {
  schema_version: "3.1", mode: "inspect", table_id: null, columns: [], subject_ref: null,
  currency: null, timezone: null, date_format: null, adjustment: null,
};

const roles = {
  ignore: "忽略", date: "日期", category: "分类", value: "数值", open: "开盘 Open",
  high: "最高 High", low: "最低 Low", close: "收盘 Close", volume: "成交量 Volume",
};
const pricing = ["open", "high", "low", "close", "volume"];
const numeric = (column: LabColumnV3) => column.role === "value" || pricing.includes(column.role);
const dates = { iso: "ISO · 2026-12-17", ymd: "年 / 月 / 日", mdy: "月 / 日 / 年", dmy: "日 / 月 / 年", excel: "Excel 序列号" };

export function validateMapping(input: LabPreviewV3) {
  const selected = input.columns.map(column => column.role);
  const market = selected.some(role => pricing.includes(role));
  if (!input.table_id || !input.columns.length) return "请选择有可用列的工作表。";
  for (const role of [ "date", "category", ...pricing ]) {
    if (selected.filter(value => value === role).length > 1) return "日期、分类和每个量价角色最多选择一列。";
  }
  if (market && ["date", ...pricing].some(role => !selected.some(value => value === role))) {
    return "日线需同时指定日期、开盘、最高、最低、收盘、成交量。";
  }
  if (!market && !selected.includes("value")) return "至少指定一个数值列。";
  if (selected.includes("date") && !input.date_format) return "请核对并选择日期格式。";
  if (market && (!input.subject_ref || !input.adjustment || !input.timezone || !/^[A-Z]{3}$/.test(input.currency ?? ""))) {
    return "请填写主体、三位币种、时区与复权方式。";
  }
  for (const column of input.columns.filter(numeric)) {
    if (!column.unit?.trim() || !/^\d+(?:\.\d+)?$/.test(column.multiplier) || !/[1-9]/.test(column.multiplier)) {
      return column.label + "（" + column.column_id + "）需填写单位与正数倍率。";
    }
  }
}

export function LabMapping({ mapping, locked, update }: {
  mapping: LabPreviewV3;
  locked: boolean;
  update: (value: LabPreviewV3) => void;
}) {
  const { columns } = mapping;
  const hasDate = columns.some(column => column.role === "date");
  const hasMarket = columns.some(column => pricing.includes(column.role));
  function change(id: string, patch: Partial<LabColumnV3>) {
    const next = columns.map(column => column.column_id === id ? { ...column, ...patch } : column);
    update({
      ...mapping, columns: next,
      ...(!next.some(column => column.role === "date") && { date_format: null }),
      ...(!next.some(column => pricing.includes(column.role)) && { currency: null, timezone: null, adjustment: null }),
    });
  }
  return <>
    <div className={styles.controls}>
      <label>主体代码{!hasMarket && "（可选）"}
        <input placeholder="XNAS:NVDA" value={mapping.subject_ref ?? ""} readOnly={locked}
          onChange={e => update({ ...mapping, subject_ref: e.target.value || null })} />
      </label>
      {hasDate && <label>日期格式
        <select value={mapping.date_format ?? ""} onChange={e => update({ ...mapping, date_format: e.target.value as LabPreviewV3["date_format"] || null })}>
          <option value="">选择格式</option>
          {Object.entries(dates).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
        </select>
      </label>}
      {hasMarket && <>
        <label>币种<input maxLength={3} placeholder="USD" value={mapping.currency ?? ""}
          onChange={e => update({ ...mapping, currency: e.target.value.toUpperCase() || null })} /></label>
        <label>交易时区<input placeholder="America/New_York" value={mapping.timezone ?? ""}
          onChange={e => update({ ...mapping, timezone: e.target.value || null })} /></label>
        <label>复权方式<select value={mapping.adjustment ?? ""}
          onChange={e => update({ ...mapping, adjustment: e.target.value as LabPreviewV3["adjustment"] || null })}>
          <option value="">选择方式</option><option value="raw">不复权</option><option value="split">拆股复权</option>
        </select></label>
      </>}
    </div>
    <small>按原表核对日期顺序、空值、百分号、千分位与负号。数值按填写的倍率转换一次。</small>
    {columns.map(column => {
      const name = column.label + " · " + column.column_id;
      return <div className={styles.row} key={column.column_id}>
        <strong>{column.label} <small>{column.column_id}</small></strong>
        <label>列角色<select aria-label={name + " 列角色"} value={column.role}
          onChange={e => change(column.column_id, { role: e.target.value as LabColumnV3["role"] })}>
          {Object.entries(roles).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
        </select></label>
        {numeric(column) && <>
          <label>单位<input aria-label={name + " 单位"} placeholder="元 / 股 / %" value={column.unit ?? ""}
            onChange={e => change(column.column_id, { unit: e.target.value || null })} /></label>
          <label>倍率<input aria-label={name + " 倍率"} inputMode="decimal" value={column.multiplier}
            onChange={e => change(column.column_id, { multiplier: e.target.value })} /></label>
        </>}
      </div>;
    })}
  </>;
}
