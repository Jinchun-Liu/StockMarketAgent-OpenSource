import { randomId } from "@/lib/random-id";
import { useEffect, useRef, useState } from "react";
import {
  api,
  ApiError,
  Badges,
  Dialog,
  execution,
  message,
  Pending,
  sessions,
  stamp,
  useResource,
  type Schema,
  type Session,
} from "./shared";
import { depthLabels, isWebScope, sourceLabels } from "./ComposerModel";
import { subscribe } from "./events";
import { watchAccess, watchVisibility } from "./access";
import { Reader } from "./Reader";
import { HypothesisForm } from "./Tracking";

type Operation = Schema["SessionOperationRequestV3"];
type Report = Schema["ReportVersionV3"];
type Subject = Schema["ResearchSubjectRefV3"];
const terminal = (s: Session) => ["failed", "cancelled", "succeeded"].includes(s.execution_status);
const eventLabels: Record<Schema["RunEventV3"]["kind"], string> = {
  queued: "排队", status_changed: "状态", directive_changed: "补充指令", tool_started: "启动工具",
  tool_completed: "工具完成", tool_failed: "工具异常", finding_verified: "核验", budget_warning: "预算提醒",
  report_published: "发布报告", completed: "完成", failed: "失败", cancelled: "取消",
};

function Scope({
  session,
  onClose,
  submit,
  busy,
  error,
}: {
  session: Session;
  onClose: () => void;
  submit: (request: Operation) => void;
  busy: boolean;
  error: string;
}) {
  const original = new Date(Date.parse(session.as_of) + 28800000).toISOString().slice(0, 16);
  const [when, setWhen] = useState(original);
  const cutoff = when === original ? session.as_of : when && new Date(when + "+08:00").toISOString();
  const [subjects, setSubjects] = useState<Subject[]>(session.request.subjects ?? []);
  const [q, setQ] = useState("");
  const results = useResource<Schema["InputResolutionResultV3"]>(
    q.trim() && cutoff
      ? "/instruments/resolve?" + new URLSearchParams({ q: q.trim().slice(0, 24), as_of: cutoff })
      : null,
  );
  return (
    <Dialog title="预览范围变更" onClose={onClose}>
      <div className="stack">
        <p>原研究保留在 {stamp(session.as_of)}。确认后将按以下范围创建关联研究，重新核对资料和费用。</p>
        <label>
          新信息截点（北京时间）
          <input type="datetime-local" value={when} onChange={(e) => setWhen(e.target.value)} />
        </label>
        <div className="row">
          {subjects.map((s) => (
            <button key={s.ref} onClick={() => setSubjects(subjects.filter((x) => x.ref !== s.ref))}>
              {s.display_name} ×
            </button>
          ))}
        </div>
        <label>
          更换或添加对象
          <input
            type="search"
            maxLength={24}
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder="输入公司简称或代码"
          />
        </label>
        {results.error && <Pending resource={results} />}
        {results.data?.candidates.map((c) => (
          <button
            key={c.ref}
            disabled={subjects.length >= 3 || subjects.some((x) => x.ref === c.ref)}
            onClick={() => {
              setSubjects([
                ...subjects,
                { schema_version: "3.0", kind: c.kind, ref: c.ref, display_name: c.display_name },
              ]);
              setQ("");
            }}
          >
            {c.display_name} · {c.ref}
          </button>
        ))}
        {error && <p role="alert">{error}</p>}
        <button
          className="primary"
          disabled={!when || busy || !!q}
          onClick={() =>
            submit({
              schema_version: "3.0",
              operation: "fork_scope",
              expected_directive_version: session.directive_version,
              subjects,
              as_of: cutoff,
            })
          }
        >
          确认创建关联研究
        </button>
      </div>
    </Dialog>
  );
}

function Elapsed({ from, to }: { from: string; to?: string | undefined }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (to) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [to]);
  const seconds = Math.max(0, Math.floor(((to ? Date.parse(to) : now) - Date.parse(from)) / 1000));
  return (
    <>
      {Math.floor(seconds / 60)} 分 {seconds % 60} 秒
    </>
  );
}

type WorkspaceProps = {
  renderReport?: (report: Report, reader: React.ReactNode, session: Session) => React.ReactNode;
  onReadMemo?: () => void;
  id: string;
  onOpen: (id: string, version?: number) => void;
  trackingLimit?: string;
  frozenVersion?: number | undefined;
};

