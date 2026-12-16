"use client";

import { useCallback, useEffect, useState } from "react";
import { Composer } from "./Composer";
import { purgeDrafts } from "./ComposerStorage";
import { announce, watchAccess, watchExpiry, watchVisibility } from "./access";
import { AuthGate } from "./AuthGate";
import { auth, type AuthStatus } from "./authApi";
import { History } from "./History";
import { Tracking } from "./Tracking";
import { Workspace } from "./Workspace";
import { Settings } from "./Settings";
import { api, ApiError, invalidate, message, Pending, useResource, type Bootstrap, type Session } from "./shared";
import "./workbench.css";

const pages = { new: "新研究", history: "历史", tracking: "跟踪与复盘", settings: "设置与工具" };
function clearDrafts() {
  invalidate();
  purgeDrafts(true);
}

export function Workbench() {
  const [page, setPage] = useState("new");
  const [dark, setDark] = useState(false);
  const [phase, setPhase] = useState<"ready" | "signedOut" | "switching" | "loggingOut">("ready");
  const [error, setError] = useState("");
  const [copy, setCopy] = useState<Session["request"]>();
  const [accessRevision, setAccessRevision] = useState(0);
  const status = useResource<AuthStatus>(phase === "ready" ? auth.statusPath : null);
  const { data: account, reload: reloadStatus } = status;
  const signedOut = phase === "signedOut" || (account?.auth_mode === "access_key" && !account.authenticated);
  const bootstrap = useResource<Bootstrap>(account && !signedOut ? "/workbench-bootstrap" : null);
  const { reload, refresh } = bootstrap;
  const reset = useCallback((next: "ready" | "signedOut") => {
    clearDrafts();
    setCopy(undefined);
    setError("");
    setPage("new");
    window.history.replaceState(null, "", "#new");
    setPhase(next);
    reloadStatus();
    reload();
  }, [reload, reloadStatus]);
  useEffect(() => {
    if (account?.auth_mode !== "access_key") return;
    if (account.authenticated === false) {
      purgeDrafts(true);
      return;
    }
    let live = true;
    const stop = watchVisibility(() => {
      void auth.status().then(current => {
        if (!live) return;
        if (!current.authenticated) reset("signedOut");
        else if (current.persona?.actor_id !== account.persona?.actor_id) reset("ready");
      }).catch(() => undefined);
    });
    return () => { live = false; stop(); };
  }, [account, reset]);
  useEffect(() => {
    function navigate(event?: HashChangeEvent) {
      const next = location.hash.slice(1) || "new";
      if (event && next === "new") refresh();
      setPage(next);
      if (next !== "new") setCopy(undefined);
    }
    purgeDrafts(false);
    const stopExpiry = watchExpiry(() => reset("signedOut"));
    const unsubscribe = watchAccess((change, remote) => {
      if (!remote) return;
      if (change.kind === "identity") {
        reset("ready");
        return;
      }
      // The reader independently checks access to the current session and
      // any linked parent. Avoid remounting it on unrelated deletions.
      if (location.hash.startsWith("#study/")) return;
      // Refresh protected lists independently of the mounted composer.
      setAccessRevision((n) => n + 1);
      refresh();
    });
    const frame = requestAnimationFrame(() => {
      navigate();
      setDark(localStorage.getItem("sma:v3:theme") === "dark");
    });
    window.addEventListener("hashchange", navigate);
    return () => {
      cancelAnimationFrame(frame);
      window.removeEventListener("hashchange", navigate);
      unsubscribe();
      stopExpiry();
    };
  }, [reset, refresh]);
  function open(id: string, version?: number) {
    const next = "study/" + encodeURIComponent(id) + (version ? "/v/" + version : "");
    if (page === next) reload();
    else location.hash = next;
  }
  function identityChanged(next: "ready" | "signedOut") {
    reset(next);
    announce({ kind: "identity" });
  }
  async function login(key: string, device: string) {
    await auth.login(key, device);
    identityChanged("ready");
  }
  async function changeIdentity(actor_id?: string) {
    setPhase(actor_id ? "switching" : "loggingOut");
    setCopy(undefined);
    setError("");
    clearDrafts();
    try {
      if (actor_id) await api("/session-personas/switch", "POST", { schema_version: "3.0", actor_id });
      else await auth.logout();
      identityChanged(actor_id ? "ready" : "signedOut");
    } catch (e) {
      if ((e instanceof ApiError && e.status === 401) || (e instanceof DOMException && e.name === "AbortError")) return;
      setError(message(e));
      reload();
      setPhase("ready");
    }
  }
  const data = bootstrap.data;
  const study = /^study\/([a-zA-Z0-9_-]+)(?:\/v\/([1-9]\d*))?$/.exec(page);
  const active = study ? "history" : page;
  return (
    <div className="wb" data-theme={dark ? "dark" : "light"}>
      <a
        href="#wb-main"
        className="wb-skip"
        onClick={(e) => {
          e.preventDefault();
          document.getElementById("wb-main")?.focus();
        }}
      >
        跳到主要内容
      </a>
      <header className="wb-header">
        <a className="wb-brand" href="#new" aria-label="StockMarketAgent 新研究">
          <svg width="31" height="32" viewBox="0 0 32 32" aria-hidden>
            <path fill="currentColor" d="M2 5h28v5H8v4h16l6 6v7H2v-5h22v-3H8l-6-6z" />
          </svg>
          StockMarketAgent
        </a>
        {data && <nav aria-label="主要导航">
          {Object.entries(pages).map(([id, label]) => (
            <a key={id} aria-current={active === id ? "page" : undefined} href={"#" + id}>
              {label}
            </a>
          ))}
        </nav>}
        <div className="row wb-account">
          {data && <a href="#settings">{data.display_name}</a>}
          <button
            className="quiet"
            aria-label={dark ? "浅色纸张模式" : "深色模式"}
            onClick={() => {
              localStorage.setItem("sma:v3:theme", dark ? "light" : "dark");
              setDark(!dark);
            }}
          >
            <svg
              width="20"
              height="20"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="1.8"
              aria-hidden
            >
              {dark ? (
                <>
                  <circle cx="12" cy="12" r="4" />
                  <path d="M12 1v4m0 14v4M1 12h4m14 0h4M4 4l3 3m10 10 3 3M4 20l3-3M17 7l3-3" />
                </>
              ) : (
                <path d="M20 15A9 9 0 0 1 9 3a9 9 0 1 0 11 12Z" />
              )}
            </svg>
          </button>
        </div>
      </header>
      <main id="wb-main" tabIndex={-1} key={data?.actor_id}>
        {error && <p role="alert">{error}</p>}
        {data && bootstrap.error && <Pending resource={{ error: bootstrap.error, reload: refresh }} />}
        {signedOut ? (
          <AuthGate onLogin={login} />
        ) : phase !== "ready" ? (
          <p className="wb-page" role="status">{phase === "switching" ? "切换身份中…" : "正在退出…"}</p>
        ) : !data ? (
          <div className="wb-page">
            <Pending resource={account ? bootstrap : status} />
          </div>
        ) : study ? (
          <Workspace
            key={page}
            id={study[1]!}
            frozenVersion={study[2] ? Number(study[2]) : undefined}
            onOpen={open}
            trackingLimit={data.budget.caps.tracking_limit}
          />
        ) : page === "history" ? (
          <History
            key={accessRevision}
            onOpen={open}
            onCopy={(request) => {
              setCopy(request);
              location.hash = "new";
            }}
          />
        ) : page === "tracking" ? (
          <Tracking key={accessRevision} />
        ) : page === "settings" ? (
          <Settings key={accessRevision} bootstrap={data} status={account} onSwitch={changeIdentity}
            onLogout={() => changeIdentity()} refresh={reload} />
        ) : (
          <div className="wb-home">
            <Composer
              bootstrap={data}
              initial={copy}
              onOpen={(id) => {
                setCopy(undefined);
                open(id);
              }}
            />
            {!bootstrap.refreshing && !bootstrap.error && !!data.due_hypothesis_count && (
              <a className="wb-resume" href="#tracking">
                {data.due_hypothesis_count} 项判断已到期，去核验 →
              </a>
            )}
            {!bootstrap.refreshing && !bootstrap.error && data.recent_unfinished.map((item) => (
              <a className="wb-resume" key={item.session_id} href={"#study/" + item.session_id}>
                <small>继续未完成的研究</small>
                {item.request.question} →
              </a>
            ))}
            <footer className="row wb-between">
              <span>
                {
                  {
                    offline_deterministic: "离线确定性演示",
                    live_astra: "GPT-6.3 Astra",
                    hybrid_synthetic: "GPT-6.3 Astra · 合成示例",
                  }[data.mode]
                }
              </span>
              <a href="/today/">旧版工作台 ↗</a>
            </footer>
          </div>
        )}
      </main>
    </div>
  );
}
