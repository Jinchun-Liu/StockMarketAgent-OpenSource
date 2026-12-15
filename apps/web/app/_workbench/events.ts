import { api, ApiError, message, type Schema } from "./shared";

type Event = Schema["RunEventV3"];
export function subscribe(path: string, receive: (events: Event[]) => void, fail: (reason: string) => void) {
  let disposed = false;
  let contiguousSeq = 0;
  let fetching = false;
  let delay = 1500;
  const buffer = new Map<number, Event>();
  let stream: EventSource | undefined, timer: ReturnType<typeof setTimeout> | undefined;
  function accept(items: Event[]) {
    if (disposed) return;
    const batch: Event[] = [];
    for (const item of items) {
      if (!Number.isSafeInteger(item.seq) || item.seq <= contiguousSeq) continue;
      if (!buffer.has(item.seq)) buffer.set(item.seq, item);
    }
    while (buffer.has(contiguousSeq + 1)) {
      contiguousSeq++;
      batch.push(buffer.get(contiguousSeq)!);
      buffer.delete(contiguousSeq);
    }
    if (batch.length) receive(batch);
  }
  const url = (sse: boolean) => path + "/events?after=" + contiguousSeq + "&stream=" + sse;
  async function poll() {
    if (disposed || fetching) return;
    clearTimeout(timer);
    fetching = true;
    const before = contiguousSeq;
    let more = false;
    try {
      const page = await api<Schema["RunEventPageV3"]>(url(false));
      if (disposed) return;
      accept(page.items);
      fail("");
      // A stale page or a gap still missing on the server must not cause a spin loop.
      more = page.has_more && contiguousSeq > before;
      delay = 1500;
    } catch (e) {
      if (disposed) return;
      fail(message(e));
      if (e instanceof ApiError && [401, 403, 404].includes(e.status)) {
        disposed = true;
        stream?.close();
        return;
      }
      delay = Math.min(15000, Math.max(1500, delay * 2));
    } finally {
      fetching = false;
    }
    if (!disposed && (!stream || more || buffer.size)) timer = setTimeout(poll, more ? 0 : delay);
  }
  function fallback() {
    if (!stream) return;
    stream.close();
    stream = undefined;
    void poll();
  }
  try {
    stream = new EventSource("/api/v3" + url(true), { withCredentials: true });
    stream.onmessage = (e) => {
      if (!stream || disposed) return;
      try {
        accept([JSON.parse(e.data)]);
        // Leave SSE connected during a backfill. A late frame may close the
        // gap first, in which case accept() discards its replay from JSON.
        if (buffer.size) void poll();
      } catch {
        fallback();
      }
    };
    stream.onerror = fallback;
  } catch {
    void poll();
  }
  return () => {
    disposed = true;
    stream?.close();
    clearTimeout(timer);
    buffer.clear();
  };
}
