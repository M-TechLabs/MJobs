// @vitest-environment jsdom
import React, { act, type ReactElement } from 'react';
import { createRoot } from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import {
  COPY_EXPLANATION_FAILURE_TEXT,
  formatExplanationText,
  MatchingExplanationPanel,
  type MatchingExplanationPanelProps,
  type MatchExplanationResponse,
} from './matching-explanation';

const response:MatchExplanationResponse = {
  profile_id:'profile-1',search_profile_id:'search-cloud',job_id:'job-1',score:82.5,
  resolution:'CURRENT',
  profile_resolution:{
    requested_role_family:'Cloud Operations',selected_role_family:'Cloud Operations',
    profile_id:'scoring-1',profile_version:'version-4',selection:'ROLE_FAMILY',
  },
  scoring_profile:{id:'scoring-1',version:'version-4',role_family:'Cloud Operations'},
  scoring_contributions:[
    {dimension:'skills',weight:60,raw_score:75,weighted_contribution:45,
      explanation:'Approved Kubernetes and Linux skills align with this posting.',
      provenance:{source:'approved_profile_skills',evidence_ref:'fact:skill-17'}},
    {dimension:'ai_intensity',weight:20,raw_score:null,weighted_contribution:null,
      explanation:'AI intensity is UNKNOWN because source metadata is unavailable.',
      provenance:{source:'UNKNOWN'}},
  ],
};

function props(overrides:Partial<MatchingExplanationPanelProps> = {}):MatchingExplanationPanelProps {
  return {
    profileId:'profile-1',searchProfileId:'search-cloud',jobId:'job-1',
    state:'ready',explanation:response,error:null,onRetry:undefined,...overrides,
  };
}

function html(overrides:Partial<MatchingExplanationPanelProps> = {}):string {
  return renderToStaticMarkup(<MatchingExplanationPanel {...props(overrides)}/>);
}

function button(tree:ReactElement<any>,name:string):ReactElement<any>|null {
  function find(node:unknown):ReactElement<any>|null {
    if(Array.isArray(node)) {
      for(const child of node) {
        const found=find(child);
        if(found) return found;
      }
      return null;
    }
    if(!React.isValidElement(node)) return null;
    const element=node as ReactElement<any>;
    if(element.type==='button'&&element.props.children===name) return element;
    return find(element.props.children);
  }
  return find(tree);
}

