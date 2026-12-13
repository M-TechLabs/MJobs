import React,{useEffect,useRef,useState} from 'react';
import {api} from './api';

type DiagnosticCounts={items_observed?:number|null;normalized_valid?:number|null;rejected?:number|null;quarantined?:number|null};
type DiagnosticRow={operation_id:string;state:string;refusal_reason?:string|null;
  diagnostic_result?:{stop_reason?:string;counts?:DiagnosticCounts}|null};
type DiagnosticEnvelope={profile_id:string;parent_operation_id:string;diagnostics:unknown};
export type DiagnosticRequest=(path:string,init?:RequestInit)=>Promise<unknown>;
const safeGeneratedId=(value:unknown):value is string=>typeof value==='string'&&value.length>0&&value.length<=128&&/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/.test(value);
const safeProfileId=(value:unknown):value is string=>{
  if(typeof value!=='string'||Array.from(value).length<1||Array.from(value).length>128||value==='.'||value==='..'||/[\\/]/.test(value))return false;
  try{encodeURIComponent(value);return true;}catch{return false;}
};
const STATES:Record<string,string>={QUEUED:'Queued',RUNNING:'In progress',COMPLETED:'Finished',FAILED:'Failed',BLOCKED:'Blocked',CANCELLED:'Cancelled',DEAD_LETTERED:'Needs attention',DISCARDED:'Discarded'};
const STOPS:Record<string,string>={
  SUCCESS_ARTIFACT_VERIFIED:'Collection artifact verified',OUTPUT_EMPTY:'Source returned no postings',COUNT_MISMATCH:'Result count differed',
  COUNT_UNKNOWN:'Result count was unknown',TAIL_MISMATCH:'Final result did not match',STRUCTURE_INVALID:'Results did not meet the required structure',
  PAGE_BUDGET_EXHAUSTED:'Page limit reached',SOURCE_CHANGED:'Source changed',SOURCE_BLOCKED:'A disallowed request was blocked',
  SOURCE_DISABLED:'Source is disabled',SOURCE_UNAVAILABLE:'Source was unavailable',SOURCE_PAYLOAD_INVALID:'Source response could not be validated',
  SOURCE_PAYLOAD_LIMIT:'Source response exceeded its size limit',SOURCE_NO_VALID_JOBS:'No valid postings were returned',SOURCE_INVALID_JOB:'A posting was invalid',
  SOURCE_DUPLICATE_JOB_ID:'Posting identities conflicted',AUTH_REQUIRED:'Authentication is required',NETWORK_ERROR:'Browser or source connection failed',
  RATE_LIMITED:'The source rate limit was reached',OPERATION_TIMEOUT:'Time limit reached',OPERATION_CONTROL_UNAVAILABLE:'Operation control was unavailable',
  CANCEL_REQUESTED:'Cancellation was requested',BROWSER_RUNTIME_UNAVAILABLE:'Browser runtime is unavailable',BROWSER_PAGE_UNAVAILABLE:'Source page is unavailable',
  BROWSER_PAGE_TOO_LARGE:'Source page exceeded its size limit',BROWSER_ARTIFACT_TOO_LARGE:'Saved source artifact exceeded its size limit',
  BROWSER_ITEM_LIMIT:'Source item limit was reached',BROWSER_COLLECTION_FAILED:'Browser collection failed',
  BROWSER_COLLECTION_DISABLED:'Browser collection is disabled',BROWSER_CONFIGURATION_INVALID:'Browser configuration is invalid',
  BROWSER_ORIGIN_INVALID:'Browser source origin is invalid',BROWSER_DIAGNOSTIC_BINDING_INVALID:'Saved diagnostic binding is invalid',
  BROWSER_DIAGNOSTIC_PARENT_NOT_FOUND:'Parent operation is unavailable',BROWSER_DIAGNOSTIC_PARENT_INVALID:'Parent operation is not a discovery',
  BROWSER_DIAGNOSTIC_PARENT_NOT_TERMINAL:'Parent operation is still active',BROWSER_DIAGNOSTIC_LEGACY_PARENT_UNSUPPORTED:'Parent operation has no supported saved binding',
  BROWSER_DIAGNOSTIC_PROFILE_CHANGED:'Profile changed since discovery',BROWSER_DIAGNOSTIC_SOURCE_DISABLED:'Source is disabled',
  BROWSER_DIAGNOSTIC_SOURCE_CHANGED:'Source changed since discovery',BROWSER_DIAGNOSTIC_SCOPE_CHANGED:'Saved search scope changed',
  BROWSER_DIAGNOSTIC_CONFIG_CHANGED:'Source configuration changed',BROWSER_DIAGNOSTIC_ADAPTER_REQUIRED:'Browser source adapter is unavailable',
  COMPLETED:'Collection finished',BLOCKED:'Collection was blocked for review',CANCELLED:'Collection was cancelled',DEAD_LETTERED:'Collection needs review',
};
const COUNT_LABELS:Record<keyof DiagnosticCounts,string>={items_observed:'Postings observed',normalized_valid:'Valid results',rejected:'Rejected',quarantined:'Quarantined'};
const COUNT_KEYS=Object.keys(COUNT_LABELS) as (keyof DiagnosticCounts)[];
function invalidResponse():never { throw new Error('BROWSER_DIAGNOSTIC_RESPONSE_INVALID'); }
function project(value:unknown,profileId:string,parentOperationId:string):DiagnosticRow[] {
  if(!value||typeof value!=='object')return invalidResponse();
  const envelope=value as Partial<DiagnosticEnvelope>;
  if(envelope.profile_id!==profileId||envelope.parent_operation_id!==parentOperationId
    ||!Array.isArray(envelope.diagnostics)||envelope.diagnostics.length>50)return invalidResponse();
  return envelope.diagnostics.map(item=>{
    if(!item||typeof item!=='object')return invalidResponse();
    const row=item as Record<string,unknown>;
    if(!safeGeneratedId(row.operation_id)||row.operation_type!=='BROWSER_COLLECTION_DIAGNOSTIC'
      ||row.profile_id!==profileId||row.parent_operation_id!==parentOperationId
      ||typeof row.state!=='string'||!Object.hasOwn(STATES,row.state))return invalidResponse();
    let diagnosticResult:DiagnosticRow['diagnostic_result']=null;
    if(row.diagnostic_result!==null&&row.diagnostic_result!==undefined){
      if(typeof row.diagnostic_result!=='object')return invalidResponse();
      const raw=row.diagnostic_result as Record<string,unknown>;
      let stop:string|undefined;
      if(raw.stop_reason!==undefined){if(typeof raw.stop_reason!=='string'||!Object.hasOwn(STOPS,raw.stop_reason))return invalidResponse();stop=raw.stop_reason;}
      if(!raw.counts||typeof raw.counts!=='object')return invalidResponse();
      const sourceCounts=raw.counts as Record<string,unknown>;const counts:DiagnosticCounts={};
      for(const key of COUNT_KEYS){const count=sourceCounts[key];
        if(count!==null&&(typeof count!=='number'||!Number.isSafeInteger(count)||count<0||count>100_000))return invalidResponse();
        counts[key]=count;
      }
      diagnosticResult={stop_reason:stop,counts};
    }
    let refusal:string|null=null;
    if(row.refusal_reason!==null&&row.refusal_reason!==undefined){
      if(typeof row.refusal_reason!=='string'||!Object.hasOwn(STOPS,row.refusal_reason))return invalidResponse();
      refusal=row.refusal_reason;
    }
    return {operation_id:row.operation_id,state:row.state,refusal_reason:refusal,diagnostic_result:diagnosticResult};
  });
}
type QueueResponse={operation_id:string;parent_operation_id:string;parent_attempt_count:number;profile_id:string;source_id:string;
  state:string;max_pages:number;deduplicated:boolean};
