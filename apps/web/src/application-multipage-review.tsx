import React, { useEffect, useMemo, useRef, useState } from 'react';

export type ApplicationMultipageField={
  id:string;
  label:string;
  required?:boolean;
  type?:'text'|'email'|'tel'|'url'|'textarea';
};

export type ApplicationMultipagePage={
  id:string;
  title:string;
  fields:ApplicationMultipageField[];
};

export type ApplicationMultipageState={
  profile_id:string;
  application_id:string;
  current_page_id:string|null;
  page_order:string[];
  status:'IN_PROGRESS'|'REVIEW'|'SUBMIT_PAGE';
  progress:Record<string,Record<string,string>>;
  version:number;
  updated_at:string|null;
  manual_intervention_required:boolean;
};

export type ApplicationMultipageAction='NEXT'|'PREVIOUS'|'REVIEW'|'SAVE_PROGRESS'|'SUBMIT_PAGE';

export type ApplicationMultipageTransition={
  request_id:string;
  action:ApplicationMultipageAction;
  expected_version:number;
  page_id:string;
  page_order?:string[];
  next_page_id?:string;
  previous_page_id?:string;
  progress?:Record<string,Record<string,string>>;
};

export type ApplicationMultipageClient={
  load:(profileId:string,applicationId:string)=>Promise<ApplicationMultipageState>;
  transition:(profileId:string,applicationId:string,request:ApplicationMultipageTransition)=>Promise<ApplicationMultipageState>;
};

export function canContinueApplicationPage(page:ApplicationMultipagePage,values:Record<string,string>):string[] {
  return page.fields.filter(field=>field.required&&!String(values[field.id]||'').trim()).map(field=>field.label);
}

function hasSameApplicationMultipageProgress(
  saved:Record<string,Record<string,string>>,
  proposed:Record<string,Record<string,string>>,
):boolean {
  const savedPages=Object.keys(saved).sort();
  const proposedPages=Object.keys(proposed).sort();
  return savedPages.length===proposedPages.length&&savedPages.every((pageId,index)=>{
    if(pageId!==proposedPages[index])return false;
    const savedAnswers=saved[pageId];
    const proposedAnswers=proposed[pageId];
    const savedFields=Object.keys(savedAnswers).sort();
    const proposedFields=Object.keys(proposedAnswers).sort();
    return savedFields.length===proposedFields.length&&savedFields.every((fieldId,fieldIndex)=>
      fieldId===proposedFields[fieldIndex]&&savedAnswers[fieldId]===proposedAnswers[fieldId]);
  });
}

function isMatchingState(value:ApplicationMultipageState,profileId:string,applicationId:string,pages:ApplicationMultipagePage[]):boolean {
  const expectedOrder=pages.map(page=>page.id);
  const uninitialized=value.version===0&&value.current_page_id===null&&Array.isArray(value.page_order)&&value.page_order.length===0;
  const review=value.status==='REVIEW'&&value.current_page_id==='review';
  const submitPage=value.status==='SUBMIT_PAGE'&&value.current_page_id==='submit_page';
  const knownPage=value.current_page_id!==null&&expectedOrder.includes(value.current_page_id);
  return value.profile_id===profileId&&value.application_id===applicationId
    &&Number.isInteger(value.version)&&value.version>=0
    &&Array.isArray(value.page_order)&&(uninitialized||JSON.stringify(value.page_order)===JSON.stringify(expectedOrder))
    &&(uninitialized||review||submitPage||(value.status==='IN_PROGRESS'&&knownPage))
    &&(value.status==='IN_PROGRESS'||value.status==='REVIEW'||value.status==='SUBMIT_PAGE')
    &&typeof value.manual_intervention_required==='boolean'
    &&(value.status==='IN_PROGRESS'||value.manual_intervention_required===true)
    &&typeof value.progress==='object'&&value.progress!==null&&!Array.isArray(value.progress)
    &&Object.values(value.progress).every(item=>typeof item==='object'&&item!==null&&!Array.isArray(item)
      &&Object.values(item).every(answer=>typeof answer==='string'));
}

async function transition(client:ApplicationMultipageClient,profileId:string,applicationId:string,
  pages:ApplicationMultipagePage[],request:Omit<ApplicationMultipageTransition,'request_id'>,scopeIsCurrent?:()=>boolean):Promise<ApplicationMultipageState> {
  if(scopeIsCurrent&&!scopeIsCurrent())throw new Error('The selected application changed before progress was saved.');
  const result=await client.transition(profileId,applicationId,{request_id:crypto.randomUUID(),...request});
  if(scopeIsCurrent&&!scopeIsCurrent())throw new Error('The selected application changed while progress was saving.');
  if(!isMatchingState(result,profileId,applicationId,pages))
    throw new Error('The saved progress did not match this profile and application. Reload the review before continuing.');
  return result;
}

