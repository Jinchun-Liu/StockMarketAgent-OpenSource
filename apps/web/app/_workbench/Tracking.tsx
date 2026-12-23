import { randomId } from "@/lib/random-id";
import { useRef, useState, type FormEvent } from "react";
import { api, ApiError, Dialog, message, Pending, stamp, useResource, type Schema, type Session, type SyntheticReplay } from "./shared";
import { Calibration } from "./Calibration";
import { CalibrationChart } from "./Charts";

type Report = Schema["ReportVersionV3"];
type Rule = Schema["HypothesisCreateRequestV3"];
type Card = Schema["HypothesisCardV3"];
type Review = Schema["HypothesisReviewRecordV3"];
type Trigger = Schema["HypothesisReviewTriggerRequestV3"];
type Selection = { title: string; ref: Schema["SelectionRefV3"] | undefined };

const views = { pending: "待核验", needs_supplement: "需要补充", verified: "已核验", stopped: "已停止" };
const rulings = {
  satisfied: "满足",
  unsatisfied: "未满足",
  not_applicable: "不适用",
  needs_supplement: "待补充",
};
const errors = {
  data_omission: "资料遗漏",
  scope_misread: "口径误读",
  logic_flaw: "推理错误",
  regime_change: "环境变化",
  calibration_drift: "概率偏差",
  unattributable: "无法归因",
};
const schema_version = "3.0";
const annualLabel = "年度报告（利润表与现金流量表）";
const scenarios: Record<SyntheticReplay, string> = {
  pending: "年报尚未披露",
  annual_standard: "年度报告（144 / 160）",
  annual_corrected: "更正年报（140 / 160）",
  negative_profit: "负利润（15 / −12）",
};
function evidence(report: Report, ref: Selection["ref"]) {
  const claims = report.sections_full.flatMap((s) => [...s.plain_blocks, ...s.professional_blocks]);
  const points = report.charts_3m.flatMap((c) => c.points);
  const metrics = report.summary_30s.metrics;
  const selected =
    claims.find((x) => x.claim_id === ref?.claim_id) ??
    metrics.find((x) => x.metric_id === ref?.metric_id) ??
    points.find((x) => x.chart_point_id === ref?.chart_point_id);
  const rows = selected ? [selected] : [...metrics, ...claims, ...points];
  // Hypotheses bind to source cells. A ratio change can reference two other calculations.
  const operands = new Map(report.calculations.map((trace) => [trace.calculation_id, trace.operand_evidence_ids]));
  const visited = new Set<string>();
  const sources: string[] = [];
  function visit(id: string) {
    if (visited.has(id)) return;
    visited.add(id);
    const inputs = operands.get(id);
    if (inputs) inputs.forEach(visit);
    else sources.push(id);
  }
  for (const row of rows) {
    row.evidence_ids?.forEach(visit);
    if (row.calculation_id) operands.get(row.calculation_id)?.forEach(visit);
  }
  return sources;
}
export function HypothesisForm({
  report,
  selection,
  onClose,
  trackingLimit,
}: {
  report: Report;
  selection: Selection;
  onClose: () => void;
  trackingLimit?: string | undefined;
}) {
  const [trigger, setTrigger] = useState<Rule["trigger_kind"]>("disclosure_event");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const pending = useRef<{ payload: string; key: string }>(null);
  const ids = evidence(report, selection.ref);
  const year = new Date(Date.parse(report.as_of) + 28800000).getUTCFullYear();
  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const read = (name: string) => String(form.get(name) ?? "").trim();
    const rule: Rule = {
      schema_version,
      source_session_id: report.session_id,
      source_report_version: report.version,
      evidence_ids: ids,
      proposition: read("proposition"),
      metric_expression: read("metric"),
      comparison_operator: read("operator") as Rule["comparison_operator"],
      threshold_value: read("threshold"),
      applicability_condition: read("condition"),
      trigger_kind: trigger,
      scheduled_at: trigger === "scheduled_date" ? new Date(read("time") + ":00+08:00").toISOString() : null,
      target_period: read("period"),
      ruling_sources: read("sources")
        .split(/[,，]/)
        .map((x) => x.trim())
        .map((x) => x === annualLabel ? "annual" : x)
        .filter(Boolean),
      prior_probability: read("prior") || null,
    };
    setBusy(true);
    const payload = JSON.stringify(rule);
    if (pending.current?.payload !== payload) pending.current = { payload, key: randomId() };
    try {
      await api("/hypotheses", "POST", rule, pending.current.key);
      onClose();
      window.location.assign("#tracking");
    } catch (e) {
      setError(message(e));
      setBusy(false);
    }
  }
  return (
    <Dialog title="记录验证条件" onClose={onClose}>
      <form onSubmit={save} className="stack wb-form">
        <label>
          事前命题
          <textarea required name="proposition" defaultValue={selection.title} />
        </label>
        <label>
          可观测指标
          <input name="metric" required defaultValue="经营活动现金流量净额 / 合并净利润" />
        </label>
        <div className="row">
          <label>
            比较符
            <select name="operator">
              {[">=", "<=", ">", "<", "=="].map((x) => (
                <option key={x}>{x}</option>
              ))}
            </select>
          </label>
          <label>
            阈值（0.90 即 90%）
            <input name="threshold" type="number" required step="any" defaultValue="0.90" />
          </label>
        </div>
        <label>
          适用条件
          <input name="condition" required defaultValue="合并净利润 > 0" />
        </label>
        <label>
          目标期间
          <input name="period" required defaultValue={year + "FY"} />
        </label>
        <label>
          触发方式
          <select value={trigger} onChange={(e) => setTrigger(e.target.value as Rule["trigger_kind"])}>
            <option value="disclosure_event">年报披露事件</option>
            <option value="scheduled_date">指定日期</option>
            <option value="manual">手动核验</option>
          </select>
        </label>
        {trigger === "scheduled_date" && (
          <label>
            核验时间（北京时间）
            <input type="datetime-local" required name="time" />
          </label>
        )}
        <label>
          裁定来源（逗号分隔）
          <input name="sources" required defaultValue={annualLabel} />
        </label>
        <label>
          事前概率（选填）
          <input type="number" name="prior" min="0" max="1" step="any" placeholder="0.65" />
        </label>
        <small>
          判断独立保存至主动删除。
          {report.model_mode === "offline_deterministic"
            ? "离线核验外部费用为 0。"
            : trackingLimit
              ? "预计 0–" + trackingLimit + " 计费单位，按跟踪预算封顶。"
              : "核验费用受跟踪预算限制。"}
          依据 {ids.join("、") || "缺失，请选择带引用的判断。"}
        </small>
        {error && <p role="alert">{error}</p>}
        <button className="primary" disabled={busy || !ids.length}>
          跟踪这一判断
        </button>
      </form>
    </Dialog>
  );
}

