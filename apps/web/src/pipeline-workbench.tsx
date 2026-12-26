import React, { useEffect, useState } from 'react';
import { formatMatchScore } from './match-category';
import { api } from './api';
import { Button, EmptyState, ErrorState, Field, PageHeader, SkeletonRows, StatusChip } from './ui/components';
import './pipeline-workbench.css';

export const PIPELINE_STAGES = [
  'DISCOVERED','NEEDS_SCORING','NEEDS_REVIEW','READY_TO_PREPARE','PREPARING','PREPARED','TRACKING',
] as const;
export type PipelineStage = typeof PIPELINE_STAGES[number];
export type PipelineNextAction = 'REVIEW_MATCH'|'PREPARE'|'WAIT_FOR_OPERATION'|'OPEN_APPLICATION'|'REVIEW_ROUTE'|'NONE';
export const PIPELINE_OPERATION_STATES = ['QUEUED','RUNNING','COMPLETED','FAILED','BLOCKED','CANCELLED','DEAD_LETTERED','DISCARDED'] as const;
export type PipelineOperationState = typeof PIPELINE_OPERATION_STATES[number];
export type PipelineWorkbenchItem = {
  job_id:string;
  title:string;
  company:string;
  score:number|null;
  application_id:string|null;
  stage:PipelineStage;
  blockers:Array<{code:string;message:string}>;
  can_prepare:boolean;
  fingerprint:string|null;
  route_id:string|null;
  next_action:PipelineNextAction;
  operation_id?:string|null;
};
export type PipelineWorkbenchResponse = {
  profile_id:string;
  profile_version:string;
  items:PipelineWorkbenchItem[];
  counts:{total:number;by_stage:Partial<Record<PipelineStage,number>>};
  scoring_operation:{operation_id:string;state:PipelineOperationState}|null;
};
export type PipelinePrepareRequest = {request_id:string;expected_profile_version:string;fingerprint:string};
export type PipelinePrepareAcknowledgement = {request_id:string;job_id:string;operation_id:string;state:PipelineOperationState;next_action:'REFRESH_WORKBENCH'};
export type PipelineWorkbenchClient = {
  prepare:(profileId:string,jobId:string,body:PipelinePrepareRequest)=>Promise<unknown>;
};

const STAGE_LABELS:Record<PipelineStage,string> = {
  DISCOVERED:'Newly discovered',
  NEEDS_SCORING:'Needs scoring',
  NEEDS_REVIEW:'Needs review',
  READY_TO_PREPARE:'Ready to prepare',
  PREPARING:'Preparation in progress',
  PREPARED:'Prepared',
  TRACKING:'Tracking',
};
const NEXT_ACTION_LABELS:Record<PipelineNextAction,string> = {
  REVIEW_MATCH:'Review match and requirements',
  PREPARE:'Prepare application documents',
  WAIT_FOR_OPERATION:'Wait for preparation to finish',
  OPEN_APPLICATION:'Open existing application',
  REVIEW_ROUTE:'Review application route',
  NONE:'No next action recorded',
};
const SAFE_BLOCKERS:Record<string,string> = {
  SCORE_MISSING:'This job needs a current profile score.',
  SCORE_STALE:'The profile changed since this job was scored.',
  SCORE_INVALID:'The stored profile score is not usable.',
  JOB_CLOSED:'This job is marked closed, filled, expired, or removed.',
  DOCUMENTS_MISSING:'Resume and cover letter have not been prepared.',
  DOCUMENTS_STALE:'Prepared documents use an older profile version.',
  DOCUMENTS_INCOMPLETE:'Resume and cover letter are not both available.',
  FACTS_UNVERIFIED:'At least one verified, approved profile fact is required.',
  ROUTE_UNAVAILABLE:'No usable application route is available.',
  ROUTE_REVIEW_REQUIRED:'Choose the application route that matches this posting.',
  ROUTE_SELECTION_REQUIRED:'Choose an application route before preparing.',
  MOCK_ROUTE_IN_PERSONAL_MODE:'Fixture routes are unavailable in personal mode.',
  APPLICATION_STATE_LOCKED:'The existing application state needs review.',
  PREPARATION_FAILED:'The last preparation attempt failed and needs review.',
  DISCOVERY_RUNNING:'A current profile scoring operation is still running.',
  WORKSPACE_MODE_UNAVAILABLE:'Bind this workspace to an operation mode before preparing.',
};
const STAGE_FILTERS = ['ALL',...PIPELINE_STAGES] as const;
type StageFilter = typeof STAGE_FILTERS[number];

