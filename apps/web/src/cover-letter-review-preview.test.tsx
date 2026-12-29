import {SavedLetterClaimSources} from './company-claim-sources';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import {
  CoverLetterPreviewError,
  CoverLetterReviewPreview,
  CoverLetterReviewPreviewCard,
  createCoverLetterPreviewClient,
  mapApprovedCoverLetterFactSources,
  validateCoverLetterPreview,
  type CoverLetterPreviewResult,
} from './cover-letter-review-preview';

const selection={
  profileId:'profile-exact',profileVersion:'a'.repeat(64),jobId:'job-exact',jobFingerprint:'c'.repeat(64),
  jobTitle:'Platform Administrator',company:'Northwind Systems',
};
const facts=[
  {id:'approved-linux',text:'Maintained Linux infrastructure for production services.',source:'Verified employer record · 2025',verified:true,user_approved:true},
  {id:'pending-cert',text:'New certification claim.',source:'User draft',verified:false,user_approved:false},
];

function preview(overrides:Partial<CoverLetterPreviewResult>={}):CoverLetterPreviewResult {
  return {
    profile_id:'profile-exact',profile_version:'a'.repeat(64),job_id:'job-exact',job_fingerprint:'c'.repeat(64),
    preview_text:'Alex Example\nApplication for Platform Administrator at Northwind Systems\nMaintained Linux infrastructure.',
    fact_ids:['approved-linux'],matched_terms:{'approved-linux':['linux','infrastructure']},
    responsibilities:['Maintain and troubleshoot Linux systems'],
    skills:['Linux','Python'],skill_strengths:{Linux:'REQUIRED',Python:'PREFERRED'},
    company_identity:'SOURCE_LISTED',
    company_context:{content_origin:'USER_PROVIDED',content_status:'UNVERIFIED',
      content:'Northwind supports regional infrastructure.',source_url:'https://careers.northwind.example/about'},
    company_claims:[{field:'user_provided',text:'Northwind supports regional infrastructure.',sources:[]}],
    read_only:true,document_created:false,...overrides,
  };
}

