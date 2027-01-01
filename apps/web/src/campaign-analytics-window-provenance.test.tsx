// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import {fireEvent} from '@testing-library/dom';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';
import {
  CampaignAnalytics,
  PIPELINE_FLOW_STAGES,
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

const flowPayload = (
  overrides: Record<string, unknown> = {},
) => ({
  discovery_operation_id: 'op:with:colons',
  profile_id: 'profile-a',
  stage_status: Object.fromEntries(
    PIPELINE_FLOW_STAGES.map(stage => [stage, true]),
  ),
  evaluations: [],
  mock_runs: [],
  confirmations: [],
  tracking: [],
  external_submission_enabled: false,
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

describe('CampaignAnalytics window and durable readback provenance', () => {
  it('canonicalizes offset and fractional UTC window props and fails closed on non-canonical response bounds', async () => {
    const canonicalStart = '2026-10-08T00:00:00.000000+00:00';
    const canonicalEnd = '2026-10-10T04:59:59.123456+00:00';
    const request = vi.fn(async (_path: string) => report('profile-a', {
      window: {start_at: canonicalStart, end_at: canonicalEnd},
      campaigns: [baseGroup({campaign_name: 'Offset window campaign'})],
    }));
    await mount(<CampaignAnalytics
      profileId="profile-a"
      startAt="2026-10-08T05:30:00+05:30"
      endAt="2026-10-09T23:59:59.123456-05:00"
      request={request}
    />);
    expect(request).toHaveBeenCalledWith(
      '/profiles/profile-a/campaign-analytics?start_at=2026-10-08T05%3A30%3A00%2B05%3A30&end_at=2026-10-09T23%3A59%3A59.123456-05%3A00',
    );
    expect(host.textContent).toContain('Offset window campaign');
    expect(host.textContent).toContain(canonicalStart);
    expect(host.textContent).toContain(canonicalEnd);
    expect(host.textContent).not.toContain('+05:30');

    const nonCanonical = vi.fn(async () => report('profile-a', {
      window: {
        start_at: '2026-10-08T05:30:00.000000+05:30',
        end_at: canonicalEnd,
      },
      campaigns: [baseGroup({campaign_name: 'Non-canonical campaign'})],
    }));
    await act(async () => {
      root!.render(<CampaignAnalytics
        profileId="profile-a"
        startAt="2026-10-08T05:30:00+05:30"
        endAt="2026-10-09T23:59:59.123456-05:00"
        request={nonCanonical}
      />);
    });
    await act(async () => {});
    expect(nonCanonical).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain('Campaign analytics could not be loaded for this profile.');
    expect(host.textContent).not.toContain('Non-canonical campaign');
  });

  it('applies an end-only UTC day bound and accepts valid leap-day inclusive bounds', async () => {
    const request = vi.fn(async (path: string) => reportForPath(path));
    await mount(<CampaignAnalytics profileId="profile-a" request={request}/>);
    expect(request).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain('Full funnel search');

    await setDate('Campaign analytics end date', '2026-02-28');
    await submitDates();
    expect(request).toHaveBeenCalledTimes(2);
    expect(request.mock.calls[1][0]).toBe(
      '/profiles/profile-a/campaign-analytics?end_at=2026-02-28T23%3A59%3A59.999999Z',
    );
    expect(host.textContent).toContain(
      'Window: all available history through 2026-02-28T23:59:59.999999+00:00.',
    );

    await setDate('Campaign analytics start date', '2024-02-29');
    await setDate('Campaign analytics end date', '2024-02-29');
    await submitDates();
    expect(request).toHaveBeenCalledTimes(3);
    expect(request.mock.calls[2][0]).toBe(
      '/profiles/profile-a/campaign-analytics?start_at=2024-02-29T00%3A00%3A00Z&end_at=2024-02-29T23%3A59%3A59.999999Z',
    );
    expect(host.textContent).toContain(
      'Window: 2024-02-29T00:00:00.000000+00:00 through 2024-02-29T23:59:59.999999+00:00.',
    );
    expect(host.querySelector('[role="alert"]')).toBeNull();
  });

  it('accepts API-valid space, comma-fraction, lowercase and colonless-offset window props', async () => {
    const startAt = '2026-10-08 00:00:00,5Z';
    const endAt = '2026-10-09t23:59:59,750000999+0530';
    const request = vi.fn(async (_path: string) => report('profile-a', {
      window: {
        start_at: '2026-10-08T00:00:00.500000+00:00',
        end_at: '2026-10-09T18:29:59.750000+00:00',
      },
      campaigns: [baseGroup({campaign_name: 'ISO compatible window campaign'})],
    }));
    await mount(<CampaignAnalytics
      profileId="profile-a"
      startAt={startAt}
      endAt={endAt}
      request={request}
    />);
    const path = request.mock.calls[0][0];
    const params = new URL(path, 'http://localhost').searchParams;
    expect(params.get('start_at')).toBe(startAt);
    expect(params.get('end_at')).toBe(endAt);
    expect(host.textContent).toContain('ISO compatible window campaign');
    expect(host.textContent).toContain('2026-10-08T00:00:00.500000+00:00');
    expect(host.textContent).toContain('2026-10-09T18:29:59.750000+00:00');
    expect(host.querySelector('[role="alert"]')).toBeNull();
  });

  it('derives durable flow application identifiers from record sections, ignores payload-only identifiers, and encodes colon operation ids', async () => {
    const base = baseGroup();
    const withRun = report('profile-a', {
      campaigns: [{
        ...base,
        drilldown: {
          ...base.drilldown,
          search_runs: [{
            run_id: 'op:with:colons:3',
            finished_at: '2026-10-08T12:00:00.000000+00:00',
            status: 'COMPLETED',
            new_jobs: 1,
            campaign_configuration_version: null,
          }],
        },
      }],
    });
    const flowPaths: string[] = [];
    const pendingFlows: Array<(value: unknown) => void> = [];
    const flowRequest = vi.fn((path: string) => {
      flowPaths.push(path);
      return new Promise<unknown>(resolve => {pendingFlows.push(resolve);});
    });
    await mount(<CampaignAnalytics
      profileId="profile-a"
      request={async () => withRun}
      flowRequest={flowRequest}
    />);
    const button = host.querySelector<HTMLButtonElement>(
      'button[aria-label="Show continuous-flow readback for run op:with:colons:3"]',
    )!;
    await act(async () => {fireEvent.click(button);});
    expect(flowPaths).toEqual(['/profiles/profile-a/pipeline/op%3Awith%3Acolons/flow']);
    expect(button.disabled).toBe(true);
    expect(host.querySelector('[role="status"]')?.textContent).toBe(
      'Loading continuous-flow readback…',
    );
    expect(host.textContent).toContain('Checking continuous-flow readback…');

    await act(async () => {
      pendingFlows[0](flowPayload({
        mock_runs: [{
          application_id: 'app-real',
          job_id: 'job-real',
          operation_id: 'run-op',
          mode: 'MOCK_SUBMISSION',
          operation_state: 'COMPLETED',
          attempt_state: 'CONFIRMED',
          form_fill_completed: true,
          validation_completed: true,
          confirmation_verified: true,
        }],
        application_ids: ['app-ghost', 'app-real'],
      }));
    });
    await act(async () => {});
    expect(host.textContent).toContain('Application app-real');
    expect(host.textContent).not.toContain('app-ghost');
    expect(button.disabled).toBe(false);
    expect(button.getAttribute('aria-label')).toBe(
      'Refresh continuous-flow readback for run op:with:colons:3',
    );

    await act(async () => {fireEvent.click(button);});
    await act(async () => {
      pendingFlows[1](flowPayload({application_ids: ['app-ghost']}));
    });
    await act(async () => {});
    expect(flowRequest).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain(
      'No application identifiers are recorded in this run’s continuous-flow readback.',
    );
    expect(host.textContent).not.toContain('app-ghost');
  });

  it('shows unattributed lineage statuses explicitly without guessing a campaign', async () => {
    const base = baseGroup();
    const application = (
      suffix: string,
      lineage_status: 'MISSING' | 'AMBIGUOUS' | 'INVALID',
    ) => ({
      application_id: `app-${suffix}`,
      job_id: `job-${suffix}`,
      created_at: '2026-10-08T10:00:00.000000+00:00',
      state: 'PREPARED',
      target: 'REAL',
      lineage_status,
      campaign_configuration_version: null,
    });
    const unattributed = report('profile-a', {
      campaigns: [{
        ...base,
        campaign_id: null,
        campaign_name: null,
        source: 'UNKNOWN',
        source_label: undefined,
        sample_sizes: {
          ...base.sample_sizes,
          search_runs: 0,
          runs_with_new_job_counts: 0,
          runs_missing_new_job_counts: 0,
          match_batches: 0,
          match_results: 0,
          applications: 3,
          raw_application_events: 3,
          deduplicated_application_events: 3,
          outcome_unknown: 0,
        },
        known_new_jobs: 0,
        discovered_jobs: 0,
        qualified_matches: null,
        applications: 3,
        responses: 0,
        interviews: 0,
        outcomes: {offers: 0, rejections: 0, withdrawals: 0, unknown: 0},
        configurations: [],
        time_series: [],
        attribution_coverage: 'UNATTRIBUTED',
        drilldown: {
          ...base.drilldown,
          applications: [
            application('missing', 'MISSING'),
            application('ambiguous', 'AMBIGUOUS'),
            application('invalid', 'INVALID'),
          ],
        },
      }],
    });
    await mount(<CampaignAnalytics profileId="profile-a" request={async () => unattributed}/>);
    expect(host.querySelector('h3')?.textContent).toBe('Unattributed saved search');
    expect(host.textContent).toContain('Source: UNKNOWN');
    expect(host.textContent).toContain('Unattributed');
    const rows = Array.from(
      host.querySelectorAll('section[aria-label="Funnel drill-through"] ul.campaign-drilldown-list > li'),
    );
    expect(rows).toHaveLength(3);
    expect(rows[0].textContent).toContain('app-missing');
    expect(rows[0].textContent).toContain('MISSING');
    expect(rows[1].textContent).toContain('app-ambiguous');
    expect(rows[1].textContent).toContain('AMBIGUOUS');
    expect(rows[2].textContent).toContain('app-invalid');
    expect(rows[2].textContent).toContain('INVALID');
    expect(host.textContent).toContain('This activity is unattributed to a campaign;');
  });
});
