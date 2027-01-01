// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import {fireEvent, getByRole} from '@testing-library/dom';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';
import {
  CampaignAnalytics,
  type CampaignAnalyticsReport,
} from './campaign-analytics';

const baseReport = (
  profile_id: string,
  campaignOverrides: Partial<CampaignAnalyticsReport['campaigns'][number]> = {},
): CampaignAnalyticsReport => ({
  profile_id,
  window: {start_at: null, end_at: null},
  campaigns: [{
    campaign_id: 'campaign-metrics-1',
    campaign_name: 'Metrics readback campaign',
    source: 'raw_feed_id',
    sample_sizes: {
      search_runs: 2,
      runs_with_new_job_counts: 2,
      runs_missing_new_job_counts: 0,
      match_batches: 0,
      match_results: 0,
      applications: 0,
      raw_application_events: 0,
      deduplicated_application_events: 0,
      outcome_unknown: 0,
    },
    known_new_jobs: 0,
    discovered_jobs: 0,
    qualified_matches: null,
    applications: 0,
    responses: 0,
    interviews: 0,
    outcomes: {offers: 0, rejections: 0, withdrawals: 0, unknown: 0},
    configurations: [],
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
    ...campaignOverrides,
  }],
  limitations: ['Observational counts do not establish cause.'],
});

let root: Root | undefined;
let host: HTMLDivElement;

async function mount(node: React.ReactNode) {
  host = document.createElement('div');
  document.body.append(host);
  root = createRoot(host);
  await act(async () => {root!.render(node);});
  await act(async () => {});
}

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