function isRecord(value:unknown):value is Record<string,unknown> {
  return typeof value==='object'&&value!==null&&!Array.isArray(value);
}
function boundedText(value:unknown,max=400):string|null {
  if(typeof value!=='string'||value.length>max)return null;
  return value.replace(/[\u0000-\u001f\u007f]/g,' ').replace(/\s+/g,' ').trim();
}
function isStage(value:unknown):value is PipelineStage {
  return typeof value==='string'&&(PIPELINE_STAGES as readonly string[]).includes(value);
}
function isNextAction(value:unknown):value is PipelineNextAction {
  return value==='REVIEW_MATCH'||value==='PREPARE'||value==='WAIT_FOR_OPERATION'||
    value==='OPEN_APPLICATION'||value==='REVIEW_ROUTE'||value==='NONE';
}
function isPipelineOperationState(value:unknown):value is PipelineOperationState {
  return typeof value==='string'&&(PIPELINE_OPERATION_STATES as readonly string[]).includes(value);
}
function validOptionalId(value:unknown):value is string|null {
  return value===null||(typeof value==='string'&&value.length>0&&value.length<=200);
}
function validCount(value:unknown):value is number {
  return Number.isInteger(value)&&typeof value==='number'&&value>=0&&value<=1_000_000;
}

export function parsePipelineWorkbench(value:unknown,profileId:string):PipelineWorkbenchResponse {
  if(!isRecord(value)||value.profile_id!==profileId)throw new Error('PIPELINE_SCOPE_MISMATCH');
  if(typeof value.profile_version!=='string'||!value.profile_version||value.profile_version.length>128||
     !Array.isArray(value.items)||value.items.length>500||!isRecord(value.counts)||
     !validCount(value.counts.total)||!isRecord(value.counts.by_stage))throw new Error('PIPELINE_RESPONSE_INVALID');
  const byStage:Partial<Record<PipelineStage,number>>={};
  for(const [key,count] of Object.entries(value.counts.by_stage)) {
    if(!isStage(key)||!validCount(count))throw new Error('PIPELINE_RESPONSE_INVALID');
    byStage[key]=count;
  }
  const items:PipelineWorkbenchItem[]=[];
  const jobIds=new Set<string>();
  for(const row of value.items) {
    if(!isRecord(row)||typeof row.job_id!=='string'||!row.job_id||row.job_id.length>200||jobIds.has(row.job_id)||
       typeof row.title!=='string'||row.title.length>300||typeof row.company!=='string'||row.company.length>300||
       !(row.score===null||(typeof row.score==='number'&&Number.isFinite(row.score)&&row.score>=0&&row.score<=100))||
       !validOptionalId(row.application_id)||!isStage(row.stage)||!Array.isArray(row.blockers)||row.blockers.length>20||
       typeof row.can_prepare!=='boolean'||!validOptionalId(row.fingerprint)||!validOptionalId(row.route_id)||
       !isNextAction(row.next_action)||!(row.operation_id===undefined||validOptionalId(row.operation_id))) {
      throw new Error('PIPELINE_RESPONSE_INVALID');
    }
    const blockers:Array<{code:string;message:string}>=[];
    for(const blocker of row.blockers) {
      if(!isRecord(blocker))throw new Error('PIPELINE_RESPONSE_INVALID');
      const code=boundedText(blocker.code,100);
      const message=boundedText(blocker.message,400);
      if(!code||!message||SAFE_BLOCKERS[code]!==message)throw new Error('PIPELINE_RESPONSE_INVALID');
      blockers.push({code,message});
    }
    jobIds.add(row.job_id);
    items.push({
      job_id:row.job_id,
      title:boundedText(row.title,300)||'Job title unavailable',
      company:boundedText(row.company,300)||'Company unavailable',
      score:row.score,
      application_id:row.application_id,
      stage:row.stage,
      blockers,
      can_prepare:row.can_prepare&&row.stage==='READY_TO_PREPARE'&&typeof row.fingerprint==='string'&&!!row.fingerprint,
      fingerprint:row.fingerprint,
      route_id:row.route_id,
      next_action:row.next_action,
      ...(row.operation_id!==undefined?{operation_id:row.operation_id}:{}),
    });
  }
  // Counts by stage describe the bounded page; total describes the whole profile.
  // Never render an inconsistent page as a complete or authoritative inventory.
  if(value.counts.total<items.length||PIPELINE_STAGES.some(
    stage=>(byStage[stage]||0)!==items.filter(item=>item.stage===stage).length
  ))throw new Error('PIPELINE_RESPONSE_INVALID');
  const scoring=value.scoring_operation;
  if(scoring===undefined||(scoring!==null&&(!isRecord(scoring)||typeof scoring.operation_id!=='string'||!scoring.operation_id||
    scoring.operation_id.length>200||!isPipelineOperationState(scoring.state))))throw new Error('PIPELINE_RESPONSE_INVALID');
  return {profile_id:profileId,profile_version:value.profile_version,items,counts:{total:value.counts.total,by_stage:byStage},
    scoring_operation:scoring?{operation_id:scoring.operation_id as string,state:scoring.state as PipelineOperationState}:null};
}

