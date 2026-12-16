import { randomId } from "@/lib/random-id";
import { useEffect, useRef, useState } from "react";
import { api, ApiError } from "./shared";
import { base64, materialLimit, message, selection, version, type Material, type Upload } from "./ComposerModel";
import type { Draft } from "./ComposerStorage";

type Entry = {
  key: string;
  name: string;
  size: number;
  kind: Upload["kind"] | null;
  source?: File | string;
  temporary?: boolean;
  restoringId?: string;
  range: string;
  value?: Material;
  error?: string;
  pending?: boolean;
  removing?: boolean;
  uploadKey?: string;
};

function fromMaterial(value: Material): Entry {
  return {
    key: value.material_id, name: value.display_name, size: value.size_bytes, kind: value.kind, value,
    range: (value.selection?.selected_pages?.length ? value.selection.selected_pages : value.selection?.selected_sheets)?.join(", ") ?? "",
  };
}

function fromFile(file: File): Entry {
  const ext = file.name.split(".").pop()?.toLowerCase();
  const kind = ext === "jpg" ? "jpeg" : ext;
  if (kind !== "pdf" && kind !== "xlsx" && kind !== "png" && kind !== "jpeg" && kind !== "csv") {
    throw new Error(file.name + " 格式不支持。请使用 PDF、XLSX、CSV、PNG 或 JPEG。");
  }
  if (!file.size) throw new Error(file.name + " 是空文件。");
  return { key: randomId(), name: file.name, size: file.size, kind, source: file, range: "" };
}

const statusText = { ready: "已解析", partial: "部分解析", failed: "解析失败", pending: "解析中" };

