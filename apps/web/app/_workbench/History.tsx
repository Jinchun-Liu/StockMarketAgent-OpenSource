"use client";

import { randomId } from "@/lib/random-id";
import { useState } from "react";
import { announce } from "./access";
import { api, Badges, Dialog, message, Pending, sessions, stamp, useResource, type Schema, type Session } from "./shared";

type Preview = Schema["SessionDeletionPreviewV3"];
type Deleted = Schema["SessionDeleteResultV3"];

function DeleteSession({ session, onClose, onDeleted }: {
  session: Session;
  onClose: () => void;
  onDeleted: (result: Deleted) => void;
}) {
  const base = sessions + "/" + encodeURIComponent(session.session_id);
  const resource = useResource<Preview>(base + "/deletion-preview");
  const preview = resource.data;
  const [choice, choose] = useState<Preview["choices"][number]>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [key] = useState(() => randomId());
  const visibleCount = preview?.linked_hypotheses.length ?? 0;
  const reportedCount = Number(resource.headers?.get("X-V3-Linked-Hypothesis-Count"));
  const linkedCount = Number.isSafeInteger(reportedCount) ? Math.max(visibleCount, reportedCount) : visibleCount;
  const hidden = linkedCount > visibleCount;
  const selected = linkedCount > 0 ? choice : "session_only";

  async function remove() {
    if (!selected || !preview?.choices.includes(selected) || busy) return;
    setBusy(true);
    setError("");
    try {
      onDeleted(await api<Deleted>(`${base}?delete_hypotheses=${selected === "session_and_hypotheses"}`,
        "DELETE", undefined, `${key}-${selected}`));
    } catch (e) {
      setError(message(e));
      setBusy(false);
    }
  }

  return <Dialog title="删除会话" onClose={() => { if (!busy) onClose(); }}>
    <p>{session.request.question}</p>
    {preview ? <div className="stack">
      <p>删除后将无法再访问会话、报告及其私人附件。</p>
      {linkedCount > 0 && <>
        <div>
          <strong>已保存的判断 · {linkedCount} 条</strong>
          {visibleCount > 0 && <ul>{preview.linked_hypotheses.map((card) => <li key={card.hypothesis_id}>{card.proposition}</li>)}</ul>}
        </div>
        <div role="radiogroup" aria-label="删除范围">
          {preview.choices.map((item) => <label key={item} className="row">
            <input type="radio" name="deletion" checked={item === choice} disabled={busy} onChange={() => choose(item)} />
            {item === "session_only" ? "只删会话（保留已保存的判断卡）" : hidden
              ? `一并删除关联的 ${linkedCount} 条已保存判断（当前历史插件停用已隐藏详情）`
              : "一并删除会话与关联判断"}
          </label>)}
        </div>
      </>}
      {error && <p role="alert">{error}</p>}
      <div className="row">
        <button disabled={busy} onClick={onClose}>取消</button>
        <button className="wb-danger" disabled={busy || !selected || !preview.choices.includes(selected)}
          onClick={remove}>{busy ? "正在删除…" : "确认删除"}</button>
      </div>
    </div> : <Pending resource={resource} />}
  </Dialog>;
}

export function History({ onOpen, onCopy }: {
  onOpen: (id: string) => void;
  onCopy: (request: Session["request"]) => void;
}) {
  const [cursors, setCursors] = useState<string[]>([]);
  const cursor = cursors.at(-1);
  const resource = useResource<Schema["ResearchSessionPageV3"]>(
    sessions + (cursor ? "?cursor=" + encodeURIComponent(cursor) : "")
  );
  const [deleting, setDeleting] = useState<Session>();
  const [notice, setNotice] = useState("");
  const page = resource.data;
  function previous() {
    setCursors(cursors.slice(0, -1));
  }
  function deleted(result: Deleted) {
    if (deleting) announce({kind:"deleted", sessionId:deleting.session_id});
    setDeleting(undefined);
    setNotice(`会话已删除。保留判断 ${result.retained_hypothesis_ids.length} 条，删除判断 ${result.deleted_hypothesis_ids.length} 条。`);
    if (cursor && page?.items.length === 1) previous();
    else resource.reload();
  }
  return <section className="wb-page">
    <h1>历史</h1>
    <p>会话保留 7 天。独立保存的判断可在「跟踪与复盘」中查看。</p>
    {notice && <p role="status">{notice}</p>}
    {!page ? <Pending resource={resource} /> : <>
      {!page.items.length && <p>这里还没有研究记录。前往「新研究」提出第一个问题。</p>}
      {page.items.map((session) => <article className="wb-entry stack" key={session.session_id}>
        <h2><button className="wb-question" onClick={() => onOpen(session.session_id)}>{session.request.question}</button></h2>
        <Badges session={session} />
        <div className="row wb-between">
          <small>
            {session.latest_report_version ?? 0} 个版本 · {session.hypothesis_count} 条判断 · {stamp(session.expires_at)} 到期（上海）
          </small>
          <div className="row">
            <button onClick={() => onCopy(session.request)}>复制为新任务</button>
            <button className="wb-danger" onClick={() => setDeleting(session)}>删除</button>
          </div>
        </div>
      </article>)}
      <div className="row">
        {cursor && <button onClick={previous}>上一页</button>}
        {page.next_cursor && <button onClick={() => setCursors([...cursors, page.next_cursor!])}>下一页</button>}
      </div>
    </>}
    {deleting && <DeleteSession session={deleting} onClose={() => setDeleting(undefined)} onDeleted={deleted} />}
  </section>;
}
