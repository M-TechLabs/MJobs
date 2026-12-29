import React from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {describe,expect,it} from 'vitest';
import {ApplicationReviewLedger} from './applications-ledger';
import {savedCompanyContext,SavedLetterClaimSources} from './company-claim-sources';
import {DocumentHistory,type GeneratedDocument} from './document-history';

// An older letter: company context recorded only in the job snapshot.
const generation_context={job_snapshot:{attributes:{approved_company_context:{
  content_origin:'GENERATED',source_url:'https://careers.northwind.example/about'}}}};
const letter={
  id:'letter-1',application_id:'application-1',profile_id:'profile-1',kind:'cover-letter',version:1,
  profile_version:'a'.repeat(64),fact_ids:[],facts_used:[],missing_fact_ids:[],files:{},sha256:{},
  template:'older-template',preview_text:'Saved letter text.',preview_error:null,
  generation_context,company_claims:null,
} as unknown as GeneratedDocument;
const unavailable='source sentences for the company claims in this letter are unavailable';

describe('saved letters whose source sentences cannot be shown',()=>{
  it('says so in document history and the application ledger',()=>{
    expect(renderToStaticMarkup(<DocumentHistory documents={[letter]}/>)).toContain(unavailable);
    expect(renderToStaticMarkup(<ApplicationReviewLedger profileId="profile-1" documents={[letter]}
      answerExportText={null} issues={[]} application={{title:'Engineer',company:'Northwind'} as never}/>))
      .toContain(unavailable);
  });

  it('counts a snapshot-only context as used, and never stays silent on a null list',()=>{
    expect(savedCompanyContext(generation_context)?.origin).toBe('GENERATED');
    for(const value of [{generation_context,company_claims:[]},{generation_context},
      {generation_context:{},company_claims:null}]){
      expect(renderToStaticMarkup(<SavedLetterClaimSources letter={value}/>)).toContain(unavailable);
    }
    expect(renderToStaticMarkup(<SavedLetterClaimSources letter={{generation_context:{},company_claims:[]}}/>)).toBe('');
  });
});