describe('CampaignAnalytics mounted metrics readback distinctions', () => {
  it('distinguishes captured zero matches from null unknown matches and keeps zero-denominator rates unknown', async () => {
    const zeroCaptured = baseReport('profile-metrics', {
      qualified_matches: 0,
      sample_sizes: {
        search_runs: 1,
        runs_with_new_job_counts: 1,
        runs_missing_new_job_counts: 0,
        match_batches: 1,
        match_results: 0,
        applications: 0,
        raw_application_events: 1,
        deduplicated_application_events: 1,
        outcome_unknown: 0,
      },
    });
    await mount(<CampaignAnalytics profileId="profile-metrics" request={async () => zeroCaptured}/>);

    const text = host.textContent || '';
    expect(text).toContain('Qualified matches: 0 from 0 captured match results.');
    expect(text).toContain('Sample sizes: 1 campaign match batch; 1 raw application event deduplicated to 1.');
    expect(text).toContain('Observational rates: qualified unknown, response unknown, interview unknown, unknown outcome unknown.');
    expect(text).not.toContain('NaN');
    expect(text).not.toContain('Infinity');
    const chart = host.querySelector('section[aria-label="Funnel chart"]')!;
    const qualifiedButton = chart.querySelector('[data-stage="qualified_matches"]')!;
    expect(qualifiedButton.getAttribute('data-count')).toBe('0');
    expect(qualifiedButton.querySelector('small')).toBeNull();

    const unknownMatches = baseReport('profile-metrics', {
      qualified_matches: null,
      sample_sizes: {
        search_runs: 1,
        runs_with_new_job_counts: 1,
        runs_missing_new_job_counts: 0,
        match_batches: 0,
        match_results: 0,
        applications: 0,
        raw_application_events: 0,
        deduplicated_application_events: 0,
        outcome_unknown: 0,
      },
    });
    await act(async () => {
      root!.render(<CampaignAnalytics profileId="profile-metrics" request={async () => unknownMatches}/>);
    });
    await act(async () => {});

    const unknownChart = host.querySelector('section[aria-label="Funnel chart"]')!;
    const unknownButton = unknownChart.querySelector('[data-stage="qualified_matches"]')!;
    expect(unknownButton.getAttribute('data-count')).toBe('unknown');

    await act(async () => {fireEvent.click(unknownButton);});
    const drill = host.querySelector('section[aria-label="Funnel drill-through"]')!;
    expect(drill.textContent).toContain(
      'Qualified matches are unknown because no campaign match batches were captured in this window.',
    );
    expect(drill.textContent).toContain('No captured match batches in this window.');

    await act(async () => {fireEvent.click(getByRole(host, 'button', {name: 'All stages'}));});
    expect(getByRole(host, 'button', {name: 'All stages'}).getAttribute('aria-pressed')).toBe('true');
    expect(drill.textContent).toContain('Showing 0 of 0 deduplicated records.');
  });

  it('distinguishes named-unavailable campaigns, source labels, partial daily bars, and truncated drill-through totals', async () => {
    const truncatedReport = baseReport('profile-metrics', {
      campaign_id: 'campaign-id-only',
      campaign_name: null,
      source: 'raw_feed_id',
      source_label: 'Synthetic Feed A',
      applications: 5,
      sample_sizes: {
        search_runs: 2,
        runs_with_new_job_counts: 1,
        runs_missing_new_job_counts: 1,
        match_batches: 0,
        match_results: 0,
        applications: 5,
        raw_application_events: 5,
        deduplicated_application_events: 5,
        outcome_unknown: 0,
      },
      time_series: [
        {date: '2026-10-08', search_runs: 1, runs_with_new_job_counts: 1, known_new_jobs: 4, discovered_jobs: 4},
        {date: '2026-10-09', search_runs: 1, runs_with_new_job_counts: 0, known_new_jobs: 1, discovered_jobs: null},
      ],
      attribution_coverage: 'DISCOVERY_AND_FUNNEL',
      drilldown: {
        search_runs: [],
        search_runs_truncated: false,
        qualified_matches: [],
        applications: [
          {
            application_id: 'app-1',
            job_id: 'job-1',
            created_at: '2026-10-08T10:00:00.000000+00:00',
            state: 'PREPARED',
            target: 'MOCK',
            lineage_status: 'ATTRIBUTED',
            campaign_configuration_version: null,
          },
          {
            application_id: 'app-2',
            job_id: 'job-2',
            created_at: '2026-10-08T11:00:00.000000+00:00',
            state: 'PREPARED',
            target: 'MOCK',
            lineage_status: 'ATTRIBUTED',
            campaign_configuration_version: null,
          },
        ],
        responses: [],
        interviews: [],
        outcomes: {offers: [], rejections: [], withdrawals: [], unknown: []},
        truncated: true,
      },
    });
    await mount(<CampaignAnalytics profileId="profile-metrics" request={async () => truncatedReport}/>);

    expect(host.querySelector('h3')?.textContent).toBe('Campaign name unavailable');
    expect(host.textContent).not.toContain('Unattributed saved search');
    expect(host.textContent).toContain('Source: Synthetic Feed A');
    expect(host.textContent).not.toContain('Source: raw_feed_id');

    const dailyRows = host.querySelectorAll('li.campaign-daily-row');
    expect(dailyRows).toHaveLength(2);
    expect(dailyRows[0].textContent).toContain('4 jobs');
    expect(dailyRows[0].querySelector('.campaign-funnel-fill.is-partial')).toBeNull();
    expect(dailyRows[1].textContent).toContain('1 known jobs, total unknown');
    expect(dailyRows[1].querySelector('.campaign-funnel-fill.is-partial')).not.toBeNull();

    const drill = host.querySelector('section[aria-label="Funnel drill-through"]')!;
    expect(drill.textContent).toContain(
      'Deduplicated records counted above; the displayed drill-through list is truncated.',
    );
    expect(drill.textContent).toContain('Showing 2 of 5 deduplicated records.');

    const emptyDays = baseReport('profile-metrics', {time_series: []});
    await act(async () => {
      root!.render(<CampaignAnalytics profileId="profile-metrics" request={async () => emptyDays}/>);
    });
    await act(async () => {});
    expect(host.textContent).toContain('No daily events in this window.');
  });

  it('merges deduplicated flow readback rows by application and distinguishes zero from null submission counts', async () => {
    const withRun = baseReport('profile-metrics', {
      drilldown: {
        search_runs: [{
          run_id: 'op-metrics:1',
          finished_at: '2026-10-08T12:00:00.000000+00:00',
          status: 'COMPLETED',
          new_jobs: 2,
          campaign_configuration_version: null,
        }],
        search_runs_truncated: false,
        qualified_matches: [],
        applications: [],
        responses: [],
        interviews: [],
        outcomes: {offers: [], rejections: [], withdrawals: [], unknown: []},
        truncated: false,
      },
    });
    const flowRequest = vi.fn(async () => ({
      discovery_operation_id: 'op-metrics',
      profile_id: 'profile-metrics',
      evaluations: [],
      mock_runs: [{
        application_id: 'app-partial',
        job_id: null,
        operation_id: null,
        mode: null,
        operation_state: null,
        attempt_state: null,
        form_fill_completed: true,
        validation_completed: false,
        confirmation_verified: false,
      }],
      confirmations: [
        {
          application_id: 'app-partial',
          job_id: null,
          state: 'PENDING',
          confirmation_reference: null,
          submission_count: null,
        },
        {
          application_id: 'app-zero-count',
          job_id: 'job-zero',
          state: 'NOT_SUBMITTED',
          confirmation_reference: null,
          submission_count: 0,
        },
      ],
      tracking: [
        {
          application_id: 'app-partial',
          job_id: null,
          pipeline_tracking_status: null,
          pipeline_tracking_attribution: null,
        },
        {
          application_id: 'app-track-only',
          job_id: 'job-track',
          pipeline_tracking_status: 'APPLIED',
          pipeline_tracking_attribution: 'USER_REPORTED',
        },
      ],
      stage_status: {
        discovery: true,
        evaluation: false,
        preparation: true,
        form_fill: true,
        validation: false,
        confirmation: false,
        tracking: false,
      },
      external_submission_enabled: false,
    }));

    await mount(
      <CampaignAnalytics
        profileId="profile-metrics"
        request={async () => withRun}
        flowRequest={flowRequest}
      />,
    );
    const button = host.querySelector<HTMLButtonElement>('button[aria-label^="Show continuous-flow readback"]')!;
    await act(async () => {fireEvent.click(button);});
    await act(async () => {});

    const items = Array.from(
      host.querySelectorAll('ul[aria-label="Associated application identifiers"] > li'),
    );
    expect(items).toHaveLength(3);

    const partialText = items[0].textContent || '';
    expect(partialText).toContain('Application app-partial · job identifier not recorded');
    expect(partialText).toContain(
      'Mock run: mode unknown · operation state unknown · attempt state unknown · form fill recorded · validation not recorded · confirmation not verified',
    );
    expect(partialText).toContain('Confirmation: PENDING · reference not recorded · submission count unknown');
    expect(partialText).toContain('Tracking: no user status recorded · attribution unknown');

    const zeroText = items[1].textContent || '';
    expect(zeroText).toContain('Application app-zero-count · job job-zero');
    expect(zeroText).toContain('Confirmation: NOT_SUBMITTED · reference not recorded · submission count 0');

    const trackOnlyText = items[2].textContent || '';
    expect(trackOnlyText).toContain('Application app-track-only · job job-track');
    expect(trackOnlyText).toContain('Tracking: APPLIED · USER_REPORTED');
  });
});
