// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import {fireEvent} from '@testing-library/dom';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';
import {CampaignAnalytics, campaignConfigurationKey, type CampaignAnalyticsReport} from './campaign-analytics';

const report = (profile_id: string, overrides: Partial<CampaignAnalyticsReport> = {}): CampaignAnalyticsReport => ({
  profile_id, window: {start_at: null, end_at: null}, campaigns: [{
    campaign_id: 'campaign-a', campaign_name: 'Winter search', source: 'fixture',
    sample_sizes: {search_runs: 2, runs_with_new_job_counts: 2, runs_missing_new_job_counts: 0},
    known_new_jobs: 0, discovered_jobs: 0, qualified_matches: null, applications: null,
    responses: null, interviews: null, outcomes: {offers: null, rejections: null, withdrawals: null, unknown: null},
    configurations: [{id: 'campaign-a', name: 'Winter search', criteria: {}, source_ids: ['fixture'], updated_at: '2026-01-01T00:00:00.000000+00:00'}],
    time_series: [{date: '2026-01-02', search_runs: 2, runs_with_new_job_counts: 2, known_new_jobs: 0, discovered_jobs: 0}],
    attribution_coverage: 'DISCOVERY_ONLY',
  }], limitations: ['Observational counts do not establish cause.'], ...overrides,
});
let root: Root | undefined; let host: HTMLDivElement;
async function mount(node: React.ReactNode) {
  host = document.createElement('div'); document.body.append(host); root = createRoot(host);
  await act(async () => {root!.render(node);});
  await act(async () => {});
}
function deferred<T>() { let resolve!: (value: T) => void; const promise = new Promise<T>(done => {resolve = done;}); return {promise, resolve: (value: T) => resolve(value)}; }
beforeEach(() => {vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);});
afterEach(() => {if (root) act(() => root!.unmount()); document.body.innerHTML = ''; root = undefined; vi.unstubAllGlobals(); vi.restoreAllMocks();});

describe('CampaignAnalytics', () => {
  it('requests the exact encoded profile and selected UTC window', async () => {
    const request = vi.fn(async () => report('profile/a', {window: {start_at: '2026-01-01T00:00:00.000000+00:00', end_at: '2026-02-01T00:00:00.000000+00:00'}}));
    await mount(<CampaignAnalytics profileId="profile/a" startAt="2026-01-01T00:00:00Z" endAt="2026-02-01T00:00:00Z" request={request}/>);
    expect(request).toHaveBeenCalledWith('/profiles/profile%2Fa/campaign-analytics?start_at=2026-01-01T00%3A00%3A00Z&end_at=2026-02-01T00%3A00%3A00Z');
    expect(host.textContent).toContain('Winter search');
    expect(host.textContent).toContain('2026-01-01T00:00:00.000000+00:00');
    expect(host.textContent).toContain('2026-02-01T00:00:00.000000+00:00');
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
    expect(host.textContent).toContain('applications, responses, interviews, and outcomes: unknown');
    expect(host.textContent).toContain('Observational counts do not establish cause.');
    const missing = report('profile-a', {campaigns: [{...report('profile-a').campaigns[0], sample_sizes: {search_runs: 2, runs_with_new_job_counts: 1, runs_missing_new_job_counts: 1}, known_new_jobs: 2, discovered_jobs: null, time_series: [{date: '2026-01-02', search_runs: 2, runs_with_new_job_counts: 1, known_new_jobs: 2, discovered_jobs: null}]}]});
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
    expect(host.textContent).toContain('This activity is unattributed to a campaign.');
    expect(host.textContent).toContain('Qualified matches, applications, responses, interviews, and outcomes: unknown');
    expect(host.textContent).toContain('Event-level readback is not available from this API.');
  });
  it('reports an unavailable response and retries only on explicit request', async () => {
    const request = vi.fn()
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce(report('profile-a'));
    await mount(<CampaignAnalytics profileId="profile-a" request={request}/>);
    expect(request).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain('Campaign analytics could not be loaded for this profile.');
    expect(host.textContent).not.toContain('Winter search');
    await act(async () => {
      fireEvent.click(host.querySelector('button')!);
    });
    await act(async () => {});
    expect(request).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain('Winter search');
  });
  it('does not render any report while no profile is selected', async () => {
    const request = vi.fn();
    await mount(<CampaignAnalytics profileId="" request={request}/>);
    expect(host.textContent).toContain('Select a profile');
    expect(host.textContent).not.toContain('Winter search');
    expect(request).not.toHaveBeenCalled();
  });
});
