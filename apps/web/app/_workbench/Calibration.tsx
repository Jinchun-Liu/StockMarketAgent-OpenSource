import { useState, type ReactNode } from "react";
import { calibrationAccept, calibrationPath, type AnalysisPageV3, type DataAuthenticityLabelV3 } from "./financeTypes";
import { FinancePlots } from "./plots";
import { Citation } from "./Provenance";
import { Pending, stamp, useResource } from "./shared";
import { Select, Sheet } from "./ui";

const cohorts = {synthetic_demo:"合成示例", dev_only_unverified:"开发研究 · 未核验", licensed_real:"正式授权"};

export function Calibration({view, children}: {view:string; children: ReactNode}) {
  const [cohort, setCohort] = useState<DataAuthenticityLabelV3>("synthetic_demo");
  const [ids, setIds] = useState<string[]>([]);
  const resource = useResource<AnalysisPageV3>(calibrationPath(cohort, view), true, calibrationAccept);
  const page = resource.data;
  const legacy = (page && "items" in page) || [404,406,422].includes(resource.status ?? 0);
  const valid = page?.schema_version === "3.1" && page.view === "calibration" && page.data_authenticity === cohort &&
    page.session_id === null && page.version === null;
  return <>
    <div className="row"><Select label="校准数据范围" value={cohort} options={cohorts}
      onChange={next => { setIds([]); setCohort(next); }}/>
      {valid && <small>全部记录 · 截点 {stamp(page.as_of)}（上海）</small>}
    </div>
    {legacy ? children : !page ? <Pending resource={resource}/> : !valid ?
      <p role="alert">校准分组与所选范围不一致。</p> : <>
        {page.gaps.map(gap => <p key={gap}>{gap}</p>)}
        <FinancePlots page={page} onPoint={point => setIds(point.evidence_ids)}/>
        {!!ids.length && <Sheet title="复盘依据" onClose={() => setIds([])}>
          {page.sources.filter(source => ids.includes(source.evidence_id)).map(source =>
            <Citation key={source.evidence_id} source={source}/>)}
        </Sheet>}
      </>}
  </>;
}
