import { randomId } from "@/lib/random-id";
import type { Options, Request } from "./ComposerModel";

const DRAFT_PREFIX = "sma:v3:draft:";
const PENDING_PREFIX = "sma:v3:pending:";
const TTL = 24 * 60 * 60 * 1000;
export type Draft = {
  text: string;
  voicePending: boolean;
  options?: Options;
  chosen?: string[] | null;
  subjects?: NonNullable<Request["subjects"]>;
  budget_limit_units?: string;
  as_of?: string | null;
  template_id?: string | null;
  materials?: { id: string; temporary: boolean }[];
};
type Pending = { idempotencyKey: string; createdAt: number };
type PendingMap = Record<string, Pending>;

function fresh(timestamp: number) {
  const now = Date.now();
  return Number.isFinite(timestamp) && timestamp <= now && timestamp + TTL > now;
}

function read(key: string) {
  try {
    return JSON.parse(localStorage.getItem(key) ?? "null");
  } catch {
    /* Storage can be unavailable, or contain pre-expiry plain text. */
  }
}

function readPending(name: string): PendingMap {
  const data = read(name);
  // Upgrade unresolved requests from the original single-slot format.
  const records: PendingMap = typeof data?.canonicalRequestHash === "string"
    ? { [data.canonicalRequestHash]: { idempotencyKey: data.idempotencyKey, createdAt: data.createdAt } }
    : data ?? {};
  return Object.fromEntries(Object.entries(records).filter(([digest, entry]) =>
    /^[0-9a-f]{64}$/.test(digest) && typeof entry?.idempotencyKey === "string" && fresh(entry.createdAt)));
}

function savePending(name: string, records: PendingMap) {
  if (!Object.keys(records).length) localStorage.removeItem(name);
  else localStorage.setItem(name, JSON.stringify(records));
}

// Serialize the short read/modify/write operation across tabs. Never hold a
// lock while waiting for the research API.
async function withPending<T>(actor: string, update: (records: PendingMap) => T) {
  const name = PENDING_PREFIX + actor;
  const apply = () => {
    const records = readPending(name);
    const result = update(records);
    savePending(name, records);
    return result;
  };
  return navigator.locks ? navigator.locks.request(name, apply) : apply();
}

export function purgeDrafts(all: boolean) {
  try {
    for (const key of Object.keys(localStorage)) {
      if (key.startsWith(DRAFT_PREFIX)) {
        if (all || !readDraft(key.slice(DRAFT_PREFIX.length))) localStorage.removeItem(key);
      } else if (key.startsWith(PENDING_PREFIX)) {
        if (all) localStorage.removeItem(key);
        else void withPending(key.slice(PENDING_PREFIX.length), () => undefined).catch(() => {});
      }
    }
  } catch {
    /* No accessible browser storage to purge. */
  }
}

export function readDraft(actor: string): (Draft & { savedAt: number }) | undefined {
  const draft = read(DRAFT_PREFIX + actor);
  if (typeof draft?.text === "string" && fresh(draft.savedAt)) return draft;
}

export function writeDraft(actor: string, draft: Draft) {
  try {
    const saved = { ...draft, savedAt: Date.now() };
    localStorage.setItem(DRAFT_PREFIX + actor, JSON.stringify(saved));
    return saved;
  } catch {
    /* Keep the editable draft in memory if storage is unavailable. */
  }
}

export function clearDraft(actor: string, submitted: ReturnType<typeof readDraft>) {
  const name = DRAFT_PREFIX + actor;
  try {
    // Another tab may already be editing a different draft.
    if (submitted && localStorage.getItem(name) === JSON.stringify(submitted)) localStorage.removeItem(name);
  } catch {
    /* Storage may have been disabled during submission. */
  }
}

// Stable object keys preserve semantic identity across remounts. Array order remains significant.
export async function requestHash(request: Request) {
  const canonical = JSON.stringify(request, (_, value) =>
    value && typeof value === "object" && !Array.isArray(value)
      ? Object.fromEntries(
          Object.keys(value)
            .sort()
            .map((key) => [key, value[key]]),
        )
      : value,
  );
  const bytes = new TextEncoder().encode(canonical);
  const digest = crypto.subtle
    ? await crypto.subtle.digest("SHA-256", bytes)
    : (await import("./requestDigest")).requestDigest(bytes);
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

export async function pendingKey(actor: string, digest: string, active: () => boolean) {
  try {
    return await withPending(actor, records => {
      if (!active()) return;
      records[digest] ??= { idempotencyKey: randomId(), createdAt: Date.now() };
      return records[digest].idempotencyKey;
    });
  } catch {
    throw new Error("无法保存重试凭据，尚未提交。请允许本站使用本地存储后重试。");
  }
}

export async function clearPending(actor: string, digest: string, key: string) {
  try {
    await withPending(actor, records => {
      if (records[digest]?.idempotencyKey === key) delete records[digest];
    });
  } catch {
    /* A cleanup failure must not turn a confirmed submission into an error. */
  }
}
