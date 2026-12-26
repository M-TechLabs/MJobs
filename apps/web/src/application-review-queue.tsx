import React from 'react';
import {
  Button,
  EmptyState,
  ErrorState,
  PageHeader,
  StatusChip,
} from './ui/components';
import './review-queue.css';
import {classifyAnswerQuestion, isAlwaysHeldAnswerQuestion} from './answer-matching';

type MissingQuestion = {
  question_id:string;
  question:string;
  fact_ids?:string[];
  answer_ids?:string[];
  profile_paths?:string[];
  document_kinds?:string[];
  application_context?:string[];
};

export type ReviewBlockerCategory = 'CAPTCHA'|'LOGIN'|'UNKNOWN_QUESTION'|'SENSITIVE_QUESTION'|
  'LOW_CONFIDENCE_FIELD'|'UNSUPPORTED_ATS'|'AMBIGUOUS_SUBMISSION'|'DOCUMENT_VALIDATION';

export type ReviewQueueBlocker = {
  category:ReviewBlockerCategory;
  label:string;
  explanation:string;
  action:string;
  source?:string;
  persisted_codes?:string[];
  questions?:Array<{question_id?:string;question?:string;field_id?:string;label?:string;missing?:string}>;
  preflight?:{result:string;reason:string|null}|null;
};

export type ReviewQueueApplication = {
  id:string;
  profile_id:string;
  title:string;
  company:string;
  state?:string;
  target?:string;
  trace?:string[];
  question_preflight?:{
    result:'PASS'|'FAIL'|'UNKNOWN';
    reason:string|null;
    is_current?:boolean|null;
    missing:MissingQuestion[];
  }|null;
  review_blockers?:ReviewQueueBlocker[]|null;
};

type StateBlocker = {label:string;nextStep:string};
type OperationMode = 'FIXTURE'|'PERSONAL'|null;
type ReviewQueueItem = {
  application:ReviewQueueApplication;
  stateBlocker:StateBlocker|null;
  preflight:ReviewQueueApplication['question_preflight'];
  preflightUnavailable:boolean;
  preflightCategory:PreflightCategory|null;
  typedBlockers:ReviewQueueBlocker[]|null;
};
type PreflightCategory = {
  label:string;
  nextStep:string;
};

const mockLoginGuidance = {
  FIXTURE:'Open the saved application review, then choose Open MOCK sign-in to open the fixture browser. Rerun is a separate action.',
  PERSONAL:'MOCK sign-in is unavailable in personal mode. Open the saved application review to check its status.',
};

function currentStateBlocker(application:ReviewQueueApplication,operationMode:OperationMode):StateBlocker|null {
  if(application.state==='AUTH_REQUIRED')return {
    label:'Login required',
    nextStep:application.target==='MOCK'
      ?(operationMode?mockLoginGuidance[operationMode]:'Open the saved application review to check which MOCK actions are available.')
      :'Sign in yourself through the provider’s normal login flow. Then reopen the application review and check its saved status.',
  };
  if(application.state==='USER_INTERVENTION_REQUIRED') {
    // Only the latest marker describes this challenge; never display raw trace details.
    if(application.trace?.at(-1)==='CAPTCHA_REQUIRED')return application.target==='MOCK'?{
      label:'Simulated CAPTCHA stopped the run',
      nextStep:'Open the saved application review to inspect the recorded stop.',
    }:{
      label:'CAPTCHA needs your attention',
      nextStep:'Complete the CAPTCHA yourself on the provider’s page. Then reopen the application review and check its saved status.',
    };
    return {
      label:'Application needs your attention',
      nextStep:'Inspect the current challenge in the application review and complete any required manual steps on the provider’s site. Check the saved status before choosing a next action.',
    };
  }
  if(application.state==='SUBMISSION_UNCONFIRMED')return {
    label:'Submission result is unconfirmed',
    nextStep:'Check the provider’s receipt or application history before another attempt. Open the application review to inspect confirmation evidence; do not retry while the result is uncertain.',
  };
  return null;
}

function currentPreflightCategory(preflight:ReviewQueueApplication['question_preflight']):PreflightCategory|null {
  if(!preflight||preflight.is_current!==true)return null;
  if(preflight.reason==='UNEXPECTED_SENSITIVE_REQUIRED_QUESTION')return {
    label:'Sensitive question',
    nextStep:'Review the flagged required question manually against your profile and the application policy. Do not save an answer or proceed with automation until you have resolved the review.',
  };
  if(preflight.reason==='UNSUPPORTED_ATS')return {
    label:'Unsupported ATS',
    nextStep:'Open the saved application review to inspect its route and available manual options. This ATS has no supported question preflight; do not proceed with automated answers or submission.',
  };
  return null;
}

