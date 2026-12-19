import React,{useCallback,useEffect,useRef,useState} from 'react';
import {api} from './api';
import {OperationProgress,type OperationProgressRecord} from './operation-progress';
import type {DiagnosticRequest} from './browser-diagnostic-action';

type ProgressResponse={operations:OperationProgressRecord[]};
type ProgressRequest=(path:string)=>Promise<ProgressResponse>;
type ProgressStream={
  onmessage:((event:MessageEvent)=>unknown)|null;
  onopen:((event:Event)=>unknown)|null;
  onerror:((event:Event)=>unknown)|null;
  close:()=>void;
};
type ProgressStreamFactory=(path:string)=>ProgressStream|null;
const defaultProgressRequest:ProgressRequest=path=>api<ProgressResponse>(path);
const defaultProgressStreamFactory:ProgressStreamFactory=path=>
  typeof EventSource==='undefined'?null:new EventSource(path);
const POLL_INTERVAL_MS=2000;
const MAX_ERROR_BACKOFF_MS=30000;
const ACTIVE_STATES=new Set(['QUEUED','RUNNING','PENDING','RETRY_PENDING','RETRYING','SCHEDULED','WAITING','CANCEL_REQUESTED']);
type ProgressProps={profileId:string|null;request?:ProgressRequest;streamFactory?:ProgressStreamFactory;diagnosticRequest?:DiagnosticRequest};
export function OperationProgressConnected({profileId,request=defaultProgressRequest,
  streamFactory=defaultProgressStreamFactory,diagnosticRequest}:ProgressProps){
  // A profile switch immediately unmounts its previous view. Track outstanding
  // reads by scope so a delayed old response cannot block a different profile.
  const requestsInFlight=useRef(new Set<string>());
  return <ProfileProgress key={profileId===null?'none':JSON.stringify(profileId)} profileId={profileId}
    request={request} streamFactory={streamFactory} diagnosticRequest={diagnosticRequest} requestsInFlight={requestsInFlight.current}/>;
}
function ProfileProgress({profileId,request,streamFactory,diagnosticRequest,requestsInFlight}:{profileId:string|null;request:ProgressRequest;streamFactory:ProgressStreamFactory;diagnosticRequest?:DiagnosticRequest;requestsInFlight:Set<string>}){
  const [generation,setGeneration]=useState(0);
  const [state,setState]=useState<{loading:boolean;error:boolean;operations:OperationProgressRecord[]}>({loading:false,error:false,operations:[]});
  const refresh=useCallback(()=>setGeneration(value=>value+1),[]);
  useEffect(()=>{
    let active=true;
    let fallbackEnabled=false;
    let timer:ReturnType<typeof setTimeout>|undefined;
    let errorBackoff=POLL_INTERVAL_MS;
    let fallbackEpoch=0;
    let stream:ProgressStream|null=null;
    const clearTimer=()=>{if(timer!==undefined){clearTimeout(timer);timer=undefined;}};
    const schedule=(delay:number)=>{
      if(!active||!profileId||!fallbackEnabled)return;
      clearTimer();
      timer=setTimeout(load,delay);
    };
    const load=()=>{
      if(!active||!profileId||!fallbackEnabled)return;
      if(requestsInFlight.has(profileId)){schedule(100);return;}
      const epoch=fallbackEpoch;
      requestsInFlight.add(profileId);
      setState(current=>({loading:current.operations.length===0,error:false,operations:current.operations}));
      void Promise.resolve().then(()=>request(`/profiles/${encodeURIComponent(profileId)}/operations/progress`)).then(value=>{
        if(!value||!Array.isArray(value.operations))throw new Error('OPERATIONS_RESPONSE_INVALID');
        if(!active||epoch!==fallbackEpoch)return;
        errorBackoff=POLL_INTERVAL_MS;
        setState({loading:false,error:false,operations:value.operations});
        schedule(value.operations.some(operation=>ACTIVE_STATES.has(operation.state))
          ?POLL_INTERVAL_MS:MAX_ERROR_BACKOFF_MS);
      }).catch(()=>{
        if(!active||epoch!==fallbackEpoch)return;
        setState(current=>({loading:false,error:true,operations:current.operations}));
        schedule(errorBackoff);
        errorBackoff=Math.min(errorBackoff*2,MAX_ERROR_BACKOFF_MS);
      }).finally(()=>{requestsInFlight.delete(profileId);});
    };
    if(!profileId){setState({loading:false,error:false,operations:[]});return()=>{active=false;};}
    setState(current=>({loading:current.operations.length===0,error:false,operations:current.operations}));
    try{stream=streamFactory(`/profiles/${encodeURIComponent(profileId)}/operations/progress/events`);}catch{stream=null;}
    if(stream){
      stream.onopen=()=>{
        if(!active)return;
        fallbackEnabled=false;
        fallbackEpoch++;
        clearTimer();
        errorBackoff=POLL_INTERVAL_MS;
        setState(current=>({...current,error:false}));
      };
      stream.onmessage=event=>{
        if(!active)return;
        try{
          const value=JSON.parse(event.data) as ProgressResponse;
          if(!value||!Array.isArray(value.operations))throw new Error('OPERATIONS_RESPONSE_INVALID');
          fallbackEnabled=false;
          fallbackEpoch++;
          clearTimer();
          errorBackoff=POLL_INTERVAL_MS;
          setState({loading:false,error:false,operations:value.operations});
        }catch{
          fallbackEnabled=true;
          setState(current=>({loading:false,error:true,operations:current.operations}));
          load();
        }
      };
      stream.onerror=()=>{
        if(!active)return;
        fallbackEnabled=true;
        load();
      };
    }else{
      fallbackEnabled=true;
      load();
    }
    return()=>{active=false;clearTimer();if(stream)stream.close();};
  },[profileId,generation,request,streamFactory,requestsInFlight]);
  return <section className="panel" aria-label="Saved operation progress" aria-busy={state.loading}>
    <div className="toolbar"><h2>Saved operation progress</h2><button type="button" className="quiet" onClick={refresh} disabled={!profileId}>Refresh progress</button></div>
    {!profileId?<p>Select a profile to view saved operations.</p>:<><OperationProgress profileId={profileId} diagnosticRequest={diagnosticRequest} operations={state.operations} loading={state.loading} error={state.error&&state.operations.length===0} recovered/>{state.error&&state.operations.length>0&&<p role="alert">The latest progress could not be refreshed. Showing saved progress and retrying automatically.</p>}</>}
  </section>;
}
