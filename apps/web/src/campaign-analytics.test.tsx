// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import {fireEvent, getByRole} from '@testing-library/dom';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';
import {
  CampaignAnalytics,
  PIPELINE_FLOW_STAGES,
  campaignConfigurationKey,
  operationIdForRunId,
  parsePipelineFlowReadback,
  type CampaignAnalyticsReport,
} from './campaign-analytics';

const report = (profile_id: string, overrides: Partial<CampaignAnalyticsReport> = {}): CampaignAnalyticsReport => ({
  profile_id, window: {start_at: null, end_at: null}, campaigns: [{
    campaign_id: 'campaign-a', campaign_name: 'Winter search', source: 'fixture',
    sample_sizes: {
      search_runs: 2, runs_with_new_job_counts: 2, runs_missing_new_job_counts: 0,
      match_batches: 0, match_results: 0, applications: 0, raw_application_events: 0,
      deduplicated_application_events: 0, outcome_unknown: 0,
    },
    known_new_jobs: 0, discovered_jobs: 0, qualified_matches: null, applications: 0,
    responses: 0, interviews: 0, outcomes: {offers: 0, rejections: 0, withdrawals: 0, unknown: 0},
    configurations: [{id: 'campaign-a', name: 'Winter search', criteria: {}, source_ids: ['fixture'], updated_at: '2026-01-01T00:00:00.000000+00:00'}],
    time_series: [{date: '2026-01-02', search_runs: 2, runs_with_new_job_counts: 2, known_new_jobs: 0, discovered_jobs: 0}],
    attribution_coverage: 'DISCOVERY_ONLY',
    drilldown: {
      search_runs: [], search_runs_truncated: false,
      qualified_matches: [], applications: [], responses: [], interviews: [],
      outcomes: {offers: [], rejections: [], withdrawals: [], unknown: []}, truncated: false,
    },
  }], limitations: ['Observational counts do not establish cause.'], ...overrides,
});
let root: Root | undefined; let host: HTMLDivElement;
async function mount(node: React.ReactNode) {
  host = document.createElement('div'); document.body.append(host); root = createRoot(host);
  await act(async () => {root!.render(node);});
  await act(async () => {});
}
function deferred<T>() { let resolve!: (value: T) => void; const promise = new Promise<T>(done => {resolve = done;}); return {promise, resolve: (value: T) => resolve(value)}; }
function apiWindowBound(value: string | null): string | null {
  if (!value) return null;
  const milliseconds = Date.parse(value);
  if (!Number.isFinite(milliseconds)) return null;
  const fraction = value.match(/T\d{2}:\d{2}:\d{2}(?:\.(\d+))?/i)?.[1] || '';
  return `${new Date(milliseconds).toISOString().slice(0, 19)}.${fraction.slice(0, 6).padEnd(6, '0')}+00:00`;
}
function reportForPath(path: string, profileId = 'profile-a', campaigns?: CampaignAnalyticsReport['campaigns']): CampaignAnalyticsReport {
  const params = new URL(path, 'http://localhost').searchParams;
  return report(profileId, {
    window: {start_at: apiWindowBound(params.get('start_at')), end_at: apiWindowBound(params.get('end_at'))},
    ...(campaigns ? {campaigns} : {}),
  });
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
async function clickButton(name: string) {
  await act(async () => {fireEvent.click(getByRole(host, 'button', {name}));});
  await act(async () => {});
}
beforeEach(() => {vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);});
afterEach(() => {if (root) act(() => root!.unmount()); document.body.innerHTML = ''; root = undefined; vi.unstubAllGlobals(); vi.restoreAllMocks();});

