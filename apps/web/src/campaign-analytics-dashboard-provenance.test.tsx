// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import {fireEvent, getByRole} from '@testing-library/dom';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';
import {
  CampaignAnalytics,
  PIPELINE_FLOW_STAGES,
  parsePipelineFlowReadback,
  type CampaignAnalyticsGroup,
  type CampaignAnalyticsReport,
} from './campaign-analytics';

const baseGroup = (overrides: Partial<CampaignAnalyticsGroup> = {}): CampaignAnalyticsGroup => ({
  campaign_id: 'campaign-a',
  campaign_name: 'Full funnel search',
  source: 'fixture',
  source_label: 'Fixture Feed',
  sample_sizes: {
    search_runs: 3,
    runs_with_new_job_counts: 3,
    runs_missing_new_job_counts: 0,
    match_batches: 1,
    match_results: 2,
    applications: 2,
    raw_application_events: 8,
    deduplicated_application_events: 6,
    outcome_unknown: 1,
  },
  known_new_jobs: 2,
  discovered_jobs: 2,
  qualified_matches: 2,
  applications: 2,
  responses: 1,
  interviews: 1,
  outcomes: {offers: 1, rejections: 1, withdrawals: 1, unknown: 1},
  configurations: [],
  time_series: [{
    date: '2026-10-08',
    search_runs: 3,
    runs_with_new_job_counts: 3,
    known_new_jobs: 2,
    discovered_jobs: 2,
  }],
  attribution_coverage: 'DISCOVERY_AND_FUNNEL',
  drilldown: {
    search_runs: [],
    search_runs_truncated: false,
    qualified_matches: [
      {job_id: 'job-1', evaluated_at: '2026-10-08T10:00:00.000000+00:00', score: 90},
      {job_id: 'job-2', evaluated_at: '2026-10-08T10:05:00.000000+00:00', score: 85},
    ],
    applications: [
      {
        application_id: 'app-1',
        job_id: 'job-1',
        created_at: '2026-10-08T12:00:00.000000+00:00',
        state: 'PREPARED',
        target: 'REAL',
        lineage_status: 'ATTRIBUTED',
        campaign_configuration_version: null,
      },
      {
        application_id: 'app-2',
        job_id: 'job-2',
        created_at: '2026-10-08T13:00:00.000000+00:00',
        state: 'PREPARED',
        target: 'REAL',
        lineage_status: 'ATTRIBUTED',
        campaign_configuration_version: null,
      },
    ],
    responses: [{
      event_id: 'response-1',
      application_id: 'app-1',
      record_kind: 'PIPELINE_STATUS',
      kind: 'RECRUITER_CONTACT',
      occurred_at: '2026-10-09T09:00:00.000000+00:00',
      attribution: 'USER_REPORTED',
      campaign_configuration_version: null,
    }],
    interviews: [{
      event_id: 'interview-1',
      application_id: 'app-2',
      record_kind: 'PIPELINE_STATUS',
      kind: 'INTERVIEW',
      occurred_at: '2026-10-10T09:00:00.000000+00:00',
      attribution: 'USER_REPORTED',
      campaign_configuration_version: null,
    }],
    outcomes: {
      offers: [{
        event_id: 'offer-1',
        application_id: 'app-1',
        record_kind: 'PIPELINE_STATUS',
        kind: 'OFFER',
        occurred_at: '2026-10-11T09:00:00.000000+00:00',
        attribution: 'USER_REPORTED',
        campaign_configuration_version: null,
      }],
      rejections: [{
        event_id: 'rejection-1',
        application_id: 'app-2',
        record_kind: 'PIPELINE_STATUS',
        kind: 'REJECTED',
        occurred_at: '2026-10-12T09:00:00.000000+00:00',
        attribution: 'USER_REPORTED',
        campaign_configuration_version: null,
      }],
      withdrawals: [{
        event_id: 'withdrawal-1',
        application_id: 'app-1',
        record_kind: 'PIPELINE_STATUS',
        kind: 'WITHDRAWN',
        occurred_at: '2026-10-13T09:00:00.000000+00:00',
        attribution: 'USER_REPORTED',
        campaign_configuration_version: null,
      }],
      unknown: [{
        application_id: 'app-2',
        job_id: 'job-2',
        created_at: '2026-10-08T13:00:00.000000+00:00',
        state: 'PREPARED',
        target: 'REAL',
        lineage_status: 'ATTRIBUTED',
        campaign_configuration_version: null,
      }],
    },
    truncated: false,
  },
  ...overrides,
});

