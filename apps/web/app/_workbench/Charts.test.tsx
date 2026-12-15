import { fireEvent, render, screen, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { Chart, CalibrationChart } from "./Charts";
import { waterfall } from "./Charts.fixture";
import type { Schema } from "./shared";

it("shows waterfall steps, explicit residual, net change and original source bindings", () => {
  const onSelect = vi.fn();
  const onChangeSelect = vi.fn();
  render(<Chart chart={{ ...waterfall, residual_delta: "1", points: waterfall.points.map((p, i) =>
    i === 6 ? { ...p, value: "73" } : p) }} onSelect={onSelect} onChangeSelect={onChangeSelect} />);
  fireEvent.click(screen.getByRole("button", { name: /经营性应收项目.*-55/ }));
  expect(onSelect.mock.calls[0]?.[0].chart_point_id).toBe("p2");
  fireEvent.click(screen.getByText(/查看数据表/));
  const table = within(screen.getByRole("table"));
  expect(table.getByText("调节残差")).toBeTruthy();
  expect(table.getByText("-55")).toBeTruthy();
  fireEvent.click(table.getByText("-37"));
  expect(onSelect).toHaveBeenCalledTimes(1);
  expect(onChangeSelect.mock.calls[0]?.[0]).toMatchObject({ value: "-37", evidence_ids: ["E06", "E05"] });
});

it("routes both net-change affordances through their own operands, without selecting the ending point", () => {
  const onSelect = vi.fn(), onChangeSelect = vi.fn();
  render(<Chart chart={waterfall} onSelect={onSelect} onChangeSelect={onChangeSelect} />);
  fireEvent.click(screen.getByRole("button", { name: /净变化.*-38/ }));
  fireEvent.click(screen.getByText(/查看数据表/));
  fireEvent.click(within(screen.getByRole("table")).getByText("-38"));
  expect(onSelect).not.toHaveBeenCalled();
  expect(onChangeSelect).toHaveBeenCalledTimes(2);
  for (const [change] of onChangeSelect.mock.calls) {
    expect(change).toEqual({
      start: waterfall.points[0], end: waterfall.points[6], value: "-38",
      evidence_ids: ["E06", "E05"], unit: "百万元",
    });
  }
});

it.each(["horizontal_peer", "stacked_bar", "line_bar", "event_timeline", "calibration"] as const)(
  "%s preserves chart metadata, correction flags and point navigation in its table", kind => {
    const points = waterfall.points.slice(0, 3).map((p, i) => ({
      ...p, label: "项目" + i, period: "2026", value: String(i * 10), unit: "%",
      known_at: "2026-10-29T00:00:00Z", is_corrected: i === 2,
      incomparable_reason: kind === "horizontal_peer" && i === 1 ? "财年不一致" : null,
    }));
    const chart = { ...waterfall, kind, points, unit: "%", sample_size: 60,
      columns: [...waterfall.columns, { schema_version: "3.0" as const, key: "probability", label: "预测" }],
      rows: points.map(p => ({ schema_version: p.schema_version, chart_point_id: p.chart_point_id,
        cells: { value: p.value, probability: "0.2" } })) };
    const onSelect = vi.fn();
    const { container } = render(<Chart chart={chart} onSelect={onSelect} />);
    expect(container.querySelector("svg")).toBeTruthy();
    if (kind === "line_bar" || kind === "stacked_bar" || kind === "calibration") {
      const svg = within(screen.getByRole("group", { name: /各项占比|按期间排列|校准曲线/ }));
      fireEvent.keyDown(svg.getByRole("button", { name: /项目0.*0.0.*%/ }), { key: "Enter" });
      expect(onSelect.mock.calls[0]?.[0].value).toBe("0");
    }
    fireEvent.click(screen.getByText(/查看数据表/));
    const table = within(screen.getByRole("table"));
    expect(table.getByText(/已更正/)).toBeTruthy();
    expect(table.getByText("0.0")).toBeTruthy();
    if (kind === "horizontal_peer") expect(table.getByText(/不可比.*财年不一致/)).toBeTruthy();
    fireEvent.click(table.getByText("项目2"));
    expect(onSelect.mock.calls.at(-1)?.[0].chart_point_id).toBe("p2");
  });

it("leaves a missing trend observation disconnected and suppresses small-sample bands", () => {
  const points = waterfall.points.slice(0, 4).map((p, i) =>
    i === 1 ? { ...p, value: null, is_missing: true } : i === 3 ? { ...p, label: "历史分位" } : p);
  const { container } = render(<Chart chart={{ ...waterfall, kind: "line_bar", market_structure: true,
    sample_size: 40, suppress_historical_band: true, points }} onSelect={vi.fn()} />);
  expect(container.textContent).not.toContain("历史分位");
  expect(container.querySelectorAll("svg > g > path")).toHaveLength(0);
  expect(within(screen.getByRole("group", { name: /按期间排列/ })).getByRole("button", { name: /合并净利润.*缺失/ })).toBeTruthy();
});

it("scores the latest binary ruling only, leaving inapplicable judgments out of Brier", () => {
  const review = (ruling: string) => ({ ruling, brier_error: "0.1225", reviewed_at: "2027-03-31T08:00:00Z" });
  const items = [
    { prior_probability: "0.65", reviews: [review("unsatisfied"), review("satisfied")] },
    { prior_probability: "0.15", reviews: [review("not_applicable")] },
    { prior_probability: null, reviews: [review("satisfied")] },
  ] as Schema["HypothesisCardV3"][];
  render(<CalibrationChart items={items} />);
  expect(screen.getByText(/成熟样本 1 \/ 2.*50.0%/)).toBeTruthy();
  fireEvent.click(screen.getByText("查看校准分组表"));
  const table = within(screen.getByRole("table"));
  expect(table.getByText("[60%, 80%)")).toBeTruthy();
  expect(table.getByText("0.1225")).toBeTruthy();
});