export async function queuePipelineScoring(profileId:string,requestId:string,
  send:(body:{profile_id:string;request_id:string})=>Promise<unknown>):Promise<{operation_id:string;state:PipelineOperationState}> {
  if(!profileId||!requestId)throw new Error('PIPELINE_SCORING_INVALID');
  const response=await send({profile_id:profileId,request_id:requestId});
  if(!isRecord(response)||typeof response.operation_id!=='string'||!response.operation_id||response.operation_id.length>200||
    !isPipelineOperationState(response.state))throw new Error('PIPELINE_SCORING_ACK_INVALID');
  return {operation_id:response.operation_id,state:response.state};
}

export function pipelineScoringNotice(state:PipelineOperationState):string {
  if(state==='QUEUED'||state==='RUNNING')return 'Scores are refreshing for this profile. Preparation waits until scoring finishes.';
  if(state==='COMPLETED')return 'Score refresh completed. Readiness reflects the saved scores for this profile.';
  return 'Score refresh did not complete. Review readiness, then refresh scores again when ready.';
}

export async function queuePipelinePreparation(
  client:PipelineWorkbenchClient,
  profileId:string,
  profileVersion:string,
  item:PipelineWorkbenchItem,
  requestId:string,
):Promise<PipelinePrepareAcknowledgement> {
  if(!profileId||!profileVersion||!requestId||!item.can_prepare||item.stage!=='READY_TO_PREPARE'||!item.fingerprint) {
    throw new Error('PIPELINE_ITEM_NOT_READY');
  }
  const body={request_id:requestId,expected_profile_version:profileVersion,fingerprint:item.fingerprint};
  const response=await client.prepare(profileId,item.job_id,body);
  if(!isRecord(response)||response.request_id!==requestId||response.job_id!==item.job_id||
     typeof response.operation_id!=='string'||!response.operation_id||response.operation_id.length>200||
     !isPipelineOperationState(response.state)||response.next_action!=='REFRESH_WORKBENCH') {
    throw new Error('PIPELINE_QUEUE_ACK_INVALID');
  }
  return {request_id:requestId,job_id:item.job_id,operation_id:response.operation_id,state:response.state,next_action:'REFRESH_WORKBENCH'};
}

export function requestIdForPipelinePreparation(
  requestIds:Map<string,string>,profileId:string,jobId:string,createId:()=>string=()=>crypto.randomUUID(),
):string {
  const key=`${profileId}\u0000${jobId}`;
  const existing=requestIds.get(key);
  if(existing)return existing;
  const requestId=createId();
  if(!requestId||requestId.length>200)throw new Error('PIPELINE_REQUEST_ID_INVALID');
  requestIds.set(key,requestId);
  return requestId;
}

export function pipelinePreparationNotice(state:PipelineOperationState):string {
  switch(state) {
    case 'QUEUED':return 'Preparation queued. It has not been submitted.';
    case 'RUNNING':return 'Preparation is in progress. It has not been submitted.';
    case 'COMPLETED':return 'Preparation completed. No employer submission was made.';
    case 'FAILED':return 'Preparation failed. Refresh readiness to review safe reasons. No employer submission was made.';
    case 'BLOCKED':return 'Preparation is blocked. Refresh readiness to review safe reasons. No employer submission was made.';
    case 'CANCELLED':return 'Preparation was cancelled. No employer submission was made.';
    case 'DEAD_LETTERED':return 'Preparation stopped after repeated failures. Refresh readiness to review safe reasons. No employer submission was made.';
    case 'DISCARDED':return 'Preparation was discarded. No employer submission was made.';
  }
}