const emptyGroup = (overrides: Partial<CampaignAnalyticsGroup> = {}): CampaignAnalyticsGroup => baseGroup({
  campaign_id: 'campaign-b',
  campaign_name: null,
  source: 'raw_b',
  source_label: undefined,
  sample_sizes: {
    search_runs: 1,
    runs_with_new_job_counts: 1,
    runs_missing_new_job_counts: 0,
    match_batches: 1,
    match_results: 0,
    applications: 0,
    raw_application_events: 0,
    deduplicated_application_events: 0,
    outcome_unknown: 0,
  },
  known_new_jobs: 0,
  discovered_jobs: 0,
  qualified_matches: 0,
  applications: 0,
  responses: 0,
  interviews: 0,
  outcomes: {offers: 0, rejections: 0, withdrawals: 0, unknown: 0},
  configurations: [{
    id: 'campaign-b',
    name: 'Historical configuration',
    criteria: {remote: true},
    source_ids: ['raw_b'],
    updated_at: '2026-10-01T00:00:00.000000+00:00',
  }],
  time_series: [],
  attribution_coverage: 'DISCOVERY_ONLY',
  drilldown: {
    search_runs: [],
    search_runs_truncated: false,
    qualified_matches: [],
    applications: [],
    responses: [],
    interviews: [],
    outcomes: {offers: [], rejections: [], withdrawals: [], unknown: []},
    truncated: false,
  },
  ...overrides,
});

const report = (
  profile_id: string,
  overrides: Partial<CampaignAnalyticsReport> = {},
): CampaignAnalyticsReport => ({
  profile_id,
  window: {start_at: null, end_at: null},
  campaigns: [baseGroup()],
  limitations: ['Observational counts do not establish cause.'],
  ...overrides,
});

function apiWindowBound(value: string | null): string | null {
  if (!value) return null;
  const milliseconds = Date.parse(value);
  if (!Number.isFinite(milliseconds)) return null;
  const fraction = value.match(/T\d{2}:\d{2}:\d{2}(?:\.(\d+))?/i)?.[1] || '';
  return `${new Date(milliseconds).toISOString().slice(0, 19)}.${fraction.slice(0, 6).padEnd(6, '0')}+00:00`;
}

function reportForPath(path: string, profileId = 'profile-a'): CampaignAnalyticsReport {
  const params = new URL(path, 'http://localhost').searchParams;
  return report(profileId, {
    window: {
      start_at: apiWindowBound(params.get('start_at')),
      end_at: apiWindowBound(params.get('end_at')),
    },
  });
}

let root: Root | undefined;
let host: HTMLDivElement;

async function mount(node: React.ReactNode) {
  host = document.createElement('div');
  document.body.append(host);
  root = createRoot(host);
  await act(async () => {root!.render(node);});
  await act(async () => {});
}

async function setDate(label: string, value: string) {
  const input = host.querySelector<HTMLInputElement>(`[aria-label="${label}"]`)!;
  await act(async () => {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
    setter.call(input, value);
    input.dispatchEvent(new Event('change', {bubbles: true}));
  });
}

async function submitDates() {
  await act(async () => {
    fireEvent.submit(host.querySelector('form[aria-label="Campaign analytics time window"]')!);
  });
  await act(async () => {});
}

function flowPayload(
  profileId: string,
  operationId: string,
  overrides: Record<string, unknown> = {},
) {
  return {
    discovery_operation_id: operationId,
    profile_id: profileId,
    stage_status: Object.fromEntries(PIPELINE_FLOW_STAGES.map(stage => [stage, true])),
    evaluations: [],
    mock_runs: [],
    confirmations: [],
    tracking: [],
    external_submission_enabled: false,
    ...overrides,
  };
}

const flowMockRun = (index: number, overrides: Record<string, unknown> = {}) => ({
  application_id: `app-${index}`,
  job_id: null,
  operation_id: null,
  mode: null,
  operation_state: null,
  attempt_state: null,
  form_fill_completed: false,
  validation_completed: false,
  confirmation_verified: false,
  ...overrides,
});

const flowConfirmation = (index: number, overrides: Record<string, unknown> = {}) => ({
  application_id: `app-${index}`,
  job_id: null,
  state: 'PENDING',
  confirmation_reference: null,
  submission_count: null,
  ...overrides,
});

const flowTracking = (index: number, overrides: Record<string, unknown> = {}) => ({
  application_id: `app-${index}`,
  job_id: null,
  pipeline_tracking_status: null,
  pipeline_tracking_attribution: null,
  ...overrides,
});

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
});