describe('CampaignAnalytics', () => {
  it('shows daily funnel activity and distinguishes unavailable counts from zero', async () => {
    const base = report('profile-a');
    const campaign = base.campaigns[0];
    const request = vi.fn(async () => report('profile-a', {campaigns: [{...campaign,
      qualified_matches: 1,
      time_series: [
        {date: '2026-01-02', search_runs: 2, runs_with_new_job_counts: 2, known_new_jobs: 0,
          discovered_jobs: 0, qualified_matches: 1, applications: 2, responses: 1,
          interviews: 1, offers: 0, rejections: 0, withdrawals: 0},
        {date: '2026-01-03', search_runs: 0, runs_with_new_job_counts: 0, known_new_jobs: 0,
          discovered_jobs: null},
      ],
    }]}));
    await mount(<CampaignAnalytics profileId="profile-a" request={request}/>);
    const daily = host.querySelector('[aria-label="Daily campaign event totals"]')!;
    expect(daily.textContent).toContain('Daily campaign activity (UTC)');
    expect(daily.textContent).toContain('Qualified matches: 1; applications: 2; responses: 1; interviews: 1; offers: 0');
    expect(daily.textContent).toContain('0 known jobs, total unknown');
    expect(daily.textContent).toContain('applications: unavailable');
  });
  it('requests the exact encoded profile and selected UTC window', async () => {
    const request = vi.fn(async () => report('profile/a', {window: {start_at: '2026-01-01T00:00:00.000000+00:00', end_at: '2026-02-01T00:00:00.000000+00:00'}}));
    await mount(<CampaignAnalytics profileId="profile/a" startAt="2026-01-01T00:00:00Z" endAt="2026-02-01T00:00:00Z" request={request}/>);
    expect(request).toHaveBeenCalledWith('/profiles/profile%2Fa/campaign-analytics?start_at=2026-01-01T00%3A00%3A00Z&end_at=2026-02-01T00%3A00%3A00Z');
    expect(host.querySelector('form[aria-label="Campaign analytics time window"]')).toBeNull();
    expect(host.textContent).toContain('Winter search');
    expect(host.textContent).toContain('2026-01-01T00:00:00.000000+00:00');
    expect(host.textContent).toContain('2026-02-01T00:00:00.000000+00:00');
  });
  it('applies inclusive UTC day bounds, supports open-ended dates, and resets to all history', async () => {
    const request = vi.fn(async (path: string) => reportForPath(path));
    await mount(<CampaignAnalytics profileId="profile-a" request={request}/>);
    expect(request).toHaveBeenCalledTimes(1);
    expect(request.mock.calls[0][0]).toBe('/profiles/profile-a/campaign-analytics');
    expect(host.textContent).toContain('Window: all available history through now.');
    expect(host.textContent).toContain('start and end bounds are inclusive');
    await setDate('Campaign analytics start date', '2026-10-08');
    await setDate('Campaign analytics end date', '2026-10-09');
    expect(request).toHaveBeenCalledTimes(1);
    await submitDates();
    expect(request).toHaveBeenCalledTimes(2);
    expect(request.mock.calls[1][0]).toBe('/profiles/profile-a/campaign-analytics?start_at=2026-10-08T00%3A00%3A00Z&end_at=2026-10-09T23%3A59%3A59.999999Z');
    expect(host.textContent).toContain('2026-10-08T00:00:00.000000+00:00');
    expect(host.textContent).toContain('2026-10-09T23:59:59.999999+00:00');
    await setDate('Campaign analytics end date', '');
    await submitDates();
    expect(request).toHaveBeenCalledTimes(3);
    expect(request.mock.calls[2][0]).toBe('/profiles/profile-a/campaign-analytics?start_at=2026-10-08T00%3A00%3A00Z');
    expect(host.textContent).toContain('2026-10-08T00:00:00.000000+00:00');
    expect(host.textContent).toContain('now');
    await clickButton('Reset dates');
    expect(request).toHaveBeenCalledTimes(4);
    expect(request.mock.calls[3][0]).toBe('/profiles/profile-a/campaign-analytics');
    expect((host.querySelector('[aria-label="Campaign analytics start date"]') as HTMLInputElement).value).toBe('');
    expect((host.querySelector('[aria-label="Campaign analytics end date"]') as HTMLInputElement).value).toBe('');
    expect(host.textContent).toContain('Window: all available history through now.');
  });
  it('rejects a reversed UTC range without requesting or changing the applied window', async () => {
    const request = vi.fn(async (path: string) => reportForPath(path));
    await mount(<CampaignAnalytics profileId="profile-a" request={request}/>);
    expect(request).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain('Winter search');
    await setDate('Campaign analytics start date', '2026-10-10');
    await setDate('Campaign analytics end date', '2026-10-09');
    await submitDates();
    expect(request).toHaveBeenCalledTimes(1);
    expect(host.querySelector('[role="alert"]')?.textContent).toContain(
      'The UTC start date must be on or before the UTC end date.');
    expect(host.textContent).toContain('Winter search');
    await clickButton('Reset dates');
    expect(host.querySelector('[role="alert"]')).toBeNull();
    expect((host.querySelector('[aria-label="Campaign analytics start date"]') as HTMLInputElement).value).toBe('');
    expect((host.querySelector('[aria-label="Campaign analytics end date"]') as HTMLInputElement).value).toBe('');
    expect(request).toHaveBeenCalledTimes(1);
  });
  it('hides old date-window data and ignores stale responses across applied dates and profile change', async () => {
    const pending: Array<{path: string; resolve: (value: CampaignAnalyticsReport) => void}> = [];
    const request = vi.fn((path: string) => new Promise<CampaignAnalyticsReport>(resolve => {
      pending.push({path, resolve});
    }));
    await mount(<CampaignAnalytics profileId="profile-a" request={request}/>);
    expect(pending).toHaveLength(1);
    expect(pending[0].path).toBe('/profiles/profile-a/campaign-analytics');
    await act(async () => {pending[0].resolve(reportForPath(pending[0].path));});
    expect(host.textContent).toContain('Winter search');
    await setDate('Campaign analytics start date', '2026-01-01');
    await setDate('Campaign analytics end date', '2026-01-31');
    await submitDates();
    expect(pending).toHaveLength(2);
    expect(pending[1].path).toBe('/profiles/profile-a/campaign-analytics?start_at=2026-01-01T00%3A00%3A00Z&end_at=2026-01-31T23%3A59%3A59.999999Z');
    expect(host.textContent).toContain('Loading campaign analytics');
    expect(host.textContent).not.toContain('Winter search');
    await setDate('Campaign analytics start date', '2026-02-01');
    await setDate('Campaign analytics end date', '2026-02-28');
    await submitDates();
    expect(pending).toHaveLength(3);
    expect(pending[2].path).toBe('/profiles/profile-a/campaign-analytics?start_at=2026-02-01T00%3A00%3A00Z&end_at=2026-02-28T23%3A59%3A59.999999Z');
    await act(async () => {pending[1].resolve(reportForPath(pending[1].path, 'profile-a', [{...report('profile-a').campaigns[0], campaign_name: 'Stale January window'}]));});
    expect(host.textContent).not.toContain('Stale January window');
    await act(async () => {root!.render(<CampaignAnalytics profileId="profile-b" request={request}/>);});
    expect(pending).toHaveLength(4);
    expect(pending[3].path).toBe('/profiles/profile-b/campaign-analytics?start_at=2026-02-01T00%3A00%3A00Z&end_at=2026-02-28T23%3A59%3A59.999999Z');
    expect(host.textContent).toContain('Loading campaign analytics');
    await act(async () => {pending[2].resolve(reportForPath(pending[2].path, 'profile-a', [{...report('profile-a').campaigns[0], campaign_name: 'Late Profile A window'}]));});
    expect(host.textContent).not.toContain('Late Profile A window');
    await act(async () => {pending[3].resolve(reportForPath(pending[3].path, 'profile-b', [{...report('profile-b').campaigns[0], campaign_name: 'Profile B window'}]));});
    expect(host.textContent).toContain('Profile B window');
    expect(host.textContent).not.toContain('Late Profile A window');
    expect(host.textContent).toContain('2026-02-01T00:00:00.000000+00:00');
    expect(host.textContent).toContain('2026-02-28T23:59:59.999999+00:00');
  });
  it('hides stale profile data while the next profile is pending and ignores its late response', async () => {
    const old = deferred<CampaignAnalyticsReport>(); const fresh = deferred<CampaignAnalyticsReport>();
    const request = vi.fn((path: string) => path.includes('profile-a') ? old.promise : fresh.promise);
    await mount(<CampaignAnalytics profileId="profile-a" request={request}/>);
    await act(async () => root!.render(<CampaignAnalytics profileId="profile-b" request={request}/>));
    expect(host.textContent).toContain('Loading campaign analytics');
    expect(host.textContent).not.toContain('Profile A result');
    await act(async () => {old.resolve(report('profile-a', {campaigns: [{...report('profile-a').campaigns[0], campaign_name: 'Late Profile A'}]}));});
    expect(host.textContent).not.toContain('Late Profile A');
    await act(async () => {fresh.resolve(report('profile-b', {campaigns: [{...report('profile-b').campaigns[0], campaign_name: 'Profile B result'}]}));});
    expect(host.textContent).toContain('Profile B result');
    const mismatch = vi.fn(async () => report('other-profile'));
    await act(async () => root!.render(<CampaignAnalytics profileId="profile-c" request={mismatch}/>));
    expect(host.textContent).toContain('could not be loaded');
    expect(host.textContent).not.toContain('Profile B result');
  });
  it('hides old same-profile window data while pending and rejects a late old-window response', async () => {
    const old = deferred<CampaignAnalyticsReport>(); const fresh = deferred<CampaignAnalyticsReport>();
    const jan = '2026-01-01T00:00:00Z', feb = '2026-02-01T00:00:00Z', mar = '2026-03-01T00:00:00Z';
    const first = report('profile-a', {window: {start_at: '2026-01-01T00:00:00.000000+00:00', end_at: '2026-02-01T00:00:00.000000+00:00'}, campaigns: [{...report('profile-a').campaigns[0], campaign_name: 'January window'}]});
    const second = report('profile-a', {window: {start_at: '2026-02-01T00:00:00.000000+00:00', end_at: '2026-03-01T00:00:00.000000+00:00'}, campaigns: [{...report('profile-a').campaigns[0], campaign_name: 'February window'}]});
    const request = vi.fn((path: string) => path.includes('start_at=2026-02') ? fresh.promise : old.promise);
    await mount(<CampaignAnalytics profileId="profile-a" startAt={jan} endAt={feb} request={async () => first}/>);
    expect(host.textContent).toContain('January window');
    await act(async () => root!.render(<CampaignAnalytics profileId="profile-a" startAt={jan} endAt={feb} request={async () => old.promise}/>));
    expect(host.textContent).not.toContain('January window');
    expect(host.textContent).toContain('Loading campaign analytics');
    await act(async () => root!.render(<CampaignAnalytics profileId="profile-a" startAt={feb} endAt={mar} request={request}/>));
    expect(host.textContent).toContain('Loading campaign analytics');
    expect(host.textContent).not.toContain('January window');
    await act(async () => {old.resolve(first);});
    expect(host.textContent).not.toContain('January window');
    expect(host.textContent).not.toContain('February window');
    await act(async () => {fresh.resolve(second);});
    expect(host.textContent).toContain('February window');
  });
  it('distinguishes a complete zero count from missing counts and unknown funnels', async () => {
    const base = report('profile-a').campaigns[0];
    const capturedConfiguration = {id: 'search-a', name: 'Systems roles', criteria: {include_titles: ['Systems Administrator']}, source_ids: ['feed-a'], updated_at: '2026-10-07T09:00:00.000000+00:00'};
    const criteriaVariation = {...capturedConfiguration, criteria: {include_titles: ['Systems Administrator', 'NOC Engineer']}};
    const revisedConfiguration = {...capturedConfiguration, name: 'Systems roles revised', criteria: {include_titles: ['Systems Administrator', 'NOC Engineer']}, source_ids: ['feed-a', 'feed-b'], updated_at: '2026-10-08T09:00:00.000000+00:00'};
    expect(campaignConfigurationKey(capturedConfiguration)).not.toBe(campaignConfigurationKey(criteriaVariation));
    expect(campaignConfigurationKey(capturedConfiguration)).not.toBe(campaignConfigurationKey(revisedConfiguration));
    expect(campaignConfigurationKey({...capturedConfiguration, criteria: {b: 2, a: [1, 3]}}))
      .toBe(campaignConfigurationKey({...capturedConfiguration, criteria: {a: [1, 3], b: 2}}));
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    const zero = report('profile-a', {campaigns: [{...base, configurations: [capturedConfiguration, criteriaVariation, revisedConfiguration]}]});
    await mount(<CampaignAnalytics profileId="profile-a" request={async () => zero}/>);
    expect(host.textContent).toContain('Runs with job counts: 2 of 2; missing counts: 0');
    expect(host.textContent).toContain('Discovered jobs: 0');
    expect(host.textContent).toContain('Systems roles');
    expect(host.textContent).toContain('Systems roles revised');
    expect(host.querySelectorAll('section[aria-label="Historical campaign configuration"] li')).toHaveLength(3);
    expect(consoleError.mock.calls.flat().join(' ')).not.toContain('same key');
    expect(host.textContent).not.toContain('snapshot_id');
    expect(host.textContent).toContain('Qualified matches: unknown (no captured campaign match batches in this window).');
    expect(host.textContent).toContain('Applications: 0; responses: 0; interviews: 0; outcomes: 0 offers, 0 rejections, 0 withdrawals, 0 unknown.');
    expect(host.textContent).toContain('No attributed funnel records in this window.');
    expect(host.textContent).toContain('Observational counts do not establish cause.');
    const missing = report('profile-a', {campaigns: [{...report('profile-a').campaigns[0], sample_sizes: {...report('profile-a').campaigns[0].sample_sizes, search_runs: 2, runs_with_new_job_counts: 1, runs_missing_new_job_counts: 1}, known_new_jobs: 2, discovered_jobs: null, time_series: [{date: '2026-01-02', search_runs: 2, runs_with_new_job_counts: 1, known_new_jobs: 2, discovered_jobs: null}]}]});
    await act(async () => root!.render(<CampaignAnalytics profileId="profile-a" request={async () => missing}/>));
    expect(host.textContent).toContain('Complete discovered-job total is unknown');
    expect(host.textContent).toContain('total unknown');
    await act(async () => root!.render(<CampaignAnalytics profileId="profile-a" request={async () => report('profile-a', {campaigns: []})}/>));
    expect(host.textContent).toContain('No campaign events are recorded');
  });
  it('shows unattributed discovery runs truthfully without inferring downstream outcomes', async () => {
    const base = report('profile-a').campaigns[0];
    const unattributed = report('profile-a', {campaigns: [{
      ...base, campaign_id: null, campaign_name: null, attribution_coverage: 'UNATTRIBUTED',
      configurations: [],
    }]});
    await mount(<CampaignAnalytics profileId="profile-a" request={async () => unattributed}/>);
    expect(host.textContent).toContain('Unattributed saved search');
    expect(host.textContent).toContain('This activity is unattributed to a campaign; records without deterministic campaign lineage are shown here as unknown/unattributed.');
    expect(host.textContent).toContain('Qualified matches: unknown (no captured campaign match batches in this window).');
    expect(host.textContent).toContain('Applications: 0; responses: 0; interviews: 0; outcomes: 0 offers, 0 rejections, 0 withdrawals, 0 unknown.');
    expect(host.textContent).toContain('Funnel drill-through');
  });
  it('renders attributed funnel counts, chart bars, and interactive stage drill-through', async () => {
    const base = report('profile-a').campaigns[0];
    const configVersion = `sha256:${'a'.repeat(64)}`;
    const funnel: CampaignAnalyticsReport['campaigns'][number] = {
      ...base,
      qualified_matches: 1,
      applications: 2,
      responses: 1,
      interviews: 1,
      outcomes: {offers: 1, rejections: 0, withdrawals: 0, unknown: 1},
      sample_sizes: {
        ...base.sample_sizes, match_batches: 2, match_results: 2, applications: 2,
        raw_application_events: 12, deduplicated_application_events: 3, outcome_unknown: 1,
      },
      attribution_coverage: 'DISCOVERY_AND_FUNNEL',
      drilldown: {
        ...base.drilldown,
        qualified_matches: [{job_id: 'job-1', evaluated_at: '2026-10-08T10:00:00.000000+00:00', score: 80}],
        applications: [
          {
            application_id: 'app-1', job_id: 'job-1',
            created_at: '2026-10-08T12:00:00.000000+00:00', state: 'PREPARED',
            target: 'REAL', lineage_status: 'ATTRIBUTED',
            campaign_configuration_version: configVersion,
          },
          {
            application_id: 'app-2', job_id: 'job-2',
            created_at: '2026-10-08T13:00:00.000000+00:00', state: 'PREPARED',
            target: 'REAL', lineage_status: 'ATTRIBUTED',
            campaign_configuration_version: null,
          },
        ],
        responses: [{
          event_id: 'response-1', campaign_configuration_version: configVersion,
          application_id: 'app-1', record_kind: 'PIPELINE_STATUS',
          kind: 'RECRUITER_CONTACT', occurred_at: '2026-10-10T09:00:00.000000+00:00',
          attribution: 'USER_REPORTED', target: 'REAL',
        }],
        interviews: [{
          event_id: 'interview-1', campaign_configuration_version: configVersion,
          application_id: 'app-1', record_kind: 'PIPELINE_STATUS',
          kind: 'INTERVIEW', occurred_at: '2026-10-11T09:00:00.000000+00:00',
          attribution: 'USER_REPORTED', target: 'REAL',
        }],
        outcomes: {
          offers: [{
            event_id: 'offer-1', campaign_configuration_version: configVersion,
            application_id: 'app-1', record_kind: 'PIPELINE_STATUS',
            kind: 'OFFER', occurred_at: '2026-10-12T09:00:00.000000+00:00',
            attribution: 'USER_REPORTED', target: 'REAL',
          }],
          rejections: [],
          withdrawals: [],
          unknown: [{
            application_id: 'app-2', job_id: 'job-2',
            created_at: '2026-10-08T13:00:00.000000+00:00', state: 'PREPARED',
            target: 'REAL', lineage_status: 'ATTRIBUTED',
            campaign_configuration_version: null,
          }],
        },
        truncated: false,
      },
    };
    await mount(<CampaignAnalytics profileId="profile-a" request={async () => report('profile-a', {campaigns: [funnel]})}/>);
    expect(host.textContent).toContain('Qualified matches: 1 from 2 captured match results.');
    expect(host.textContent).toContain('Applications: 2; responses: 1; interviews: 1; outcomes: 1 offers, 0 rejections, 0 withdrawals, 1 unknown.');
    expect(host.textContent).toContain('Sample sizes: 2 campaign match batches; 12 raw application events deduplicated to 3.');
    expect(host.textContent).toContain('Observational rates: qualified 50.0% (1/2), response 50.0% (1/2), interview 50.0% (1/2), unknown outcome 50.0% (1/2).');
    expect(host.textContent).toContain('Campaign attribution includes explicit downstream lineage records.');
    expect(host.textContent).not.toContain('Local-only mock');
    expect(host.textContent).not.toContain('breakdown unavailable');
    const chart = host.querySelector('section[aria-label="Funnel chart"]')!;
    expect(chart.querySelector('[data-stage="qualified_matches"]')?.getAttribute('data-count')).toBe('1');
    expect(chart.querySelector('[data-stage="applications"]')?.getAttribute('data-count')).toBe('2');
    expect(chart.querySelector('[data-stage="unknown"]')?.getAttribute('data-count')).toBe('1');
    const drill = host.querySelector('section[aria-label="Funnel drill-through"]')!;
    expect(drill.textContent).toContain('Deduplicated records counted above.');
    expect(drill.textContent).toContain('Showing 7 of 7 deduplicated records.');
    expect(drill.textContent).toContain('job-1');
    expect(drill.textContent).toContain('app-1');
    expect(drill.textContent).toContain('RECRUITER_CONTACT');
    expect(drill.querySelector(`[title="${configVersion}"]`)).not.toBeNull();

    await act(async () => {fireEvent.click(chart.querySelector('[data-stage="responses"]')!);});
    expect(drill.textContent).toContain('Showing 1 of 1 deduplicated record for responses.');
    expect(drill.textContent).toContain('RECRUITER_CONTACT');
    expect(drill.textContent).not.toContain('Qualified match');

    await act(async () => {fireEvent.click(chart.querySelector('[data-stage="unknown"]')!);});
    expect(drill.textContent).toContain('Showing 1 of 1 deduplicated record for unknown outcomes.');
    expect(drill.textContent).toContain('Unknown outcome · app-2');
    expect(drill.textContent).not.toContain('RECRUITER_CONTACT');

    await act(async () => {fireEvent.click(chart.querySelector('[data-stage="unknown"]')!);});
    expect(drill.textContent).toContain('Showing 7 of 7 deduplicated records.');
  });
  it('labels local-only mock applications and events in a mixed fixture and real breakdown', async () => {
    const base = report('profile-a').campaigns[0];
    const configVersion = `sha256:${'b'.repeat(64)}`;
    const application = (applicationId: string, target: string) => ({
      application_id: applicationId, job_id: `job-${applicationId}`,
      created_at: '2026-10-08T12:00:00.000000+00:00', state: 'PREPARED',
      target, lineage_status: 'ATTRIBUTED' as const,
      campaign_configuration_version: configVersion,
    });
    const event = (eventId: string, applicationId: string, kind: string, target: string) => ({
      event_id: eventId, application_id: applicationId,
      record_kind: 'PIPELINE_STATUS' as const, kind,
      occurred_at: '2026-10-10T09:00:00.000000+00:00',
      attribution: 'USER_REPORTED', target, campaign_configuration_version: configVersion,
    });
    const mixed: CampaignAnalyticsReport['campaigns'][number] = {
      ...base,
      qualified_matches: 1,
      applications: 3,
      responses: 2,
      interviews: 1,
      outcomes: {offers: 2, rejections: 0, withdrawals: 0, unknown: 1},
      local_only: {
        applications: 2, responses: 1, interviews: 0,
        outcomes: {offers: 1, rejections: 0, withdrawals: 0, unknown: 1},
      },
      sample_sizes: {
        ...base.sample_sizes, match_batches: 1, match_results: 1,
        applications: 3, raw_application_events: 6,
        deduplicated_application_events: 6, outcome_unknown: 1,
      },
      attribution_coverage: 'DISCOVERY_AND_FUNNEL',
      drilldown: {
        ...base.drilldown,
        qualified_matches: [{job_id: 'job-q1', evaluated_at: '2026-10-08T10:00:00.000000+00:00', score: 80}],
        applications: [
          application('app-real', 'REAL'),
          application('app-mock', 'MOCK'),
          application('app-mock-unknown', 'MOCK'),
        ],
        responses: [
          event('response-real', 'app-real', 'RECRUITER_CONTACT', 'REAL'),
          event('response-mock', 'app-mock', 'RECRUITER_CONTACT', 'MOCK'),
        ],
        interviews: [event('interview-real', 'app-real', 'INTERVIEW', 'REAL')],
        outcomes: {
          offers: [
            event('offer-real', 'app-real', 'OFFER', 'REAL'),
            event('offer-mock', 'app-mock', 'OFFER', 'MOCK'),
          ],
          rejections: [], withdrawals: [],
          unknown: [application('app-mock-unknown', 'MOCK')],
        },
        truncated: false,
      },
    };
    await mount(<CampaignAnalytics profileId="profile-a" request={async () => report('profile-a', {campaigns: [mixed]})}/>);
    expect(host.textContent).toContain('Applications: 3; responses: 2; interviews: 1; outcomes: 2 offers, 0 rejections, 0 withdrawals, 1 unknown.');
    expect(host.textContent).toContain(
      'Local-only mock records included in these totals and rates (not real employer outcomes): 2 applications, 1 response, 0 interviews, 1 offer, 0 rejections, 0 withdrawals, 1 unknown outcome.');
    expect(host.textContent).toContain(
      'Observational rates: qualified 100.0% (1/1), response 66.7% (2/3), interview 33.3% (1/3), unknown outcome 33.3% (1/3).');
    const chart = host.querySelector('section[aria-label="Funnel chart"]')!;
    expect(chart.querySelector('[data-stage="applications"]')?.textContent).toContain('2 local-only mock');
    expect(chart.querySelector('[data-stage="responses"]')?.textContent).toContain('1 local-only mock');
    expect(chart.querySelector('[data-stage="offers"]')?.textContent).toContain('1 local-only mock');
    expect(chart.querySelector('[data-stage="unknown"]')?.textContent).toContain('1 local-only mock');
    expect(chart.querySelector('[data-stage="interviews"]')?.textContent).not.toContain('local-only mock');
    expect(chart.querySelector('[data-stage="qualified_matches"]')?.textContent).not.toContain('local-only mock');
    const drill = host.querySelector('section[aria-label="Funnel drill-through"]')!;
    const items = Array.from(drill.querySelectorAll('li'));
    const findItem = (fragment: string) => items.find(item => item.textContent?.includes(fragment));
    expect(findItem('Application · app-real')?.textContent).not.toContain('Local-only mock');
    expect(findItem('Application · app-mock ·')?.textContent).toContain('Local-only mock');
    expect(findItem('Application · app-mock-unknown')?.textContent).toContain('Local-only mock');
    expect(findItem('Response · app-real')?.textContent).not.toContain('Local-only mock');
    expect(findItem('Response · app-mock')?.textContent).toContain('Local-only mock');
    expect(findItem('Interview · app-real')?.textContent).not.toContain('Local-only mock');
    expect(findItem('Offer · app-real')?.textContent).not.toContain('Local-only mock');
    expect(findItem('Offer · app-mock')?.textContent).toContain('Local-only mock');
    expect(findItem('Unknown outcome · app-mock-unknown')?.textContent).toContain('Local-only mock');
  });
  it('labels external-reported targets distinctly and keeps them out of local-only mock counts', async () => {
    const base = report('profile-a').campaigns[0];
    const application = (applicationId: string, target: string) => ({
      application_id: applicationId, job_id: `job-${applicationId}`,
      created_at: '2026-10-08T12:00:00.000000+00:00', state: 'PREPARED',
      target, lineage_status: 'ATTRIBUTED' as const,
      campaign_configuration_version: null,
    });
    const event = (eventId: string, applicationId: string, kind: string, target: string) => ({
      event_id: eventId, application_id: applicationId,
      record_kind: 'PIPELINE_STATUS' as const, kind,
      occurred_at: '2026-10-10T09:00:00.000000+00:00',
      attribution: target === 'EXTERNAL_REPORTED' ? 'EXTERNAL_USER_REPORTED' : 'USER_REPORTED',
      target, campaign_configuration_version: null,
    });
    const mixed: CampaignAnalyticsReport['campaigns'][number] = {
      ...base,
      applications: 3, responses: 2, interviews: 0,
      outcomes: {offers: 0, rejections: 0, withdrawals: 0, unknown: 3},
      sample_sizes: {
        ...base.sample_sizes, applications: 3, raw_application_events: 2,
        deduplicated_application_events: 2, outcome_unknown: 3,
      },
      attribution_coverage: 'DISCOVERY_AND_FUNNEL',
      drilldown: {
        ...base.drilldown,
        applications: [
          application('app-real', 'REAL'),
          application('app-mock', 'MOCK'),
          application('app-external', 'EXTERNAL_REPORTED'),
        ],
        responses: [
          event('response-mock', 'app-mock', 'RECRUITER_CONTACT', 'MOCK'),
          event('response-external', 'app-external', 'RECRUITER_CONTACT', 'EXTERNAL_REPORTED'),
        ],
        outcomes: {
          offers: [], rejections: [], withdrawals: [],
          unknown: [
            application('app-real', 'REAL'),
            application('app-mock', 'MOCK'),
            application('app-external', 'EXTERNAL_REPORTED'),
          ],
        },
        truncated: false,
      },
    };
    await mount(<CampaignAnalytics profileId="profile-a" request={async () => report('profile-a', {campaigns: [mixed]})}/>);
    const text = host.textContent || '';
    expect(text).toContain(
      'Local-only mock records included in these totals and rates (not real employer outcomes): 1 application, 1 response, 0 interviews, 0 offers, 0 rejections, 0 withdrawals, 1 unknown outcome.');
    expect(text).not.toContain('breakdown unavailable');
    expect(text).not.toContain('Target not recorded');
    const chart = host.querySelector('section[aria-label="Funnel chart"]')!;
    expect(chart.querySelector('[data-stage="applications"]')?.textContent).toContain('1 local-only mock');
    expect(chart.querySelector('[data-stage="responses"]')?.textContent).toContain('1 local-only mock');
    expect(chart.querySelector('[data-stage="unknown"]')?.textContent).toContain('1 local-only mock');
    const drill = host.querySelector('section[aria-label="Funnel drill-through"]')!;
    const items = Array.from(drill.querySelectorAll('li'));
    const findItem = (fragment: string) => items.find(item => item.textContent?.includes(fragment));
    expect(findItem('Application · app-real')?.textContent).not.toContain('Externally reported');
    expect(findItem('Application · app-real')?.textContent).not.toContain('Local-only mock');
    expect(findItem('Application · app-mock ·')?.textContent).toContain('Local-only mock');
    expect(findItem('Application · app-external')?.textContent).toContain('Externally reported');
    expect(findItem('Application · app-external')?.textContent).not.toContain('Local-only mock');
    expect(findItem('Response · app-mock')?.textContent).toContain('Local-only mock');
    expect(findItem('Response · app-external')?.textContent).toContain('Externally reported');
    expect(findItem('Response · app-external')?.textContent).not.toContain('Local-only mock');
    expect(findItem('Unknown outcome · app-external')?.textContent).toContain('Externally reported');
    expect(findItem('Unknown outcome · app-external')?.textContent).not.toContain('Local-only mock');
  });
  it('marks local-only breakdown unavailable for legacy withdrawal events without a target', async () => {
    const base = report('profile-a').campaigns[0];
    const legacy: CampaignAnalyticsReport['campaigns'][number] = {
      ...base,
      applications: 1,
      outcomes: {offers: 0, rejections: 0, withdrawals: 1, unknown: 0},
      sample_sizes: {
        ...base.sample_sizes, applications: 1, raw_application_events: 1,
        deduplicated_application_events: 1,
      },
      attribution_coverage: 'DISCOVERY_AND_FUNNEL',
      drilldown: {
        ...base.drilldown,
        applications: [{
          application_id: 'app-real', job_id: 'job-real',
          created_at: '2026-10-08T12:00:00.000000+00:00', state: 'PREPARED',
          target: 'REAL', lineage_status: 'ATTRIBUTED',
          campaign_configuration_version: null,
        }],
        outcomes: {
          offers: [], rejections: [],
          withdrawals: [{
            event_id: 'legacy-withdrawal', application_id: 'app-real',
            record_kind: 'PIPELINE_STATUS', kind: 'WITHDRAWN',
            occurred_at: '2026-10-10T09:00:00.000000+00:00',
            attribution: 'USER_REPORTED', campaign_configuration_version: null,
          }],
          unknown: [],
        },
        truncated: false,
      },
    };
    await mount(<CampaignAnalytics profileId="profile-a" request={async () => report('profile-a', {campaigns: [legacy]})}/>);
    expect(host.textContent).toContain(
      'Local-only mock breakdown unavailable: some legacy records do not record a target.');
    expect(host.textContent).not.toContain('records included in these totals');
    const chart = host.querySelector('section[aria-label="Funnel chart"]')!;
    expect(chart.querySelector('[data-stage="withdrawals"]')?.textContent).not.toContain('local-only mock');
    const drill = host.querySelector('section[aria-label="Funnel drill-through"]')!;
    const withdrawal = Array.from(drill.querySelectorAll('li'))
      .find(item => item.textContent?.includes('Withdrawal · app-real'));
    expect(withdrawal?.textContent).toContain('Target not recorded');
    expect(withdrawal?.textContent).not.toContain('Local-only mock');
    expect(drill.textContent).not.toContain('records included in these totals');
  });
  it('marks absent local-only breakdown unavailable for capped rows and keeps authoritative counts', async () => {
    const base = report('profile-a').campaigns[0];
    const application = {
      application_id: 'app-real', job_id: 'job-real',
      created_at: '2026-10-08T12:00:00.000000+00:00', state: 'PREPARED',
      target: 'REAL', lineage_status: 'ATTRIBUTED' as const,
      campaign_configuration_version: null,
    };
    const truncated: CampaignAnalyticsReport['campaigns'][number] = {
      ...base,
      applications: 501,
      outcomes: {offers: 0, rejections: 0, withdrawals: 0, unknown: 501},
      sample_sizes: {...base.sample_sizes, applications: 501, outcome_unknown: 501},
      attribution_coverage: 'DISCOVERY_AND_FUNNEL',
      drilldown: {
        ...base.drilldown,
        applications: [application],
        outcomes: {offers: [], rejections: [], withdrawals: [], unknown: [application]},
        truncated: true,
      },
    };
    await mount(<CampaignAnalytics profileId="profile-a" request={async () => report('profile-a', {campaigns: [truncated]})}/>);
    expect(host.textContent).toContain(
      'Local-only mock breakdown unavailable: capped drill-through rows are incomplete.');
    expect(host.textContent).not.toContain('records included in these totals');
    let chart = host.querySelector('section[aria-label="Funnel chart"]')!;
    expect(chart.querySelector('[data-stage="applications"]')?.textContent).not.toContain('local-only mock');
    expect(chart.querySelector('[data-stage="unknown"]')?.textContent).not.toContain('local-only mock');

    const authoritative: CampaignAnalyticsReport['campaigns'][number] = {
      ...truncated,
      local_only: {
        applications: 3, responses: 0, interviews: 0,
        outcomes: {offers: 0, rejections: 0, withdrawals: 0, unknown: 2},
      },
    };
    await act(async () => {root!.render(<CampaignAnalytics profileId="profile-a" request={async () => report('profile-a', {campaigns: [authoritative]})}/>);});
    await act(async () => {});
    expect(host.textContent).not.toContain('breakdown unavailable');
    expect(host.textContent).toContain(
      'Local-only mock records included in these totals and rates (not real employer outcomes): 3 applications, 0 responses, 0 interviews, 0 offers, 0 rejections, 0 withdrawals, 2 unknown outcomes.');
    chart = host.querySelector('section[aria-label="Funnel chart"]')!;
    expect(chart.querySelector('[data-stage="applications"]')?.textContent).toContain('3 local-only mock');
    expect(chart.querySelector('[data-stage="unknown"]')?.textContent).toContain('2 local-only mock');
  });
  it('does not present cross-window stage events as ratios of in-window applications', async () => {
    const base = report('profile-a').campaigns[0];
    const application = {
      application_id: 'app-new', job_id: 'job-new',
      created_at: '2026-10-10T08:00:00.000000+00:00', state: 'PREPARED',
      target: 'REAL', lineage_status: 'ATTRIBUTED' as const,
      campaign_configuration_version: null,
    };
    const event = (event_id: string, application_id: string, kind: string, occurred_at: string) => ({
      event_id, application_id, record_kind: 'PIPELINE_STATUS' as const, kind,
      occurred_at, attribution: 'USER_REPORTED', campaign_configuration_version: null,
    });
    const mixed: CampaignAnalyticsReport['campaigns'][number] = {
      ...base,
      applications: 1, responses: 2, interviews: 1,
      outcomes: {offers: 1, rejections: 0, withdrawals: 0, unknown: 1},
      sample_sizes: {
        ...base.sample_sizes, applications: 1, raw_application_events: 4,
        deduplicated_application_events: 4, outcome_unknown: 1,
      },
      attribution_coverage: 'DISCOVERY_AND_FUNNEL',
      drilldown: {
        ...base.drilldown,
        applications: [application],
        responses: [
          event('response-1', 'app-old', 'RECRUITER_CONTACT', '2026-10-10T09:00:00.000000+00:00'),
          event('response-2', 'app-old-2', 'RECRUITER_CONTACT', '2026-10-10T09:05:00.000000+00:00'),
        ],
        interviews: [
          event('interview-1', 'app-old', 'INTERVIEW', '2026-10-10T10:00:00.000000+00:00'),
        ],
        outcomes: {
          offers: [event('offer-1', 'app-old', 'OFFER', '2026-10-10T11:00:00.000000+00:00')],
          rejections: [], withdrawals: [], unknown: [application],
        },
        truncated: false,
      },
    };
    await mount(<CampaignAnalytics profileId="profile-a" request={async () => report('profile-a', {campaigns: [mixed]})}/>);
    const text = host.textContent || '';
    expect(text).toContain('response not comparable (2 responses from applications created outside this window)');
    expect(text).toContain('interview not comparable (1 interview from an application created outside this window)');
    expect(text).toContain('unknown outcome 100.0% (1/1)');
    expect(text).not.toContain('200.0% (2/1)');
    const chart = host.querySelector('section[aria-label="Funnel chart"]')!;
    expect(chart.querySelector('[data-stage="responses"] small')).toBeNull();
    expect(chart.querySelector('[data-stage="interviews"] small')).toBeNull();
    expect(chart.querySelector('[data-stage="offers"] small')).toBeNull();
    expect(chart.querySelector('[data-stage="unknown"] small')?.textContent).toBe(' / 1 apps');
  });
  it('marks cross-window rates unverified when drill-through records are truncated', async () => {
    const base = report('profile-a').campaigns[0];
    const truncated: CampaignAnalyticsReport['campaigns'][number] = {
      ...base,
      applications: 501, responses: 1,
      sample_sizes: {...base.sample_sizes, applications: 501},
      drilldown: {
        ...base.drilldown,
        applications: [{
          application_id: 'app-1', job_id: 'job-1',
          created_at: '2026-10-10T08:00:00.000000+00:00', state: 'PREPARED',
          target: 'REAL', lineage_status: 'ATTRIBUTED',
          campaign_configuration_version: null,
        }],
        responses: [{
          event_id: 'response-1', application_id: 'app-old',
          record_kind: 'PIPELINE_STATUS', kind: 'RECRUITER_CONTACT',
          occurred_at: '2026-10-10T09:00:00.000000+00:00',
          attribution: 'USER_REPORTED', campaign_configuration_version: null,
        }],
        truncated: true,
      },
    };
    await mount(<CampaignAnalytics profileId="profile-a" request={async () => report('profile-a', {campaigns: [truncated]})}/>);
    expect(host.textContent).toContain('response unverified (drill-through truncated)');
    const chart = host.querySelector('section[aria-label="Funnel chart"]')!;
    expect(chart.querySelector('[data-stage="responses"] small')).toBeNull();
  });
  it('does not divide out-of-window response events by zero in-window applications', async () => {
    const base = report('profile-a').campaigns[0];
    const eventsOnly: CampaignAnalyticsReport['campaigns'][number] = {
      ...base,
      applications: 0, responses: 1,
      sample_sizes: {...base.sample_sizes},
      drilldown: {
        ...base.drilldown,
        applications: [],
        responses: [{
          event_id: 'response-1', application_id: 'app-old',
          record_kind: 'PIPELINE_STATUS', kind: 'RECRUITER_CONTACT',
          occurred_at: '2026-10-10T09:00:00.000000+00:00',
          attribution: 'USER_REPORTED', campaign_configuration_version: null,
        }],
        truncated: false,
      },
    };
    await mount(<CampaignAnalytics profileId="profile-a" request={async () => report('profile-a', {campaigns: [eventsOnly]})}/>);
    expect(host.textContent).toContain(
      'response not comparable (1 response from an application created outside this window)');
    const chart = host.querySelector('section[aria-label="Funnel chart"]')!;
    expect(chart.querySelector('[data-stage="responses"] small')).toBeNull();
  });
  it('reports an unavailable response and retries only on explicit request', async () => {
    const request = vi.fn()
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce(report('profile-a'));
    await mount(<CampaignAnalytics profileId="profile-a" request={request}/>);
    expect(request).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain('Campaign analytics could not be loaded for this profile.');
    expect(host.textContent).not.toContain('Winter search');
    await clickButton('Retry campaign analytics');
    expect(request).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain('Winter search');
  });
  it('does not render any report while no profile is selected', async () => {
    const request = vi.fn();
    await mount(<CampaignAnalytics profileId="" request={request}/>);
    expect(host.textContent).toContain('Select a profile');
    expect(host.textContent).not.toContain('Winter search');
    expect(request).not.toHaveBeenCalled();
    expect((host.querySelector('[aria-label="Campaign analytics start date"]') as HTMLInputElement).disabled).toBe(true);
  });
});

