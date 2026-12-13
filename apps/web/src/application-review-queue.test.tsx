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
});