export function Workspace(props: WorkspaceProps) {
  const [removed, setRemoved] = useState(false);
  const [denial, setDenial] = useState("");
  const [epoch, setEpoch] = useState(0);
  useEffect(
    () =>
      watchAccess((change) => {
        if (change.kind === "deleted") {
          if (change.sessionId === props.id) setRemoved(true);
        } else if (change.kind === "identity") setRemoved(true);
        else {
          setDenial("");
          setEpoch((value) => value + 1);
        }
      }),
    [props.id],
  );
  if (removed)
    return (
      <div className="wb-page" role="alert">
        会话已删除或无法访问。<a href="#history">返回历史</a>
      </div>
    );
  if (denial)
    return (
      <div className="wb-page">
        <Pending resource={{ error: denial, reload: () => setDenial("") }} />
      </div>
    );
  return <AuthorizedWorkspace key={epoch} {...props} onDenied={setDenial} />;
}

function AuthorizedWorkspace({
  id,
  renderReport,
  onReadMemo,
  onOpen,
  trackingLimit,
  frozenVersion,
  onDenied,
}: WorkspaceProps & { onDenied: (message: string) => void }) {
  const path = sessions + "/" + id;
  const [session, setSession] = useState<Session>();
  const [events, setEvents] = useState<Schema["RunEventV3"][]>([]);
  const [reason, setReason] = useState("");
  const [streamError, setStreamError] = useState("");
  const [busy, setBusy] = useState(false);
  const [text, setText] = useState("");
  const [trace, setTrace] = useState(false);
  const reading = useRef<HTMLElement>(null);
  const [fork, setFork] = useState(false);
  const [results, setResults] = useState(false);
  const [selection, setSelection] = useState<{ title: string; ref: Schema["SelectionRefV3"] | undefined }>();
  const [refresh, setRefresh] = useState(0);
  const [retry, setRetry] = useState(0);
  const pending = useRef<{ payload: string; key: string }>(null);
  const stopped = !!session && terminal(session);
  const version = session && (frozenVersion ?? session.latest_report_version);
  const report = useResource<Report>(version ? path + "/results/" + version : null, true);
  const historical = frozenVersion !== undefined ||
    (!!report.data && report.data.version !== session?.latest_report_version);
  const latest = events.at(-1);
  useEffect(() => {
    if (historical || stopped) return;
    let active = true;
    const done = subscribe(
      path,
      (batch) => {
        if (active)
          setEvents((old) => [...old, ...batch.filter((item) => item.seq > (old.at(-1)?.seq ?? 0))]);
      },
      setStreamError,
    );
    return () => {
      active = false;
      done();
    };
  }, [path, retry, historical, stopped]);
  useEffect(() => {
    if (historical || !stopped) return;
    let active = true;
    async function archive() {
      let cursor = 0;
      const records = new Map<number, Schema["RunEventV3"]>();
      while (active) {
        const page = await api<Schema["RunEventPageV3"]>(path + "/events?after=" + cursor + "&stream=false");
        if (!active) return;
        for (const item of page.items) records.set(item.seq, item);
        if (!page.has_more || page.last_seq <= cursor) break;
        cursor = page.last_seq;
      }
      if (active) {
        setEvents([...records.values()].sort((a, b) => a.seq - b.seq));
        setStreamError("");
      }
    }
    archive().catch((e) => {
      if (active) setStreamError(message(e));
    });
    return () => {
      active = false;
    };
  }, [path, retry, historical, stopped]);
  useEffect(() => {
    let generation = 0;
    async function read() {
      const current = ++generation;
      try {
        const data = await api<Session>(path);
        if (current !== generation) return;
        setSession((old) =>
          old &&
          (old.directive_version > data.directive_version ||
            old.last_seq > data.last_seq ||
            old.execution_status === "cancelled")
            ? old
            : data,
        );
      } catch (e) {
        if (current !== generation) return;
        if (e instanceof ApiError && [401, 403, 404].includes(e.status)) {
          onDenied(message(e));
          return;
        }
        setReason(message(e));
      }
    }
    void read();
    const unwatch = historical || stopped ? watchVisibility(read) : undefined;
    const timer = historical || stopped ? undefined : setInterval(read, 10000);
    return () => {
      generation++;
      unwatch?.();
      clearInterval(timer);
    };
  }, [path, latest?.seq, refresh, retry, historical, stopped, onDenied]);
  async function submit(request: Operation) {
    if (historical || busy) return;
    setBusy(true);
    setReason("");
    const payload = JSON.stringify(request);
    if (pending.current?.payload !== payload) pending.current = { payload, key: randomId() };
    try {
      const response = await api<Schema["SessionOperationResultV3"]>(
        path + "/operations",
        "POST",
        request,
        pending.current.key,
      );
      pending.current = null;
      setSession(response.session);
      setFork(false);
      setTrace(false);
      if (request.operation === "supplement") setText("");
      if (response.fork) onOpen(response.fork.session_id);
      if (request.operation === "finish_with_current") setResults(true);
    } catch (e) {
      setReason(message(e));
      setRefresh((n) => n + 1);
    } finally {
      setBusy(false);
    }
  }
  function reload() {
    setReason("");
    setEvents([]);
    setRetry((n) => n + 1);
  }
  if (!session)
    return (
      <div className="wb-page">
        <Pending resource={{ error: reason, reload }} />
      </div>
    );
  if (
    report.data &&
    (report.data.session_id !== id ||
      !Number.isInteger(report.data.version) ||
      report.data.version < 1 ||
      !version ||
      (frozenVersion !== undefined ? report.data.version !== frozenVersion : report.data.version > version))
  )
    return (
      <div className="wb-page" role="alert">
        报告版本不匹配，无法展示。<a href="#history">返回历史</a>
      </div>
    );
  const { request, budget, execution_status: status, partial_findings: findings } = session;
  const { parent_session_id: parentId, parent_report_version: parentVersion } = session;
  const parentLink = parentId && parentVersion && (
    <button className="quiet" onClick={() => onOpen(parentId, parentVersion)}>查看原研究 v{parentVersion}</button>
  );
  const reportBody = report.data && (
    <>
      <Reader
        key={id + "/" + report.data.version}
        report={report.data}
        historical={historical}
        parent={
          session.parent_session_id && session.parent_report_version
            ? { sessionId: session.parent_session_id, version: session.parent_report_version }
            : undefined
        }
        initialStyle={historical ? undefined : request.output?.style}
        extraActions={stopped && !historical ? <>
          {parentLink}
          <button className="quiet" aria-haspopup="dialog" aria-expanded={trace} onClick={() => setTrace(true)}>
            执行轨迹与追问（{events.length}）
          </button>
          {status !== "cancelled" && (
            <button className="quiet" aria-haspopup="dialog" onClick={() => setFork(true)}>新建范围/截点对比</button>
          )}
        </> : undefined}
        onOpen={historical && frozenVersion === undefined ? report.reload : onOpen}
        onTrack={(title, ref) => setSelection({ title, ref })}
      />
      {selection && (
        <HypothesisForm
          report={report.data}
          selection={selection}
          trackingLimit={trackingLimit}
          onClose={() => setSelection(undefined)}
        />
      )}
    </>
  );
  const reader = report.data && renderReport ? renderReport(report.data, reportBody, session) : reportBody;
  if (historical)
    return (
      <section className="wb-page" aria-label="研究结果">
        {reader ?? <Pending resource={report} />}
      </section>
    );
  const act = (operation: Operation["operation"]) =>
    submit({
      schema_version: "3.0",
      operation,
      expected_directive_version: session.directive_version,
      ...(operation === "supplement" ? { instruction: text.trim() } : {}),
    });
  const dialogue = (
    <aside className="wb-dialogue" aria-label="研究对话">
      <div className="stack">
        <a href="#history">← 历史</a>
        <h1>{request.question}</h1>
        <Badges session={session} />
        <small>
          {[
            request.subjects?.map((x) => x.display_name).join("、"),
            depthLabels[request.depth],
            isWebScope(request) ? "官方财报 + 联网资讯" : sourceLabels[request.source_policy],
          ]
            .filter(Boolean)
            .join(" · ")}
          <br />
          {!request.as_of && !stopped && !report.data && !session.parent_session_id && session.model_mode === "live_astra"
            ? "正在同步，截点待确认" : <>截点 {stamp(report.data?.as_of ?? session.as_of)}（北京时间）</>}
        </small>
        {parentLink}
        <div role="status">
          {stopped ? execution[status] : (latest?.summary ?? execution[status])}
          {!stopped && status !== "paused" && <progress aria-label="研究进度" aria-valuetext={latest?.summary ?? execution[status]} />}
          {status === "paused" && <p>在途工具 {session.in_flight_count} 项</p>}
        </div>
        <small>
          耗时{" "}
          {stopped && !latest ? (
            "暂无记录"
          ) : (
            <Elapsed from={session.created_at} to={stopped ? latest?.occurred_at : undefined} />
          )}{" "}
          · {latest ? "更新于 " + stamp(latest.occurred_at) : "创建于 " + stamp(session.created_at)}
        </small>
        {!stopped && findings.length > 0 && <p>最新核验 · {findings.at(-1)?.summary}</p>}
        <div>
          已结算 {budget.settled_units} ＋ 预留 {budget.reserved_units} / {budget.limit_units} 预算单位
          <progress aria-label="已用及预留预算" max="1" value={Number(budget.utilization_ratio)} />
          {budget.warning_80pct && <strong role="alert">已用及预留达到预算的 80%</strong>}
        </div>
        {(reason || streamError) && <Pending resource={{ error: reason || streamError, reload }} />}
        {!stopped && (
          <>
            <textarea
              rows={3}
              aria-label="补充要求"
              placeholder="补充要求，或调整调查方向"
              value={text}
              onChange={(e) => setText(e.target.value)}
            />
            <div className="row">
              <button className="primary" disabled={busy || !text.trim()} onClick={() => act("supplement")}>
                补充要求
              </button>
              <button disabled={busy} onClick={() => act(status === "paused" ? "resume" : "pause")}>
                {status === "paused" ? "恢复" : "暂停"}
              </button>
              <button disabled={busy} onClick={() => act("cancel")}>
                取消研究
              </button>
              <button onClick={() => setResults(true)}>先看已有结果</button>
              <button disabled={busy} onClick={() => act("finish_with_current")}>
                以当前结果结束
              </button>
            </div>
          </>
        )}
        {status === "failed" && (
          <button disabled={busy} onClick={() => act("retry")}>
            从检查点重试
          </button>
        )}
        {status !== "cancelled" && <button onClick={() => { setTrace(false); setFork(true); }}>更改对象或截点</button>}
        <details open={!stopped || trace}>
          <summary>研究记录（{events.length}）</summary>
          {events.map((event) => (
            <p key={event.seq}>
              <small>{eventLabels[event.kind]} · {stamp(event.occurred_at)}</small>
              <br />
              {event.summary}
            </p>
          ))}
        </details>
      </div>
    </aside>
  );
  const scope = fork && (
    <Scope session={session} onClose={() => setFork(false)} busy={busy} submit={submit} error={reason} />
  );
  if (stopped && report.data) {
    const current = report.data.version;
    return (
      <section ref={reading} className="wb-page wb-immersive" aria-label="研究结果">
        {reader}
        {trace && (
          <Dialog title="执行轨迹与追问" onClose={() => setTrace(false)}>
            <div className="wb-trace">
              <div className="row">
                <button className="primary" onClick={() => {
                  setTrace(false);
                  onReadMemo?.();
                  requestAnimationFrame(() => reading.current?.querySelector<HTMLTextAreaElement>(".rr-follow textarea")?.focus());
                }}>追问当前报告</button>
                {current > 1 && <label>查看报告版本
                  <select value={current} onChange={e => onOpen(id, Number(e.target.value))}>
                    {Array.from({length: current}, (_, i) => <option key={i} value={current - i}>v{current - i}</option>)}
                  </select>
                </label>}
              </div>
              {dialogue}
            </div>
          </Dialog>
        )}
        {scope}
      </section>
    );
  }
  return (
    <section className="wb-study" data-results={results}>
      <div className="wb-segment row">
        <button aria-pressed={!results} onClick={() => setResults(false)}>
          对话
        </button>
        <button aria-pressed={results} onClick={() => setResults(true)}>
          研究结果
        </button>
      </div>
      {dialogue}
      <section className="wb-results" aria-label="研究结果">
        {reader ?? (version ? (
          <Pending resource={report} />
        ) : (
          <div className="stack" aria-live="polite">
            <h2>已核验的发现</h2>
            {!findings.length && <p>{stopped ? "本次研究没有可用结果。" : "首条发现核验后将在这里显示。"}</p>}
            {findings.map((item, i) => (
              <article key={i} className="wb-entry">
                <p>{item.summary}</p>
                {item.open_questions.map((q) => (
                  <p key={q}>待核实 · {q}</p>
                ))}
              </article>
            ))}
          </div>
        ))}
      </section>
      {scope}
    </section>
  );
}