afterEach(() => {
  if (root) act(() => root!.unmount());
  document.body.innerHTML = '';
  root = undefined;
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('CampaignAnalytics dashboard and filter provenance readback', () => {
  it('rejects a non-four-digit UTC date, clears the alert on edit, and retries with the same applied window', async () => {
    let failNext = false;
    const request = vi.fn((path: string) => {
      if (failNext) {
        failNext = false;
        return Promise.reject(new Error('offline'));
      }
      return Promise.resolve(reportForPath(path));
    });
    await mount(<CampaignAnalytics profileId="profile-a" request={request}/>);
    expect(request).toHaveBeenCalledTimes(1);

    await setDate('Campaign analytics start date', '10000-01-01');
    await submitDates();
    expect(request).toHaveBeenCalledTimes(1);
    expect(host.querySelector('[role="alert"]')?.textContent).toBe(
      'Enter valid UTC dates in YYYY-MM-DD format.',
    );
    expect(host.textContent).toContain('Full funnel search');

    await setDate('Campaign analytics start date', '2026-10-08');
    expect(host.querySelector('[role="alert"]')).toBeNull();
    await submitDates();
    expect(request).toHaveBeenCalledTimes(2);
    expect(request.mock.calls[1][0]).toBe(
      '/profiles/profile-a/campaign-analytics?start_at=2026-10-08T00%3A00%3A00Z',
    );
    expect(host.textContent).toContain('2026-10-08T00:00:00.000000+00:00');
    expect(host.textContent).toContain('now');

    failNext = true;
    await setDate('Campaign analytics end date', '2026-10-09');
    await submitDates();
    expect(request).toHaveBeenCalledTimes(3);
    expect(request.mock.calls[2][0]).toBe(
      '/profiles/profile-a/campaign-analytics?start_at=2026-10-08T00%3A00%3A00Z&end_at=2026-10-09T23%3A59%3A59.999999Z',
    );
    expect(host.textContent).toContain('Campaign analytics could not be loaded for this profile.');

    await act(async () => {
      fireEvent.click(getByRole(host, 'button', {name: 'Retry campaign analytics'}));
    });
    await act(async () => {});
    expect(request).toHaveBeenCalledTimes(4);
    expect(request.mock.calls[3][0]).toBe(request.mock.calls[2][0]);
    expect(host.textContent).toContain('Full funnel search');
    expect(host.textContent).toContain('2026-10-09T23:59:59.999999+00:00');
  });

  it('fails closed on a requested-window scope mismatch and exposes aria-busy across loading and retry', async () => {
    const pending: Array<{path: string; resolve: (value: CampaignAnalyticsReport) => void}> = [];
    const request = vi.fn((path: string) => new Promise<CampaignAnalyticsReport>(resolve => {
      pending.push({path, resolve});
    }));
    await mount(<CampaignAnalytics
      profileId="profile-a"
      startAt="2026-10-08T00:00:00Z"
      request={request}
    />);
    const section = host.querySelector('section[aria-label="Campaign analytics"]')!;
    expect(section.getAttribute('aria-busy')).toBe('true');
    expect(host.textContent).toContain('Loading campaign analytics');
    expect(pending).toHaveLength(1);
    expect(pending[0].path).toBe(
      '/profiles/profile-a/campaign-analytics?start_at=2026-10-08T00%3A00%3A00Z',
    );

    await act(async () => {
      pending[0].resolve(report('profile-a', {
        window: {start_at: '2026-10-09T00:00:00.000000+00:00', end_at: null},
        campaigns: [baseGroup({campaign_name: 'Wrong window result'})],
      }));
    });
    expect(section.getAttribute('aria-busy')).toBe('false');
    expect(host.textContent).toContain('Campaign analytics could not be loaded for this profile.');
    expect(host.textContent).not.toContain('Wrong window result');

    await act(async () => {
      fireEvent.click(getByRole(host, 'button', {name: 'Retry campaign analytics'}));
    });
    expect(section.getAttribute('aria-busy')).toBe('true');
    expect(pending).toHaveLength(2);
    expect(pending[1].path).toBe(pending[0].path);
    await act(async () => {
      pending[1].resolve(report('profile-a', {
        window: {start_at: '2026-10-08T00:00:00.000000+00:00', end_at: null},
        campaigns: [baseGroup({campaign_name: 'Recovered window result'})],
      }));
    });
    expect(section.getAttribute('aria-busy')).toBe('false');
    expect(host.textContent).toContain('Recovered window result');
  });

  it('keeps stage filters per campaign, reconciles every stage drill-through, and resets to all stages', async () => {
    const twoGroups = report('profile-a', {campaigns: [baseGroup(), emptyGroup()]});
    await mount(<CampaignAnalytics profileId="profile-a" request={async () => twoGroups}/>);
    const cards = Array.from(host.querySelectorAll('article.fact'));
    expect(cards).toHaveLength(2);
    const [cardA, cardB] = cards;
    const drillA = cardA.querySelector('section[aria-label="Funnel drill-through"]')!;
    const drillB = cardB.querySelector('section[aria-label="Funnel drill-through"]')!;
    const chartA = cardA.querySelector('section[aria-label="Funnel chart"]')!;
    const chartB = cardB.querySelector('section[aria-label="Funnel chart"]')!;

    expect(cardA.textContent).toContain('Observational rates: qualified 100.0% (2/2), response 50.0% (1/2), interview 50.0% (1/2), unknown outcome 50.0% (1/2).');
    expect(chartA.querySelector('[data-stage="qualified_matches"] small')?.textContent).toBe(' / 2 captured');
    expect(chartA.querySelector('[data-stage="applications"] small')).toBeNull();
    for (const stage of ['responses', 'interviews', 'offers', 'rejections', 'withdrawals', 'unknown']) {
      expect(chartA.querySelector(`[data-stage="${stage}"] small`)?.textContent).toBe(' / 2 apps');
    }
    expect(drillA.textContent).toContain('Showing 10 of 10 deduplicated records.');
    expect(cardA.querySelector('section[aria-label="Historical campaign configuration"]')).toBeNull();
    expect(cardA.querySelector('details.campaign-search-run-details')).toBeNull();
    expect(cardB.textContent).toContain('Campaign name unavailable');
    expect(cardB.textContent).toContain('Source: raw_b');
    expect(cardB.querySelector('section[aria-label="Historical campaign configuration"]')).not.toBeNull();
    expect(cardB.textContent).toContain('No daily events in this window.');
    expect(drillB.textContent).toContain('Showing 0 of 0 deduplicated records.');

    const stageCases: Array<{key: string; label: string; expected: string; absent: string}> = [
      {key: 'qualified_matches', label: 'qualified matches', expected: 'Qualified match · job job-1', absent: 'Application · app-1'},
      {key: 'applications', label: 'applications', expected: 'Application · app-1', absent: 'Qualified match · job job-1'},
      {key: 'responses', label: 'responses', expected: 'Response · app-1', absent: 'Interview · app-2'},
      {key: 'interviews', label: 'interviews', expected: 'Interview · app-2', absent: 'Response · app-1'},
      {key: 'offers', label: 'offers', expected: 'Offer · app-1', absent: 'Rejection · app-2'},
      {key: 'rejections', label: 'rejections', expected: 'Rejection · app-2', absent: 'Offer · app-1'},
      {key: 'withdrawals', label: 'withdrawals', expected: 'Withdrawal · app-1', absent: 'Offer · app-1'},
      {key: 'unknown', label: 'unknown outcomes', expected: 'Unknown outcome · app-2', absent: 'Withdrawal · app-1'},
    ];
    for (const stageCase of stageCases) {
      const stageButton = chartA.querySelector(`[data-stage="${stageCase.key}"]`)!;
      await act(async () => {fireEvent.click(stageButton);});
      expect(stageButton.getAttribute('aria-pressed')).toBe('true');
      expect(stageButton.classList.contains('is-selected')).toBe(true);
      expect(drillA.textContent).toContain(stageCase.expected);
      expect(drillA.textContent).not.toContain(stageCase.absent);
      expect(drillA.textContent).toMatch(
        new RegExp(`Showing [12] of [12] deduplicated record(?:s)? for ${stageCase.label}\\.`),
      );
      expect(drillB.textContent).toContain('Showing 0 of 0 deduplicated records.');
      expect(Array.from(chartB.querySelectorAll('button[data-stage]')).every(
        button => button.getAttribute('aria-pressed') === 'false',
      )).toBe(true);
      expect(chartB.querySelector('.campaign-stage-reset')?.getAttribute('aria-pressed')).toBe('true');
    }

    await act(async () => {
      fireEvent.click(cardA.querySelector('.campaign-stage-reset')!);
    });
    expect(cardA.querySelector('.campaign-stage-reset')?.getAttribute('aria-pressed')).toBe('true');
    expect(drillA.textContent).toContain('Showing 10 of 10 deduplicated records.');
    expect(drillA.textContent).toContain('Qualified match · job job-1');
    expect(drillA.textContent).toContain('Withdrawal · app-1');

    await act(async () => {
      fireEvent.click(chartB.querySelector('[data-stage="applications"]')!);
    });
    expect(drillB.textContent).toContain('Showing 0 of 0 deduplicated records for applications.');
    expect(drillB.textContent).toContain('No records for applications in this window.');
    await act(async () => {
      fireEvent.click(cardB.querySelector('.campaign-stage-reset')!);
    });
    expect(drillB.textContent).toContain('No attributed funnel records in this window.');
  });

  it('shows durable event attribution and record kind in funnel drill-through', async () => {
    const base = baseGroup();
    const funnel = report('profile-a', {
      campaigns: [{
        ...base,
        outcomes: {...base.outcomes, offers: 2},
        drilldown: {
          ...base.drilldown,
          outcomes: {
            ...base.drilldown.outcomes,
            offers: [
              ...base.drilldown.outcomes.offers,
              {
                event_id: 'observed-offer-1',
                application_id: 'app-2',
                record_kind: 'OBSERVED_OUTCOME',
                kind: 'OFFER',
                occurred_at: '2026-10-14T09:00:00.000000+00:00',
                attribution: 'USER_REPORTED_EMAIL',
                campaign_configuration_version: null,
              },
            ],
          },
        },
      }],
    });
    await mount(<CampaignAnalytics profileId="profile-a" request={async () => funnel}/>);
    const drill = host.querySelector('section[aria-label="Funnel drill-through"]')!;
    expect(drill.textContent).toContain(
      'Response · app-1 · RECRUITER_CONTACT · 2026-10-09T09:00:00.000000+00:00 · USER_REPORTED · PIPELINE_STATUS',
    );
    expect(drill.textContent).toContain(
      'Offer · app-2 · OFFER · 2026-10-14T09:00:00.000000+00:00 · USER_REPORTED_EMAIL · OBSERVED_OUTCOME',
    );
  });

  it('rejects malformed optional flow readback fields and applies the 100-row cap per section', () => {
    const valid = flowPayload('profile-a', 'op-1');
    const parsed = parsePipelineFlowReadback(valid, 'profile-a', 'op-1');
    expect(parsed.truncated).toBe(false);
    expect(parsed.external_submission_enabled).toBe(false);

    const malformedCases: Array<Record<string, unknown>> = [
      {stage_status: []},
      {mock_runs: [flowMockRun(0, {job_id: ' bad'})]},
      {mock_runs: [flowMockRun(0, {operation_id: 'bad\u0000'})]},
      {mock_runs: [flowMockRun(0, {mode: 'x'.repeat(61)})]},
      {mock_runs: [flowMockRun(0, {operation_state: ''})]},
      {mock_runs: [flowMockRun(0, {attempt_state: 7})]},
      {mock_runs: [flowMockRun(0, {form_fill_completed: 'true'})]},
      {mock_runs: ['not-an-object']},
      {confirmations: [flowConfirmation(0, {confirmation_reference: ' bad'})]},
      {confirmations: [flowConfirmation(0, {submission_count: -1})]},
      {confirmations: [flowConfirmation(0, {submission_count: 1.5})]},
      {confirmations: [flowConfirmation(0, {submission_count: 1_000_001})]},
      {confirmations: [flowConfirmation(0, {submission_count: '1'})]},
      {confirmations: [null]},
      {tracking: [flowTracking(0, {pipeline_tracking_status: '\u0007'})]},
      {tracking: [42]},
    ];
    for (const malformed of malformedCases) {
      expect(() => parsePipelineFlowReadback(
        flowPayload('profile-a', 'op-1', malformed),
        'profile-a',
        'op-1',
      )).toThrow('FLOW_READBACK_INVALID');
    }

    const hundred = {
      mock_runs: Array.from({length: 100}, (_, index) => flowMockRun(index)),
      confirmations: Array.from({length: 100}, (_, index) => flowConfirmation(index)),
      tracking: Array.from({length: 100}, (_, index) => flowTracking(index)),
    };
    const exactBoundary = parsePipelineFlowReadback(
      flowPayload('profile-a', 'op-1', hundred),
      'profile-a',
      'op-1',
    );
    expect(exactBoundary.truncated).toBe(false);
    expect(exactBoundary.mock_runs).toHaveLength(100);
    expect(exactBoundary.confirmations).toHaveLength(100);
    expect(exactBoundary.tracking).toHaveLength(100);

    const cappedTracking = parsePipelineFlowReadback(
      flowPayload('profile-a', 'op-1', {
        mock_runs: Array.from({length: 1}, (_, index) => flowMockRun(index)),
        confirmations: Array.from({length: 1}, (_, index) => flowConfirmation(index)),
        tracking: Array.from({length: 101}, (_, index) => flowTracking(index)),
      }),
      'profile-a',
      'op-1',
    );
    expect(cappedTracking.truncated).toBe(true);
    expect(cappedTracking.tracking).toHaveLength(100);
    expect(cappedTracking.application_ids).toHaveLength(100);
  });

  it('keeps per-run flow readback states independent and shows enabled external-submission provenance', async () => {
    const base = baseGroup();
    const withRuns = report('profile-a', {
      campaigns: [{
        ...base,
        drilldown: {
          ...base.drilldown,
          search_runs: [
            {
              run_id: 'op-a:1',
              finished_at: '2026-10-08T12:00:00.000000+00:00',
              status: 'COMPLETED',
              new_jobs: 1,
              campaign_configuration_version: null,
            },
            {
              run_id: 'op-b:1',
              finished_at: '2026-10-08T13:00:00.000000+00:00',
              status: 'FAILED',
              new_jobs: null,
              campaign_configuration_version: null,
            },
          ],
        },
      }],
    });
    const flowCalls: string[] = [];
    const flowRequest = vi.fn(async (path: string) => {
      flowCalls.push(path);
      if (path.includes('/op-a/')) {
        const refreshed = flowCalls.filter(item => item.includes('/op-a/')).length > 1;
        return flowPayload('profile-a', 'op-a', {
          external_submission_enabled: true,
          mock_runs: [flowMockRun(0, {
            application_id: refreshed ? 'app-a-refreshed' : 'app-a',
            job_id: 'job-a',
            mode: 'MOCK_SUBMISSION',
            operation_state: 'COMPLETED',
            attempt_state: 'CONFIRMED',
            form_fill_completed: true,
            validation_completed: true,
            confirmation_verified: true,
          })],
        });
      }
      return flowPayload('profile-a', 'op-b', {
        external_submission_enabled: false,
        tracking: [flowTracking(0, {
          application_id: 'app-b',
          job_id: 'job-b',
          pipeline_tracking_status: 'APPLIED',
          pipeline_tracking_attribution: 'USER_REPORTED',
        })],
      });
    });

    await mount(<CampaignAnalytics
      profileId="profile-a"
      request={async () => withRuns}
      flowRequest={flowRequest}
    />);
    expect(flowRequest).not.toHaveBeenCalled();

    const showA = host.querySelector<HTMLButtonElement>(
      'button[aria-label="Show continuous-flow readback for run op-a:1"]',
    )!;
    await act(async () => {fireEvent.click(showA);});
    await act(async () => {});
    expect(flowCalls).toEqual(['/profiles/profile-a/pipeline/op-a/flow']);
    expect(host.textContent).toContain('Persisted readback for discovery operation op-a. External submission: enabled.');
    expect(host.textContent).toContain('Application app-a');
    expect(host.textContent).not.toContain('Application app-b');

    const showB = host.querySelector<HTMLButtonElement>(
      'button[aria-label="Show continuous-flow readback for run op-b:1"]',
    )!;
    await act(async () => {fireEvent.click(showB);});
    await act(async () => {});
    expect(flowCalls).toEqual([
      '/profiles/profile-a/pipeline/op-a/flow',
      '/profiles/profile-a/pipeline/op-b/flow',
    ]);
    expect(host.textContent).toContain('Persisted readback for discovery operation op-b. External submission: off.');
    expect(host.textContent).toContain('Application app-b');
    expect(host.textContent).toContain('Tracking: APPLIED · USER_REPORTED');
    expect(host.textContent).toContain('Application app-a');

    const refreshA = host.querySelector<HTMLButtonElement>(
      'button[aria-label="Refresh continuous-flow readback for run op-a:1"]',
    )!;
    await act(async () => {fireEvent.click(refreshA);});
    await act(async () => {});
    expect(flowCalls[2]).toBe('/profiles/profile-a/pipeline/op-a/flow');
    expect(host.textContent).toContain('Application app-a-refreshed');
    expect(host.textContent).not.toContain('Application app-a ·');
    expect(host.textContent).toContain('Application app-b');
  });
});