function ReviewRecord({
  review,
  update,
  disabled,
}: {
  review: Review;
  update: (request: Trigger) => void;
  disabled: boolean;
}) {
  const p = review.post_mortem;
  return (
    <section className="wb-review">
      <strong>
        {rulings[review.ruling]} · {stamp(review.reviewed_at)}
      </strong>
      {review.brier_error != null && <span> · Brier 误差 {review.brier_error}</span>}
      {review.change_reason && <p>{review.change_reason}</p>}
      <dl className="wb-columns">
        {Object.entries({
          当时依据: p.prior_basis,
          后来新增: p.new_disclosures,
          改变了什么: p.what_changed,
          仍无法判断什么: p.still_unknown,
        }).map(([label, value]) => (
          <div key={label}>
            <dt>{label}</dt>
            <dd>{value}</dd>
          </div>
        ))}
      </dl>
      <label>
        错误归因{" "}
        <select
          disabled={disabled}
          value={review.error_attribution ?? ""}
          onChange={(e) =>
            update({
              schema_version,
              review_id: review.review_id,
              error_attribution: e.target.value as NonNullable<Trigger["error_attribution"]>,
            })
          }
        >
          <option value="" disabled>
            选择原因
          </option>
          {Object.entries(errors).map(([id, name]) => (
            <option key={id} value={id}>
              {name}
            </option>
          ))}
        </select>
      </label>
    </section>
  );
}

function hasYuanchuanEvidence(card: Card) {
  // A saved card outlives the originating session. Never infer demo access
  // from a missing session alone, or from a mixture of real and demo evidence.
  if ((process.env.NEXT_PUBLIC_RUNTIME_MODE ?? "RUNTIME_API") !== "RUNTIME_API") return false;
  if (card.evidence_ids?.length)
    return card.evidence_ids.every((id) => /^(?:yc\d{2}|demo-yuanchuan(?::|$)|synthetic:.+)/i.test(id));
  return card.ruling_sources.some((source) => /^synthetic:.+/i.test(source));
}

