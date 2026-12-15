// Connected builds retain the authenticated preview and the live workbench.
// The public export resolves this entry to the snapshot-only module instead.
export { AppShell } from "./_instrument/app-shell";
export { AuthCallback } from "./_instrument/auth-callback";
export { HomeClient } from "./_instrument/home-client";
export { HistoryClient } from "./_instrument/history-client";
export { ResearchClient } from "./_instrument/research-client";
export { LegacyRoute } from "./_instrument/legacy-route";
export { Workbench } from "./_workbench/Workbench";
