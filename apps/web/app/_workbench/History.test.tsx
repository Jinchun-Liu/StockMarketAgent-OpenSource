import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { History } from "./History";

const request = { question: "利润为何增长？", source_policy: "attachments_only", material_refs: ["m1"] };
const session = {
  session_id: "s1", request, execution_status: "succeeded", completeness_status: "partial",
  data_authenticity: "synthetic_demo", model_mode: "offline_deterministic",
  latest_report_version: 2, hypothesis_count: 1, expires_at: "2026-11-10T00:00:00Z",
};
const reply = (data: unknown) => Response.json({ data });

function mount() {
  const onOpen = vi.fn();
  const onCopy = vi.fn();
  const fetcher = vi.fn<typeof fetch>().mockResolvedValueOnce(reply({ items: [session] }));
  vi.stubGlobal("fetch", fetcher);
  render(<History onOpen={onOpen} onCopy={onCopy} />);
  return { fetcher, onOpen, onCopy };
}

it("opens or copies a session without resubmitting it", async () => {
  const { fetcher, onOpen, onCopy } = mount();
  fireEvent.click(await screen.findByText(request.question));
  expect(onOpen).toHaveBeenCalledWith("s1");
  expect(screen.getByText("部分可用")).toBeTruthy();
  expect(screen.getByText("合成示例")).toBeTruthy();
  expect(screen.getByText(/2 个版本.*到期/)).toBeTruthy();
  fireEvent.click(screen.getByText("复制为新任务"));
  expect(onCopy).toHaveBeenCalledWith(request);
  expect(fetcher).toHaveBeenCalledTimes(1);
});

it.each([
  ["只删会话（保留已保存的判断卡）", false],
  ["一并删除会话与关联判断", true],
] as const)("waits for the explicit choice %s", async (label, cascade) => {
  const { fetcher } = mount();
  fetcher.mockResolvedValueOnce(reply({
    session_id: "s1", linked_hypotheses: [{ hypothesis_id: "h1", proposition: "比率达到 90%" }],
    choices: ["session_only", "session_and_hypotheses"],
  })).mockResolvedValueOnce(reply({
    retained_hypothesis_ids: cascade ? [] : ["h1"], deleted_hypothesis_ids: cascade ? ["h1"] : [],
  })).mockResolvedValueOnce(reply({ items: [] }));
  fireEvent.click(await screen.findByText("删除"));
  expect(await screen.findByText("比率达到 90%")).toBeTruthy();
  expect(fetcher.mock.calls[1]?.[0]).toBe("/api/v3/research-sessions/s1/deletion-preview");
  const button = screen.getByRole("button", { name: "确认删除" });
  expect(button.hasAttribute("disabled")).toBe(true);
  fireEvent.click(screen.getByLabelText(label));
  fireEvent.click(button);
  await waitFor(() => expect(screen.queryByText(request.question)).toBeNull());
  const call = fetcher.mock.calls[2];
  expect(call?.[0]).toBe(`/api/v3/research-sessions/s1?delete_hypotheses=${cascade}`);
  expect(call?.[1]?.method).toBe("DELETE");
  expect(new Headers(call?.[1]?.headers).get("Idempotency-Key")).toBeTruthy();
  expect(await screen.findByText(/会话已删除/)).toBeTruthy();
  expect(localStorage.getItem("sma:v3:deleted")).toBe(session.session_id);
});

it.each([false, true])("P2-10 requires an explicit choice for hidden linked judgments (cascade %s)", async (cascade) => {
  const { fetcher } = mount();
  fetcher.mockResolvedValueOnce(Response.json({ data: {
    session_id: "s1", linked_hypotheses: [], choices: ["session_only", "session_and_hypotheses"],
  } }, { headers: { "X-V3-Linked-Hypothesis-Count": "3" } }))
    .mockResolvedValueOnce(reply({ retained_hypothesis_ids: [], deleted_hypothesis_ids: [] }))
    .mockResolvedValueOnce(reply({ items: [] }));
  fireEvent.click(await screen.findByText("删除"));
  const confirm = await screen.findByRole("button", { name: "确认删除" });
  expect(confirm).toBeDisabled();
  expect(screen.getAllByRole("radio")).toHaveLength(2);
  expect(screen.getByText("已保存的判断 · 3 条")).toBeInTheDocument();
  const both = screen.getByLabelText("一并删除关联的 3 条已保存判断（当前历史插件停用已隐藏详情）");
  fireEvent.click(cascade ? both : screen.getByLabelText(/只删会话/));
  fireEvent.click(confirm);
  await screen.findByText(/会话已删除/);
  expect(fetcher.mock.calls[2]?.[0]).toBe(`/api/v3/research-sessions/s1?delete_hypotheses=${cascade}`);
});

it("does not offer a cascade when the preview reports no linked judgments", async () => {
  const { fetcher } = mount();
  fetcher.mockResolvedValueOnce(Response.json({ data: {
    session_id: "s1", linked_hypotheses: [], choices: ["session_only", "session_and_hypotheses"],
  } }, { headers: { "X-V3-Linked-Hypothesis-Count": "0" } }));
  fireEvent.click(await screen.findByText("删除"));
  expect(await screen.findByRole("button", { name: "确认删除" })).toBeEnabled();
  expect(screen.queryByRole("radio")).toBeNull();
});