export async function saveApplicationMultipageProgress(client:ApplicationMultipageClient,profileId:string,applicationId:string,
  state:ApplicationMultipageState,pages:ApplicationMultipagePage[],progress:Record<string,Record<string,string>>,scopeIsCurrent?:()=>boolean):Promise<ApplicationMultipageState> {
  if(scopeIsCurrent&&!scopeIsCurrent())throw new Error('The selected application changed before progress was saved.');
  if(!isMatchingState(state,profileId,applicationId,pages))
    throw new Error('The current progress no longer matches this profile and application. Reload before saving.');
  if(state.status!=='IN_PROGRESS')throw new Error('Manual review is a stop state. Return to a form page before saving progress.');
  const pageId=state.current_page_id||pages[0]?.id;
  if(!pageId)throw new Error('This application has no configured form pages.');
  return transition(client,profileId,applicationId,pages,{
    action:'SAVE_PROGRESS',expected_version:state.version,page_id:pageId,page_order:pages.map(page=>page.id),progress,
  },scopeIsCurrent);
}

export async function moveApplicationMultipageReview(client:ApplicationMultipageClient,profileId:string,applicationId:string,
  state:ApplicationMultipageState,pages:ApplicationMultipagePage[],progress:Record<string,Record<string,string>>,direction:'NEXT'|'PREVIOUS',scopeIsCurrent?:()=>boolean):
  Promise<ApplicationMultipageState> {
  if(scopeIsCurrent&&!scopeIsCurrent())throw new Error('The selected application changed before progress was saved.');
  if(!isMatchingState(state,profileId,applicationId,pages))
    throw new Error('The current progress no longer matches this profile and application. Reload before continuing.');
  if(state.status==='SUBMIT_PAGE') {
    if(direction==='NEXT')throw new Error('The submit page is the final step. Complete any employer submission yourself.');
    return transition(client,profileId,applicationId,pages,{
      action:'PREVIOUS',expected_version:state.version,page_id:'submit_page',page_order:pages.map(page=>page.id),previous_page_id:'review',
      progress:state.progress,
    },scopeIsCurrent);
  }
  if(state.status==='REVIEW') {
    if(direction==='NEXT')return transition(client,profileId,applicationId,pages,{
      action:'SUBMIT_PAGE',expected_version:state.version,page_id:'review',page_order:pages.map(page=>page.id),progress:state.progress,
    },scopeIsCurrent);
    const previousPageId=pages[pages.length-1]?.id;
    if(!previousPageId)throw new Error('There is no prior form page to review.');
    return transition(client,profileId,applicationId,pages,{
      action:'PREVIOUS',expected_version:state.version,page_id:'review',page_order:pages.map(page=>page.id),previous_page_id:previousPageId,
      progress:state.progress,
    },scopeIsCurrent);
  }
  const currentPageId=state.current_page_id||pages[0]?.id;
  const currentIndex=pages.findIndex(page=>page.id===currentPageId);
  if(currentIndex<0)throw new Error('The saved page is unavailable. Reload this application review.');
  const destinationIndex=currentIndex+(direction==='NEXT'?1:-1);
  if(direction==='PREVIOUS'&&destinationIndex<0)
    throw new Error('There is no previous page in that direction.');
  if(direction==='NEXT') {
    const missing=canContinueApplicationPage(pages[currentIndex],progress[currentPageId]||{});
    if(missing.length)throw new Error(`Complete required fields before continuing: ${missing.join(', ')}.`);
  }
  // A prior Continue can durably save the draft and then fail during navigation.
  // After reload, reuse that snapshot so retry sends only the still-pending move.
  const saved=hasSameApplicationMultipageProgress(state.progress,progress)
    ?state
    :await saveApplicationMultipageProgress(client,profileId,applicationId,state,pages,progress,scopeIsCurrent);
  const isFinal=direction==='NEXT'&&destinationIndex>=pages.length;
  const request:Omit<ApplicationMultipageTransition,'request_id'>={
    action:isFinal?'REVIEW':direction,expected_version:saved.version,page_id:saved.current_page_id||currentPageId,
    page_order:pages.map(page=>page.id),progress:saved.progress,
    ...(!isFinal&&direction==='NEXT'?{next_page_id:pages[destinationIndex].id}:{}),
    ...(direction==='PREVIOUS'?{previous_page_id:pages[destinationIndex].id}:{}),
  };
  return transition(client,profileId,applicationId,pages,request,scopeIsCurrent);
}

