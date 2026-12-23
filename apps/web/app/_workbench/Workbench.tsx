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
import { Terminal, peerQuestion, type Destination } from "./Terminal";
import { Dashboard } from "./Dashboard";
import { Lab } from "./Lab";
import type { View } from "./financeTypes";
import "./workbench.css";
import "./ui/utilities.css";
import "./terminal.css";

function clearDrafts() {
  invalidate();
  purgeDrafts(true);
}

export function Workbench() {
  const [page, setPage] = useState("new");
  const [view, setView] = useState<View>("memo");
  const [seed, setSeed] = useState("");
  const [seedRevision, setSeedRevision] = useState(0);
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
    setView("memo");
    setSeed("");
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
      if (next !== "new") {
        setCopy(undefined);
        setSeed("");
      } else setView("memo");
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
    else window.location.assign("#" + next);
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
  function ask(question: string) {
    setCopy(undefined);
    setSeed(question);
    setSeedRevision((n) => n + 1);
    setView("memo");
    window.location.assign("#new");
  }
  function navigate(destination: Destination) {
    if (destination === "tracking") {
      window.location.assign("#tracking");
      return;
    }
    setView(destination);
    if (!study) window.location.assign(destination === "memo" ? "#new" : destination === "lab" ? "#lab" : "#history");
  }
  function bound(id: string, target: "market" | "lab") {
    setView(target);
    open(id);
  }
  const active = study || page === "history" ? view : page === "new" ? "memo" : page;
  const authed = Boolean(data && !signedOut && phase === "ready");
  return (
    <div className="wb" data-theme={dark ? "dark" : "light"} data-shell={authed}>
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
      <Terminal data={signedOut || phase !== "ready" ? undefined : data} active={active} dark={dark} navigate={navigate} ask={ask}
        logout={account?.auth_mode === "access_key" ? () => void changeIdentity() : undefined}
        toggle={() => {
          localStorage.setItem("sma:v3:theme", dark ? "light" : "dark");
          setDark(!dark);
        }}/>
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
            onReadMemo={() => setView("memo")}
            renderReport={(report, reader, session) =>
              <Dashboard key={[report.session_id, report.version, view].join("/")} report={report} view={view}
                latest={session.latest_report_version ?? report.version} reader={reader} navigate={navigate}
                ask={ask} onCreated={bound} onVersion={version => open(report.session_id, version)}/>}

          />
        ) : page === "lab" ? (
          <div className="wb-page"><Lab onCreated={bound} onPoint={() => undefined}/></div>
        ) : page === "history" ? (
          <>
          {view !== "memo" && <div className="fa-history">选择已发布的研究查看{({overview:"总览看板",fundamentals:"财务分析",market:"量价图表",peers:"同行估值",lab:"数据实验室"})[view]}
            {view === "peers" && <button onClick={() => ask(peerQuestion)}>比较 NVDA、AMD 与 INTC</button>}
            <a href="#new">发起新研究</a>
          </div>}
          <History
            key={accessRevision}
            onOpen={open}
            onCopy={(request) => {
              setCopy(request);
              window.location.assign("#new");
            }}
          />
          </>
        ) : page === "tracking" ? (
          <Tracking key={accessRevision} />
        ) : page === "settings" ? (
          <Settings key={accessRevision} bootstrap={data} status={account} onSwitch={changeIdentity}
            onLogout={() => changeIdentity()} refresh={reload} />
        ) : (
          <div className="wb-home">
            <Composer key={seed ? `${seedRevision}:${seed}` : "draft"} seed={seed || undefined}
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
