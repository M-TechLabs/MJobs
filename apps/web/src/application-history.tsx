import React, { useEffect, useRef, useState } from 'react';
import { api } from './api';
import { APPLICATION_PIPELINE_STATUSES } from './application-pipeline-status-filter';

export type ApplicationHistoryRow = {
  id:string;
  profile_id:string;
  title:string;
  company:string;
  state:string;
  target:string;
  document_version:number;
  pipeline_status?:string|null;
  pipeline_attribution?:string|null;
  external_reports?:unknown[];
};

export type ApplicationHistoryPage = {
  profile_id:string;
  applications:ApplicationHistoryRow[];
  total_count:number;
  limit:number;
  has_more:boolean;
  next_cursor:string|null;
};

export type ApplicationHistoryClient = {
  load:(profileId:string,limit:number,cursor:string|null)=>Promise<unknown>;
  summary:(profileId:string,applicationId:string)=>Promise<unknown>;
};

export const APPLICATION_HISTORY_PAGE_SIZE=40;

export const applicationHistoryClient:ApplicationHistoryClient={
  load:(profileId,limit,cursor)=>{
    const params=new URLSearchParams({view:'history',profile_id:profileId,limit:String(limit)});
    if(cursor)params.set('cursor',cursor);
    return api<unknown>(`/applications?${params}`);
  },
  summary:(profileId,applicationId)=>{
    const params=new URLSearchParams({view:'history',profile_id:profileId,history_application_id:applicationId});
    return api<unknown>(`/applications?${params}`);
  },
};

export function parseApplicationHistoryPage(value:unknown,profileId:string,limit=APPLICATION_HISTORY_PAGE_SIZE):ApplicationHistoryPage {
  if(!value||typeof value!=='object')throw new Error('APPLICATION_HISTORY_RESPONSE_INVALID');
  const row=value as Record<string,unknown>;
  if(row.profile_id!==profileId||!Array.isArray(row.applications)||row.applications.length>limit||
    !Number.isSafeInteger(row.total_count)||Number(row.total_count)<row.applications.length||
    row.limit!==limit||typeof row.has_more!=='boolean'||
    (row.next_cursor!==null&&typeof row.next_cursor!=='string')||
    (row.has_more&&!(typeof row.next_cursor==='string'&&row.next_cursor))||
    (!row.has_more&&row.next_cursor!==null)) {
    throw new Error(row.profile_id!==profileId?'APPLICATION_HISTORY_SCOPE_MISMATCH':'APPLICATION_HISTORY_RESPONSE_INVALID');
  }
  const applications=row.applications.map(item=>{
    if(!item||typeof item!=='object')throw new Error('APPLICATION_HISTORY_RESPONSE_INVALID');
    const app=item as Record<string,unknown>;
    if(app.profile_id!==profileId||typeof app.id!=='string'||!app.id||typeof app.title!=='string'||
      typeof app.company!=='string'||typeof app.state!=='string'||typeof app.target!=='string'||
      !Number.isSafeInteger(app.document_version)||
      (app.pipeline_status!==undefined&&app.pipeline_status!==null&&typeof app.pipeline_status!=='string')||
      (typeof app.pipeline_status==='string'&&
        !APPLICATION_PIPELINE_STATUSES.includes(app.pipeline_status as typeof APPLICATION_PIPELINE_STATUSES[number]))||
      (app.pipeline_attribution!==undefined&&app.pipeline_attribution!==null&&typeof app.pipeline_attribution!=='string')||
      (app.external_reports!==undefined&&!Array.isArray(app.external_reports))) {
      throw new Error('APPLICATION_HISTORY_RESPONSE_INVALID');
    }
    return app as ApplicationHistoryRow;
  });
  return {...row,applications} as ApplicationHistoryPage;
}