export function ApplicationMultipageReviewView({pages,state,draft,pending,error,validationAttempted=false,onFieldChange,onPrevious,onContinue,onSaveProgress,onReload}:
  {pages:ApplicationMultipagePage[];state:ApplicationMultipageState;draft:Record<string,string>;pending:boolean;error:string|null;
    validationAttempted?:boolean;onFieldChange:(fieldId:string,value:string)=>void;onPrevious:()=>void;onContinue:()=>void;onSaveProgress:()=>void;onReload:()=>void}) {
  const isSubmitPage=state.status==='SUBMIT_PAGE';
  const isReview=state.status==='REVIEW';
  const isFormPage=!isReview&&!isSubmitPage;
  const steps:ApplicationMultipagePage[]=[...pages,{id:'review',title:'Review',fields:[]},{id:'submit_page',title:'Submit page',fields:[]}];
  const currentIndex=isSubmitPage?pages.length+1:isReview?pages.length:Math.max(0,pages.findIndex(page=>page.id===(state.current_page_id||pages[0]?.id)));
  const current=steps[currentIndex];
  if(!current)return <section className="panel" aria-label="Multi-page application review"><p role="alert">The saved page is unavailable. Reload this application review.</p></section>;
  const missing=canContinueApplicationPage(current,draft);
  const totalPages=steps.length;
  return <section className="panel application-multipage-review" aria-label="Multi-page application review">
    <div className="toolbar"><div><h2>Application review</h2><p>Progress is saved to this profile and application only.</p></div><span className="tag">Page {currentIndex+1} of {totalPages}</span></div>
    <ol aria-label="Application progress" className="application-progress">{steps.map((page,index)=><li key={page.id} aria-current={index===currentIndex?'step':undefined}>
      {index+1}. {page.title}{index===currentIndex?' · Current':''}
    </li>)}</ol>
    <h3>{current.title}</h3>
    {isReview?<div className="fact" role="status"><strong>Manual intervention required</strong>
      <p>Review the employer form yourself and submit it on the employer’s website. MJobs does not submit applications.</p>
    </div>:isSubmitPage?<div className="fact" role="status"><strong>Manual intervention required</strong>
      <p>This is where the employer’s form is submitted. Do that yourself on the employer’s website. MJobs has not submitted anything.</p>
    </div>:<div className="application-page-fields">{current.fields.map(field=>{
      const value=draft[field.id]||'';
      const invalid=validationAttempted&&field.required&&!value.trim();
      return <label key={field.id}>
        {field.label}{field.required?<span aria-hidden="true"> *</span>:null}
        {field.type==='textarea'?<textarea aria-label={field.label} required={field.required} aria-invalid={invalid||undefined}
          value={value} disabled={pending} onChange={event=>onFieldChange(field.id,event.currentTarget.value)}/>:<input aria-label={field.label}
          type={field.type||'text'} required={field.required} aria-invalid={invalid||undefined} value={value} disabled={pending}
          onChange={event=>onFieldChange(field.id,event.currentTarget.value)}/>}
        {invalid&&<span role="alert">{field.label} is required.</span>}
      </label>;
    })}</div>}
    {validationAttempted&&missing.length>0&&<p role="alert">Complete required fields before continuing: {missing.join(', ')}.</p>}
    {!validationAttempted&&missing.length>0&&<p className="muted" role="status">Required to continue: {missing.join(', ')}.</p>}
    {error&&<p role="alert">{error}</p>}
    <div className="toolbar">
      <button type="button" disabled={pending||currentIndex===0} onClick={onPrevious}>Previous</button>
      {isFormPage&&<button type="button" disabled={pending||missing.length>0} onClick={onContinue}>Continue</button>}
      {isReview&&<button type="button" disabled={pending} onClick={onContinue}>Go to final step</button>}
      {isFormPage&&<button type="button" disabled={pending} onClick={onSaveProgress}>Save progress</button>}
      {error&&<button type="button" disabled={pending} onClick={onReload}>Reload saved progress</button>}
    </div>
    <p className="muted">External submission is unavailable in this review.</p>
  </section>;
}