function Judgment({ card, onChange }: { card: Card; onChange: (status: Card["status"]) => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [deleting, setDeleting] = useState(false);
  const path = "/hypotheses/" + card.hypothesis_id;
  const locked = card.status === "stopped";
  const [scenario, setScenario] = useState<SyntheticReplay | "">("");
  const [replayDenied, setReplayDenied] = useState(false);
  const source = useResource<Session>(
    !locked && card.source_session_id ? "/research-sessions/" + encodeURIComponent(card.source_session_id) : null,
  );
  const synthetic = !replayDenied && hasYuanchuanEvidence(card) && (
    source.status === 404 ||
    (source.data?.session_id === card.source_session_id && source.data?.data_authenticity === "synthetic_demo")
  );
  async function change(action: "reviews" | "stop" | "delete", body?: Trigger) {
    const replay = action === "reviews" && synthetic && !body?.review_id && scenario ? scenario : undefined;
    setBusy(true);
    setError("");
    try {
      if (action === "delete") {
        await api(path, "DELETE");
        onChange(card.status);
      } else if (action === "stop") {
        await api(path + "/stop", "POST");
        onChange("stopped");
      } else {
        await api<Review>(path + "/reviews", "POST", body, undefined, replay);
        // Replaying a disclosure can return an old review without changing the card.
        // The review is committed. If the status lookup fails, refresh the current
        // list and calibration without inviting the user to submit the review twice.
        const updated = await api<Card>(path).catch(() => undefined);
        onChange(updated?.status ?? card.status);
      }
    } catch (e) {
      if (replay && e instanceof ApiError && e.status === 403) {
        setReplayDenied(true);
        setScenario("");
      }
      setError(message(e));
      setDeleting(false);
      setBusy(false);
    }
  }
  return (
    <article className="wb-entry stack">
      <h2>{card.proposition}</h2>
      <div>
        {card.metric_expression} {card.comparison_operator} {card.threshold_value} · {card.target_period}
        <br />
        <small>
          报告 v{card.source_report_version} ·{" "}
          {card.scheduled_at
            ? stamp(card.scheduled_at)
            : card.trigger_kind === "manual"
              ? "手动核验"
              : "披露后核验"}
          {card.established_at && " · 登记于 " + stamp(card.established_at)}
        </small>
        <br />
        <small>
          适用条件 {card.applicability_condition} · 来源{" "}
          {card.ruling_sources.map((s) => s === "annual" || s === "annual_report" ? annualLabel : s).join("、")} · 事前概率{" "}
          {card.prior_probability ?? "未填写"}
        </small>
      </div>
      {card.reviews.map((r) => (
        <ReviewRecord
          key={r.review_id}
          review={r}
          disabled={busy || locked}
          update={(body) => change("reviews", body)}
        />
      ))}
      <div className="row">
        {!locked && (
          <>
            {synthetic && (
              <label>
                合成披露情形{" "}
                <select disabled={busy} value={scenario} onChange={(e) => setScenario(e.target.value as SyntheticReplay | "")}>
                  <option value="">按当前披露核验</option>
                  {Object.entries(scenarios).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
                </select>
              </label>
            )}
            <button className="primary" disabled={busy} onClick={() => change("reviews", { schema_version })}>
              立即核验
            </button>
            <button disabled={busy} onClick={() => change("stop")}>
              停止跟踪
            </button>
          </>
        )}
        <button className="quiet" disabled={busy} onClick={() => setDeleting(true)}>
          删除判断
        </button>
      </div>
      {error && <p role="alert">{error}</p>}
      {deleting && (
        <Dialog title="删除判断" onClose={() => setDeleting(false)}>
          <p>同时撤销派生经验和待执行核验。</p>
          <button className="wb-danger" disabled={busy} onClick={() => change("delete")}>
            确认删除
          </button>
        </Dialog>
      )}
    </article>
  );
}
export function Tracking() {
  const [calibrationRevision, setCalibrationRevision] = useState(0);
  const [view, setView] = useState<Card["status"]>("pending");
  const [cursor, setCursor] = useState("");
  const resource = useResource<Schema["HypothesisPageV3"]>(
    "/hypotheses?view=" + view + "&limit=100" + (cursor ? "&cursor=" + encodeURIComponent(cursor) : ""),
  );
  const data = resource.data;
  const cards = data?.items;
  function switchView(next: Card["status"]) {
    setCursor("");
    setView(next);
  }
  return (
    <section className="wb-page stack">
      <h1>跟踪与复盘</h1>
      <div className="wb-seg" aria-label="核验状态">
        {Object.entries(views).map(([id, label]) => (
          <button key={id} aria-pressed={id === view} onClick={() => switchView(id as Card["status"])}>
            {label}
          </button>
        ))}
      </div>
      {!data ? (
        <Pending resource={resource} />
      ) : (
        <>
          {!cards?.length && <p>当前页没有{views[view]}的判断。</p>}
          {cards?.map((card) => (
            <Judgment
              key={card.hypothesis_id}
              card={card}
              onChange={(status) => {
                setCalibrationRevision(revision => revision + 1);
                if (status !== view) switchView(status);
                resource.reload();
              }}
            />
          ))}
          <div className="row">
            {cursor && <button onClick={() => setCursor("")}>首页</button>}
            {data.next_cursor && <button onClick={() => setCursor(data.next_cursor!)}>下一页</button>}
          </div>
        </>
      )}
      {data && <h2>概率校准</h2>}
      <Calibration view={view} revision={calibrationRevision} ready={!!data}>
        {data && <>
          <small>
            {views[view]} · 当前页共 {data.items.length} 项判断，以下校准图仅统计本页。
            当前状态全部页面的 Brier 误差均值为 {data.grouped_brier_error ?? "未评分"}。
          </small>
          <CalibrationChart items={data.items} />
        </>}
      </Calibration>
    </section>
  );
}