export async function loadApplicationHistorySummary(
  client:ApplicationHistoryClient,profileId:string,applicationId:string,
):Promise<ApplicationHistoryRow> {
  const value=await client.summary(profileId,applicationId);
  if(!value||typeof value!=='object')throw new Error('APPLICATION_HISTORY_RESPONSE_INVALID');
  const response=value as Record<string,unknown>;
  if(response.profile_id!==profileId||!response.application||typeof response.application!=='object')
    throw new Error(response.profile_id!==profileId?'APPLICATION_HISTORY_SCOPE_MISMATCH':'APPLICATION_HISTORY_RESPONSE_INVALID');
  const application=response.application as ApplicationHistoryRow;
  if(application.profile_id!==profileId||application.id!==applicationId||typeof application.title!=='string'||
    typeof application.company!=='string')throw new Error('APPLICATION_HISTORY_SCOPE_MISMATCH');
  return application;
}

function statusLabel(status:string) {
  if(status==='APPLIED')return 'Applied — reported by you';
  return status.split('_').map(word=>word[0]+word.slice(1).toLowerCase()).join(' ');
}

type ViewProps={
  profileId:string|null;
  page:ApplicationHistoryPage|null;
  pageNumber:number;
  loading:boolean;
  error:string|null;
  onRefresh:()=>void;
  onNext:()=>void;
  onPrevious:()=>void;
  onRetry?:()=>void;
  onOpenApplication:(id:string,row:ApplicationHistoryRow)=>void;
};

export function ApplicationHistoryView({profileId,page,pageNumber,loading,error,onRefresh,onNext,onPrevious,onRetry,
  onOpenApplication}:ViewProps) {
  if(!profileId)return <section className="panel" aria-label="Application history">
    <h2>Application history</h2><p>Select a profile to browse its logged applications.</p></section>;
  if(loading&&!page)return <section className="panel" aria-label="Application history" aria-busy="true">
    <h2>Application history</h2><p role="status">Loading application history…</p></section>;
  if(error&&!page)return <section className="panel" aria-label="Application history">
    <h2>Application history</h2><p role="alert">{error}</p>{onRetry&&<button type="button" onClick={onRetry}>Retry history</button>}</section>;
  const rows=page?.applications||[];
  const untracked=rows.filter(application=>!application.pipeline_status);
  const groups=[
    {key:'NOT_TRACKED',label:'Not tracked',rows:untracked},
    ...APPLICATION_PIPELINE_STATUSES.map(status=>({key:status,label:statusLabel(status),
      rows:rows.filter(application=>application.pipeline_status===status)})),
  ];
  return <section className="panel application-history" aria-label="Application history" aria-busy={loading}>
    <div className="toolbar"><div><h2>Application history</h2>
      <p>{page?.total_count||0} logged applications for this profile. Stages below show only this page; “Applied” is your report and does not verify employer receipt.</p>
      {page&&<p role="status" aria-live="polite">Page {pageNumber} · showing {rows.length} of {page.total_count} applications</p>}
    </div><button type="button" disabled={loading} onClick={onRefresh}>Refresh history</button></div>
    {error&&<p role="alert">{error}</p>}
    {loading&&<p role="status" aria-live="polite">Loading application page…</p>}
    {page&&rows.length===0?<p className="empty">No logged applications for this profile.</p>:page&&<div className="pipeline-columns">
      {groups.filter(group=>group.rows.length>0).map(group=><section className="pipeline-column" key={group.key} aria-label={`${group.label} on this page`}>
        <h3>{group.label} <span className="tag">{group.rows.length} on this page</span></h3>
        {group.rows.map(application=><article className="job-card" key={application.id}>
          <strong>{application.company}</strong><p>{application.title}</p>
          <p className="muted">{application.state} · documents v{application.document_version}</p>
          <button type="button" onClick={()=>onOpenApplication(application.id,application)}>
            Open {application.company} — {application.title}
          </button>
        </article>)}
      </section>)}
    </div>}
    <div className="toolbar" role="region" aria-label="Application history pagination">
      <button type="button" disabled={loading||pageNumber<=1} onClick={onPrevious}>Previous applications</button>
      <button type="button" disabled={loading||!page?.has_more||!page.next_cursor} onClick={onNext}>Next applications</button>
      {page?.has_more&&<span className="muted">More applications are available.</span>}
    </div>
  </section>;
}

