// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getByRole, queryByRole, queryByText } from '@testing-library/dom';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  JobComparisonWorkspace,
  JobComparisonWorkspaceView,
  loadJobComparison,
  normalizeJobComparisonResponse,
  type JobComparisonRequest,
  type JobComparisonResponse,
  type JobComparisonWorkspaceViewProps,
} from './job-comparison-workspace';
import { JobComparisonClientError } from './job-comparison-client';

const jobs = [
  { job_id: 'job-a', title: 'Cloud Engineer', company: 'Example One' },
  { job_id: 'job-b', title: 'Platform Engineer', company: 'Example Two' },
  { job_id: 'job-c', title: 'Systems Engineer', company: 'Example Three' },
];

const response: JobComparisonResponse = {
  profile_id: 'profile-a',
  search_profile_id: 'search-a',
  job_ids: ['job-a', 'job-b'],
  jobs: [
    {
      job_id: 'job-a',
      title: 'Cloud Engineer',
      company: 'Example One',
      match_score: 82,
      scoring_contributions: [
        {
          dimension: 'skills', weight: 70, raw_score: 80, weighted_contribution: 56,
          explanation: 'The stored skill signal matched the job snapshot.',
          provenance: { source: 'saved_match', evidence_ref: 'match:job-a:skills' },
        },
        {
          dimension: 'certification', weight: 10, raw_score: null, weighted_contribution: null,
          explanation: 'No stored certification contribution is available.',
          provenance: { source: 'UNKNOWN' },
        },
      ],
    },
    {
      job_id: 'job-b', title: 'Platform Engineer', company: 'Example Two',
      match_score: null, scoring_contributions: [],
    },
  ],
  shared_requirements: [
    {
      term: 'Linux', job_ids: ['job-a', 'job-b'],
      provenance: [
        { job_id: 'job-a', source: 'normalized_required_skill', evidence_ref: 'job-a:req:linux' },
        { job_id: 'job-b', source: 'normalized_required_skill', evidence_ref: 'job-b:req:linux' },
      ],
    },
  ],
  job_specific_requirements: [
    {
      term: 'Kubernetes', job_id: 'job-a',
      provenance: { source: 'normalized_required_skill', evidence_ref: 'job-a:req:kubernetes' },
    },
  ],
  unknowns: [
    { category: 'match_score', job_ids: ['job-b'], reason: 'MATCH_SCORE_MISSING' },
    { category: 'contributions', job_ids: ['job-b'], reason: 'SCORING_CONTRIBUTIONS_MISSING' },
    { category: 'required_terms', job_ids: ['job-b'], reason: 'REQUIREMENTS_MISSING' },
  ],
};
let container:HTMLDivElement;
let root:Root;

beforeEach(()=>{
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT',true);
  container=document.createElement('div');document.body.append(container);root=createRoot(container);
});
afterEach(async()=>{
  await act(async()=>root.unmount());container.remove();vi.unstubAllGlobals();
});

function findElement(
  node: React.ReactNode,
  predicate: (element: React.ReactElement<any>) => boolean,
): React.ReactElement<any> | null {
  if (Array.isArray(node)) {
    for (const child of node) {
      const found = findElement(child, predicate);
      if (found) return found;
    }
    return null;
  }
  if (!React.isValidElement(node)) return null;
  const element = node as React.ReactElement<any>;
  if (predicate(element)) return element;
  return findElement(element.props.children, predicate);
}

function viewProps(
  overrides: Partial<JobComparisonWorkspaceViewProps> = {},
): JobComparisonWorkspaceViewProps {
  return {
    profileId: 'profile-a',
    searchProfileId: 'search-a',
    availableJobs: jobs,
    selectedJobIds: ['job-a', 'job-b'],
    state: 'ready',
    response,
    error: null,
    onSelectionChange: vi.fn(),
    onCompare: vi.fn(),
    onRetry: vi.fn(),
    ...overrides,
  };
}

