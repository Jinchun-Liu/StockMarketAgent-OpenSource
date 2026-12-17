import { act, renderHook, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { announce } from "./access";
import type { Report } from "./financeTypes";
import { MAX_PAGES, useFullAnalysis } from "./useFullAnalysis";

const report = {session_id:"a/b", version:2, as_of:"2026-12-01T00:00:00Z", data_authenticity:"synthetic_demo"} as Report;
const query = {view:"market", window:"day"} as const;
function page(days: string[], next_cursor: string | null = null) {
  const series = {panel_id:"risk", subject_ref:"XNAS:TEST", metric_id:"drawdown", unit:"%", window:"day",
    plot:"area", role:"value", points: days.map(period => ({period, value:"0.00"}))};
  return {...report, schema_version:"3.1", view:"market", status:"ready", gaps:[], next_cursor, has_more:!!next_cursor,
    market:{interval:"day", bars:days.map(day => ({day}))}, sources: days.map(evidence_id => ({evidence_id})),
    series:[series, {...series, role:"summary"}, {...series, plot:"line"}, {...series, unit:"pp"}]};
}
const reply = (data: unknown) => Response.json({data});

it("loads every cursor in sequence, sorting time keys and preserving distinct roles, units and plots", async () => {
  const fetcher = vi.fn(async (path:string) => path.includes("cursor=") ?
    reply(page(["2026-01-02","2026-01-03"])) : reply(page(["2026-01-02","2026-01-01"],"a+/=")));
  vi.stubGlobal("fetch",fetcher);
  const {result} = renderHook(() => useFullAnalysis(report, {...query}));
  await waitFor(() => expect(result.current.data).toBeDefined());
  expect(fetcher.mock.calls.map(args => args[0])).toEqual([
    "/api/v3/research-sessions/a%2Fb/results/2/analyses?view=market&window=day",
    "/api/v3/research-sessions/a%2Fb/results/2/analyses?view=market&window=day&cursor=a%2B%2F%3D",
  ]);
  const data = result.current.data;
  const dates = ["2026-01-01","2026-01-02","2026-01-03"];
  expect(data?.market?.bars.map(b => b.day)).toEqual(dates);
  expect(data?.series).toHaveLength(4);
  for (const s of data?.series ?? []) expect(s.points.map(p => p.period)).toEqual(dates);
  expect(data?.sources).toHaveLength(3);
  expect(data?.next_cursor).toBeNull();
});

it.each(["cycle","limit","version","denied"])("rejects partial history on %s", async reason => {
  let count = 0;
  vi.stubGlobal("fetch",vi.fn(async () => {
    count++;
    if (count === 2 && reason === "version") return reply({...page([]),version:3});
    if (count === 2 && reason === "denied") return new Response(null,{status:403});
    return reply(page(["2026-01-01"], reason === "cycle" ? "same" : String(count)));
  }));
  const {result} = renderHook(() => useFullAnalysis(report,query));
  await waitFor(() => expect(result.current.error).toBeTruthy());
  expect(result.current.data).toBeUndefined();
  expect(count).toBe(reason === "limit" ? MAX_PAGES : 2);
  if (reason === "denied") expect(result.current.status).toBe(403);
});

it("cancels stale requests on version, rights, disable and unmount", () => {
  const signals: AbortSignal[] = [];
  vi.stubGlobal("fetch",vi.fn((_:string, init:RequestInit) => {
    if (init.signal) signals.push(init.signal);
    return new Promise<Response>(() => {});
  }));
  const {rerender, unmount} = renderHook(({version, enabled}) =>
    useFullAnalysis({...report, version}, query, enabled), {initialProps:{version:2, enabled:false}});
  expect(signals).toHaveLength(0);
  rerender({version:2, enabled:true});
  rerender({version:3, enabled:true});
  act(() => announce({kind:"rights"}));
  rerender({version:3, enabled:false});
  rerender({version:3, enabled:true});
  unmount();
  expect(signals.map(s => s.aborted)).toEqual([true,true,true,true]);
});

it("retains 1,260 daily bars across fourteen pages and distinct observations on the same date", async () => {
  const days = Array.from({length:1260}, (_, i) => new Date(Date.UTC(2021,0,1+i)).toISOString().slice(0,10));
  const fetcher = vi.fn(async (path:string) => {
    const offset = Number(new URL(path,"https://example.org").searchParams.get("cursor"));
    const next = offset + 96;
    const data = page(days.slice(offset,next), next < days.length ? String(next) : null);
    const split = ["A","B"].map(series => ({series,period:days[0],value:"1"}));
    return reply({...data, series:[...data.series,{...data.series[0],metric_id:"components",points:split}]});
  });
  vi.stubGlobal("fetch",fetcher);
  const {result} = renderHook(() => useFullAnalysis(report,query));
  await waitFor(() => expect(result.current.data).toBeDefined());
  expect(fetcher).toHaveBeenCalledTimes(14);
  const data = result.current.data;
  expect(data?.market?.bars.map(bar => bar.day)).toEqual(days);
  expect(data?.series[0]?.points).toHaveLength(1260);
  expect(data?.series.at(-1)?.points.map(p => p.series)).toEqual(["A","B"]);
  expect(data?.sources).toHaveLength(1260);
});

it("never restores disabled data before reauthorization", async () => {
  let authorized = true;
  vi.stubGlobal("fetch",vi.fn(async () => authorized ? reply(page(["2026-01-01"])) : new Response(null,{status:403})));
  const {result,rerender} = renderHook((enabled:boolean) => useFullAnalysis(report,query,enabled), {initialProps:true});
  await waitFor(() => expect(result.current.data).toBeDefined());
  rerender(false);
  authorized = false;
  act(() => announce({kind:"rights"}));
  rerender(true);
  expect(result.current.data).toBeUndefined();
  await waitFor(() => expect(result.current.status).toBe(403));
});
