import { afterEach, describe, expect, it, vi } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { loadDashboardMetrics } from './dashboard-metrics-client';
import {
  DashboardMetricsPanelView,
  type DashboardMetricsResponse,
  type DashboardMetricsState,
} from './dashboard-metrics';

const response: DashboardMetricsResponse = {
  profile_id: 'profile one',
  as_of_date_utc: '2026-12-06',
  metrics: {
    jobs_discovered_today: 1,
    unique_jobs: 2,
    duplicates_merged: 3,
    new_companies: 4,
    direct_company_sources_added: 5,
    strong_matches: 6,
    applications_prepared: 7,
    applications_submitted: 8,
    confirmations_reported_by_you: 12,
    manual_reviews: 9,
    interviews: 10,
    offers: 11,
  },
};

afterEach(() => vi.unstubAllGlobals());

describe('dashboard metrics client', () => {
  it('loads and validates the selected profile dashboard response', async () => {
    const fetcher = vi.fn(async () => new Response(JSON.stringify(response), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    }));
    vi.stubGlobal('fetch', fetcher);

    await expect(loadDashboardMetrics('profile one')).resolves.toEqual(response);
    expect(fetcher).toHaveBeenCalledWith(
      '/profiles/profile%20one/dashboard/metrics',
      expect.objectContaining({ headers: expect.objectContaining({ 'Content-Type': 'application/json' }) }),
    );
  });

  it('rejects profile-mismatched or invalid metric counts instead of displaying them', async () => {
    const invalid = { ...response, metrics: { ...response.metrics, offers: -1 } };
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(invalid), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    })));

    await expect(loadDashboardMetrics('profile one')).rejects.toThrow('DASHBOARD_METRICS_RESPONSE_INVALID');
    await expect(loadDashboardMetrics('bad/profile')).rejects.toThrow('DASHBOARD_METRICS_PROFILE_INVALID');
  });

  it('rejects a valid metric payload that belongs to another profile', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
      ...response, profile_id: 'other-profile',
    }), { status: 200, headers: { 'Content-Type': 'application/json' } })));

    await expect(loadDashboardMetrics('profile one')).rejects.toThrow('DASHBOARD_METRICS_RESPONSE_INVALID');
  });
});

describe('dashboard metrics view', () => {
  it('renders all requested metrics with their counts and evidence definitions', () => {
    const state: DashboardMetricsState = { status: 'ready', response };
    const html = renderToStaticMarkup(
      <DashboardMetricsPanelView profileId="profile one" state={state} onRetry={() => {}} />,
    );

    for (const label of [
      'Jobs discovered today', 'Unique jobs', 'Duplicates merged', 'New companies',
      'Direct company sources added', 'Strong matches', 'Applications prepared',
      'Applications submitted', 'Manual reviews', 'Interviews', 'Offers',
    ]) expect(html).toContain(label);
    for (let count = 1; count <= 11; count += 1) expect(html).toContain(`>${count}<`);
    expect(html).toContain('2026-12-06 (UTC)');
    expect(html).toContain('Distinct canonical jobs first observed today (UTC).');
    expect(html).not.toContain('posting collected today');
    expect(html).toContain('75 or higher');
    expect(html).toContain('user-reported APPLIED status');
    expect(html).toContain('Confirmations reported by you: 12');
    expect(html).toContain('Applications submitted: 8');
    expect(html).toContain('local MOCK confirmations are excluded');
    expect(html).not.toContain('type="submit"');
  });

  it('shows a profile selection message rather than fabricated zeroes when no profile is selected', () => {
    const html = renderToStaticMarkup(
      <DashboardMetricsPanelView profileId="" state={{ status: 'loading' }} onRetry={() => {}} />,
    );

    expect(html).toContain('Select a profile to view profile-scoped metrics.');
    expect(html).not.toContain('>0<');
  });

  it('offers a read-only retry after a metrics request fails', () => {
    const html = renderToStaticMarkup(
      <DashboardMetricsPanelView profileId="profile one" state={{ status: 'error' }} onRetry={() => {}} />,
    );

    expect(html).toContain('role="alert"');
    expect(html).toContain('Dashboard metrics unavailable');
    expect(html).toContain('Could not load dashboard metrics. Try again.');
    expect(html).toContain('Retry loading dashboard metrics');
  });

  it('renders skeleton rows while loading and marks zero counts cleanly', () => {
    const loadingHtml = renderToStaticMarkup(
      <DashboardMetricsPanelView profileId="profile one" state={{ status: 'loading' }} onRetry={() => {}} />,
    );
    expect(loadingHtml).toContain('role="status"');
    expect(loadingHtml).toContain('skeleton-row');

    const zeroHtml = renderToStaticMarkup(
      <DashboardMetricsPanelView
        profileId="profile one"
        state={{
          status: 'ready',
          response: {
            ...response,
            metrics: { ...response.metrics, offers: 0, manual_reviews: 2 },
          },
        }}
        onRetry={() => {}}
      />,
    );
    expect(zeroHtml).toContain('dashboard-metric is-zero');
    expect(zeroHtml).toContain('Needs review');
    expect(zeroHtml).toContain('Workspace totals');
    expect(zeroHtml).toContain('Selected profile outcomes');
  });

  it('does not render counts from a response for a different selected profile', () => {
    const mismatched: DashboardMetricsState = {
      status: 'ready', response: { ...response, profile_id: 'other-profile' },
    };
    const html = renderToStaticMarkup(
      <DashboardMetricsPanelView profileId="profile one" state={mismatched} onRetry={() => {}} />,
    );

    expect(html).toContain('Could not load dashboard metrics. Try again.');
    expect(html).not.toContain('>11<');
  });
});