function reportWithRun(profileId: string, runId: string): CampaignAnalyticsReport {
  const base = report(profileId);
  return {
    ...base,
    campaigns: [{
      ...base.campaigns[0],
      sample_sizes: {
        ...base.campaigns[0].sample_sizes,
        search_runs: 1, runs_with_new_job_counts: 1, runs_missing_new_job_counts: 0,
      },
      drilldown: {
        ...base.campaigns[0].drilldown,
        search_runs: [{
          run_id: runId, finished_at: '2026-10-08T12:00:00.000000+00:00',
          status: 'COMPLETED', new_jobs: 1, campaign_configuration_version: null,
        }],
      },
    }],
  };
}

function flowReadbackPayload(profileId = 'profile-a', operationId = 'op-1', overrides: Record<string, unknown> = {}) {
  return {
    discovery_operation_id: operationId,
    profile_id: profileId,
    source_id: 'feed-a',
    search_profile_id: 'campaign-a',
    evaluations: [{operation_id: 'eval-op', request_id: 'eval-req', state: 'COMPLETED'}],
    mock_runs: [{
      application_id: 'app-flow-1', job_id: 'job-flow-1', operation_id: 'run-op-1',
      request_id: 'req-run', mode: 'MOCK_SUBMISSION', operation_state: 'COMPLETED',
      attempt_state: 'CONFIRMED', form_fill_completed: true, validation_completed: true,
      confirmation_verified: true, external_submission_enabled: false,
    }],
    confirmations: [{
      application_id: 'app-flow-1', job_id: 'job-flow-1', state: 'CONFIRMED',
      confirmation_reference: 'MOCK-156', submission_count: 1,
    }],
    tracking: [{
      application_id: 'app-flow-1', job_id: 'job-flow-1', request_id: 'req-track',
      confirmation_reference: 'MOCK-156', pipeline_tracking_status: 'APPLIED',
      pipeline_tracking_attribution: 'USER_REPORTED', manual_tracking: null,
    }],
    stage_status: {
      discovery: true, evaluation: true, preparation: true, form_fill: true,
      validation: true, confirmation: true, tracking: true,
    },
    external_submission_enabled: false,
    ...overrides,
  };
}