const apiClient:PipelineWorkbenchClient&{load:(profileId:string)=>Promise<unknown>}={
  load:(profileId)=>api<unknown>(`/profiles/${encodeURIComponent(profileId)}/pipeline-workbench`),
  prepare:(profileId,jobId,body)=>api<unknown>(
    `/profiles/${encodeURIComponent(profileId)}/pipeline-workbench/${encodeURIComponent(jobId)}/prepare`,
    {method:'POST',body:JSON.stringify(body)},
  ),
};

type ViewProps={
  profileId:string|null;
  workbench:PipelineWorkbenchResponse|null;
  loading:boolean;
  error:boolean;
  notice?:string|null;
  actionError?:string|null;
  stageFilter?:StageFilter;
  onStageFilter?:(value:StageFilter)=>void;
  onRetry:()=>void;
  onPrepare:(item:PipelineWorkbenchItem)=>void;
  onOpenApplication?:(applicationId:string)=>void;
  busyJobId?:string|null;
  onRefreshScores?:()=>void;
  scoringBusy?:boolean;
};

function selectedItems(items:PipelineWorkbenchItem[],filter:StageFilter):PipelineWorkbenchItem[] {
  return filter==='ALL'?items:items.filter(item=>item.stage===filter);
}

function matchGrade(score:number):{level:1|2|3;toneClass:string} {
  if(score>=75)return {level:3,toneClass:'is-strong'};
  if(score>=50)return {level:2,toneClass:'is-fair'};
  return {level:1,toneClass:'is-weak'};
}

