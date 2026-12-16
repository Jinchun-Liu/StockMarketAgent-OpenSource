import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { Calibration } from "./Calibration";
import { Tracking } from "./Tracking";
import { calibrationAccept } from "./financeTypes";
import type { PlotProps } from "./plots/model";

vi.mock("./plots", () => ({
  FinancePlots: ({page, onPoint}: PlotProps) => {
    const point = page.series[0]!.points[0]!;
    return <button onClick={() => onPoint(point)}>校准 Brier {point.value}</button>;
  },
}));

vi.mock("./ui", async importOriginal => ({
  ...await importOriginal<typeof import("./ui")>(),
  Select: ({value, onChange}: {value: string; onChange: (value: string) => void}) =>
    <select aria-label="校准数据范围" value={value} onChange={event => onChange(event.target.value)}>
      <option>synthetic_demo</option><option>dev_only_unverified</option>
    </select>,
}));

const time = "2026-12-01T00:00:00Z";
const reply = (data: unknown) => Response.json({ data });
const snapshot = {
  schema_version: "3.1", view: "calibration", as_of: time, data_authenticity: "synthetic_demo",
  session_id: null, version: null, material_id: null, lab_binding_id: null, status: "ready", gaps: [],
  series: [{ points: [{ value: "0.0900", evidence_ids: ["review-1"] }] }],
  sources: [{ evidence_id: "review-1", title: "裁决依据", known_at: time, retrieved_at: time }],
};

it("drops the evidence drawer and previous sample immediately on revision changes", async () => {
  const fetcher = vi.fn().mockResolvedValueOnce(reply(snapshot)).mockResolvedValueOnce(
    reply({...snapshot, series: [{points: [{value:"0.1600", evidence_ids:["review-1"]}]}]}),
  );
  vi.stubGlobal("fetch", fetcher);
  const {rerender} = render(<Calibration view="verified" revision={0}>旧版</Calibration>);
  fireEvent.click(await screen.findByText("校准 Brier 0.0900"));
  expect(await screen.findByText("裁决依据")).toBeVisible();
  rerender(<Calibration view="verified" revision={1}>旧版</Calibration>);
  expect(screen.queryByText("校准 Brier 0.0900")).toBeNull();
  expect(await screen.findByText("校准 Brier 0.1600")).toBeVisible();
  expect(screen.queryByText("复盘依据")).toBeNull();
  expect(fetcher).toHaveBeenCalledTimes(2);
});

it.each(["重新核验", "核验后回读失败", "删除", "错误归因"])("refreshes the same verified cohort after %s", async action => {
  const card = {
    hypothesis_id: "h", status: "verified", proposition: "利润核验", ruling_sources: ["annual"],
    evidence_ids: [], reviews: [{review_id: "review-1", ruling: "satisfied", reviewed_at: time, post_mortem: {}}],
  };
  let changed = false;
  const reads: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (path: string, init: RequestInit) => {
    const params = new URL(path, "https://test.invalid").searchParams;
    if (init.method === "POST" || init.method === "DELETE") {
      changed = true;
      return reply({});
    }
    if (path.endsWith("/hypotheses/h")) {
      return action === "核验后回读失败" ? new Response(null, {status: 503}) : reply(card);
    }
    if (new Headers(init.headers).get("Accept") === calibrationAccept) {
      const cohort = params.get("cohort");
      reads.push(params.get("view") + "/" + cohort);
      return reply({...snapshot, data_authenticity: cohort, series: [{points: [{
        value: changed ? "0.0000" : cohort === "synthetic_demo" ? "0.0900" : "0.2400", evidence_ids: [],
      }]}]});
    }
    return reply({items: params.get("view") === "verified" && !(changed && action === "删除") ? [card] : []});
  }));
  render(<Tracking/>);
  fireEvent.click(screen.getByText("已核验"));
  await screen.findByText("校准 Brier 0.0900");
  fireEvent.change(screen.getByLabelText("校准数据范围"), {target: {value: "dev_only_unverified"}});
  await screen.findByText("校准 Brier 0.2400");
  if (action === "删除") {
    fireEvent.click(screen.getByText("删除判断"));
    fireEvent.click(screen.getByText("确认删除"));
  } else if (action === "重新核验" || action === "核验后回读失败") {
    fireEvent.click(screen.getByText("立即核验"));
  } else {
    fireEvent.change(screen.getByLabelText("错误归因"), {target: {value: "scope_misread"}});
  }
  expect(await screen.findByText("校准 Brier 0.0000")).toBeVisible();
  expect(screen.queryByText("校准 Brier 0.2400")).toBeNull();
  expect(reads.slice(-2)).toEqual(["verified/dev_only_unverified", "verified/dev_only_unverified"]);
});

it.each(["material_id", "lab_binding_id"])("rejects calibration with a populated %s", async field => {
  vi.stubGlobal("fetch", vi.fn(async () => reply({...snapshot, [field]: "unrelated"})));
  render(<Calibration view="verified">旧版</Calibration>);
  expect(await screen.findByRole("alert")).toHaveTextContent("不一致");
  expect(screen.queryByText(/校准 Brier/)).toBeNull();
});

it("displays the unavailable reason without mounting plots or falling back to legacy counts", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => reply({...snapshot, status: "unavailable", gaps: ["无成熟样本"]})));
  render(<Calibration view="verified">旧版</Calibration>);
  expect(await screen.findByText("无成熟样本")).toBeVisible();
  expect(screen.queryByText(/校准 Brier|旧版/)).toBeNull();
});