describe('user-reviewed cover letter preview',()=>{
  it('requests a read-only preview for the exact selected scope and options',async()=>{
    const api=vi.fn(async()=>preview());
    const client=createCoverLetterPreviewClient({...selection,api});

    const result=await client.generate({style:'technical',length:'DETAILED'});

    expect(api).toHaveBeenCalledTimes(1);
    expect(api).toHaveBeenCalledWith(
      '/profiles/profile-exact/jobs/job-exact/cover-letter-preview',
      {method:'POST',headers:{'Content-Type':'application/json','accept':'application/json'},
        body:JSON.stringify({expected_profile_version:'a'.repeat(64),expected_job_fingerprint:'c'.repeat(64),style:'technical',length:'detailed'})},
    );
    expect(result.profile_id).toBe('profile-exact');
    expect(result.job_id).toBe('job-exact');
  });

  it('shows a blocked reason instead of a letter when the company is not verified',async()=>{
    const api=vi.fn(async()=>{throw Object.assign(new Error('blocked'),{code:'COVER_LETTER_COMPANY_UNVERIFIED',status:422});});
    const client=createCoverLetterPreviewClient({...selection,api});

    await expect(client.generate({style:'warm',length:'NORMAL'})).rejects.toMatchObject({
      code:'COMPANY_UNVERIFIED',
    });
    await expect(client.generate({style:'warm',length:'NORMAL'})).rejects.toThrow(/blocked until this company is verified/);
  });

  it('preserves the exact owner when encoding a profile ID with boundary spaces',async()=>{
    const profileId=' profile-exact ';
    const api=vi.fn(async()=>preview({profile_id:profileId}));
    const client=createCoverLetterPreviewClient({...selection,profileId,api});

    const result=await client.generate({style:'professional',length:'NORMAL'});

    expect(api).toHaveBeenCalledWith('/profiles/%20profile-exact%20/jobs/job-exact/cover-letter-preview',expect.anything());
    expect(result.profile_id).toBe(profileId);
    expect(()=>validateCoverLetterPreview(preview(),{...selection,profileId})).toThrow(CoverLetterPreviewError);
  });

  it('keeps the job detail renderable when preview cannot use its profile route',()=>{
    const api=vi.fn();
    expect(renderToStaticMarkup(<CoverLetterReviewPreview
      {...selection} profileId=".." approvedFacts={facts} api={api}/>)).toContain('Preview cover letter');
    expect(()=>createCoverLetterPreviewClient({...selection,profileId:'..',api})).toThrow(CoverLetterPreviewError);
    expect(api).not.toHaveBeenCalled();
  });

  it('maps every user-visible length to the mounted API vocabulary',async()=>{
    const api=vi.fn(async(_path:string,_init:RequestInit)=>preview());
    const client=createCoverLetterPreviewClient({...selection,api});
    for(const [length,expected] of [['VERY_SHORT','very short'],['CONCISE','concise'],['NORMAL','normal'],['DETAILED','detailed']] as const){
      await client.generate({style:'professional',length});
      expect(JSON.parse(api.mock.calls.at(-1)![1].body as string).length).toBe(expected);
    }
  });

  it('rejects stale profile/job scope and changed revision metadata',()=>{
    expect(()=>validateCoverLetterPreview(preview({profile_id:'another-profile'}),selection)).toThrow(CoverLetterPreviewError);
    expect(()=>validateCoverLetterPreview(preview({job_id:'another-job'}),selection)).toThrow(CoverLetterPreviewError);
    expect(()=>validateCoverLetterPreview(preview({profile_version:'b'.repeat(64)}),selection)).toThrow(CoverLetterPreviewError);
    expect(()=>validateCoverLetterPreview(preview({job_fingerprint:'d'.repeat(64)}),selection)).toThrow(CoverLetterPreviewError);
  });

  it('rejects any response that does not prove preview-only behavior',()=>{
    expect(()=>validateCoverLetterPreview({...preview(),read_only:false},selection)).toThrow(CoverLetterPreviewError);
    expect(()=>validateCoverLetterPreview({...preview(),document_created:true},selection)).toThrow(CoverLetterPreviewError);
  });

  it('shows only returned facts with unique verified, approved source provenance',()=>{
    expect(mapApprovedCoverLetterFactSources(preview(),facts)).toEqual([
      {id:'approved-linux',text:'Maintained Linux infrastructure for production services.',
        source:'Verified employer record · 2025',matchedTerms:['linux','infrastructure']},
    ]);
    expect(()=>mapApprovedCoverLetterFactSources(preview({fact_ids:['pending-cert']}),facts)).toThrow(CoverLetterPreviewError);
    expect(()=>mapApprovedCoverLetterFactSources(preview({fact_ids:['missing']}),facts)).toThrow(CoverLetterPreviewError);
    expect(()=>mapApprovedCoverLetterFactSources(preview(),[facts[0],facts[0]])).toThrow(CoverLetterPreviewError);
  });

  it('renders the draft, exact fact source, job evidence/strength, and unverified company context',()=>{
    const html=renderToStaticMarkup(<CoverLetterReviewPreviewCard
      profileId={selection.profileId} jobId={selection.jobId} jobTitle={selection.jobTitle}
      company={selection.company} approvedFacts={facts} preview={preview()}/>);

    expect(html).toContain('Alex Example');
    expect(html).toContain('Approved fact sources');
    expect(html).toContain('Verified employer record · 2025');
    expect(html).toContain('Matched job terms: linux, infrastructure');
    expect(html).toContain('Source: saved job posting job-exact');
    expect(html).toContain('Maintain and troubleshoot Linux systems');
    expect(html).toContain('Required');
    expect(html).toContain('Preferred');
    expect(html).toContain('USER_PROVIDED / CONTENT UNVERIFIED');
    expect(html).toContain('Northwind supports regional infrastructure.');
    expect(html).toContain('No document is saved by preview');
    expect(html).not.toContain('Submit application');
  });

  it('accepts and labels reviewed source-grounded generated company context',()=>{
    const generated=preview({company_claims:[{field:'summary',text:'supports regional infrastructure',sources:[
      {origin:'PAGE',sentence:'Northwind no longer supports regional infrastructure.',preceding:['Our history.'],cut_off:false},
    ]}],company_context:{
      content_origin:'GENERATED',content_status:'SOURCE_GROUNDED',
      content:'{"company_name":"Northwind Systems","summary":"Northwind supports regional infrastructure."}',
      rendered_content:'Northwind supports regional infrastructure. Industry: Logistics',
      source_url:'https://careers.northwind.example/about',
    }});
    expect(validateCoverLetterPreview(generated,selection).company_context).toEqual(generated.company_context);
    const html=renderToStaticMarkup(<CoverLetterReviewPreviewCard
      profileId={selection.profileId} jobId={selection.jobId} jobTitle={selection.jobTitle}
      company={selection.company} approvedFacts={facts} preview={generated}/>);

    expect(html).toContain('AI-GENERATED / SOURCE-GROUNDED');
    expect(html).toContain('Northwind supports regional infrastructure. Industry: Logistics');
    expect(html).not.toContain('USER_PROVIDED / CONTENT UNVERIFIED');
    expect(html).toContain('<blockquote>Northwind no longer supports regional infrastructure.</blockquote>');
    expect(html).toContain('Text just before: Our history.');
    expect(html).toContain('It does not check meaning.');
  });

  it('refuses a preview whose company claims cannot all be reviewed',()=>{
    const context={content_origin:'GENERATED' as const,content_status:'SOURCE_GROUNDED' as const,
      content:'{}',source_url:'https://careers.northwind.example/about'};
    for(const company_claims of [undefined,[],[{field:'summary' as const,text:'supports',sources:[]}]]){
      expect(()=>validateCoverLetterPreview(preview({company_context:context,company_claims}),selection))
        .toThrow('A company claim is missing its source sentence.');
    }
    expect(()=>validateCoverLetterPreview(preview({company_claims:undefined}),selection)).toThrow(CoverLetterPreviewError);
  });

  it('warns instead of staying silent when a saved letter cannot show its sources',()=>{
    const generation_context={company_context:{content_origin:'GENERATED',source_url:'https://careers.northwind.example/about'}};
    for(const company_claims of [null,undefined,[]]){
      expect(renderToStaticMarkup(<SavedLetterClaimSources letter={{generation_context,company_claims}}/>))
        .toContain('are unavailable');
    }
    expect(renderToStaticMarkup(<SavedLetterClaimSources letter={{generation_context:{},company_claims:[]}}/>)).toBe('');
  });

  it('rejects company context with a mismatched or unverified origin/status pair',()=>{
    expect(()=>validateCoverLetterPreview(preview({company_context:{
      content_origin:'GENERATED',content_status:'UNVERIFIED',
      content:'Northwind supports regional infrastructure.',source_url:'https://careers.northwind.example/about',
    }}),selection)).toThrow(CoverLetterPreviewError);
    expect(()=>validateCoverLetterPreview(preview({company_context:{
      content_origin:'USER_PROVIDED',content_status:'SOURCE_GROUNDED',
      content:'Northwind supports regional infrastructure.',source_url:'https://careers.northwind.example/about',
    }}),selection)).toThrow(CoverLetterPreviewError);
  });

  it('labels absent company context without inventing content',()=>{
    const html=renderToStaticMarkup(<CoverLetterReviewPreviewCard
      profileId={selection.profileId} jobId={selection.jobId} jobTitle={selection.jobTitle}
      company={selection.company} approvedFacts={facts} preview={preview({company_context:null})}/>);

    expect(html).toContain('No reviewed company context was included in this preview.');
    expect(html).not.toContain('CONTENT UNVERIFIED');
  });

  it('waits for an explicit preview action and names the exact current selection',()=>{
    const api=vi.fn();
    const html=renderToStaticMarkup(<CoverLetterReviewPreview
      {...selection} approvedFacts={facts} api={api}/>);

    expect(html).toContain('aria-label="Cover letter review preview"');
    expect(html).toContain('profile-exact');
    expect(html).toContain('job-exact');
    expect(html).toContain('Preview cover letter');
    expect(html).toContain('No document is saved until you choose the existing Prepare flow');
    expect(html).not.toContain('Application for Platform Administrator at Northwind Systems');
    expect(api).not.toHaveBeenCalled();
  });

  it('turns stale API conflicts into a clear safe-to-recover message',async()=>{
    const api=vi.fn().mockRejectedValue({status:409,code:'TARGET_JOB_CHANGED',message:'private server detail'});
    const client=createCoverLetterPreviewClient({...selection,api});

    await expect(client.generate({style:'professional',length:'NORMAL'})).rejects.toMatchObject({
      code:'STALE_SELECTION',message:expect.stringContaining('Reload the selected profile and job'),
    });
    await expect(client.generate({style:'professional',length:'NORMAL'})).rejects.not.toThrow('private server detail');
  });
});
