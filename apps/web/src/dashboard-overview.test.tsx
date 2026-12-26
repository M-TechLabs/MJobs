// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { fireEvent, within } from '@testing-library/dom';
import { describe, expect, it, vi } from 'vitest';
import {
  DashboardOverview,
  type DashboardJobItem,
  type DashboardSourceItem,
} from './dashboard-overview';
import type { DashboardMetricsResponse } from './dashboard-metrics-client';

const metricsResponse: DashboardMetricsResponse = {
  profile_id: 'morgan-example',
  as_of_date_utc: '2026-12-20',
  metrics: {
    jobs_discovered_today: 2,
    unique_jobs: 8,
    duplicates_merged: 2,
    new_companies: 1,
    direct_company_sources_added: 0,
    strong_matches: 3,
    applications_prepared: 2,
    applications_submitted: 1,
    manual_reviews: 1,
    interviews: 0,
    offers: 0,
  },
};

const sampleJobs: DashboardJobItem[] = [
  {
    id: 'job-2',
    title: 'Platform Engineer',
    company: 'Cedar Labs',
    provider: 'fictional-board',
    location: 'Remote (US)',
    remote_type: 'REMOTE_US',
    match_score: 68,
    attributes: { last_collected_at: '2026-12-19T12:00:00Z' },
  },
  {
    id: 'job-1',
    title: 'Senior Data Analyst',
    company: 'Northstar Metrics',
    provider: 'manual',
    location: 'Remote (US)',
    remote_type: 'REMOTE',
    match_score: 86,
    salary_min: 95000,
    salary_max: 110000,
    salary_currency: 'USD',
    salary_period: 'YEAR',
    salary_source: 'SOURCE_PROVIDED',
    posting_sources: ['Manual capture'],
    attributes: { last_collected_at: '2026-12-20T08:00:00Z' },
  },
  {
    id: 'job-3',
    title: 'Technical Writer',
    company: 'Fieldnote Studio',
    provider: 'fictional-board',
    location: 'Chicago, IL',
    remote_type: 'HYBRID',
    match_score: null,
    posting_sources: ['http://127.0.0.1:38003/ats/example/jobs'],
    attributes: {},
  },
];

const sampleSources: DashboardSourceItem[] = [
  {
    id: 'src-degraded',
    provider: 'greenhouse',
    name: 'Pinecone Board',
    enabled: true,
    health_status: 'DEGRADED',
    jobs_seen: 4,
    last_error: 'Timeout',
    last_success: '2026-12-18T10:00:00Z',
    collection_snapshot: null,
  },
  {
    id: 'src-ok',
    provider: 'mock',
    name: 'Mock Careers',
    enabled: true,
    health_status: 'HEALTHY',
    jobs_seen: 6,
    last_error: null,
    last_success: '2026-12-20T09:00:00Z',
    collection_snapshot: {
      captured_at: '2026-12-20T09:00:00Z',
      new_postings: 2,
      duplicates: 1,
      rejected: 0,
      partial: false,
    },
  },
  {
    id: 'src-paused',
    provider: 'lever',
    name: 'Paused Feed',
    enabled: false,
    health_status: 'OK',
    jobs_seen: 0,
    last_error: null,
    last_success: null,
    collection_snapshot: null,
  },
];

function mount(props: Partial<React.ComponentProps<typeof DashboardOverview>> = {}) {
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  const onOpenJobs = vi.fn();
  const onOpenJob = vi.fn();
  const onOpenReviewQueue = vi.fn();
  const onOpenSources = vi.fn();
  const onOpenProfile = vi.fn();
  const loadMetrics = vi.fn(async () => metricsResponse);

  act(() => {
    root.render(<DashboardOverview
      profileId="morgan-example"
      profileName="Morgan Example"
      jobs={sampleJobs}
      applicationsCount={3}
      reviewQueueCount={0}
      sources={sampleSources}
      loadMetrics={loadMetrics}
      onOpenJobs={onOpenJobs}
      onOpenJob={onOpenJob}
      onOpenReviewQueue={onOpenReviewQueue}
      onOpenSources={onOpenSources}
      onOpenProfile={onOpenProfile}
      {...props}
    />);
  });

  return {
    host,
    onOpenJobs,
    onOpenJob,
    onOpenReviewQueue,
    onOpenSources,
    onOpenProfile,
    cleanup: () => {
      act(() => root.unmount());
      host.remove();
    },
  };
}