// Both the list and sidebar count applications, even when one has several blockers.
export function selectApplicationReviewItems(applications:ReviewQueueApplication[],profileId:string,operationMode:OperationMode=null):ReviewQueueItem[] {
  if(!profileId)return [];
  return applications.flatMap(application=>{
    if(application.profile_id!==profileId)return [];
    // A version-current preflight can still predate confirmation, cancellation
    // or an external report. Those persisted states take precedence over it.
    if(['CONFIRMED','CANCELLED','EXTERNALLY_APPLIED'].includes(application.state||''))return [];
    const stateBlocker=currentStateBlocker(application,operationMode);
    const saved=application.question_preflight;
    const preflight=saved?.is_current!==false&&(saved?.result==='UNKNOWN'||saved?.result==='FAIL')?saved:null;
    const preflightCategory=currentPreflightCategory(preflight);
    // A missing preparation check is unavailable evidence, not a persisted failure.
    // Finished, cancelled and externally reported applications do not need a new check.
    const preflightUnavailable=!saved&&['PREPARED','REVIEW_REQUIRED','DRY_RUN_COMPLETE'].includes(application.state||'');
    // Typed blockers come from the persisted application record. When the API
    // supplies that projection it is authoritative, including an empty list.
    const typedBlockers=Array.isArray(application.review_blockers)?application.review_blockers:null;
    const item={application,stateBlocker,preflight,preflightUnavailable,preflightCategory,typedBlockers};
    // A supplied typed list is the server's complete persisted projection, so
    // an empty list means no blocker even when legacy fields are unavailable.
    return typedBlockers!==null?(typedBlockers.length?[item]:[])
      :(stateBlocker||preflight||preflightUnavailable?[item]:[]);
  });
}

function unresolvedDetails(question:MissingQuestion):string {
  const missing=Object.entries({facts:question.fact_ids,answers:question.answer_ids,profile:question.profile_paths,documents:question.document_kinds,application:question.application_context})
    .filter(([,values])=>values?.length)
    .map(([kind,values])=>`${kind}: ${values!.join(', ')}`)
    .join('; ');
  return missing?`Persisted preflight is missing ${missing}.`:'The persisted preflight did not identify a resolvable mapping.';
}

function blockerChipVariant(category:ReviewBlockerCategory):'degraded'|'stale' {
  if(category==='CAPTCHA'||category==='AMBIGUOUS_SUBMISSION'||category==='SENSITIVE_QUESTION'||category==='DOCUMENT_VALIDATION'){
    return 'degraded';
  }
  return 'stale';
}

function QueueLoadingRows({label}:{label:string}) {
  return <div className="review-queue-loading" role="status">
    <p className="review-queue-loading-text">{label}</p>
    <div className="skeleton-rows" aria-hidden="true">
      {[0,1,2].map(index=><div className="skeleton-row" key={index}><i/><span><b/><b/></span><i/></div>)}
    </div>
  </div>;
}

function itemSummaryChips(item:ReviewQueueItem):React.ReactNode {
  if(item.typedBlockers?.length){
    const visible=item.typedBlockers.slice(0,2);
    const remaining=item.typedBlockers.length-visible.length;
    return <>
      {visible.map((blocker,index)=><StatusChip
        key={`${blocker.category}-${index}`}
        variant={blockerChipVariant(blocker.category)}
        icon={blockerChipVariant(blocker.category)==='degraded'?'warning':'clock'}
      >{blocker.label}</StatusChip>)}
      {remaining>0&&<StatusChip variant="attribute">+{remaining} more</StatusChip>}
    </>;
  }
  if(item.stateBlocker){
    const variant=item.application.state==='AUTH_REQUIRED'?'stale':'degraded';
    return <StatusChip variant={variant} icon={variant==='degraded'?'warning':'clock'}>{item.stateBlocker.label}</StatusChip>;
  }
  if(item.preflightCategory){
    const variant=item.preflight?.reason==='UNEXPECTED_SENSITIVE_REQUIRED_QUESTION'?'degraded':'stale';
    return <StatusChip variant={variant} icon={variant==='degraded'?'warning':'clock'}>{item.preflightCategory.label}</StatusChip>;
  }
  if(item.preflight){
    return <StatusChip variant={item.preflight.result==='FAIL'?'degraded':'stale'} icon="warning">Preflight {item.preflight.result.toLowerCase()}</StatusChip>;
  }
  if(item.preflightUnavailable){
    return <StatusChip variant="attribute" icon="clock">Preflight unavailable</StatusChip>;
  }
  return null;
}

