import { useState, type ReactNode } from "react";
import { calibrationAccept, calibrationPath, type AnalysisPageV3, type DataAuthenticityLabelV3 } from "./financeTypes";
import { Gaps } from "./financePresentation";
import { FinancePlots } from "./plots";
import { Citation } from "./Provenance";
import { Pending, stamp, useResource } from "./shared";
import { Select, Sheet } from "./ui";

const cohorts = {synthetic_demo:"合成示例", dev_only_unverified:"开发研究 · 未核验", licensed_real:"正式授权"};

type Props = { view: string; revision?: number; ready?: boolean; children: ReactNode };

export function Calibration({view, revision = 0, ready = true, children}: Props) {
  const [cohort, setCohort] = useState<DataAuthenticityLabelV3>("synthetic_demo");
  // Keep the user's scope across list reloads, but never retain an earlier result or its evidence selection.
  if (!ready) return null;
  return <>
    <div className="row">
      <Select label="校准数据范围" value={cohort} options={cohorts} onChange={setCohort}/>
    </div>
    <CalibrationResults key={[view, cohort, revision].join("/")} view={view} cohort={cohort}>
      {children}
    </CalibrationResults>
  </>;
}

function CalibrationResults({view, cohort, children}: {
  view: string; cohort: DataAuthenticityLabelV3; children: ReactNode;
}) {
  const [ids, setIds] = useState<string[]>([]);
  const resource = useResource<AnalysisPageV3>(calibrationPath(cohort, view), true, calibrationAccept);
  const page = resource.data;
  if ((page && "items" in page) || [404, 406, 422].includes(resource.status ?? 0)) return <>{children}</>;
  if (!page) return <Pending resource={resource}/>;
  if (page.schema_version !== "3.1" || page.view !== "calibration" || page.data_authenticity !== cohort ||
      page.session_id !== null || page.version !== null || page.material_id !== null || page.lab_binding_id !== null) {
    return <p role="alert">校准分组与所选范围不一致。</p>;
  }
  return <>
    <small>全部记录 · 截点 {stamp(page.as_of)}（上海）</small>
    <Gaps gaps={page.gaps}/>
    {page.status !== "unavailable" && <>
      <FinancePlots page={page} onPoint={point => setIds(point.evidence_ids ?? [])}/>
      {!!ids.length && <Sheet title="复盘依据" onClose={() => setIds([])}>
        {page.sources.filter(source => ids.includes(source.evidence_id)).map(source =>
          <Citation key={source.evidence_id} source={source}/>)}
      </Sheet>}
    </>}
  </>;
}