export function PipelineWorkbenchView({profileId,workbench,loading,error,notice,actionError,stageFilter='ALL',onStageFilter,
  onRetry,onPrepare,onOpenApplication,busyJobId,onRefreshScores,scoringBusy}:ViewProps) {
  if(!profileId)return <section className="pipeline-workbench" aria-label="Pipeline workbench">
    <PageHeader headingLevel={2} title="Pipeline workbench" description="Readiness and local preparation steps for each saved job."/>
    <EmptyState title="Select a profile to view its pipeline" reason="Pipeline readiness is profile-specific and depends on approved facts, routes, and saved documents."/>
  </section>;
  if(loading)return <section className="pipeline-workbench" aria-label="Pipeline workbench" aria-busy="true">
    <PageHeader headingLevel={2} title="Pipeline workbench" description="Loading readiness for the active profile."/>
    {notice&&<p className="notice" role="status">{notice}</p>}
    <p className="pipeline-sr-only" role="status">Loading pipeline readiness…</p>
    <SkeletonRows count={4}/>
  </section>;
  if(error)return <section className="pipeline-workbench" aria-label="Pipeline workbench">
    <PageHeader headingLevel={2} title="Pipeline workbench"/>
    <ErrorState title="Pipeline readiness unavailable" problem="Pipeline readiness could not be loaded for this profile."
      recovery="Retry the request. If the issue persists, confirm the local API service is running."
      action={<Button variant="secondary" type="button" onClick={onRetry}>Retry</Button>}/>
  </section>;
  if(!workbench)return <section className="pipeline-workbench" aria-label="Pipeline workbench">
    <PageHeader headingLevel={2} title="Pipeline workbench"/>
    <ErrorState title="Pipeline readiness unavailable" problem="Pipeline readiness is unavailable."
      recovery="Reload readiness for this profile to check saved jobs and blockers."
      action={<Button variant="secondary" type="button" onClick={onRetry}>Retry</Button>}/>
  </section>;
  if(workbench.profile_id!==profileId)return <section className="pipeline-workbench" aria-label="Pipeline workbench">
    <PageHeader headingLevel={2} title="Pipeline workbench"/>
    <ErrorState title="Profile scope mismatch" problem="This workbench does not match the selected profile. Reload before viewing."
      recovery="Reload the pipeline so readiness reflects only the active profile."
      action={<Button variant="secondary" type="button" onClick={onRetry}>Reload pipeline</Button>}/>
  </section>;

  const visible=selectedItems(workbench.items,stageFilter);
  const scoringActive=scoringBusy||['QUEUED','RUNNING'].includes(workbench.scoring_operation?.state||'');
  const preparingActive=workbench.items.some(item=>item.stage==='PREPARING');
  const groups=stageFilter==='ALL'?PIPELINE_STAGES:[stageFilter];
  const populatedStages=PIPELINE_STAGES.filter(stage=>(workbench.counts.by_stage[stage]||0)>0);
  const description=`${workbench.counts.total} jobs in this profile.${
    workbench.counts.total>workbench.items.length
      ? ` Showing ${workbench.items.length} of ${workbench.counts.total} jobs; readiness counts cover only displayed jobs.`
      : ''
  } Readiness is profile-specific and may change when facts, routes, or documents change.`;

  return <section className="pipeline-workbench" aria-label="Pipeline workbench">
    <PageHeader headingLevel={2} title="Pipeline workbench" description={description}
      action={<div className="pipeline-header-actions">
        {onRefreshScores&&<Button variant="quiet" size="small" type="button" onClick={onRefreshScores}
          disabled={scoringActive||!!busyJobId||preparingActive}>Refresh all scores for this profile</Button>}
        <Button variant="secondary" size="small" type="button" onClick={onRetry}>Refresh readiness</Button>
      </div>}/>
    {onRefreshScores&&<p className="pipeline-header-note">Re-score known jobs using this profile. No new source collection or employer submission.</p>}
    {workbench.scoring_operation&&<p className="pipeline-status-line" role="status">{pipelineScoringNotice(workbench.scoring_operation.state)}</p>}
    {notice&&<p className="notice" role="status">{notice}</p>}
    {actionError&&<ErrorState title="Action could not be completed" problem={actionError}
      recovery="Refresh readiness to review current blockers before retrying."/>}
    <div className="pipeline-filter-bar">
      <div className="pipeline-filter-select">
        <Field id="pipeline-readiness-filter" label="Group by readiness">
          <select aria-label="Group by readiness" value={stageFilter} onChange={event=>onStageFilter?.(event.target.value as StageFilter)}>
            <option value="ALL">All readiness groups</option>
            {PIPELINE_STAGES.map(stage=><option key={stage} value={stage}>{STAGE_LABELS[stage]}</option>)}
          </select>
        </Field>
      </div>
      {populatedStages.length>0&&<div className="pipeline-stage-counts" role="group" aria-label="Filter by readiness stage">
        {populatedStages.map(stage=>{
          const count=workbench.counts.by_stage[stage]||0;
          const active=stageFilter===stage;
          return <button type="button" key={stage}
            className={`pipeline-stage-count-item num${active?' is-active':''}`}
            aria-pressed={active} disabled={!onStageFilter}
            onClick={()=>onStageFilter?.(active?'ALL':stage)}>
            {STAGE_LABELS[stage]}: {count}
          </button>;
        })}
      </div>}
    </div>
    {stageFilter!=='ALL'&&<p className="pipeline-filter-status" role="status" aria-live="polite">
      Showing {visible.length} of {workbench.items.length} displayed jobs in {STAGE_LABELS[stageFilter]}.
    </p>}
    {!visible.length?<EmptyState
      title={workbench.items.length===0?'No jobs in this pipeline yet':'No jobs in this readiness group'}
      reason={workbench.items.length===0
        ? 'No jobs are available in this profile’s pipeline yet.'
        : 'No jobs match this readiness group.'}
      action={stageFilter!=='ALL'&&onStageFilter
        ?<Button variant="secondary" size="small" type="button" onClick={()=>onStageFilter('ALL')}>Show all readiness groups</Button>
        :undefined}/>
      : <div className="pipeline-stage-groups">{groups.map(stage=>{
        const rows=visible.filter(item=>item.stage===stage);
        if(!rows.length)return null;
        return <section key={stage} className="ledger-section pipeline-stage-group" aria-label={STAGE_LABELS[stage]}>
          <div className="ledger-section-heading pipeline-group-heading">
            <h3>{STAGE_LABELS[stage]}</h3>
            <span className="pipeline-stage-count num">{workbench.counts.by_stage[stage]||rows.length}</span>
          </div>
          <div className="pipeline-table-head" aria-hidden="true">
            <span>Role &amp; company</span>
            <span>Match</span>
            <span>Next action</span>
            <span className="pipeline-head-action">Action</span>
          </div>
          <ul className="pipeline-workbench-items">{rows.map(item=>{
            const busy=busyJobId===item.job_id;
            const scoreLabel=formatMatchScore(item.score);
            const grade=item.score===null?null:matchGrade(item.score);
            return <li key={item.job_id} className="fact pipeline-record-row">
              <div className="pipeline-cell-role">
                <h3>{item.title}</h3>
                <p className="pipeline-company">{item.company}</p>
              </div>
              <div className="pipeline-cell-match">
                {grade!==null&&scoreLabel!==null
                  ?<div className={`pipeline-grade ${grade.toneClass}`}>
                    <StatusChip variant="grade" gradeLevel={grade.level}>{scoreLabel}</StatusChip>
                  </div>
                  :<StatusChip variant="attribute">Unknown score — not treated as zero</StatusChip>}
              </div>
              <div className="pipeline-cell-action-detail">
                <p className="pipeline-next-action"><span className="pipeline-sr-only">Next action: </span>{NEXT_ACTION_LABELS[item.next_action]}</p>
                {item.blockers.length
                  ?<details className="pipeline-diagnostics">
                    <summary>
                      Readiness details
                      <span className="pipeline-diagnostics-count num"> · {item.blockers.length} {item.blockers.length===1?'reason':'reasons'}</span>
                      <span className="pipeline-sr-only"> for {item.title}</span>
                    </summary>
                    <ul className="pipeline-blockers" aria-label={`Readiness reasons for ${item.title}`}>
                      {item.blockers.map((blocker,index)=><li key={`${blocker.code}-${index}`}>{blocker.message}</li>)}
                    </ul>
                  </details>
                  : item.can_prepare
                    ?<p className="pipeline-reason">Readiness checks passed for the current profile version.</p>
                    :<p className="pipeline-reason">No additional readiness reason was recorded.</p>}
              </div>
              <div className="pipeline-workbench-actions">
                {item.can_prepare&&item.stage==='READY_TO_PREPARE'&&<Button variant="primary" size="small" type="button"
                  loading={busy} disabled={busy||!!busyJobId||scoringActive} onClick={()=>onPrepare(item)}>
                  {busy?'Queueing preparation…':'Prepare application documents'}
                </Button>}
                {item.application_id&&onOpenApplication&&<Button variant="secondary" size="small" type="button"
                  onClick={()=>onOpenApplication(item.application_id!)}>
                  Open existing application
                </Button>}
              </div>
            </li>;
          })}</ul>
        </section>;
      })}</div>}
    <p className="pipeline-disclaimer">Preparing documents only creates local application materials. Queue acceptance is not employer submission or confirmation.</p>
  </section>;
}

