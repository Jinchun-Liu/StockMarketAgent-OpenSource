import { randomId } from "@/lib/random-id";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import type { components } from "@/lib/api/openapi.generated";
import { sessionExpired, watchAccess, watchVisibility } from "./access";

export type Schema = components["schemas"];
export type Session = Schema["ResearchSessionViewV3"];
export type Bootstrap = Schema["WorkbenchBootstrapV3"];
export const sessions = "/research-sessions";
export const stamp = (iso: string) =>
  new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    dateStyle: "medium",
    timeStyle: "short",
    hour12: false,
  }).format(new Date(iso));
export const message = (e: unknown) => (e instanceof Error ? e.message : "请求失败，请稍后重试");

let identity = new AbortController();
export function invalidate() {
  identity.abort();
  identity = new AbortController();
}
export class ApiError extends Error {
  constructor(
    public status: number,
    detail?: string,
  ) {
    super(
      (
        {
          401: "登录已失效，请重新登录",
          403: "当前权限不足，请检查资料授权",
          404: "记录已删除、过期或不可访问",
          409: "内容有变化，请刷新后重试",
          413: "文件超出大小限制",
          429: "额度不足或请求频繁，请检查预算",
        } as Record<number, string>
      )[status] ??
        detail ??
        "服务暂不可用，请稍后重试",
    );
  }
}
export type SyntheticReplay = "pending" | "annual_standard" | "annual_corrected" | "negative_profit";
async function request<T>(
  path: string,
  method = "GET",
  body?: unknown,
  key?: string,
  option?: SyntheticReplay | { adminKey: string },
  accept = "application/json",
  cancel?: AbortSignal,
): Promise<{ data: T; headers: Headers }> {
  const signal = cancel ? AbortSignal.any([identity.signal, cancel]) : identity.signal;
  let response: Response;
  try {
    response = await fetch("/api/v3" + path, {
      method,
      credentials: "same-origin",
      cache: "no-store",
      redirect: "error",
      signal,
      headers: {
        Accept: accept,
        ...(path === "/auth/admin/keys" && typeof option === "object" ? { "X-V3-Admin-Key": option.adminKey } : {}),
        ...(typeof option === "string" ? { "X-V3-Synthetic-Replay": option } : {}),
        ...(method === "GET" ? {} : { "Idempotency-Key": key ?? randomId() }),
        ...(body === undefined ? {} : { "Content-Type": "application/json" }),
      },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    });
  } catch {
    signal.throwIfAborted();
    throw new Error("连接中断，请检查网络后重试");
  }
  const payload = await response.json().catch(() => null);
  signal.throwIfAborted();
  if (!response.ok) {
    if (response.status === 401 && path !== "/auth/login" && path !== "/auth/admin/keys") sessionExpired();
    const detail = !path.startsWith("/auth/") && typeof payload?.detail === "string" ? payload.detail : undefined;
    throw new ApiError(response.status, detail);
  }
  if (!payload || typeof payload !== "object" || !("data" in payload))
    throw new Error("服务返回的数据不完整，请重试");
  // Strip restricted fields before a redacted response can enter React state,
  // even when an older service still populates one of the optional fields.
  if (payload.data?.redacted === true && path.includes("/evidence/")) {
    payload.data = {
      ...payload.data,
      excerpt: null,
      table_preview: null,
      calculation_trace: null,
      revision_chain: [],
    };
  }
  return { data: payload.data, headers: response.headers };
}
export async function api<T>(...args: Parameters<typeof request>): Promise<T> {
  return (await request<T>(...args)).data;
}
export function useResource<T>(path: string | null, reauthorize = false, accept = "application/json") {
  const [epoch, setEpoch] = useState(0);
  const [revision, setRevision] = useState(0);
  const [result, setResult] = useState<{
    path: string; epoch: number; revision: number; data?: T; headers?: Headers; error?: string; status?: number | undefined;
  }>();
  useEffect(() => {
    if (!path) return;
    let generation = 0;
    let removed = false;
    const read = () => {
      if (removed) return;
      const token = ++generation;
      request<T>(path, "GET", undefined, undefined, undefined, accept).then(
        ({ data, headers }) => {
          if (token === generation) setResult({ path, epoch, revision, data, headers });
        },
        (err) => {
          if (token !== generation) return;
          const status = err instanceof ApiError ? err.status : undefined;
          const failure = { path, epoch, revision, error: message(err), status };
          // Only an explicit background refresh may keep the same owner's
          // mounted form during a transient failure. Access denials clear it.
          setResult((old) => {
            if (status !== undefined && [401, 403, 404, 410].includes(status)) return failure;
            if (old?.path === path && old.epoch === epoch && old.revision !== revision)
              return { ...old, ...failure };
            return failure;
          });
        },
      );
    };
    read();
    const stopChecking = reauthorize && watchVisibility(read);
    const stopWatching =
      reauthorize &&
      watchAccess((change) => {
        if (change.kind === "deleted" && !path.startsWith(sessions + "/" + change.sessionId + "/")) return;
        generation++;
        removed = change.kind !== "rights";
        setResult(
          removed
            ? { path, epoch, revision, error: message(new ApiError(change.kind === "deleted" ? 404 : 401)) }
            : undefined,
        );
        if (!removed) read();
      });
    return () => {
      generation++;
      if (stopChecking) stopChecking();
      if (stopWatching) stopWatching();
    };
  }, [path, epoch, revision, reauthorize, accept]);
  const current = result?.path === path && result.epoch === epoch ? result : undefined;
  const reload = useCallback(() => setEpoch((n) => n + 1), []);
  const refresh = useCallback(() => setRevision((n) => n + 1), []);
  return {
    data: current?.data, headers: current?.headers, error: current?.error, status: current?.status,
    refreshing: !!current && current.revision !== revision, reload, refresh,
  };
}
export function Pending({ resource }: { resource: { error: string | undefined; reload: () => void } }) {
  return resource.error ? (
    <p role="alert">
      {resource.error} <button onClick={resource.reload}>重试</button>
    </p>
  ) : (
    <p role="status">正在读取…</p>
  );
}
export function Dialog({
  title,
  onClose,
  children,
}: {
  title: string;
  onClose: () => void;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const el = ref.current!;
    el.showModal();
    return () => el.close();
  }, []);
  return (
    <dialog
      ref={ref}
      aria-label={title}
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
    >
      <div className="row wb-between">
        <h2>{title}</h2>
        <button className="quiet" aria-label="关闭" onClick={onClose}>
          ✕
        </button>
      </div>
      {children}
    </dialog>
  );
}
export const execution = {
  queued: "排队中",
  running: "研究中",
  paused: "已暂停",
  succeeded: "已完成",
  cancelled: "已取消",
  failed: "执行失败",
};
export function Badges({ session: s }: { session: Session }) {
  return (
    <div className="row wb-badges">
      <span>{execution[s.execution_status]}</span>
      <span>
        {
          { pending: "待评估", full: "完整", partial: "部分可用", insufficient_evidence: "资料不足" }[
            s.completeness_status
          ]
        }
      </span>
      <span>{s.model_mode === "live_astra" ? "GPT-6.3 Astra" : "离线确定性演示"}</span>
      <span>
        {
          { licensed_real: "正式授权", synthetic_demo: "合成示例", dev_only_unverified: "DEV_ONLY" }[
            s.data_authenticity
          ]
        }
      </span>
    </div>
  );
}