export function useComposerMaterials(saved?: Draft["materials"]) {
  // FileReader can finish after a persona switch. Never upload the previous owner's bytes.
  const activeFiles = useRef(new Set<string>());
  useEffect(() => {
    const files = activeFiles.current;
    return () => files.clear();
  }, []);
  // Persist only server references. Reauthorize the metadata on restore and
  // block submission until every retained reference can be accounted for.
  const [restored] = useState(() => saved ?? []);
  const [items, setItems] = useState<Entry[]>(() => restored.map(({ id, temporary }) => ({
    key: id, restoringId: id, temporary, name: "已保存的附件", range: "", kind: null, size: 0, pending: true,
  })));
  useEffect(() => {
    let active = true;
    for (const { id, temporary } of restored) {
      api<Material>("/materials/" + encodeURIComponent(id)).then(value => {
        if (value.material_id !== id) throw new Error("附件已不可用，请重新添加。");
        if (active) update(id, { ...fromMaterial(value), temporary });
      }).catch(err => {
        if (active) setItems(rows => rows.map(row => row.key === id ? { ...row, pending: false, error: message(err) } : row));
      });
    }
    return () => { active = false; };
  }, [restored]);
  const [error, setError] = useState("");
  const [url, setUrl] = useState("");
  const [expanded, setExpanded] = useState(false);

  function update(key: string, next: Entry) {
    setItems(rows => rows.map(row => row.key === key ? next : row));
  }

  useEffect(() => {
    const pending = items.filter(row => row.value?.status === "pending" && !row.error && !row.pending);
    if (!pending.length) return;
    let active = true;
    const id = window.setTimeout(() => {
      for (const row of pending) {
        api<Material>("/materials/" + row.value?.material_id).then(value => {
          if (active) update(row.key, { ...row, value });
        }).catch(err => {
          if (active) update(row.key, { ...row, error: message(err) });
        });
      }
    }, 1500);
    return () => { active = false; window.clearTimeout(id); };
  }, [items]);

  async function deleteTemporary(row: Entry) {
    if ((!row.source && !row.temporary) || !row.value) return;
    try {
      await api("/materials/" + row.value.material_id, "DELETE");
    } catch (err) {
      if (!(err instanceof ApiError && err.status === 404)) throw err;
    }
  }

  async function remove(row: Entry) {
    if (row.pending || row.removing) return;
    update(row.key, { ...row, removing: true });
    try {
      await deleteTemporary(row);
      activeFiles.current.delete(row.key);
      setItems(rows => rows.filter(item => item.key !== row.key));
      setError("");
    } catch (err) {
      update(row.key, { ...row, removing: false });
      setExpanded(true);
      setError("未能删除临时资料。" + message(err));
    }
  }

  async function upload(row: Entry) {
    const { source, kind, name, range, key, size } = row;
    if (!source || !kind) return;
    const uploadKey = row.value ? randomId() : row.uploadKey ?? randomId();
    const next = { source, kind, name, range, key, size, uploadKey };
    if (row.value) {
      update(key, { ...row, pending: true });
      try {
        await deleteTemporary(row);
      } catch (err) {
        update(key, { ...row, pending: false, error: "无法替换旧资料。" + message(err) });
        return;
      }
      if (!activeFiles.current.has(key)) return;
    }
    activeFiles.current.add(key);
    update(key, { ...next, pending: true });
    try {
      const scope = selection(kind, range);
      const body: Upload = typeof source === "string"
        ? { ...version, kind, public_url: source }
        : { ...version, kind, filename: name, selection: scope, content_base64: await base64(source) };
      if (!activeFiles.current.has(key)) return;
      const value = await api<Material>("/materials", "POST", body, uploadKey);
      update(key, { ...next, value });
    } catch (err) {
      update(key, { ...next, error: message(err) });
    }
  }

  function add(rows: Entry[]) {
    const issue = materialLimit([...items, ...rows].map(row => row.value?.size_bytes ?? row.size));
    if (issue) { setExpanded(true); setError(issue); return; }
    setError("");
    setItems([...items, ...rows]);
    for (const row of rows) if (row.source && row.kind !== "pdf" && row.kind !== "xlsx") void upload(row);
  }

  function addUrl() {
    try {
      const parsed = new URL(url);
      if (!["https:", "http:"].includes(parsed.protocol) || parsed.username || parsed.password || !parsed.hostname.includes(".")) {
        throw new Error();
      }
      add([{ key: randomId(), source: parsed.href, name: parsed.href, kind: "public_url", size: 0, range: "" }]);
      setUrl("");
    } catch {
      setError("请输入不含账号密码的公开 http 或 https 链接。");
    }
  }

  const savedMaterials = items.flatMap(row => {
    const id = row.value?.material_id ?? row.restoringId;
    return id ? [{ id, temporary: Boolean(row.source || row.temporary) }] : [];
  });
  const refs = [...new Set(savedMaterials.map(row => row.id))];
  const issue = materialLimit(items.map(row => row.value?.size_bytes ?? row.size)) ||
    (items.some(row => row.error || row.removing || row.pending || !row.value || row.value.status === "failed" || row.value.status === "pending")
      ? "请先确认附件范围并等待解析完成，或移除未就绪的附件。" : "");

  return {
    refs, issue, savedMaterials,
    attach: (material: Material) => { if (!refs.includes(material.material_id)) add([fromMaterial(material)]); },
    button: <button type="button" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>＋ 添加资料</button>,
    panel: <>
      {expanded && <div className="cq-panel">
        <small>PDF、XLSX、CSV、PNG、JPEG · 最多 5 个，每个 20 MiB，合计 50 MiB</small>
        <input type="file" aria-label="上传资料" multiple accept=".pdf,.xlsx,.csv,.png,.jpg,.jpeg" onChange={event => {
          try { add(Array.from(event.currentTarget.files ?? [], fromFile)); }
          catch (err) { setError(message(err)); }
          event.currentTarget.value = "";
        }} />
        <div className="row">
          <input type="url" value={url} aria-label="公开链接" placeholder="https://…" onChange={e => setUrl(e.target.value)} />
          <button type="button" onClick={addUrl}>添加链接</button>
        </div>
        {error && <span role="alert">{error}</span>}
      </div>}
      {items.map(row => <div key={row.key} className="cq-panel">
        <div className="row">
          <b>{row.name}</b>
          <span role="status">{row.removing ? "删除中" : row.pending ? (row.restoringId ? "恢复中" : "上传中") : row.value ? statusText[row.value.status] : "待确认上传"}</span>
          <button type="button" disabled={row.pending || row.removing} onClick={() => remove(row)}>
            {!row.source && !row.temporary ? "解除引用" : row.value ? "删除临时资料" : "移除"}
          </button>
        </div>
        {(row.source || row.temporary) && row.value && (row.kind === "pdf" || row.kind === "xlsx") &&
          <small>已选范围 · {row.range || "全部"}。如需更改，请删除临时资料后重新上传。</small>}
        {row.source && !row.value && (row.kind === "pdf" || row.kind === "xlsx") && <div className="row">
          <label>{row.kind === "pdf" ? "页码范围" : "工作表名称"}
            <input value={row.range} disabled={row.pending} placeholder={row.kind === "pdf" ? "全部，或 1-3, 6" : "全部，或 表1, 表2"}
              onChange={e => update(row.key, { key: row.key, name: row.name, kind: row.kind, source: row.source!, size: row.size, range: e.target.value })} />
          </label>
          <button type="button" disabled={row.pending} onClick={() => upload(row)}>确认范围并上传</button>
        </div>}
        {row.value?.skipped_ranges.length ? <small>已跳过 · {row.value.skipped_ranges.join("、")}</small> : null}
        {row.value?.low_confidence_cells.filter(cell => !cell.verified).map((cell, i) =>
          <span role="alert" key={i}>OCR 置信度低 · {cell.location}「{cell.extracted_text}」需核实后再计算</span>)}
        {(row.error || row.value?.status === "failed") && <div role="alert">
          {row.error || row.value?.error || "资料损坏"}
          {row.source && <button type="button" disabled={row.pending || row.removing} onClick={() => upload(row)}>重试</button>}
        </div>}
      </div>)}
    </>,
  };
}
