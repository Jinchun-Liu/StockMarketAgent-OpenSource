import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import assert from "node:assert/strict";
import { chromium } from "@playwright/test";
import { waterfall } from "../app/_workbench/Charts.fixture.ts";

const origin = "http://127.0.0.1:18306";
const server = spawn(
  process.execPath,
  ["node_modules/next/dist/bin/next", "start", "-H", "127.0.0.1", "-p", "18306"],
  { windowsHide: true, stdio: "ignore" },
);
const date = "2026-10-30T00:00:00Z";
const budget = {
  caps: { per_task_limit: "10" },
  utilization_ratio: "0.6",
  settled_units: "6",
  reserved_units: "0",
  limit_units: "10",
};
const session = {
  session_id: "demo",
  created_at: date,
  as_of: date,
  latest_report_version: 1,
  execution_status: "succeeded",
  model_mode: "offline_deterministic",
  data_authenticity: "synthetic_demo",
  completeness_status: "full",
  budget,
  request: {
    question: "利润增长，现金为什么减少？",
    depth: "standard",
    source_policy: "official_disclosures_only",
  },
};
const report = {
  ...session,
  version: 1,
  scope: "合并",
  sections_full: [],
  methods_ledger: [],
  calculations: [],
  charts_3m: [waterfall],
  summary_30s: {
    headline: "利润增长，现金净流量却减少",
    core_answer: "经营性应收项目的变化是主要原因。",
    counter_evidence_or_gap: "无法判断回款原因。",
    metrics: [
      {
        metric_id: "cash",
        label: "经营现金净流量",
        value: "-38",
        unit: "百万元",
        period: "2026Q1-Q3",
        direction: "down",
        evidence_ids: ["E1"],
      },
    ],
  },
};
function denseChart(kind) {
  const values = ["1", "2", "4", "5", "7", "10", "11", "13", "15", "32"];
  const points = values.map((value, i) => ({
    ...waterfall.points[1], chart_point_id: kind + i, value, unit: "%",
    label: "分组 " + (i + 1), period: kind === "line_bar" ? String(2017 + i) : "2026",
  }));
  return {
    ...waterfall, kind, chart_id: kind, points, unit: "%", sample_size: 100, takeaway: "分组数据核查",
    columns: [{ key: "value", label: "占比" }, { key: "probability", label: "预测概率" }],
    rows: points.map((p, i) => ({
      chart_point_id: p.chart_point_id, cells: { value: p.value, probability: String(i / 10) },
    })),
  };
}
const bootstrap = {
  actor_id: "alpha",
  display_name: "研究员",
  mode: session.model_mode,
  permissions: { enabled_plugin_ids: [] },
  budget,
  presets: ["看懂一家公司", "读最新财报", "查异常", "同行比较", "行业研究", "找反证", "复查旧判断"].map(
    (name) => ({ name, preset_id: name }),
  ),
  recent_unfinished: [],
};
const executablePath = [
  process.env.CHROMIUM_PATH,
  "C:/Program Files/Google/Chrome/Application/chrome.exe",
].find((x) => x && existsSync(x));
let browser;
try {
  for (let i = 0; i < 60; i++) {
    if (server.exitCode !== null) throw Error("Next server failed to start");
    if (
      await fetch(origin)
        .then((r) => r.ok)
        .catch(() => false)
    )
      break;
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
  browser = await chromium.launch({ headless: true, ...(executablePath ? { executablePath } : {}) });
  const page = await browser.newPage();
  page.setDefaultTimeout(6000);
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.route("**/api/v3/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/auth/status"))
      return route.fulfill({ json: { data: { auth_mode: "local_workbench", authenticated: true } } });
    const data = path.endsWith("bootstrap")
      ? bootstrap
      : path.endsWith("/demo")
        ? session
        : path.endsWith("/results/1")
          ? report
          : { items: [] };
    return route.fulfill({ json: { data }, status: path.includes("evidence/") ? 404 : 200 });
  });
  async function check() {
    const metrics = await page.evaluate(() => {
      const style = getComputedStyle(document.querySelector(".wb"));
      const luminance = (name) => {
        const raw = style.getPropertyValue("--" + name).trim();
        const hex = raw.length === 4 ? "#" + [...raw.slice(1)].map((x) => x + x).join("") : raw;
        return [1, 3, 5].reduce((sum, offset, i) => {
          const channel = parseInt(hex.slice(offset, offset + 2), 16) / 255;
          return (
            sum +
            [0.2126, 0.7152, 0.0722][i] *
              (channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4)
          );
        }, 0);
      };
      const ratios = ["paper", "surface", "tint"].flatMap((bg) =>
        ["ink", "muted", "blue", "green", "red"].map((color) => {
          const a = luminance(bg),
            b = luminance(color);
          return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
        }),
      );
      return {
        ratio: Math.min(...ratios),
        overflow: [
          document.documentElement,
          ...document.querySelectorAll(".wb-dialogue,.wb-results,.rr-reader,.cq"),
        ]
          .filter((el) => el.scrollWidth > el.clientWidth + 1)
          .map((el) => el.className),
      };
    });
    assert.deepEqual(metrics.overflow, []);
    assert.ok(metrics.ratio >= 4.5, "Contrast " + metrics.ratio);
  }
  for (const width of [390, 768, 1280, 1440, 320, 640]) {
    // 640 × 440 CSS pixels gives the reflow viewport of 1280 × 880 at 200%.
    await page.setViewportSize({ width, height: width === 640 ? 440 : 880 });
    await page.goto(origin + "/");
    await page.getByLabel("研究问题").waitFor();
    await check();
    const send = await page.locator(".cq-send").boundingBox();
    if (width <= 768) assert.ok(send.height >= 44 && send.width >= 44);
    if (width === 390 || width === 1280) await page.screenshot({ path: ".next/home-" + width + ".png" });
    await page.evaluate(() => location.assign("#study/demo"));
    if (width <= 940) await page.getByRole("button", { name: "研究结果", exact: true }).click();
    const metric = page.locator(".rr-metrics button").first();
    await metric.waitFor();
    for (let i = 0; i < 2; i++) {
      await check();
      await metric.focus();
      await page.keyboard.press("Enter");
      const drawer = page.getByRole("dialog", { name: "核查侧栏" });
      await drawer.waitFor();
      const box = await drawer.boundingBox();
      if (width <= 390) assert.equal(Math.round(box.width), width);
      await page.keyboard.press("Escape");
      await drawer.waitFor({ state: "hidden" });
      assert.ok(await metric.evaluate((el) => el === document.activeElement));
      await page.locator(".wb-account button").click();
    }
    assert.equal(await page.locator(".rr-reader table").count(), 1);
    if (width === 390 || width === 1280) await page.screenshot({ path: ".next/study-" + width + ".png" });
    console.log(width, "px · both themes · overflow / contrast / keyboard / evidence / table OK");
  }
  await page.setViewportSize({ width: 390, height: 880 });
  for (const kinds of [["line_bar", "stacked_bar", "calibration"], ["horizontal_peer", "event_timeline", "waterfall"]]) {
    report.charts_3m = kinds.map(kind => kind === "waterfall" ? waterfall : denseChart(kind));
    await page.goto(origin + "/");
    await page.getByLabel("研究问题").waitFor();
    await page.evaluate(() => location.assign("#study/demo"));
    await page.getByRole("button", { name: "研究结果", exact: true }).click();
    for (const kind of kinds) {
      const figure = page.locator('figure[data-chart="' + kind + '"]');
      await figure.waitFor();
      const pointCount = report.charts_3m.find(c => c.kind === kind).points.length;
      assert.ok(await figure.getByRole("button").count() >= pointCount, kind + " requires an accessible control for every point");
      await figure.locator("summary").click();
      const undersized = await figure.locator('button:visible,[role="button"]:visible,summary:visible').evaluateAll(nodes =>
        nodes.filter(node => {
          const rect = node.getBoundingClientRect();
          return rect.width < 44 || rect.height < 44;
        }).map(node => {
          const {width, height} = node.getBoundingClientRect();
          return [node.getAttribute("aria-label") || node.textContent, width, height, getComputedStyle(node).minHeight];
        }),
      );
      assert.deepEqual(undersized, [], kind + " contains targets smaller than 44×44 CSS pixels");
      await figure.locator("summary").click();
    }
    await check();
  }
  console.log("390 px · all six charts · 44×44 targets and equivalent tables OK");
  // Exercise the actual lazy-loaded engines in the production bundle.
  const finance = {schema_version:"3.1", session_id:"demo", version:1, as_of:date,
    data_authenticity:"synthetic_demo", status:"ready", gaps:[], sources:[], stats:[],
    columns:[], tables:[], has_more:false, next_cursor:null, market:null};
  const series = {schema_version:"3.1", panel_id:"income", metric_id:"revenue", subject_ref:"demo",
    role:"value", label:"合成营收", unit:"元", window:"fy", plot:"bar",
    points:["0.00","25.30","47.80"].map((value,i)=>({schema_version:"3.0", value, label:"营收",
      unit:"元", period:String(2023+i), chart_point_id:"revenue-"+i, evidence_ids:["E1"],
      calculation_id:"calc-"+i, known_at:date, is_missing:false, is_corrected:false, incomparable_reason:null}))};
  const measures = ["open", "high", "low", "close", "volume"];
  const matrix = measures.map(label => ({
    ...series, panel_id:"lab_correlation", metric_id:label, label, unit:"r", plot:"heatmap", window:"sample",
    points:measures.map(period=>({...series.points[0], period, series:label, label:period, unit:"r",
      chart_point_id:label+"-"+period, value:label===period ? "1" : "0.5"})),
  }));
  const overview = ["百万USD","%","%","pp"].map((unit,i)=>({
    ...series, panel_id:i<2 ? "overview_scale" : "overview_profitability", unit,
    plot:i===0 ? "bar" : "line", metric_id:i<2 ? "revenue" : "gross_margin",
    label:i<2 ? "合成营收" : "合成毛利率", role:["value","yoy","value","delta_pp"][i],
    points:series.points.map(p=>({...p, unit, chart_point_id:i+"-"+p.chart_point_id})),
  }));
  const quality = ["XNAS:DEMO","XNAS:TEST"].flatMap(subject_ref=>["%","pp"].map((unit,i)=>({
    ...series, subject_ref, panel_id:"peer_quality", metric_id:"quality-"+i, unit,
    label:i ? "毛利率稳定性" : "盈利现金转化率",
    points:series.points.map(p=>({...p, unit, period:"FY"+p.period, chart_point_id:subject_ref+i+p.chart_point_id})),
  })));
  await page.route("**/analyses?**", route => {
    const view = new URL(route.request().url()).searchParams.get("view");
    const market = view === "market" ? {schema_version:"3.1",subject_ref:"demo",source_id:"synthetic-market",
      timezone:"Asia/Shanghai",currency:"CNY",interval:"day",adjustment:"raw",adjustment_version:"1",
      bars:[20,21,22].map(day=>({day:"2026-10-"+day,open:"10.00",high:"11.00",low:"9.00",close:"10.20",
        volume:"1000",known_at:date,calculation_id:"bar-"+day,evidence_ids:["E1"],event_ids:[],incomplete:false}))} : null;
    const panels = {overview, peers:quality, lab:matrix, market:[]};
    return route.fulfill({json:{data:{...finance,view,market,series:panels[view] ?? [series]}}});
  });
  for (const width of [390,1280]) {
    await page.setViewportSize({width,height:880});
    for (const label of ["财务分析","量价图表"]) {
      if (width < 941) await page.getByRole("button",{name:"打开导航"}).click();
      await page.getByRole("button",{name:label,exact:true}).click();
      const market = label === "量价图表";
      const plot = page.locator(".fa-snapshot figure[data-chart]").first();
      await plot.locator(market ? "canvas" : "svg path").first().waitFor({state:"attached"});
      if (market) await plot.getByRole("link",{name:/TradingView/}).waitFor();
      await plot.locator("summary").click();
      await plot.locator("table").first().waitFor();
      await check();
      await page.locator(".wb-account button").click();
      await check();
      await page.screenshot({path:".next/finance-" + width + "-" + (market ? "market" : "fy") + ".png"});
      console.log(width,label,"· live engine / table / both themes OK");
    }
  }
  for (const width of [390,1280]) {
    await page.setViewportSize({width,height:880});
    for (const [label, count] of [["总览看板",2],["同行估值",1],["数据实验室",1]]) {
      if (width < 941) await page.getByRole("button",{name:"打开导航"}).click();
      await page.getByRole("button",{name:label,exact:true}).click();
      const charts = page.locator(".fa-snapshot figure[data-chart] svg");
      await charts.nth(count-1).locator("path").first().waitFor({state:"attached"});
      assert.equal(await charts.count(),count);
      if (label==="同行估值") await charts.getByText("DEMO · FY2025",{exact:true}).waitFor();
      if (label==="数据实验室") assert.equal(await charts.getByText(/^(1\.00|0\.50)$/).count(),25);
      await check();
      console.log(width,label,"· rendered financial panels OK");
    }
  }
  assert.deepEqual(errors, []);
} finally {
  await browser?.close();
  server.kill();
}
