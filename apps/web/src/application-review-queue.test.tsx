import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { ApplicationReviewQueue, type ReviewQueueApplication } from './application-review-queue';

const application = (overrides:Partial<ReviewQueueApplication> = {}):ReviewQueueApplication => ({
  id:'app-unknown',profile_id:'profile-a',title:'Systems Administrator',company:'Acme',
  question_preflight:{result:'UNKNOWN',reason:'No supported question metadata was found.',missing:[]},
  ...overrides,
});

describe('application review queue',()=>{
  it('lists inactive wording and offers only an eligible exact review',()=>{
    const mark=vi.fn();
    const html=renderToStaticMarkup(<ApplicationReviewQueue profileId="profile-a" applications={[]}
      ignoredOrdinaryQuestions={['Country','Are you eligible for this position?',
        'Do you certify these responses are accurate?','Are you legally permitted to be employed here?']}
      onReview={vi.fn()} onMarkOrdinary={mark}/>);
    expect(html).toContain('Country');
    expect(html).toContain('Are you eligible for this position?');
    expect(html.match(/Remember this exact wording as ordinary/g)).toHaveLength(1);
    expect(mark).not.toHaveBeenCalled();
  });
  it('groups identical held wording once and offers exact-only ordinary review for uncertain prompts',()=>{
    const html=renderToStaticMarkup(<ApplicationReviewQueue profileId="profile-a" applications={[
      application({id:'held-a',question_preflight:{result:'UNKNOWN',reason:'UNKNOWN_QUESTION',is_current:true,missing:[{question_id:'q1',question:'Tell us more about your approach'}]}}),
      application({id:'held-b',question_preflight:{result:'UNKNOWN',reason:'UNKNOWN_QUESTION',is_current:true,missing:[{question_id:'q2',question:'Tell us more about your approach'},{question_id:'q3',question:'Are you eligible to work?'}]}}),
    ]} onReview={()=>undefined} onMarkOrdinary={()=>undefined}/>);
    expect(html).toContain('2 applications');
    expect(html).toContain('Remember this exact wording as ordinary');
    expect(html).toContain('Are you eligible to work?');
  });
  it('shows only this profile’s persisted UNKNOWN or FAIL preflight blockers and exact question reasons',()=>{
    const html=renderToStaticMarkup(<ApplicationReviewQueue profileId="profile-a" applications={[
      application(),
      application({id:'app-fail',title:'Cloud Administrator',company:'Northwind',question_preflight:{
        result:'FAIL',reason:'UNRESOLVED_REQUIRED_QUESTIONS',missing:[{
          question_id:'azure-tenants',question:'Describe your experience managing Azure subscriptions.',
          answer_ids:['azure-proof'],profile_paths:['facts.azure'],
        }],
      }}),
      application({id:'app-pass',question_preflight:{result:'PASS',reason:null,missing:[]}}),
      application({id:'app-stale',title:'Historical result',question_preflight:{result:'FAIL',reason:'OLD_REVISION',is_current:false,missing:[]}}),
      application({id:'other-profile',profile_id:'profile-b'}),
    ]} onReview={vi.fn()}/>);
    expect(html).toContain('Acme');
    expect(html).toContain('No supported question metadata was found.');
    expect(html).toContain('Northwind');
    expect(html).toContain('Describe your experience managing Azure subscriptions.');
    expect(html).toContain('Persisted preflight is missing answers: azure-proof; profile: facts.azure.');
    expect(html).not.toContain('app-pass');
    expect(html).not.toContain('Historical result');
    expect(html).not.toContain('app-stale');
    expect(html).not.toContain('other-profile');
    expect(html).not.toContain('suggested answer');
  });

  it('has navigation-only review actions for each queued application',()=>{
    const onReview=vi.fn();
    const html=renderToStaticMarkup(<ApplicationReviewQueue profileId="profile-a" applications={[application()]} onReview={onReview}/>);
    expect(html).toContain('Review application');
    expect(html).toContain('External submission remains OFF');
    expect(html).not.toMatch(/\b(Submit|Continue|Save answer)\b/);
    expect(onReview).not.toHaveBeenCalled();
  });

  it('separates current persisted sensitive-question and unsupported-ATS reasons',()=>{
    const html=renderToStaticMarkup(<ApplicationReviewQueue profileId="profile-a" applications={[
      application({id:'sensitive',question_preflight:{
        result:'UNKNOWN',reason:'UNEXPECTED_SENSITIVE_REQUIRED_QUESTION',is_current:true,missing:[{
          question_id:'citizenship',question:'Are you legally authorized to work here?',
        }],
      }}),
      application({id:'unsupported',title:'Unsupported role',question_preflight:{
        result:'UNKNOWN',reason:'UNSUPPORTED_ATS',is_current:true,missing:[],
      }}),
    ]} onReview={vi.fn()}/>);

    expect(html).toContain('<strong>Review category:</strong> Sensitive question');
    expect(html).toContain('Review the flagged required question manually against your profile and the application policy.');
    expect(html).toContain('<strong>Review category:</strong> Unsupported ATS');
    expect(html).toContain('This ATS has no supported question preflight; do not proceed with automated answers or submission.');
  });

  it('does not infer categories from free text, unrelated or stale preflight results',()=>{
    const html=renderToStaticMarkup(<ApplicationReviewQueue profileId="profile-a" applications={[
      application({id:'text-only',question_preflight:{
        result:'UNKNOWN',reason:'An unsupported ATS and sensitive question were mentioned in diagnostic text.',is_current:true,missing:[],
      }}),
      application({id:'unknown-reason',question_preflight:{
        result:'UNKNOWN',reason:'QUESTION_METADATA_UNAVAILABLE',is_current:true,missing:[],
      }}),
      application({id:'stale-sensitive',question_preflight:{
        result:'UNKNOWN',reason:'UNEXPECTED_SENSITIVE_REQUIRED_QUESTION',is_current:false,missing:[],
      }}),
      application({id:'other-profile',profile_id:'profile-b',question_preflight:{
        result:'UNKNOWN',reason:'UNSUPPORTED_ATS',is_current:true,missing:[],
      }}),
    ]} onReview={vi.fn()}/>);

    expect(html).toContain('An unsupported ATS and sensitive question were mentioned in diagnostic text.');
    expect(html).not.toContain('stale-sensitive');
    expect(html).not.toContain('other-profile');
    expect(html.match(/<strong>Review category:<\/strong>/g)).toBeNull();
  });

  it('shows an unavailable elevated status and no review action for an empty unread queue',()=>{
    const onReview=vi.fn();
    const html=renderToStaticMarkup(<ApplicationReviewQueue profileId="profile-a" applications={[]} onReview={onReview} loadError/>);

    expect(html).toContain('role="alert"');
    expect(html).toContain('No successfully read applications currently need review; the queue is incomplete, and unread applications may still need review.');
    expect(html).toContain('0 known blockers');
    expect(html).not.toContain('Review application');
    expect(html).not.toContain('No saved applications currently need review.');
    expect(onReview).not.toHaveBeenCalled();
  });

  it('requires an explicit current marker for specialized persisted categories',()=>{
    const html=renderToStaticMarkup(<ApplicationReviewQueue profileId="profile-a" applications={[
      application({id:'legacy-sensitive',question_preflight:{
        result:'UNKNOWN',reason:'UNEXPECTED_SENSITIVE_REQUIRED_QUESTION',missing:[],
      }}),
      application({id:'null-current-unsupported',question_preflight:{
        result:'UNKNOWN',reason:'UNSUPPORTED_ATS',is_current:null,missing:[],
      }}),
    ]} onReview={vi.fn()}/>);

    expect(html).toContain('UNEXPECTED_SENSITIVE_REQUIRED_QUESTION');
    expect(html).toContain('UNSUPPORTED_ATS');
    expect(html.match(/<strong>Review category:<\/strong>/g)).toBeNull();
  });

  it('renders all eight typed persisted blockers with their exact explanation and supported action, scoped to this profile',()=>{
    const categories = ['CAPTCHA','LOGIN','UNKNOWN_QUESTION','SENSITIVE_QUESTION','LOW_CONFIDENCE_FIELD','UNSUPPORTED_ATS','AMBIGUOUS_SUBMISSION','DOCUMENT_VALIDATION'] as const;
    const labels = ['CAPTCHA needs your attention','Login required','Unknown question','Sensitive question','Low-confidence field','Unsupported ATS','Submission result is unconfirmed','Document validation'];
    const blockers = labels.map((label,index)=>({
      category:categories[index],
      label,
      explanation:`Persisted record ${index} explains exactly what is needed.`,
      action:`Supported action ${index} opens the saved application review only.`,
      source:'application_state',
      persisted_codes:[`CODE_${index}`],
    }));
    const html=renderToStaticMarkup(<ApplicationReviewQueue profileId="profile-a" applications={[
      application({id:'typed',title:'Typed role',question_preflight:{result:'PASS',reason:null,is_current:true,missing:[]},review_blockers:blockers}),
      application({id:'other-profile',profile_id:'profile-b',title:'PRIVATE_OTHER',review_blockers:blockers}),
    ]} onReview={vi.fn()}/>);

    expect(html).toContain('1 known blocker');
    for(const [index,label] of labels.entries()){
      const prefix=categories[index]==='LOGIN'||categories[index]==='UNKNOWN_QUESTION'?'Typed review':'Review category';
      expect(html).toContain(`${prefix}:</strong> ${label}`);
      expect(html).toContain(`Persisted record ${index} explains exactly what is needed.`);
      expect(html).toContain(`Supported action ${index} opens the saved application review only.`);
    }
    expect(html).toContain('Typed review blockers for Typed role');
    expect(html).not.toContain('PRIVATE_OTHER');
    expect(html).not.toContain('Submit');
    expect(html).not.toContain('Continue');
    expect(html).not.toContain('Save answer');
  });

  it('treats an authoritative empty typed list as no blocker and keeps load errors distinct from empty',()=>{
    const html=renderToStaticMarkup(<ApplicationReviewQueue profileId="profile-a" applications={[
      application({id:'clean',title:'Clean role',state:'PREPARED',review_blockers:[]}),
    ]} onReview={vi.fn()} loadError/>);
    expect(html).toContain('0 known blockers');
    expect(html).toContain('Some saved application details could not be read.');
    expect(html).toContain('No successfully read applications currently need review; the queue is incomplete');
    expect(html).not.toContain('Clean role');
    expect(html).not.toContain('No saved applications currently need review.');
  });

  it('shows typed question and field details for unknown-question and low-confidence records',()=>{
    const html=renderToStaticMarkup(<ApplicationReviewQueue profileId="profile-a" applications={[
      application({id:'typed-detail',question_preflight:{result:'UNKNOWN',reason:'QUESTION_METADATA_UNAVAILABLE',is_current:true,missing:[]},review_blockers:[{
        category:'UNKNOWN_QUESTION',label:'Unknown question',
        explanation:'Persisted question preflight result UNKNOWN with reason QUESTION_METADATA_UNAVAILABLE.',
        action:'Open the saved application review and review each persisted question.',
        questions:[{question_id:'q-1',question:'Describe your lab work.',missing:'answers: lab-answer'}],
      },{
        category:'LOW_CONFIDENCE_FIELD',label:'Low-confidence field',
        explanation:'Persisted dynamic form metadata marks a field for manual review.',
        action:'Confirm the field yourself before any automation.',
        questions:[{field_id:'f-1',label:'Sensitive or ambiguous question requires manual review'}],
      }]}),
    ]} onReview={vi.fn()}/>);
    expect(html).toContain('Describe your lab work.');
    expect(html).toContain('Question ID:</strong> q-1');
    expect(html).toContain('What needs review:</strong> answers: lab-answer');
    expect(html).toContain('Field ID:</strong> f-1');
    expect(html).toContain('Sensitive or ambiguous question requires manual review');
  });

  it('keeps the retained legacy labels and exact wording inside typed records',()=>{
    const html=renderToStaticMarkup(<ApplicationReviewQueue profileId="profile-a" applications={[
      application({id:'captcha',state:'USER_INTERVENTION_REQUIRED',target:'MOCK',trace:['CAPTCHA_REQUIRED'],review_blockers:[{
        category:'CAPTCHA',label:'CAPTCHA needs your attention',
        explanation:'Persisted application state USER_INTERVENTION_REQUIRED with the CAPTCHA_REQUIRED marker: Simulated CAPTCHA stopped the run.',
        action:'Open the saved application review to inspect the recorded stop.',
      }]}),
      application({id:'sensitive',review_blockers:[{
        category:'SENSITIVE_QUESTION',label:'Sensitive question',
        explanation:'UNEXPECTED_SENSITIVE_REQUIRED_QUESTION: a required question is sensitive.',
        action:'Review the flagged required question manually.',
        preflight:{result:'UNKNOWN',reason:'UNEXPECTED_SENSITIVE_REQUIRED_QUESTION'},
        questions:[{question_id:'authorization',question:'Are you legally authorized to work?',missing:'answers: work_authorization'}],
      }]}),
      application({id:'real-login',state:'AUTH_REQUIRED',target:'REAL',review_blockers:[{
        category:'LOGIN',label:'Login required',
        explanation:"Persisted application state AUTH_REQUIRED: The saved application is waiting for provider sign-in. Open the saved application review. Sign in yourself through the provider's normal login flow, then check its saved status.",
        action:'Open the saved application review and check the recorded sign-in status.',
      }]}),
    ]} onReview={vi.fn()}/>);

    expect(html).toContain('Simulated CAPTCHA stopped the run');
    expect(html).toContain('Sign in yourself through the provider');
    expect(html).toContain('Reason:</strong> UNEXPECTED_SENSITIVE_REQUIRED_QUESTION:');
    expect(html).toContain('Question preflight:</strong> UNKNOWN');
    expect(html).toContain('answers: work_authorization');
    expect(html).not.toContain('Review category:</strong> Login required');
  });
});