describe('job comparison workspace', () => {
  it('retains only explicitly selected comparison choices across cursor pages and clears them on scope change', async () => {
    const onCompare=vi.fn(async(_request:JobComparisonRequest)=>response);
    const pageOne=jobs.slice(0,2);
    const pageTwo=[{job_id:'job-d',title:'Data Engineer',company:'Example Four'}];
    await act(async()=>root.render(<JobComparisonWorkspace
      profileId="profile-a" searchProfileId="search-a" availableJobs={pageOne} onCompare={onCompare}/>));
    await act(async()=>{
      fireEvent.click(getByRole(container,'checkbox',{name:'Compare Cloud Engineer at Example One'}));
      fireEvent.click(getByRole(container,'checkbox',{name:'Compare Platform Engineer at Example Two'}));
    });
    await act(async()=>root.render(<JobComparisonWorkspace
      profileId="profile-a" searchProfileId="search-a" availableJobs={pageTwo} onCompare={onCompare}/>));
    expect((getByRole(container,'checkbox',{name:'Compare Cloud Engineer at Example One'}) as HTMLInputElement).checked).toBe(true);
    expect((getByRole(container,'checkbox',{name:'Compare Platform Engineer at Example Two'}) as HTMLInputElement).checked).toBe(true);
    expect(queryByRole(container,'checkbox',{name:'Compare Systems Engineer at Example Three'})).toBeNull();
    expect(getByRole(container,'checkbox',{name:'Compare Data Engineer at Example Four'})).toBeTruthy();
    await act(async()=>fireEvent.click(getByRole(container,'button',{name:'Compare selected jobs'})));
    expect(onCompare).toHaveBeenCalledWith({profile_id:'profile-a',search_profile_id:'search-a',job_ids:['job-a','job-b']});

    await act(async()=>root.render(<JobComparisonWorkspace
      profileId="profile-b" searchProfileId="search-b" availableJobs={[{job_id:'foreign',title:'Other role',company:'Other Co'}]}
      onCompare={onCompare}/>));
    expect(queryByRole(container,'checkbox',{name:'Compare Cloud Engineer at Example One'})).toBeNull();
    expect(queryByText(container,'2 selected. Choose 2–10 unique jobs.')).toBeNull();
    expect(container.textContent).toContain('0 selected. Choose 2–10 unique jobs.');
    const singleScopeChoice=getByRole(container,'checkbox',{name:'Compare Other role at Other Co'}) as HTMLInputElement;
    expect(singleScopeChoice.checked).toBe(false);
    const compareButton=getByRole(container,'button',{name:'Compare selected jobs'}) as HTMLButtonElement;
    expect(compareButton.disabled).toBe(true);
    await act(async()=>fireEvent.click(singleScopeChoice));
    expect((getByRole(container,'checkbox',{name:'Compare Other role at Other Co'}) as HTMLInputElement).checked).toBe(true);
    expect(getByRole(container,'button',{name:'Compare selected jobs'})).toHaveProperty('disabled',true);
    await act(async()=>root.render(<JobComparisonWorkspace
      profileId="profile-b" searchProfileId="search-b"
      availableJobs={[{job_id:'job-e',title:'Security Engineer',company:'Example Five'}]}
      onCompare={onCompare}/>));
    expect((getByRole(container,'checkbox',{name:'Compare Other role at Other Co'}) as HTMLInputElement).checked).toBe(true);
    const secondChoice=getByRole(container,'checkbox',{name:'Compare Security Engineer at Example Five'}) as HTMLInputElement;
    expect(secondChoice.checked).toBe(false);
    await act(async()=>fireEvent.click(secondChoice));
    expect(getByRole(container,'button',{name:'Compare selected jobs'})).toHaveProperty('disabled',false);
  });

  it('renders saved scores and contribution provenance with shared and job-specific observed terms', async () => {
    const onCompare = vi.fn(async (_request: JobComparisonRequest) => response);
    const loaded = await loadJobComparison(onCompare, {
      profile_id: 'profile-a', search_profile_id: 'search-a', job_ids: ['job-a', 'job-b'],
    });
    expect(onCompare).toHaveBeenCalledExactlyOnceWith({
      profile_id: 'profile-a', search_profile_id: 'search-a', job_ids: ['job-a', 'job-b'],
    });
    expect(loaded.state).toBe('ready');
    const html = renderToStaticMarkup(<JobComparisonWorkspaceView {...viewProps({
      response: loaded.response,
    })} />);
    expect(html).toContain('Saved match score');
    expect(html).toContain('82/100 — Strong Match');
    expect(html).toContain('saved_match');
    expect(html).toContain('match:job-a:skills');
    expect(html).toContain('The stored skill signal matched the job snapshot.');
    expect(html).toContain('Shared observed requirements');
    expect(html).toContain('Linux');
    expect(html).toContain('job-a:req:linux');
    expect(html).toContain('Job-specific observed requirements');
    expect(html).toContain('Kubernetes');
    expect(html).toContain('job-a:req:kubernetes');
    expect(html).toContain('Observed in job descriptions; not verified candidate qualifications');
  });

  it('labels missing scores, contributions, requirement evidence, and UNKNOWN rows', () => {
    const noRequirements: JobComparisonResponse = {
      ...response,
      shared_requirements: [],
      job_specific_requirements: [],
    };
    const html = renderToStaticMarkup(<JobComparisonWorkspaceView {...viewProps({
      response: noRequirements,
    })} />);
    expect(html).toContain('Platform Engineer');
    expect(html).toContain('UNKNOWN (MATCH_SCORE_MISSING)');
    expect(html).toContain('MATCH_SCORE_MISSING');
    expect(html).toContain('SCORING_CONTRIBUTIONS_MISSING');
    expect(html).toContain('REQUIREMENTS_MISSING');
    expect(html).toContain('certification');
    expect(html).toContain('No stored certification contribution is available.');
    expect(html).toContain('No shared observed requirements are available (UNKNOWN evidence).');
    expect(html).not.toContain('The profile has Kubernetes');
  });

  it('renders the service unknown-reason contract and missing job labels without losing evidence', async () => {
    const serviceResponse = {
      ...response,
      jobs: response.jobs.map(job => job.job_id === 'job-b'
        ? { ...job, title: null, company: null }
        : job),
      unknowns: [
        { category: 'required_terms', job_ids: ['job-b'], reason: 'REQUIREMENTS_MISSING' },
        { category: 'match_score', job_ids: ['job-b'], reason: 'MATCH_SCORE_MISSING' },
        { category: 'contributions', job_ids: ['job-b'], reason: 'SCORING_CONTRIBUTIONS_MISSING' },
      ],
    };
    const request = {
      profile_id: 'profile-a', search_profile_id: 'search-a', job_ids: ['job-a', 'job-b'],
    };
    const loaded = await loadJobComparison(vi.fn(async () => serviceResponse), request);

    expect(loaded.state).toBe('ready');
    expect(normalizeJobComparisonResponse(serviceResponse, request).unknowns.map(row => row.reason)).toEqual([
      'REQUIREMENTS_MISSING', 'MATCH_SCORE_MISSING', 'SCORING_CONTRIBUTIONS_MISSING',
    ]);
    const html = renderToStaticMarkup(<JobComparisonWorkspaceView {...viewProps({
      response: loaded.response,
    })} />);
    expect(html).toContain('Platform Engineer — Example Two');
    expect(html).toContain('job-b — Employer unavailable');
    expect(html).toContain('REQUIREMENTS_MISSING');
    expect(html).toContain('MATCH_SCORE_MISSING');
    expect(html).toContain('SCORING_CONTRIBUTIONS_MISSING');
    expect(html).toContain('UNKNOWN evidence');
  });

  it('rejects foreign profile, saved-search, and job response scope without returning result data', async () => {
    const malformedScope = [
      { ...response, profile_id: 'profile-other' },
      { ...response, search_profile_id: 'search-other' },
      { ...response, job_ids: ['job-a', 'job-foreign'] },
      { ...response, jobs: [response.jobs[0], { ...response.jobs[1], job_id: 'job-foreign' }] },
    ];
    for (const returned of malformedScope) {
      const loaded = await loadJobComparison(vi.fn(async () => returned), {
        profile_id: 'profile-a', search_profile_id: 'search-a', job_ids: ['job-a', 'job-b'],
      });
      expect(loaded.state).toBe('scope-mismatch');
      expect(loaded.response).toBeNull();
      const html = renderToStaticMarkup(<JobComparisonWorkspaceView {...viewProps({
        state: loaded.state, response: loaded.response, error: loaded.error,
      })} />);
      expect(html).toContain('does not match the selected profile, saved search, and jobs');
      expect(html).not.toContain('82/100');
      expect(html).not.toContain('Kubernetes');
    }
  });

  it('shows explicit stale recovery and clears all prior comparison data', async () => {
    const stale = Object.assign(new Error('private stale details'), {
      detail: { code: 'JOB_COMPARISON_STALE_CONTEXT' },
    });
    const loaded = await loadJobComparison(vi.fn(async () => { throw stale; }), {
      profile_id: 'profile-a', search_profile_id: 'search-a', job_ids: ['job-a', 'job-b'],
    });
    expect(loaded.state).toBe('stale');
    const html = renderToStaticMarkup(<JobComparisonWorkspaceView {...viewProps({
      state: loaded.state, response: loaded.response, error: loaded.error,
    })} />);
    expect(html).toContain('Saved job or profile context changed');
    expect(html).toContain('Refresh or change the selected jobs');
    expect(html).not.toContain('private stale details');
    expect(html).not.toContain('82/100');
    expect(html).not.toContain('Kubernetes');
    expect(html).not.toContain('Retry comparison');
    const staleTree = JobComparisonWorkspaceView(viewProps({ state: 'stale', response: null }));
    const compareButton = findElement(staleTree, element => element.props['aria-label'] === 'Compare selected jobs');
    expect(compareButton?.props.disabled).toBe(true);
  });

  it('classifies typed client scope and stale failures and lets users change selection safely', async () => {
    const scenarios = [
      { kind: 'SCOPE_MISMATCH' as const, recovery: 'NONE' as const,
        expected: 'scope-mismatch', explanation: 'does not match the selected profile' },
      { kind: 'STALE_CONTEXT' as const, recovery: 'REFRESH' as const,
        expected: 'stale', explanation: 'Saved job or profile context changed' },
    ];
    for (const scenario of scenarios) {
      const failure = new JobComparisonClientError(
        scenario.kind, 409, scenario.recovery, false, 'private remote context details',
      );
      const loaded = await loadJobComparison(vi.fn(async () => { throw failure; }), {
        profile_id: 'profile-a', search_profile_id: 'search-a', job_ids: ['job-a', 'job-b'],
      });
      expect(loaded.state).toBe(scenario.expected);
      expect(loaded.response).toBeNull();
      const props = viewProps({
        state: loaded.state, response: loaded.response, error: loaded.error,
      });
      const html = renderToStaticMarkup(<JobComparisonWorkspaceView {...props} />);
      expect(html).toContain(scenario.explanation);
      expect(html).not.toContain('private remote context details');
      expect(html).not.toContain('82/100');
      const changeSelection = findElement(
        JobComparisonWorkspaceView(props),
        element => element.type === 'button' && element.props.children === 'Change job selection',
      );
      expect(changeSelection).not.toBeNull();
      changeSelection?.props.onClick();
      expect(props.onSelectionChange).toHaveBeenCalledExactlyOnceWith([]);
    }

    const conflict = new JobComparisonClientError(
      'CONFLICT', 409, 'NONE', false, 'private conflict details',
    );
    const loaded = await loadJobComparison(vi.fn(async () => { throw conflict; }), {
      profile_id: 'profile-a', search_profile_id: 'search-a', job_ids: ['job-a', 'job-b'],
    });
    expect(loaded.state).toBe('error');
    expect(loaded.error).toContain('could not be loaded');
    expect(loaded.error).not.toContain('private conflict details');
  });

  it('fails closed on malformed data and hides private transport details', async () => {
    const invalid = await loadJobComparison(vi.fn(async () => ({
      ...response,
      shared_requirements: [{ ...response.shared_requirements[0], term: '' }],
    })), {
      profile_id: 'profile-a', search_profile_id: 'search-a', job_ids: ['job-a', 'job-b'],
    });
    expect(invalid.state).toBe('error');
    expect(invalid.response).toBeNull();

    const foreignRequirement = await loadJobComparison(vi.fn(async () => ({
      ...response,
      shared_requirements: [{ ...response.shared_requirements[0], job_ids: ['job-a', 'foreign-job'] }],
    })), {
      profile_id: 'profile-a', search_profile_id: 'search-a', job_ids: ['job-a', 'job-b'],
    });
    expect(foreignRequirement.state).toBe('scope-mismatch');
    expect(foreignRequirement.response).toBeNull();

    const failure = await loadJobComparison(vi.fn(async () => {
      throw new Error('private transport details');
    }), { profile_id: 'profile-a', search_profile_id: 'search-a', job_ids: ['job-a', 'job-b'] });
    const html = renderToStaticMarkup(<JobComparisonWorkspaceView {...viewProps({
      state: failure.state, response: failure.response, error: failure.error,
    })} />);
    expect(html).toContain('Job comparison could not be loaded');
    expect(html).toContain('Retry comparison');
    expect(html).not.toContain('private transport details');
    expect(html).not.toContain('82/100');
  });

  it('requires explicit selection and compare action for between two and ten unique jobs', () => {
    const onSelectionChange = vi.fn();
    const onCompare = vi.fn();
    const tree = JobComparisonWorkspaceView(viewProps({
      selectedJobIds: ['job-a'], onSelectionChange, onCompare,
    }));
    const compareButton = findElement(tree, element => element.props['aria-label'] === 'Compare selected jobs');
    expect(compareButton?.props.disabled).toBe(true);
    findElement(tree, element => element.props['aria-label'] === 'Compare Platform Engineer at Example Two')
      ?.props.onChange({ currentTarget: { checked: true } });
    expect(onSelectionChange).toHaveBeenCalledWith(['job-a', 'job-b']);
    expect(onCompare).not.toHaveBeenCalled();

    const selectedTree = JobComparisonWorkspaceView(viewProps({ onCompare }));
    findElement(selectedTree, element => element.props['aria-label'] === 'Compare selected jobs')
      ?.props.onClick();
    expect(onCompare).toHaveBeenCalledTimes(1);
  });

  it('rejects invalid, duplicate, and out-of-range job selections before calling the client', async () => {
    for (const jobIds of [[], ['job-a'], ['job-a', 'job-a'], Array.from({ length: 11 }, (_, index) => `job-${index}`)]) {
      const onCompare = vi.fn(async () => response);
      const loaded = await loadJobComparison(onCompare, {
        profile_id: 'profile-a', search_profile_id: 'search-a', job_ids: jobIds,
      });
      expect(loaded.state).toBe('error');
      expect(loaded.error).toContain('Select between 2 and 10 unique jobs');
      expect(onCompare).not.toHaveBeenCalled();
    }
  });

  it('does not expose scoring, generation, eligibility, or submission actions', () => {
    const html = renderToStaticMarkup(<JobComparisonWorkspaceView {...viewProps()} />);
    expect(html).toContain('Read-only comparison');
    expect(html).not.toMatch(/\b(Recalculate|Generate|Reject|Exclude|Submit|Apply now)\b/i);
  });

  it('renders signed feedback and preferred-skill deductions that reconcile with the saved score', () => {
    const reconciled: JobComparisonResponse = {
      ...response,
      jobs: [
        {
          ...response.jobs[0],
          match_score: 55.37,
          scoring_contributions: [
            { dimension: 'skills', weight: 100, raw_score: 66.67, weighted_contribution: 66.67,
              explanation: 'Deterministic skill coverage baseline before deductions.',
              provenance: { source: 'LEGACY_MATCH_BASELINE' } },
            { dimension: 'feedback_preference_salary', weight: 15, raw_score: 0,
              weighted_contribution: -8.3,
              explanation: 'Reviewed salary feedback preference reduced the score.',
              provenance: { source: 'FEEDBACK_PREFERENCE_SALARY_FIT',
                evidence_ref: 'match:fit_factors/salary' } },
            { dimension: 'preferred_skill_deduction_kubernetes', weight: 3, raw_score: 0,
              weighted_contribution: -3,
              explanation: 'Preferred skill explicitly denied in approved profile evidence: Kubernetes (-3 points).',
              provenance: { source: 'EXPLICIT_APPROVED_DENIAL',
                evidence_ref: 'preferred_skill_denial:KUBERNETES' } },
          ],
        },
        response.jobs[1],
      ],
    };
    const html = renderToStaticMarkup(<JobComparisonWorkspaceView
      {...viewProps({ response: reconciled })} />);
    expect(html).toContain('55.37');
    expect(html).toContain('55.4/100 — Weak Match');
    expect(html).toContain('66.67');
    expect(html).toContain('-8.3');
    expect(html).toContain('-3');
    expect(html).toContain('feedback_preference_salary');
    expect(html).toContain('preferred_skill_deduction_kubernetes');
    expect(html).toContain('Contribution reconciliation for');
    expect(html).toContain('Contribution total:');
    expect(html).toContain('reconciled');
  });

  it('explains why an unscored job has no saved match score without inventing a number', () => {
    const html = renderToStaticMarkup(<JobComparisonWorkspaceView {...viewProps()} />);
    expect(html).toContain('Saved match score for Platform Engineer');
    expect(html).toContain('UNKNOWN (MATCH_SCORE_MISSING)');
    expect(html).not.toContain('0/100 — Poor Match');

    const withoutUnknown: JobComparisonResponse = {
      ...response,
      unknowns: response.unknowns.filter(row => row.category !== 'match_score'),
    };
    const fallbackHtml = renderToStaticMarkup(
      <JobComparisonWorkspaceView {...viewProps({ response: withoutUnknown })} />,
    );
    expect(fallbackHtml).toContain('UNKNOWN (no saved match score)');
    expect(fallbackHtml).not.toContain('0/100 — Poor Match');
  });
});
