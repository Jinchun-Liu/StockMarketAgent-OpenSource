import type { ReactNode } from "react";
import { PublicSnapshotProvider } from "./_components/public-snapshot-provider";
import { ResearchOverview } from "./_components/research-overview";
import { ResearchDetails } from "./_components/research-details";
import { CurrentEvidencePage } from "./_components/current-evidence";
import { loadHistoricalReplay } from "@/lib/data/historical-replay";

export async function AppShell({ children }: { children: ReactNode }) {
  return (
    <PublicSnapshotProvider fallback={await loadHistoricalReplay()} enableDynamicLoad>
      {children}
    </PublicSnapshotProvider>
  );
}

export {
  ResearchOverview as HomeClient,
  ResearchOverview as Workbench,
  ResearchOverview as ResearchClient,
  ResearchOverview as HistoryClient,
  ResearchOverview as AuthCallback,
};

export function LegacyRoute({ label }: { label: string }) {
  return label.includes("证据") ? <CurrentEvidencePage /> : <ResearchDetails />;
}