describe('DashboardOverview (Career Ledger)', () => {
  it('renders a semantic h2 header, scope strip, sorted next roles and source activity', async () => {
    const view = mount();
    await act(async () => { await Promise.resolve(); });
    const page = within(view.host);

    expect(page.getByRole('heading', { level: 2, name: 'Next in this search' })).toBeTruthy();
    expect(page.queryByRole('heading', { level: 1 })).toBeNull();

    const scope = page.getByLabelText('Workspace and profile scope summary');
    expect(scope.textContent).toContain('Morgan Example');
    expect(scope.textContent).toContain('Visible jobs (profile)');
    expect(scope.textContent).toContain('3');
    expect(scope.textContent).toContain('2');

    const rolesTable = page.getByRole('table', { name: 'Next roles to review' });
    const roleButtons = within(rolesTable).getAllByRole('button');
    expect(roleButtons.map(btn => btn.querySelector('strong')?.textContent)).toEqual([
      'Senior Data Analyst',
      'Platform Engineer',
      'Technical Writer',
    ]);
    expect(rolesTable.textContent).toMatch(/\d\/100 — \w+ Match/);
    expect(rolesTable.textContent).toContain('Not scored');
    expect(rolesTable.textContent).toContain('Pay not listed');
    expect(rolesTable.textContent).toContain('Manual capture, 2026-12-20');
    expect(rolesTable.textContent).toContain('127.0.0.1');
    expect(rolesTable.textContent).not.toContain('http://127.0.0.1:38003');
    expect(rolesTable.textContent).not.toMatch(/\d+%/);

    fireEvent.click(roleButtons[0]);
    expect(view.onOpenJob).toHaveBeenCalledWith('job-1');

    const sourcesTable = page.getByRole('table', { name: 'Recent source activity' });
    expect(sourcesTable.textContent).toContain('Mock Careers');
    expect(sourcesTable.textContent).toContain('Current');
    expect(sourcesTable.textContent).toContain('2 new, 1 duplicate');
    expect(sourcesTable.textContent).toContain('Pinecone Board');
    expect(sourcesTable.textContent).toContain('Degraded');
    expect(sourcesTable.textContent).toContain('Paused');

    expect(view.host.querySelector('button[type="submit"]')).toBeNull();
    expect(view.host.querySelector('.dashboard-metric.is-highlight .dashboard-metric-value')?.textContent).toBe('3');
    expect(view.host.textContent).toContain('Needs review');

    view.cleanup();
  });

  it('offers the queue without claiming zero when its details have not loaded', () => {
    const view = mount({ reviewQueueCount: null });
    const scope = within(view.host).getByLabelText('Workspace and profile scope summary');
    const queue = within(scope).getByRole('button', { name: 'Review queue' });
    expect(queue.parentElement?.textContent).not.toContain('0');
    fireEvent.click(queue);
    expect(view.onOpenReviewQueue).toHaveBeenCalledOnce();
    expect(view.host.querySelector('.page-header-action')?.textContent).toBe('Open jobs');
    view.cleanup();
  });

  it('chooses one primary next action by urgency: review queue, profile setup, then open jobs', () => {
    const review = mount({ reviewQueueCount: 2 });
    fireEvent.click(within(review.host).getByRole('button', { name: 'Review queue (2)' }));
    expect(review.onOpenReviewQueue).toHaveBeenCalledOnce();
    fireEvent.click(within(review.host).getByRole('button', { name: 'Open all jobs' }));
    expect(review.onOpenJobs).toHaveBeenCalledOnce();
    review.cleanup();

    const noProfile = mount({ profileId: '', profileName: '', jobs: [], sources: [] });
    const scope = within(noProfile.host).getByLabelText('Workspace and profile scope summary');
    expect(scope.textContent).toContain('None selected');
    expect(scope.textContent).toContain('Visible jobs (workspace)');
    expect(within(noProfile.host).getByRole('heading', { name: 'No profile selected' })).toBeTruthy();
    expect(within(noProfile.host).getByRole('heading', { name: 'No jobs loaded yet' })).toBeTruthy();
    expect(within(noProfile.host).getByRole('heading', { name: 'No sources configured yet' })).toBeTruthy();
    const headerBtn = noProfile.host.querySelector('.page-header-action button') as HTMLButtonElement;
    expect(headerBtn.textContent).toBe('Set up profile');
    fireEvent.click(headerBtn);
    expect(noProfile.onOpenProfile).toHaveBeenCalledOnce();
    noProfile.cleanup();

    const jobsReady = mount({ reviewQueueCount: 0 });
    fireEvent.click(within(jobsReady.host).getByRole('button', { name: 'Open jobs' }));
    expect(jobsReady.onOpenJobs).toHaveBeenCalledOnce();
    jobsReady.cleanup();
  });
});
