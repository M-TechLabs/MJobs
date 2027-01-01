// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import {fireEvent} from '@testing-library/dom';
import {afterEach, beforeEach, describe, expect, it} from 'vitest';
import {
  CampaignAnalytics,
  PIPELINE_FLOW_STAGES,
  parsePipelineFlowReadback,
  type CampaignAnalyticsReport,
} from './campaign-analytics';

const BASE_REPORT = (overrides: Partial<CampaignAnalyticsReport> = {}): CampaignAnalyticsReport => ({
  profile_id: 'profile-v',
  window: {start_at: null, end_at: null},
  campaigns: [{
    campaign_id: 'campaign-v',
    campaign_name: 'Version lineage search',
    source: 'fixture',
    sample_sizes: {
      search_runs: 5,
      runs_with_new_job_counts: 4,
      runs_missing_new_job_counts: 1,
      match_batches: 0,
      match_results: 0,
      applications: 2,
      raw_application_events: 4,
      deduplicated_application_events: 4,
      outcome_unknown: 0,
    },
    known_new_jobs: 3,
    discovered_jobs: null,
    qualified_matches: null,
    applications: 2,
    responses: 0,
    interviews: 0,
    outcomes: {offers: 1, rejections: 1, withdrawals: 1, unknown: 0},
    configurations: [{
      id: 'campaign-v',
      name: 'Version lineage search',
      criteria: {remote: true},
      source_ids: ['fixture'],
      updated_at: '2026-10-01T00:00:00.000000+00:00',
    }],
    time_series: [{
      date: '2026-10-02',
      search_runs: 5,
      runs_with_new_job_counts: 4,
      known_new_jobs: 3,
      discovered_jobs: null,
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
  }],
  limitations: ['Observational counts do not establish cause.'],
  ...overrides,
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
  (globalThis as typeof globalThis & {IS_REACT_ACT_ENVIRONMENT: boolean}).IS_REACT_ACT_ENVIRONMENT = true;
});

afterEach(async () => {
  await act(async () => {root?.unmount();});
  host?.remove();
  root = undefined;
});

describe('CampaignAnalytics version and truncation readback', () => {
  it('truncates long config versions at the 19-character boundary, preserves exact titles, and omits missing badges', async () => {
    const exact19 = 'v1.0-exact-19-chars';
    const exact20 = 'v1.0-exact-20-charss';
    const shaVersion = `sha256:${'a'.repeat(64)}`;
    expect(exact19.length).toBe(19);
    expect(exact20.length).toBe(20);

    const base = BASE_REPORT();
    base.campaigns[0].drilldown.search_runs = [
      {
        run_id: 'op-1:1',
        finished_at: '2026-10-02T01:00:00.000000+00:00',
        status: 'COMPLETED',
        new_jobs: 1,
        campaign_configuration_version: exact19,
      },
      {
        run_id: 'op-2:1',
        finished_at: '2026-10-02T02:00:00.000000+00:00',
        status: 'FAILED',
        new_jobs: null,
        campaign_configuration_version: null,
      },
      {
        run_id: 'op-3:1',
        finished_at: '2026-10-02T03:00:00.000000+00:00',
        status: 'COMPLETED',
        new_jobs: 2,
        campaign_configuration_version: exact20,
      },
    ];
    base.campaigns[0].drilldown.applications = [
      {
        application_id: 'app-sha',
        job_id: 'job-sha',
        created_at: '2026-10-03T01:00:00.000000+00:00',
        state: 'PREPARED',
        target: 'REAL',
        lineage_status: 'ATTRIBUTED',
        campaign_configuration_version: shaVersion,
      },
      {
        application_id: 'app-null',
        job_id: 'job-null',
        created_at: '2026-10-03T02:00:00.000000+00:00',
        state: 'PREPARED',
        target: 'REAL',
        lineage_status: 'ATTRIBUTED',
        campaign_configuration_version: null,
      },
    ];
    base.campaigns[0].drilldown.outcomes = {
      offers: [{
        event_id: 'ev-offer',
        application_id: 'app-sha',
        record_kind: 'PIPELINE_STATUS',
        kind: 'OFFER',
        occurred_at: '2026-10-04T01:00:00.000000+00:00',
        attribution: 'USER_REPORTED',
        campaign_configuration_version: shaVersion,
      }],
      rejections: [{
        event_id: 'ev-reject',
        application_id: 'app-null',
        record_kind: 'PIPELINE_STATUS',
        kind: 'REJECTED',
        occurred_at: '2026-10-04T02:00:00.000000+00:00',
        attribution: 'USER_REPORTED',
        campaign_configuration_version: null,
      }],
      withdrawals: [],
      unknown: [],
    };
    base.campaigns[0].outcomes = {offers: 1, rejections: 1, withdrawals: 0, unknown: 0};

    await mount(<CampaignAnalytics profileId="profile-v" request={async () => base}/>);

    const details = host.querySelector('details.campaign-search-run-details')!;
    expect(details).not.toBeNull();
    expect(details.textContent).not.toContain('Showing ');

    const runItems = Array.from(details.querySelectorAll('ul[aria-label="Search runs"] > li'));
    expect(runItems).toHaveLength(3);
    expect(runItems[0].textContent).toContain('1 new job');
    expect(runItems[0].textContent).not.toContain('1 new jobs');
    expect(runItems[0].querySelector(`[title="${exact19}"]`)?.textContent).toBe(`config ${exact19}`);

    expect(runItems[1].textContent).toContain('new job count unknown');
    expect(runItems[1].textContent).toContain('configuration version unknown');
    expect(runItems[1].querySelector('span[title]')).toBeNull();

    expect(runItems[2].textContent).toContain('2 new jobs');
    expect(runItems[2].querySelector(`[title="${exact20}"]`)?.textContent).toBe(`config ${exact20.slice(0, 15)}…`);

    const drill = host.querySelector('section[aria-label="Funnel drill-through"]')!;
    const drillItems = Array.from(drill.querySelectorAll('ul.campaign-drilldown-list > li'));
    const appSha = drillItems.find(item => item.textContent?.includes('Application · app-sha'))!;
    const appNull = drillItems.find(item => item.textContent?.includes('Application · app-null'))!;
    const offerSha = drillItems.find(item => item.textContent?.includes('Offer · app-sha'))!;
    const rejectNull = drillItems.find(item => item.textContent?.includes('Rejection · app-null'))!;

    expect(appSha.querySelector(`[title="${shaVersion}"]`)?.textContent).toBe(`config ${shaVersion.slice(0, 15)}…`);
    expect(appNull.querySelector('span[title]')).toBeNull();
    expect(appNull.textContent).not.toContain('config ');
    expect(offerSha.querySelector(`[title="${shaVersion}"]`)?.textContent).toBe(`config ${shaVersion.slice(0, 15)}…`);
    expect(rejectNull.querySelector('span[title]')).toBeNull();
    expect(rejectNull.textContent).not.toContain('config ');
  });

  it('shows the authoritative search-run truncation notice when search_runs_truncated is true', async () => {
    const base = BASE_REPORT();
    base.campaigns[0].sample_sizes.search_runs = 5;
    base.campaigns[0].drilldown.search_runs_truncated = true;
    base.campaigns[0].drilldown.search_runs = [
      {
        run_id: 'op-10:1',
        finished_at: '2026-10-02T10:00:00.000000+00:00',
        status: 'COMPLETED',
        new_jobs: 2,
        campaign_configuration_version: null,
      },
      {
        run_id: 'op-11:1',
        finished_at: '2026-10-02T11:00:00.000000+00:00',
        status: 'CANCELLED',
        new_jobs: 1,
        campaign_configuration_version: null,
      },
    ];

    await mount(<CampaignAnalytics profileId="profile-v" request={async () => base}/>);

    const details = host.querySelector('details.campaign-search-run-details')!;
    expect(details.textContent).toContain('Showing 2 of 5 runs.');
    expect(details.querySelectorAll('ul[aria-label="Search runs"] > li')).toHaveLength(2);
  });

  it('omits application denominators for cross-window offers, rejections, and withdrawals', async () => {
    const base = BASE_REPORT();
    base.campaigns[0].applications = 1;
    base.campaigns[0].sample_sizes.applications = 1;
    base.campaigns[0].outcomes = {offers: 1, rejections: 1, withdrawals: 1, unknown: 0};
    base.campaigns[0].drilldown.applications = [{
      application_id: 'app-in-window',
      job_id: 'job-in-window',
      created_at: '2026-10-03T00:00:00.000000+00:00',
      state: 'PREPARED',
      target: 'REAL',
      lineage_status: 'ATTRIBUTED',
      campaign_configuration_version: null,
    }];
    base.campaigns[0].drilldown.outcomes = {
      offers: [{
        event_id: 'ev-offer-old',
        application_id: 'app-prior-window',
        record_kind: 'PIPELINE_STATUS',
        kind: 'OFFER',
        occurred_at: '2026-10-04T00:00:00.000000+00:00',
        attribution: 'USER_REPORTED',
        campaign_configuration_version: null,
      }],
      rejections: [{
        event_id: 'ev-reject-old',
        application_id: 'app-prior-window',
        record_kind: 'PIPELINE_STATUS',
        kind: 'REJECTED',
        occurred_at: '2026-10-05T00:00:00.000000+00:00',
        attribution: 'USER_REPORTED',
        campaign_configuration_version: null,
      }],
      withdrawals: [{
        event_id: 'ev-withdraw-old',
        application_id: 'app-prior-window',
        record_kind: 'PIPELINE_STATUS',
        kind: 'WITHDRAWN',
        occurred_at: '2026-10-06T00:00:00.000000+00:00',
        attribution: 'USER_REPORTED',
        campaign_configuration_version: null,
      }],
      unknown: [],
    };

    await mount(<CampaignAnalytics profileId="profile-v" request={async () => base}/>);

    const chart = host.querySelector('section[aria-label="Funnel chart"]')!;
    expect(chart.querySelector('[data-stage="offers"]')?.textContent).not.toContain('1 apps');
    expect(chart.querySelector('[data-stage="rejections"]')?.textContent).not.toContain('1 apps');
    expect(chart.querySelector('[data-stage="withdrawals"]')?.textContent).not.toContain('1 apps');
    expect(chart.querySelector('[data-stage="unknown"]')?.textContent).toContain('1 apps');
  });

  it('caps continuous-flow readback sections at 100 records and surfaces NOT_READY/INPUT_INVALID notices', async () => {
    const stageStatus = Object.fromEntries(PIPELINE_FLOW_STAGES.map(stage => [stage, true]));
    const mockRuns = Array.from({length: 101}, (_, index) => ({
      application_id: `app-${index}`,
      job_id: `job-${index}`,
      operation_id: `mock-op-${index}`,
      mode: 'MOCK',
      operation_state: 'COMPLETED',
      attempt_state: 'VERIFIED',
      form_fill_completed: true,
      validation_completed: true,
      confirmation_verified: false,
    }));
    const payload = {
      profile_id: 'profile-v',
      discovery_operation_id: 'op-cap',
      stage_status: stageStatus,
      evaluations: [],
      mock_runs: mockRuns,
      confirmations: [],
      tracking: [],
      external_submission_enabled: false,
    };
    const parsed = parsePipelineFlowReadback(payload, 'profile-v', 'op-cap');
    expect(parsed.truncated).toBe(true);
    expect(parsed.mock_runs).toHaveLength(100);

    const base = BASE_REPORT();
    base.campaigns[0].drilldown.search_runs = [
      {
        run_id: 'op-cap:1',
        finished_at: '2026-10-02T12:00:00.000000+00:00',
        status: 'COMPLETED',
        new_jobs: 1,
        campaign_configuration_version: null,
      },
      {
        run_id: 'op-not-ready:1',
        finished_at: '2026-10-02T13:00:00.000000+00:00',
        status: 'COMPLETED',
        new_jobs: 0,
        campaign_configuration_version: null,
      },
      {
        run_id: 'op-bad-input:1',
        finished_at: '2026-10-02T14:00:00.000000+00:00',
        status: 'FAILED',
        new_jobs: null,
        campaign_configuration_version: null,
      },
    ];

    const flowRequest = async (path: string) => {
      if (path.includes('op-cap')) return payload;
      if (path.includes('op-not-ready')) {
        throw Object.assign(new Error('not ready'), {status: 409, code: 'PIPELINE_DISCOVERY_NOT_READY'});
      }
      throw Object.assign(new Error('invalid input'), {status: 422, code: 'PIPELINE_FLOW_INPUT_INVALID'});
    };

    await mount(<CampaignAnalytics profileId="profile-v" request={async () => base} flowRequest={flowRequest}/>);

    const capButton = host.querySelector('button[aria-label="Show continuous-flow readback for run op-cap:1"]')!;
    const notReadyButton = host.querySelector('button[aria-label="Show continuous-flow readback for run op-not-ready:1"]')!;
    const badInputButton = host.querySelector('button[aria-label="Show continuous-flow readback for run op-bad-input:1"]')!;

    await act(async () => {fireEvent.click(capButton);});
    await act(async () => {});
    const capGroup = host.querySelector('div[aria-label="Persisted continuous-flow readback for run op-cap:1"]')!;
    expect(capGroup.textContent).toContain('Showing the first 100 records per section from this readback.');
    expect(capGroup.querySelectorAll('ul[aria-label="Associated application identifiers"] > li')).toHaveLength(100);

    await act(async () => {fireEvent.click(notReadyButton);});
    await act(async () => {});
    expect(host.textContent).toContain('This run’s discovery operation has no completed continuous-flow readback yet.');

    await act(async () => {fireEvent.click(badInputButton);});
    await act(async () => {});
    expect(host.textContent).toContain('This run record does not contain a valid discovery operation identifier for flow readback.');
  });
});