export function PipelineWorkbench({profileId,onOpenApplication}:{profileId:string|null;onOpenApplication?:(applicationId:string)=>void}) {
  const [attempt,setAttempt]=useState(0);
  const [loaded,setLoaded]=useState<PipelineWorkbenchResponse|null>(null);
  const [loadedProfileId,setLoadedProfileId]=useState<string|null>(null);
  const [loading,setLoading]=useState(!!profileId);
  const [errorProfileId,setErrorProfileId]=useState<string|null>(null);
  const [actionError,setActionError]=useState<{profileId:string;text:string}|null>(null);
  const [notice,setNotice]=useState<{profileId:string;text:string}|null>(null);
  const [busyJobId,setBusyJobId]=useState<string|null>(null);
  const [stageFilter,setStageFilter]=useState<StageFilter>('ALL');
  const requestIds=React.useRef(new Map<string,string>());
  const [scoringBusy,setScoringBusy]=useState(false);
  const scoringRequests=React.useRef(new Map<string,string>());
  const scope=React.useRef({profileId});
  if(scope.current.profileId!==profileId)scope.current={profileId};

  useEffect(()=>{
    let current=true;
    setErrorProfileId(null);
    setScoringBusy(false);
    if(!profileId){setLoaded(null);setLoadedProfileId(null);setLoading(false);setBusyJobId(null);setStageFilter('ALL');return ()=>{current=false;};}
    setLoading(true);
    setLoaded(null);
    setLoadedProfileId(null);
    setBusyJobId(null);
    setStageFilter('ALL');
    void apiClient.load(profileId).then(value=>{
      const result=parsePipelineWorkbench(value,profileId);
      if(current){setLoaded(result);setLoadedProfileId(profileId);}
    }).catch(()=>{if(current)setErrorProfileId(profileId);})
      .finally(()=>{if(current)setLoading(false);});
    return ()=>{current=false;};
  },[profileId,attempt]);

  const polling=loadedProfileId===profileId&&!!loaded&&(
    ['QUEUED','RUNNING'].includes(loaded.scoring_operation?.state||'')||loaded.items.some(item=>item.stage==='PREPARING'));
  useEffect(()=>{
    if(!profileId||!polling)return;
    let active=true;
    let timer:ReturnType<typeof setTimeout>;
    const poll=async()=>{
      try {
        const result=parsePipelineWorkbench(await apiClient.load(profileId),profileId);
        if(active){setLoaded(result);setLoadedProfileId(profileId);setNotice(null);timer=setTimeout(poll,1000);}
      } catch {if(active){setLoaded(null);setErrorProfileId(profileId);}}
    };
    timer=setTimeout(poll,1000);
    return()=>{active=false;clearTimeout(timer);};
  },[profileId,attempt,polling]);

  async function refreshScores() {
    if(!profileId||scoringBusy||busyJobId)return;
    const activeScope=scope.current;
    const key=`mjobs-pipeline-score-request:${profileId}`;
    let requestId=scoringRequests.current.get(profileId);
    try {
      requestId=requestId||sessionStorage.getItem(key)||crypto.randomUUID();
      sessionStorage.setItem(key,requestId);
      scoringRequests.current.set(profileId,requestId);
    } catch {
      setActionError({profileId,text:'Browser storage is unavailable. Enable session storage before refreshing scores so interrupted requests can be recovered.'});
      return;
    }
    setScoringBusy(true);setActionError(null);
    try {
      await queuePipelineScoring(profileId,requestId,body=>api<unknown>('/matches',{method:'POST',body:JSON.stringify(body)}));
      try {
        sessionStorage.removeItem(key);
        scoringRequests.current.delete(profileId);
      } catch {
        if(scope.current===activeScope)setActionError({profileId,text:'The saved refresh request could not be cleared. A retry will recover that same request.'});
      }
      if(scope.current===activeScope)setAttempt(value=>value+1);
    } catch {
      if(scope.current===activeScope){
        setActionError({profileId,text:'Score refresh could not be confirmed. Saved progress is shown below; retry uses the same request.'});
        setAttempt(value=>value+1);
      }
    } finally {if(scope.current===activeScope)setScoringBusy(false);}
  }

  async function prepare(item:PipelineWorkbenchItem) {
    if(!profileId||!loaded||loadedProfileId!==profileId||busyJobId||scoringBusy||
      ['QUEUED','RUNNING'].includes(loaded.scoring_operation?.state||''))return;
    const activeProfile=profileId;
    const activeScope=scope.current;
    const requestId=requestIdForPipelinePreparation(requestIds.current,activeProfile,item.job_id);
    setBusyJobId(item.job_id);setActionError(null);
    try {
      const acknowledgement=await queuePipelinePreparation(apiClient,activeProfile,loaded.profile_version,item,requestId);
      if(scope.current!==activeScope)return;
      requestIds.current.delete(`${activeProfile}\u0000${item.job_id}`);
      setNotice({profileId:activeProfile,text:pipelinePreparationNotice(acknowledgement.state)});
      setAttempt(value=>value+1);
    } catch {
      if(scope.current===activeScope)setActionError({profileId:activeProfile,text:'Readiness may have changed or preparation could not be queued. Refresh to review the latest reasons.'});
    } finally {
      if(scope.current===activeScope)setBusyJobId(null);
    }
  }

  const activeNotice=notice?.profileId===profileId?notice.text:null;
  const activeActionError=actionError?.profileId===profileId?actionError.text:null;
  const activeError=errorProfileId===profileId;
  const visibleWorkbench=loadedProfileId===profileId?loaded:null;
  return <PipelineWorkbenchView profileId={profileId} workbench={visibleWorkbench} loading={loading||!!profileId&&!visibleWorkbench&&!activeError}
    error={activeError} notice={activeNotice} actionError={activeActionError} stageFilter={stageFilter} onStageFilter={setStageFilter}
    onRetry={()=>{setActionError(null);setAttempt(value=>value+1);}} onPrepare={item=>void prepare(item)} onOpenApplication={onOpenApplication}
    busyJobId={busyJobId} onRefreshScores={()=>void refreshScores()} scoringBusy={scoringBusy}/>;
}