export function ApplicationHistory({profileId,onOpenApplication,client=applicationHistoryClient}: {
  profileId:string|null;
  onOpenApplication:(id:string,row:ApplicationHistoryRow)=>void;
  client?:ApplicationHistoryClient;
}) {
  const [page,setPage]=useState<ApplicationHistoryPage|null>(null);
  const [loadedProfileId,setLoadedProfileId]=useState<string|null>(null);
  const [pageNumber,setPageNumber]=useState(1);
  const [loading,setLoading]=useState(false);
  const [error,setError]=useState<{profileId:string|null;message:string}|null>(null);
  const cursors=useRef<(string|null)[]>([null]);
  const requestSequence=useRef(0);
  const profileRef=useRef(profileId);
  profileRef.current=profileId;

  useEffect(()=>{
    const sequence=++requestSequence.current;
    cursors.current=[null];setPage(null);setLoadedProfileId(null);setPageNumber(1);setError(null);
    if(!profileId){setLoading(false);return()=>{if(requestSequence.current===sequence)requestSequence.current++;};}
    setLoading(true);
    void client.load(profileId,APPLICATION_HISTORY_PAGE_SIZE,null).then(value=>{
      const result=parseApplicationHistoryPage(value,profileId);
      if(sequence===requestSequence.current&&profileRef.current===profileId){setPage(result);setLoadedProfileId(profileId);setError(null);}
    }).catch(reason=>{
      if(sequence===requestSequence.current&&profileRef.current===profileId)
        setError({profileId,message:reason instanceof Error?reason.message:'Application history could not be loaded.'});
    }).finally(()=>{
      if(sequence===requestSequence.current&&profileRef.current===profileId)setLoading(false);
    });
    return()=>{if(requestSequence.current===sequence)requestSequence.current++;};
  },[profileId,client]);

  async function loadPage(cursor:string|null,nextPageNumber:number) {
    if(!profileId||loading)return;
    const requestedProfile=profileId;
    const sequence=++requestSequence.current;
    setLoading(true);setError(null);
    try {
      const result=parseApplicationHistoryPage(
        await client.load(requestedProfile,APPLICATION_HISTORY_PAGE_SIZE,cursor),requestedProfile,
      );
      if(sequence!==requestSequence.current||profileRef.current!==requestedProfile)return;
      cursors.current=cursors.current.slice(0,nextPageNumber-1);
      cursors.current[nextPageNumber-1]=cursor;
      setPage(result);setLoadedProfileId(requestedProfile);setPageNumber(nextPageNumber);
    } catch(reason) {
      if(sequence===requestSequence.current&&profileRef.current===requestedProfile)
        setError({profileId:requestedProfile,message:reason instanceof Error?reason.message:'Application history could not be loaded.'});
    } finally {
      if(sequence===requestSequence.current&&profileRef.current===requestedProfile)setLoading(false);
    }
  }

  const next=()=>{
    if(page?.next_cursor&&page.has_more)void loadPage(page.next_cursor,pageNumber+1);
  };
  const previous=()=>{
    if(pageNumber>1)void loadPage(cursors.current[pageNumber-2]??null,pageNumber-1);
  };
  const refresh=()=>{
    cursors.current=[null];setPage(null);setLoadedProfileId(null);setPageNumber(1);void loadPage(null,1);
  };
  const visiblePage=loadedProfileId===profileId?page:null;
  const visibleError=error?.profileId===profileId?error.message:null;
  const visibleLoading=loading||!!profileId&&loadedProfileId!==profileId&&!visibleError;
  return <ApplicationHistoryView profileId={profileId} page={visiblePage} pageNumber={pageNumber} loading={visibleLoading}
    error={visibleError} onRefresh={refresh} onNext={next} onPrevious={previous}
    onRetry={refresh} onOpenApplication={onOpenApplication}/>;
}