async function clickFlowButton(labelPrefix: string) {
  const button = host.querySelector<HTMLButtonElement>(`button[aria-label^="${labelPrefix}"]`);
  expect(button).not.toBeNull();
  await act(async () => {fireEvent.click(button!);});
  await act(async () => {});
}

describe('CampaignAnalytics continuous-flow run readback', () => {
  it('derives the discovery operation id only from a canonical attempt run id', () => {
    const operationId = 'a'.repeat(64);
    expect(operationIdForRunId(`${operationId}:1`)).toBe(operationId);
    expect(operationIdForRunId('discover-op-156:2')).toBe('discover-op-156');
    expect(operationIdForRunId('op:with:colons:3')).toBe('op:with:colons');
    expect(operationIdForRunId('legacy-run')).toBeNull();
    expect(operationIdForRunId('op:0')).toBeNull();
    expect(operationIdForRunId('op:01')).toBeNull();
    expect(operationIdForRunId('op:abc')).toBeNull();
    expect(operationIdForRunId(':1')).toBeNull();
    expect(operationIdForRunId('op space:1')).toBeNull();
    expect(operationIdForRunId(`${'a'.repeat(128)}:1`)).toBeNull();
  });

  it('validates the persisted flow readback scope, stages, and identifiers strictly', () => {
    const parsed = parsePipelineFlowReadback(flowReadbackPayload(), 'profile-a', 'op-1');
    expect(parsed.stage_status).toEqual({
      discovery: true, evaluation: true, preparation: true, form_fill: true,
      validation: true, confirmation: true, tracking: true,
    });
    expect(parsed.application_ids).toEqual(['app-flow-1']);
    expect(parsed.mock_runs[0].application_id).toBe('app-flow-1');
    expect(parsed.external_submission_enabled).toBe(false);
    expect(parsed.truncated).toBe(false);
    expect(() => parsePipelineFlowReadback(flowReadbackPayload('other'), 'profile-a', 'op-1'))
      .toThrow('FLOW_READBACK_SCOPE_MISMATCH');
    expect(() => parsePipelineFlowReadback(flowReadbackPayload('profile-a', 'other-op'), 'profile-a', 'op-1'))
      .toThrow('FLOW_READBACK_SCOPE_MISMATCH');
    expect(() => parsePipelineFlowReadback(null, 'profile-a', 'op-1')).toThrow('FLOW_READBACK_INVALID');
    expect(() => parsePipelineFlowReadback(flowReadbackPayload('profile-a', 'op-1', {stage_status: {discovery: true}}), 'profile-a', 'op-1'))
      .toThrow('FLOW_READBACK_INVALID');
    expect(() => parsePipelineFlowReadback(flowReadbackPayload('profile-a', 'op-1', {mock_runs: 'none'}), 'profile-a', 'op-1'))
      .toThrow('FLOW_READBACK_INVALID');
    expect(() => parsePipelineFlowReadback(flowReadbackPayload('profile-a', 'op-1', {external_submission_enabled: 'off'}), 'profile-a', 'op-1'))
      .toThrow('FLOW_READBACK_INVALID');
    expect(() => parsePipelineFlowReadback(flowReadbackPayload('profile-a', 'op-1', {
      mock_runs: [{...flowReadbackPayload().mock_runs[0], application_id: ''}],
    }), 'profile-a', 'op-1')).toThrow('FLOW_READBACK_INVALID');
  });

  it('shows persisted stage blocks and associated application identifiers only on explicit request', async () => {
    const request = vi.fn(async (path: string) => {
      void path;
      return reportWithRun('profile-a', 'op-1:1');
    });
    const flowRequest = vi.fn(async () => flowReadbackPayload());
    await mount(<CampaignAnalytics profileId="profile-a" request={request} flowRequest={flowRequest}/>);
    expect(flowRequest).not.toHaveBeenCalled();
    expect(host.textContent).toContain('Run op-1:1');
    expect(host.textContent).toContain('Show continuous-flow readback');
    await clickFlowButton('Show continuous-flow readback');
    expect(flowRequest).toHaveBeenCalledTimes(1);
    expect(flowRequest).toHaveBeenCalledWith('/profiles/profile-a/pipeline/op-1/flow');
    expect(host.querySelectorAll('.campaign-flow-stage')).toHaveLength(PIPELINE_FLOW_STAGES.length);
    for (const stage of PIPELINE_FLOW_STAGES) {
      expect(host.querySelector(`[data-flow-stage="${stage}"]`)?.getAttribute('data-flow-recorded')).toBe('true');
    }
    expect(host.textContent).toContain('Persisted readback for discovery operation op-1. External submission: off.');
    expect(host.textContent).toContain('Associated application identifiers');
    expect(host.textContent).toContain('Application app-flow-1');
    expect(host.textContent).toContain('job job-flow-1');
    expect(host.textContent).toContain('Mock run: MOCK_SUBMISSION');
    expect(host.textContent).toContain('Confirmation: CONFIRMED · reference MOCK-156 · submission count 1');
    expect(host.textContent).toContain('Tracking: APPLIED · USER_REPORTED');
    expect(host.textContent).toContain('Refresh continuous-flow readback');
  });

  it('renders incomplete persisted stages truthfully without inventing application identifiers', async () => {
    const request = vi.fn(async () => reportWithRun('profile-a', 'op-2:1'));
    const flowRequest = vi.fn(async () => flowReadbackPayload('profile-a', 'op-2', {
      stage_status: {
        discovery: true, evaluation: false, preparation: false, form_fill: false,
        validation: false, confirmation: false, tracking: false,
      },
      mock_runs: [], confirmations: [], tracking: [],
    }));
    await mount(<CampaignAnalytics profileId="profile-a" request={request} flowRequest={flowRequest}/>);
    await clickFlowButton('Show continuous-flow readback');
    expect(host.querySelector('[data-flow-stage="discovery"]')?.getAttribute('data-flow-recorded')).toBe('true');
    for (const stage of PIPELINE_FLOW_STAGES.slice(1)) {
      expect(host.querySelector(`[data-flow-stage="${stage}"]`)?.getAttribute('data-flow-recorded')).toBe('false');
    }
    expect(host.textContent).toContain('No application identifiers are recorded in this run’s continuous-flow readback.');
  });

  it('reports absent, unavailable, failed, invalid, and scope-mismatched readback truthfully', async () => {
    const legacyRequest = vi.fn(async () => reportWithRun('profile-a', 'legacy-run'));
    const legacyFlowRequest = vi.fn();
    await mount(<CampaignAnalytics profileId="profile-a" request={legacyRequest} flowRequest={legacyFlowRequest}/>);
    expect(host.textContent).toContain('Continuous-flow readback unavailable: this run record does not identify a discovery operation.');
    expect(host.querySelector('button[aria-label^="Show continuous-flow readback"]')).toBeNull();
    expect(legacyFlowRequest).not.toHaveBeenCalled();

    const unavailable = vi.fn()
      .mockRejectedValueOnce(Object.assign(new Error('missing'), {status: 404, code: 'PIPELINE_DISCOVERY_NOT_FOUND'}))
      .mockRejectedValueOnce(Object.assign(new Error('not ready'), {status: 409, code: 'PIPELINE_DISCOVERY_NOT_READY'}))
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce(flowReadbackPayload('profile-a', 'op-3'));
    await act(async () => root!.render(<CampaignAnalytics profileId="profile-a"
      request={async () => reportWithRun('profile-a', 'op-3:1')} flowRequest={unavailable}/>));
    await clickFlowButton('Show continuous-flow readback');
    expect(host.textContent).toContain('No persisted continuous-flow readback exists for this run’s discovery operation.');
    expect(host.querySelector('.campaign-flow-stage')).toBeNull();
    await clickFlowButton('Check continuous-flow readback');
    expect(host.textContent).toContain('This run’s discovery operation has no completed continuous-flow readback yet.');
    await clickFlowButton('Check continuous-flow readback');
    expect(host.textContent).toContain('Continuous-flow readback could not be loaded.');
    expect(unavailable).toHaveBeenCalledTimes(3);
    await clickFlowButton('Check continuous-flow readback');
    expect(unavailable).toHaveBeenCalledTimes(4);
    expect(host.textContent).toContain('Application app-flow-1');

    const stale = vi.fn()
      .mockResolvedValueOnce(flowReadbackPayload('other'))
      .mockResolvedValueOnce({discovery_operation_id: 'op-4', profile_id: 'profile-a'});
    await act(async () => root!.render(<CampaignAnalytics profileId="profile-a"
      request={async () => reportWithRun('profile-a', 'op-4:1')} flowRequest={stale}/>));
    await clickFlowButton('Show continuous-flow readback');
    expect(host.textContent).toContain('Continuous-flow readback did not match this profile and run, so it was not displayed.');
    expect(host.querySelector('.campaign-flow-stage')).toBeNull();
    await clickFlowButton('Check continuous-flow readback');
    expect(host.textContent).toContain('Continuous-flow readback was not in the expected format and was not displayed.');
    expect(host.querySelector('.campaign-flow-stage')).toBeNull();
  });

  it('ignores an in-flight readback after the selected profile changes', async () => {
    const pending: Array<{path: string; resolve: (value: unknown) => void}> = [];
    const flowRequest = vi.fn((path: string) => new Promise<unknown>(resolve => {
      pending.push({path, resolve});
    }));
    const request = vi.fn(async (path: string) => path.includes('profile-b')
      ? reportWithRun('profile-b', 'op-b:1')
      : reportWithRun('profile-a', 'op-a:1'));
    await mount(<CampaignAnalytics profileId="profile-a" request={request} flowRequest={flowRequest}/>);
    await clickFlowButton('Show continuous-flow readback');
    expect(pending).toHaveLength(1);
    expect(pending[0].path).toBe('/profiles/profile-a/pipeline/op-a/flow');
    await act(async () => {root!.render(
      <CampaignAnalytics profileId="profile-b" request={request} flowRequest={flowRequest}/>,
    );});
    await act(async () => {pending[0].resolve(flowReadbackPayload('profile-a', 'op-a'));});
    expect(host.textContent).not.toContain('Persisted readback for discovery operation op-a');
    expect(host.querySelector('.campaign-flow-stage')).toBeNull();
    await clickFlowButton('Show continuous-flow readback');
    expect(pending).toHaveLength(2);
    expect(pending[1].path).toBe('/profiles/profile-b/pipeline/op-b/flow');
    await act(async () => {pending[1].resolve(flowReadbackPayload('profile-b', 'op-b'));});
    expect(host.textContent).toContain('Persisted readback for discovery operation op-b');
    expect(host.textContent).toContain('Application app-flow-1');
  });
});
