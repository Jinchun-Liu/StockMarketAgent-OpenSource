import { createContext, useContext } from "react";
import type { AnalysisPageV3, AnalysisSourceV3, FinancePoint } from "./financeTypes";

export type MemoPages = Record<"overview" | "day" | "week" | "fy" | "quarter" | "ttm", AnalysisPageV3 | undefined>;

export const FinanceContext = createContext<{
  sources: AnalysisSourceV3[];
  openSource: (id: string | string[] | FinancePoint) => void;
  memo?: {pages: MemoPages; onImport: () => void; pending: boolean; retry?: () => void};
} | null>(null);
export const useFinance = () => useContext(FinanceContext);
