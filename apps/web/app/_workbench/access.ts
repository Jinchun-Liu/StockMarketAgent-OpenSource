import { randomId } from "@/lib/random-id";

// Storage events only reach other documents. Deliver the same invalidation to
// active resources here without putting private content in the notification.
type Change = { kind: "rights" | "identity" } | { kind: "deleted"; sessionId: string };
const local = new EventTarget();

export function announce(change: Change) {
  local.dispatchEvent(new CustomEvent("change", { detail: change }));
  const value = change.kind === "deleted" ? change.sessionId : randomId();
  try {
    localStorage.setItem("sma:v3:" + change.kind, value);
  } catch {
    return;
  }
}

export function sessionExpired() {
  local.dispatchEvent(new Event("expired"));
}

export function watchExpiry(handler: () => void) {
  local.addEventListener("expired", handler);
  return () => local.removeEventListener("expired", handler);
}

export function watchAccess(handler: (change: Change, remote: boolean) => void) {
  function storage(event: StorageEvent) {
    if (event.key === "sma:v3:identity") handler({ kind: "identity" }, true);
    if (event.key === "sma:v3:rights") handler({ kind: "rights" }, true);
    if (event.key === "sma:v3:deleted" && event.newValue)
      handler({ kind: "deleted", sessionId: event.newValue }, true);
  }
  function sameTab(event: Event) {
    handler((event as CustomEvent<Change>).detail, false);
  }
  local.addEventListener("change", sameTab);
  window.addEventListener("storage", storage);
  return () => {
    local.removeEventListener("change", sameTab);
    window.removeEventListener("storage", storage);
  };
}

export function watchVisibility(check: () => void) {
  function visible() {
    if (document.visibilityState !== "hidden") check();
  }
  window.addEventListener("focus", visible);
  window.addEventListener("pageshow", visible);
  document.addEventListener("visibilitychange", visible);
  const timer = window.setInterval(visible, 30000);
  return () => {
    window.removeEventListener("focus", visible);
    window.removeEventListener("pageshow", visible);
    document.removeEventListener("visibilitychange", visible);
    window.clearInterval(timer);
  };
}
