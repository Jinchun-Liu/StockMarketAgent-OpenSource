import { createContext, useContext } from "react";
import type { AnalysisSourceV3 } from "./financeTypes";

export const FinanceContext = createContext<{
  sources: AnalysisSourceV3[];
  openSource: (id: string) => void;
} | null>(null);
export const useFinance = () => useContext(FinanceContext);
