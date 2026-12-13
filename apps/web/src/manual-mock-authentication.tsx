import React from 'react';

export type ManualMockAuthenticationProps = {
  applicationId:string;
  company:string;
  title:string;
  applicationState?:'AUTH_REQUIRED'|'USER_INTERVENTION_REQUIRED';
  onStartSignIn:(applicationId:string)=>void;
  onRerun:(applicationId:string)=>void;
  signInPending?:boolean;
  rerunPending?:boolean;
  heldOperations?:string[];
  onRecover?:(applicationId:string,operationId:string)=>void;
  recoveryPending?:boolean;
};

export function ManualMockAuthentication({
  applicationId,
  company,
  title,
  applicationState='AUTH_REQUIRED',
  onStartSignIn,
  onRerun,
  signInPending=false,
  rerunPending=false,
  heldOperations=[],
  onRecover,
  recoveryPending=false,
}:ManualMockAuthenticationProps) {
  const intervention=applicationState==='USER_INTERVENTION_REQUIRED';
  return <section className="panel" aria-label={intervention?'Manual MOCK challenge':'Manual MOCK authentication'}>
    <div className="toolbar"><div>
      <h2>{intervention?'Manual challenge completion is required':'Authentication is required'}</h2>
      <p>{company||'Company UNKNOWN'} — {title||'Job title UNKNOWN'}</p>
    </div><span className="tag">{applicationState}</span></div>
    <p>{intervention?'The saved MOCK attempt stopped before form work or submission. Open the exact fictional challenge page and complete it yourself, then request a fresh dry run.':'This application is paused at an authentication boundary. You can open sign-in for the MOCK fixture only, then choose whether to rerun the application.'}</p>
    <p className="muted">{intervention?'Closing the challenge window leaves the attempt paused. Resume with a fresh dry run to check the saved route again.':'Opening sign-in does not automatically rerun the application. Rerun is a separate action, and sign-in and rerun do not submit an application. Credentials are entered on the fixture sign-in page; this MJobs review does not collect or display credentials.'}</p>
    <div className="toolbar">
      <button type="button" disabled={signInPending||recoveryPending||heldOperations.length>0} aria-busy={signInPending} onClick={()=>onStartSignIn(applicationId)}>
        {signInPending?(intervention?'Opening challenge window':'Opening MOCK sign-in'):intervention?'Open fictional challenge':'Open MOCK sign-in'}
      </button>
      <button type="button" disabled={signInPending||rerunPending||recoveryPending||heldOperations.length>0} aria-busy={rerunPending} onClick={()=>onRerun(applicationId)}>
        {rerunPending?'Checking MOCK application':intervention?'Resume with a fresh dry run':'Rerun MOCK application'}
      </button>
    </div>
    {heldOperations.length>0&&<div className="safety">
      <p>A previous browser still holds this application. Close its window first. Recovery requires saved proof that the entire browser closed and the previous server stopped; restart MJobs if that server is still running. Recovery does not sign in or rerun the application.</p>
      {heldOperations.map(id=><button type="button" key={id}
        disabled={!onRecover||signInPending||rerunPending||recoveryPending}
        aria-busy={recoveryPending} onClick={()=>onRecover?.(applicationId,id)}>
        {recoveryPending?'Recovering closed browser':'Recover closed browser'}
      </button>)}
    </div>}
    <p className="muted">MOCK fixture only. External ATS access and external submission are not part of this sign-in flow.</p>
  </section>;
}