describe('matching explanation panel',()=>{
  it('shows score, selected role profile attribution, contributions, and provenance as advisory',()=>{
    const markup=html();
    expect(markup).toContain('82.5');
    expect(markup).toContain('Cloud Operations');
    expect(markup).toContain('scoring-1');
    expect(markup).toContain('version-4');
    expect(markup).toContain('skills');
    expect(markup).toContain('75');
    expect(markup).toContain('45');
    expect(markup).toContain('Approved Kubernetes and Linux skills align');
    expect(markup).toContain('approved_profile_skills');
    expect(markup).toContain('fact:skill-17');
    expect(markup).toContain('Advisory score');
    expect(markup).toContain('does not change hard eligibility');
    expect(markup).toContain('aria-label="Scoring signal contributions"');
    expect(markup).not.toContain('<form');
    expect(markup).not.toContain('Submit application');
    expect(markup).not.toContain('Generate');
  });

  it('renders absent raw score and contribution as explicit UNKNOWN with provenance',()=>{
    const markup=html();
    expect(markup).toContain('AI intensity');
    expect(markup).toContain('<th scope="row">AI intensity</th>');
    expect(markup).toContain('<th scope="col">Raw score</th>');
    expect(markup).toContain('<th scope="col">Weighted contribution</th>');
    expect(markup).toContain('<td>UNKNOWN</td><td>UNKNOWN</td>');
    expect(markup).toContain('AI intensity is UNKNOWN');
    expect(markup).toContain('UNKNOWN');
  });

  it('keeps loading and unavailable states free of prior score details',()=>{
    const loading=html({state:'loading'});
    expect(loading).toContain('role="status"');
    expect(loading).toContain('Loading saved match explanation');
    expect(loading).not.toContain('82.5');
    const empty=html({state:'empty',explanation:null});
    expect(empty).toContain('No saved score breakdown is available');
    expect(empty).not.toContain('scoring-1');
  });

  it('presents a typed unavailable score without stale refresh or invented details',()=>{
    const unavailable={
      profile_id:'profile-1',search_profile_id:'search-cloud',job_id:'job-1',
      state:'UNAVAILABLE' as const,reason:'SKILL_COVERAGE_UNAVAILABLE' as const,
    };
    const markup=html({state:'unavailable',explanation:unavailable});
    expect(markup).toContain('This saved match is unscored because no skill evidence was detected');
    expect(markup).toContain('It is not a stale result');
    expect(markup).not.toContain('Refresh explanation');
    expect(markup).not.toContain('Copy explanation');
    expect(markup).not.toContain('Scoring signal contributions');
    expect(markup).not.toContain('Saved match score:</strong> 0');
  });

  it('shows a safe error and invokes retry only after explicit user action',()=>{
    const onRetry=vi.fn();
    const markup=html({state:'error',explanation:null,error:'Saved explanation could not be loaded.',onRetry});
    expect(markup).toContain('role="alert"');
    expect(markup).toContain('Saved explanation could not be loaded.');
    expect(markup).not.toContain('82.5');
    const tree=MatchingExplanationPanel(props({state:'error',explanation:null,error:'Unavailable',onRetry}));
    const retry=button(tree,'Retry explanation');
    expect(retry).not.toBeNull();
    retry?.props.onClick();
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it.each([
    ['profileId','profile-2'],
    ['searchProfileId','search-other'],
    ['jobId','job-2'],
  ] as const)('clears a saved explanation when selected %s changes',(_field,value)=>{
    const markup=html({[_field]:value});
    expect(markup).toContain('role="alert"');
    expect(markup).toContain('does not match the selected profile, saved search, and job');
    expect(markup).not.toContain('82.5');
    expect(markup).not.toContain('Approved Kubernetes');
    expect(markup).not.toContain('fact:skill-17');
  });

  it('fails closed on invalid contribution data or inconsistent profile versions',()=>{
    const malformed={...response,scoring_contributions:[{
      ...response.scoring_contributions[0],weight:101,
    }]} as unknown as MatchExplanationResponse;
    const markup=html({explanation:malformed});
    expect(markup).toContain('Saved score explanation is unavailable');
    expect(markup).not.toContain('82.5');
    const staleProfile={...response,profile_resolution:{
      ...response.profile_resolution,profile_version:'old-version',
    }};
    const staleMarkup=html({explanation:staleProfile});
    expect(staleMarkup).toContain('Saved score explanation is unavailable');
    expect(staleMarkup).not.toContain('Approved Kubernetes');
    const inconsistentUnknown={...response,scoring_contributions:[{
      ...response.scoring_contributions[1],weighted_contribution:1,
    }]} as unknown as MatchExplanationResponse;
    const inconsistentMarkup=html({explanation:inconsistentUnknown});
    expect(inconsistentMarkup).toContain('Saved score explanation is unavailable');
    expect(inconsistentMarkup).not.toContain('82.5');
  });

  it('labels a legacy score without inventing a selected profile',()=>{
    const legacy:MatchExplanationResponse={
      ...response,resolution:'LEGACY_DEFAULT',scoring_profile:null,
      profile_resolution:{
        requested_role_family:null,selected_role_family:null,
        profile_id:null,profile_version:null,selection:'LEGACY_DEFAULT',
      },
    };
    const markup=html({explanation:legacy});
    expect(markup).toContain('Legacy default scoring');
    expect(markup).not.toContain('scoring-1');
    expect(markup).toContain('82.5');
  });

  it('formats signed positive contributions, zero, UNKNOWN, decimals, and final Score line',()=>{
    expect(formatExplanationText(response)).toBe([
      '+45 Skills',
      'UNKNOWN AI intensity',
      '',
      'Score: 82.5',
    ].join('\n'));

    const zeroAndDecimals:MatchExplanationResponse={
      ...response,
      score:12.75,
      scoring_contributions:[
        {dimension:'skills',weight:60,raw_score:0,weighted_contribution:0,
          explanation:'No approved skill evidence matched.',provenance:{source:'approved_profile_skills'}},
        {dimension:'title_similarity',weight:40,raw_score:31.88,weighted_contribution:12.75,
          explanation:'Partial title match.',provenance:{source:'title_rules'}},
      ],
    };
    expect(formatExplanationText(zeroAndDecimals)).toBe([
      '0 Skills',
      '+12.75 Title Similarity',
      '',
      'Score: 12.75',
    ].join('\n'));

    const withRealDeduction:MatchExplanationResponse={
      ...response,
      score:91,
      scoring_contributions:[
        {dimension:'skills',weight:100,raw_score:96,weighted_contribution:96,
          explanation:'Skills match.',provenance:{source:'approved_profile_skills'}},
        {dimension:'education',weight:10,raw_score:0,weighted_contribution:-5,
          explanation:'Preferred bachelor degree missing.',provenance:{source:'education_rules'}},
      ],
    };
    expect(formatExplanationText(withRealDeduction)).toBe([
      '+96 Skills',
      '',
      '-5 Education',
      '',
      'Score: 91',
    ].join('\n'));
  });

  it('renders copy action only for current, scope-validated explanations',()=>{
    expect(html()).toContain('Copy explanation');
    expect(html({state:'loading'})).not.toContain('Copy explanation');
    expect(html({state:'empty',explanation:null})).not.toContain('Copy explanation');
    expect(html({state:'error',explanation:null,error:'Unavailable'})).not.toContain('Copy explanation');
    expect(html({jobId:'job-2'})).not.toContain('Copy explanation');
    const malformed={...response,scoring_contributions:[{
      ...response.scoring_contributions[0],weight:101,
    }]} as unknown as MatchExplanationResponse;
    expect(html({explanation:malformed})).not.toContain('Copy explanation');
  });

  it('renders signed feedback and denial rows reconciling with the final legacy-default score',()=>{
    const reconciled:MatchExplanationResponse={
      profile_id:'profile-1',search_profile_id:'search-cloud',job_id:'job-1',score:55.37,
      resolution:'LEGACY_DEFAULT',
      profile_resolution:{
        requested_role_family:null,selected_role_family:null,
        profile_id:null,profile_version:null,selection:'LEGACY_DEFAULT',
      },
      scoring_profile:null,
      scoring_contributions:[
        {dimension:'skills',weight:100,raw_score:66.67,weighted_contribution:66.67,
          explanation:'Deterministic skill coverage baseline before deductions.',
          provenance:{source:'LEGACY_MATCH_BASELINE'}},
        {dimension:'feedback_preference_salary',weight:15,raw_score:0,weighted_contribution:-8.3,
          explanation:'Reviewed salary feedback preference reduced the score.',
          provenance:{source:'FEEDBACK_PREFERENCE_SALARY_FIT',evidence_ref:'match:fit_factors/salary'}},
        {dimension:'preferred_skill_deduction_kubernetes',weight:3,raw_score:0,weighted_contribution:-3,
          explanation:'Preferred skill explicitly denied in approved profile evidence: Kubernetes (-3 points).',
          provenance:{source:'EXPLICIT_APPROVED_DENIAL',evidence_ref:'preferred_skill_denial:KUBERNETES'}},
      ],
    };
    const markup=html({explanation:reconciled});
    expect(markup).toContain('55.37');
    expect(markup).toContain('66.67');
    expect(markup).toContain('-8.3');
    expect(markup).toContain('-3');
    expect(markup).toContain('Feedback Preference Salary');
    expect(markup).toContain('Preferred Skill Deduction Kubernetes');
    expect(markup).toContain('aria-label="Score reconciliation"');
    expect(markup).toContain('Contribution total:');
    expect(markup).toContain('reconciled');
    expect(formatExplanationText(reconciled)).toBe([
      '+66.67 Skills','',
      '-8.3 Feedback Preference Salary',
      '-3 Preferred Skill Deduction Kubernetes','',
      'Score: 55.37',
    ].join('\n'));
  });

  it('copies formatted explanation only on clipboard success and shows fixed failure text on error',async()=>{
    const writeText=vi.fn<(text:string)=>Promise<void>>().mockResolvedValueOnce(undefined);
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT',true);
    vi.stubGlobal('navigator',{clipboard:{writeText}});
    const container=document.createElement('div');
    const root=createRoot(container);
    try {
      await act(async()=>{
        root.render(<MatchingExplanationPanel {...props()}/>);
      });
      const copyBtn=Array.from(container.querySelectorAll('button')).find(
        el=>el.textContent==='Copy explanation',
      );
      expect(copyBtn).toBeDefined();

      await act(async()=>{
        copyBtn?.click();
      });
      expect(writeText).toHaveBeenCalledWith(formatExplanationText(response));
      expect(container.textContent).toContain('Copied explanation.');
      expect(container.textContent).not.toContain(COPY_EXPLANATION_FAILURE_TEXT);

      writeText.mockRejectedValueOnce(new Error('Raw clipboard internal error'));
      await act(async()=>{
        copyBtn?.click();
      });
      expect(container.textContent).toContain(COPY_EXPLANATION_FAILURE_TEXT);
      expect(container.textContent).not.toContain('Raw clipboard internal error');
      expect(container.textContent).not.toContain('Copied explanation.');
    } finally {
      await act(async()=>{root.unmount();});
      vi.unstubAllGlobals();
    }
  });
});