export function ApplicationReviewQueue({applications,profileId,onReview,onMarkOrdinary,ignoredOrdinaryQuestions=[],operationMode=null,loading=false,loadError=false}:{applications:ReviewQueueApplication[];profileId:string;onReview:(applicationId:string)=>void;onMarkOrdinary?:(question:string)=>void;ignoredOrdinaryQuestions?:string[];operationMode?:OperationMode;loading?:boolean;loadError?:boolean}) {
  const pending=selectApplicationReviewItems(applications,profileId,operationMode);
  const heldQuestions=new Map<string,{count:number;applicationId:string;classification:'UNKNOWN'|'SENSITIVE'}>();
  for(const item of pending)for(const question of item.preflight?.missing||[]){
    const classification=classifyAnswerQuestion(question.question);
    if(classification!=='UNKNOWN'&&classification!=='SENSITIVE')continue;
    const prior=heldQuestions.get(question.question);
    heldQuestions.set(question.question,{count:(prior?.count||0)+1,applicationId:prior?.applicationId||item.application.id,classification});
  }
  const countLabel=`${pending.length} known blocker${pending.length===1?'':'s'}`;
  const emptyState=loading?null:loadError
    ?<EmptyState
      title="Review queue is incomplete"
      reason="No successfully read applications currently need review; the queue is incomplete, and unread applications may still need review."
    />
    :<EmptyState
      title="Nothing awaiting review"
      reason="No saved applications currently need review."
    />;
  return <section className="review-queue-section" aria-label="Application review queue">
    <PageHeader
      headingLevel={2}
      title="Applications needing review"
      description="Persisted blockers from saved applications. Select an item to inspect its review details."
      action={<span className={`tag count-badge review-queue-count num${pending.length>0?' is-attention':' is-clear'}`}>{countLabel}</span>}
    />
    {!profileId?<EmptyState
      title="No profile selected"
      reason="Select a profile to view its applications needing review."
    />:<>
      {loading&&<QueueLoadingRows label="Loading saved application review details…"/>}
      {ignoredOrdinaryQuestions.length>0&&<section aria-label="Ignored ordinary question marks" className="review-queue-held-questions">
        <h3>Saved wording that is not active</h3>
        <p>These previously saved wordings are ignored because they were not approved through this owner screen. Legal, eligibility, and attestation questions can never be marked ordinary.</p>
        <ul>{ignoredOrdinaryQuestions.map(question=><li key={question}>
          <p><strong>{question}</strong></p>
          {isAlwaysHeldAnswerQuestion(question)
            ?<p>This legal, eligibility, or attestation wording cannot be marked ordinary.</p>
            :onMarkOrdinary&&<Button type="button" variant="secondary" onClick={()=>onMarkOrdinary(question)}>Remember this exact wording as ordinary</Button>}
        </li>)}</ul>
      </section>}
      {heldQuestions.size>0&&<section aria-label="Held questions for user review" className="review-queue-held-questions">
        <h3>Questions held for your review</h3>
        <p>Identical wording is grouped once; each application remains independently queued.</p>
        <ul>{[...heldQuestions.entries()].map(([question,group])=><li key={question}>
          <p><strong>{question}</strong> <span>{group.count} application{group.count===1?'':'s'}</span></p>
          <Button type="button" variant="secondary" onClick={()=>onReview(group.applicationId)}>
            {group.classification==='SENSITIVE'?'Review legal or attestation question':'Review exact wording'}
          </Button>
          {!isAlwaysHeldAnswerQuestion(question)&&onMarkOrdinary&&<Button type="button" variant="secondary" onClick={()=>onMarkOrdinary(question)}>Remember this exact wording as ordinary</Button>}
        </li>)}</ul>
      </section>}
      {loadError&&<ErrorState
        title="Some application details could not be read"
        problem="Some saved application details could not be read. Only successfully read blockers are shown and counted below."
        recovery="Refresh the workspace and reopen this queue to check for the unread applications."
      />}
      {pending.length===0?emptyState:<>
        <div className="review-queue-columns" aria-hidden="true">
          <span>Role and company</span>
          <span>Blocker details and next step</span>
          <span>Action</span>
        </div>
        <ul className="review-queue-list has-header">{pending.map(item=>{
          const {application,stateBlocker,preflight,preflightUnavailable,preflightCategory,typedBlockers}=item;
          return <li key={application.id} className="review-queue-item">
            <div className="review-queue-role">
              <h3>{application.company||'Company UNKNOWN'} — {application.title||'Job title UNKNOWN'}</h3>
              <div className="review-queue-chips">{itemSummaryChips(item)}</div>
            </div>
            <div className="review-queue-details">
              {typedBlockers?<ul className="review-queue-blockers" aria-label={`Typed review blockers for ${application.title}`}>{typedBlockers.map((blocker,index)=><li key={`${blocker.category}-${index}`} className="review-queue-blocker">
                <p><strong>{blocker.category==='LOGIN'||blocker.category==='UNKNOWN_QUESTION'?'Typed review':'Review category'}:</strong> {blocker.label}</p>
                <p className="review-queue-reason"><strong>Reason:</strong> {blocker.explanation}</p>
                {blocker.preflight&&<p className="review-queue-reason"><strong>Question preflight:</strong> {blocker.preflight.result}</p>}
                <p className="review-queue-next"><strong>What to do next:</strong> {blocker.action}</p>
                {blocker.questions?.length?<ul className="review-queue-detail-list" aria-label={`Typed review details for ${application.title}`}>{blocker.questions.map((detail,detailIndex)=><li key={`${blocker.category}-detail-${detailIndex}`}>
                  {detail.question&&<p><strong>Question:</strong> {detail.question}</p>}
                  {detail.question_id&&<p><strong>Question ID:</strong> {detail.question_id}</p>}
                  {detail.label&&<p><strong>Field:</strong> {detail.label}</p>}
                  {detail.field_id&&<p><strong>Field ID:</strong> {detail.field_id}</p>}
                  {detail.missing&&<p><strong>What needs review:</strong> {detail.missing}</p>}
                </li>)}</ul>:null}
              </li>)}</ul>:<>
                {stateBlocker&&<>
                  <p><strong>{stateBlocker.label}</strong></p>
                  <p className="review-queue-next"><strong>What to do next:</strong> {stateBlocker.nextStep}</p>
                </>}
                {preflight&&<>
                  <p className="review-queue-reason"><strong>Reason:</strong> {preflight.reason||'No reason was saved for this result.'}</p>
                  <p className="review-queue-reason"><strong>Question preflight:</strong> {preflight.result}</p>
                  {preflightCategory&&<>
                    <p><strong>Review category:</strong> {preflightCategory.label}</p>
                    <p className="review-queue-next"><strong>What to do next:</strong> {preflightCategory.nextStep}</p>
                  </>}
                  {preflight.missing?.length?<ul className="review-queue-detail-list" aria-label={`Question details for ${application.title}`}>{preflight.missing.map(question=><li key={question.question_id}>
                    <p><strong>Question:</strong> {question.question}</p>
                    <p><strong>Question ID:</strong> {question.question_id}</p>
                    <p><strong>What needs review:</strong> {unresolvedDetails(question)}</p>
                  </li>)}</ul>:<p className="review-queue-reason"><strong>What needs review:</strong> Inspect the saved application’s question-preflight details; no unresolved question mapping was recorded.</p>}
                  <p className="review-queue-next"><strong>What to do next:</strong> Open the application review, inspect the unresolved questions and their evidence, and explicitly review any answer before saving it.</p>
                </>}
                {preflightUnavailable&&<>
                  <p><strong>Question preflight unavailable</strong></p>
                  <p className="review-queue-reason">No supported question preflight result is saved. Open the application review to inspect available question checks and manual review options before proceeding.</p>
                </>}
              </>}
            </div>
            <div className="review-queue-action">
              <Button
                type="button"
                variant="primary"
                aria-label={`Review application: ${application.title} at ${application.company}`}
                onClick={()=>onReview(application.id)}
              >Review application</Button>
            </div>
          </li>;
        })}</ul>
      </>}
    </>}
    <p className="review-queue-footer">Read-only queue built from typed blocker projections on saved records; it does not answer questions, change state, or start browser automation. External submission remains OFF.</p>
  </section>;
}
