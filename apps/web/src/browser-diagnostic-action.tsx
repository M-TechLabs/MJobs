import React,{useEffect,useRef,useState} from 'react';
import {api} from './api';

type DiagnosticRow={operation_id:string;state:string;error_category?:string|null;refusal_reason?:string|null;
  diagnostic_result?:{stop_reason?:string;counts?:{items_observed?:number|null;normalized_valid?:number|null;rejected?:number|null;quarantined?:number|null}}|null};
type DiagnosticResponse={diagnostics?:unknown};
export type DiagnosticRequest=(path:string,init?:RequestInit)=>Promise<unknown>;
const safeId=(value:string)=>value.length>0&&value.length<=128&&/^[A-Za-z0-9_.:-]+$/.test(value);
const STATES=new Set(['QUEUED','RUNNING','COMPLETED','FAILED','BLOCKED','CANCELLED','DEAD_LETTERED','DISCARDED']);
const STOPS=new Set(['SUCCESS_ARTIFACT_VERIFIED','OUTPUT_EMPTY','COUNT_MISMATCH','COUNT_UNKNOWN','TAIL_MISMATCH','STRUCTURE_INVALID','SOURCE_CHANGED','PAGE_BUDGET_EXHAUSTED','SOURCE_DISABLED','SOURCE_BACKOFF','SOURCE_COOLDOWN','SOURCE_NO_VALID_JOBS','SOURCE_INVALID_JOB','SOURCE_DUPLICATE_JOB_ID','COMPANY_SOURCE_DISABLED','COMPANY_ATS_JOB_TENANT_MISMATCH','COMPANY_ATS_BINDING_REVIEW_REQUIRED','SOURCE_COMPANY_IDENTITY_REVIEW_REQUIRED','SOURCE_COMPANY_IDENTITY_CONFLICT','COMPLETED','CANCELLED','FAILED','BLOCKED','OPERATION_TIMEOUT','OPERATION_CONTROL_UNAVAILABLE','CANCEL_REQUESTED','NETWORK_ERROR','SOURCE_UNAVAILABLE','SOURCE_PAYLOAD_INVALID','SOURCE_PAYLOAD_LIMIT','PAGE_BUDGET_REQUIRED','COLLECTION_CONTRACT_REQUIRED','SOURCE_BLOCKED','SOURCE_ROUTE_IDENTITY_CONFLICT']);
const COUNT_KEYS=['items_observed','normalized_valid','rejected','quarantined'] as const;
function project(value:unknown):DiagnosticRow[] {
  if(!value||typeof value!=='object'||!Array.isArray((value as DiagnosticResponse).diagnostics))return [];
  return ((value as DiagnosticResponse).diagnostics as unknown[]).slice(0,50).flatMap(item=>{
    if(!item||typeof item!=='object')return [];
    const row=item as Record<string,unknown>;
    if(typeof row.operation_id!=='string'||!safeId(row.operation_id)||typeof row.state!=='string'||!STATES.has(row.state))return [];
    const raw=row.diagnostic_result&&typeof row.diagnostic_result==='object'?row.diagnostic_result as Record<string,unknown>:null;
    const rawCounts=raw?.counts&&typeof raw.counts==='object'?raw.counts as Record<string,unknown>:null;
    const counts:NonNullable<NonNullable<DiagnosticRow['diagnostic_result']>['counts']>={};
    if(rawCounts)for(const key of COUNT_KEYS){const count=rawCounts[key];
      if(count===null)counts[key]=null;
      else if(typeof count==='number'&&Number.isSafeInteger(count)&&count>=0)counts[key]=count;
    }
    const stop=typeof raw?.stop_reason==='string'&&STOPS.has(raw.stop_reason)?raw.stop_reason:undefined;
    return [{operation_id:row.operation_id,state:row.state,error_category:typeof row.error_category==='string'&&/^[A-Z][A-Z0-9_]{0,63}$/.test(row.error_category)?row.error_category:null,
      refusal_reason:typeof row.refusal_reason==='string'&&STOPS.has(row.refusal_reason)?row.refusal_reason:null,
      diagnostic_result:raw?{stop_reason:stop,counts:rawCounts?counts:undefined}:null}];
  });
}
export function BrowserDiagnosticAction({profileId,parentOperationId,request=api}:{profileId:string;parentOperationId:string;request?:DiagnosticRequest}){
  const [opened,setOpened]=useState(false);const [rows,setRows]=useState<DiagnosticRow[]>([]);
  const [busy,setBusy]=useState(false);const [error,setError]=useState(false);
  const [attempted,setAttempted]=useState(false);
  const active=useRef(true);useEffect(()=>()=>{active.current=false;},[]);
  const requestInFlight=useRef(false);
  const base=`/profiles/${encodeURIComponent(profileId)}/collections/${encodeURIComponent(parentOperationId)}/diagnostic-reruns`;
  const refresh=async()=>{if(requestInFlight.current||!safeId(profileId)||!safeId(parentOperationId))return;requestInFlight.current=true;setBusy(true);setError(false);
    try{const value=await request(base);if(!active.current)return;const saved=project(value);setRows(saved);if(!saved.length)setAttempted(false);setOpened(true);}catch{if(active.current)setError(true);}finally{requestInFlight.current=false;if(active.current)setBusy(false);}};
  const run=async()=>{if(requestInFlight.current||attempted||!safeId(profileId)||!safeId(parentOperationId))return;requestInFlight.current=true;setAttempted(true);setBusy(true);setError(false);
    try{const value=await request(base,{method:'POST'});const response=value&&typeof value==='object'?value as Record<string,unknown>:{};
      if(!active.current)return;
      if(typeof response.state==='string'&&STATES.has(response.state))setRows([{operation_id:typeof response.operation_id==='string'&&safeId(response.operation_id)?response.operation_id:parentOperationId,state:response.state}]);
      setOpened(true);}catch{if(active.current)setError(true);}finally{requestInFlight.current=false;if(active.current)setBusy(false);}};
  return <section aria-label="Browser diagnostic">
    <p>This may read the same source again. It does not establish correctness or change prior results.</p>
    {!opened?<button type="button" disabled={busy} onClick={()=>void refresh()}>Browser diagnostic</button>:<>
      <button type="button" disabled={busy} onClick={()=>void refresh()}>Refresh diagnostic</button>{' '}
      {!rows.length&&!attempted&&<button type="button" disabled={busy} onClick={()=>void run()}>Run diagnostic</button>}
      {busy&&<p role="status">Loading or queuing diagnostic…</p>}
      {error&&<p role="alert">Diagnostic status could not be confirmed. Refresh diagnostic before trying again.</p>}
      {rows.map(row=><article key={row.operation_id} aria-label="Saved browser diagnostic">
        <p>Diagnostic {row.state==='QUEUED'?'queued':row.state==='RUNNING'?'in progress':row.state==='BLOCKED'?'blocked':row.state==='COMPLETED'?'finished':row.state.toLowerCase()}.</p>
        {row.diagnostic_result?.counts&&<p>{COUNT_KEYS.filter(key=>row.diagnostic_result?.counts?.[key]!==undefined).map(key=>`${key}: ${row.diagnostic_result?.counts?.[key]??'not reported'}`).join(' · ')}</p>}
        {row.diagnostic_result?.stop_reason&&<p>Stop reason: {row.diagnostic_result.stop_reason}</p>}
        {row.refusal_reason&&<p>Diagnostic refused: {row.refusal_reason}</p>}
      </article>)}
    </>}
    {error&&!opened&&<p role="alert">Saved diagnostic status could not be loaded.</p>}
  </section>;
}