export function ApplicationMultipageReview({profileId,applicationId,pages,initialState,client}:
  {profileId:string;applicationId:string;pages:ApplicationMultipagePage[];initialState:ApplicationMultipageState;client:ApplicationMultipageClient}) {
  const [state,setState]=useState<ApplicationMultipageState|null>(initialState);
  const initialPageId=initialState.current_page_id||pages[0]?.id;
  const [draft,setDraft]=useState<Record<string,string>>(initialPageId?initialState.progress[initialPageId]||{}:{});
  const [pending,setPending]=useState(false);
  const [error,setError]=useState<string|null>(null);
  const [validationAttempted,setValidationAttempted]=useState(false);
  const pageKey=useMemo(()=>pages.map(page=>page.id).join('\u0000'),[pages]);
  const scopeKey=`${profileId}\u0000${applicationId}\u0000${pageKey}`;
  const scopeRef=useRef(scopeKey);
  scopeRef.current=scopeKey;

  useEffect(()=>{
    let active=true;
    setError(null);setValidationAttempted(false);
    if(isMatchingState(initialState,profileId,applicationId,pages)) {
      const pageId=initialState.current_page_id||pages[0]?.id;
      setState(initialState);setDraft(pageId?initialState.progress[pageId]||{}:{});setPending(false);
      return ()=>{active=false;};
    }
    setState(null);setDraft({});setPending(true);
    void client.load(profileId,applicationId).then(result=>{
      if(!isMatchingState(result,profileId,applicationId,pages))
        throw new Error('Saved progress is unavailable for this profile and application.');
      if(!active)return;
      const pageId=result.current_page_id||pages[0]?.id;
      setState(result);setDraft(pageId?result.progress[pageId]||{}:{});
    }).catch(reason=>{
      if(active)setError(reason instanceof Error?reason.message:'Could not load this application review.');
    }).finally(()=>{if(active)setPending(false);});
    return ()=>{active=false;};
  // Refresh local form state when the selected application or configured page sequence changes.
  },[profileId,applicationId,pageKey]);

  const reload=async()=>{
    const requestScope=scopeKey;
    setPending(true);setError(null);
    try {
      const result=await client.load(profileId,applicationId);
      if(scopeRef.current!==requestScope)return;
      if(!isMatchingState(result,profileId,applicationId,pages))throw new Error('Saved progress is unavailable for this profile and application.');
      const pageId=result.current_page_id||pages[0]?.id;
      const oldPageId=state?.current_page_id||pages[0]?.id;
      setState(result);setDraft({...((pageId&&result.progress[pageId])||{}),...(oldPageId===pageId?draft:{})});
    } catch(reason) {if(scopeRef.current===requestScope)setError(reason instanceof Error?reason.message:'Could not load this application review.');}
    finally {if(scopeRef.current===requestScope)setPending(false);}
  };

  const run=async(operation:()=>Promise<ApplicationMultipageState>)=>{
    if(!state)return;
    const requestScope=scopeKey;
    setPending(true);setError(null);
    try{
      const result=await operation();
      if(scopeRef.current!==requestScope)return;
      setState(result);setDraft(result.current_page_id&&result.current_page_id!=='review'?result.progress[result.current_page_id]||{}:{});setValidationAttempted(false);
    } catch(reason){if(scopeRef.current===requestScope)setError(reason instanceof Error?reason.message:'Progress could not be saved. Retry after checking the saved version.');}
    finally{if(scopeRef.current===requestScope)setPending(false);}
  };
  if(!state||!isMatchingState(state,profileId,applicationId,pages))return <section className="panel" aria-label="Multi-page application review">
    <h2>Application review</h2>{pending||!error?<p role="status">Loading saved application progress…</p>:<p role="alert">{error||'Saved application progress could not be loaded.'}</p>}
    {!pending&&error&&<button type="button" onClick={()=>void reload()}>Reload progress</button>}
  </section>;

  const currentPageId=state.current_page_id||pages[0]?.id;
  const current=pages.find(page=>page.id===currentPageId);
  const progress={...state.progress,...(currentPageId?{[currentPageId]:draft}:{})};
  return <ApplicationMultipageReviewView pages={pages} state={state} draft={draft} pending={pending} error={error}
    validationAttempted={validationAttempted} onFieldChange={(fieldId,value)=>setDraft(previous=>({...previous,[fieldId]:value}))}
    onPrevious={()=>{if(!state.current_page_id&&state.version===0)return;void run(()=>moveApplicationMultipageReview(client,profileId,applicationId,state,pages,progress,'PREVIOUS',()=>scopeRef.current===scopeKey));}}
    onContinue={()=>{
      setValidationAttempted(true);
      if(state.status!=='REVIEW'&&(!current||canContinueApplicationPage(current,draft).length))return;
      void run(()=>moveApplicationMultipageReview(client,profileId,applicationId,state,pages,progress,'NEXT',()=>scopeRef.current===scopeKey));
    }}
    onSaveProgress={()=>void run(()=>saveApplicationMultipageProgress(client,profileId,applicationId,state,pages,progress,()=>scopeRef.current===scopeKey))}
    onReload={()=>void reload()}/>;
}