function validateQueueResponse(value:unknown,profileId:string,parentOperationId:string):QueueResponse {
  if(!value||typeof value!=='object')return invalidResponse();
  const result=value as Partial<QueueResponse>;
  if(!safeGeneratedId(result.operation_id)||result.parent_operation_id!==parentOperationId||result.profile_id!==profileId
    ||!Number.isSafeInteger(result.parent_attempt_count)||typeof result.parent_attempt_count!=='number'||result.parent_attempt_count<1
    ||!safeGeneratedId(result.source_id)||typeof result.state!=='string'||!Object.hasOwn(STATES,result.state)
    ||!Number.isSafeInteger(result.max_pages)||typeof result.max_pages!=='number'||result.max_pages<1||result.max_pages>100
    ||typeof result.deduplicated!=='boolean')return invalidResponse();
  return result as QueueResponse;
}
export function BrowserDiagnosticAction({profileId,parentOperationId,request=api}:{profileId:string;parentOperationId:string;request?:DiagnosticRequest}){
  const [opened,setOpened]=useState(false);const [rows,setRows]=useState<DiagnosticRow[]>([]);
  const [queuedState,setQueuedState]=useState<string|null>(null);const [busy,setBusy]=useState(false);const [error,setError]=useState(false);
  const [attempted,setAttempted]=useState(false);const [verifiedEmpty,setVerifiedEmpty]=useState(false);
  const active=useRef(true);useEffect(()=>{active.current=true;return()=>{active.current=false;}},[]);
  const requestInFlight=useRef(false);
  const base=safeProfileId(profileId)&&safeGeneratedId(parentOperationId)
    ?`/profiles/${encodeURIComponent(profileId)}/collections/${encodeURIComponent(parentOperationId)}/diagnostic-reruns`:'';
  const refresh=async()=>{if(requestInFlight.current||!safeProfileId(profileId)||!safeGeneratedId(parentOperationId))return;requestInFlight.current=true;setBusy(true);setError(false);setVerifiedEmpty(false);
    try{const value=await request(base);if(!active.current)return;const saved=project(value,profileId,parentOperationId);setRows(saved);setQueuedState(null);setVerifiedEmpty(saved.length===0);if(!saved.length)setAttempted(false);setOpened(true);}
    catch{if(active.current){setError(true);setOpened(true);}}finally{requestInFlight.current=false;if(active.current)setBusy(false);}};
  const run=async()=>{if(requestInFlight.current||attempted||!verifiedEmpty||!safeProfileId(profileId)||!safeGeneratedId(parentOperationId))return;requestInFlight.current=true;setAttempted(true);setBusy(true);setError(false);
    try{const value=await request(base,{method:'POST'});const result=validateQueueResponse(value,profileId,parentOperationId);if(!active.current)return;setQueuedState(result.state);setVerifiedEmpty(false);setOpened(true);}
    catch{if(active.current)setError(true);}finally{requestInFlight.current=false;if(active.current)setBusy(false);}};
  return <section aria-label="Browser diagnostic">
    <p>This may read the same source again. It does not establish correctness or change prior results.</p>
    {!opened?<button type="button" disabled={busy} onClick={()=>void refresh()}>Browser diagnostic</button>:<>
      <button type="button" disabled={busy} onClick={()=>void refresh()}>Refresh diagnostic</button>{' '}
      {verifiedEmpty&&!rows.length&&!attempted&&<button type="button" disabled={busy} onClick={()=>void run()}>Run diagnostic</button>}
      {busy&&<p role="status">Loading or queuing diagnostic…</p>}
      {error&&<p role="alert">Diagnostic status could not be confirmed. Refresh diagnostic before trying again.</p>}
      {queuedState&&<p role="status">Diagnostic {STATES[queuedState].toLowerCase()}.</p>}
      {rows.map(row=><article key={row.operation_id} aria-label="Saved browser diagnostic">
        <p>Diagnostic {STATES[row.state].toLowerCase()}.</p>
        {row.diagnostic_result?.counts&&<p>{COUNT_KEYS.map(key=>`${COUNT_LABELS[key]}: ${row.diagnostic_result?.counts?.[key]??'Not reported'}`).join(' · ')}</p>}
        {row.diagnostic_result?.stop_reason&&<p>Stop reason: {STOPS[row.diagnostic_result.stop_reason]}</p>}
        {row.refusal_reason&&<p>Diagnostic refused: {STOPS[row.refusal_reason]}.</p>}
      </article>)}
    </>}
    {error&&!opened&&<p role="alert">Saved diagnostic status could not be loaded.</p>}
  </section>;
}
