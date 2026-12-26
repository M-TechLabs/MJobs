// @vitest-environment jsdom
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import React from 'react';
import {act} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AnalyticsConnected, AnalyticsDashboard, type AnalyticsReport } from './analytics';

const report: AnalyticsReport = {
  profile_id: 'profile-a', window_days: 90,
  window_start: '2026-09-08T00:00:00+00:00', window_end: '2026-12-06T00:00:00+00:00',
  jobs: {total: 3, timeline: [{date: '2026-12-01', count: 3}]},
  applications: {total: 2, timeline: [{date: '2026-12-02', count: 2}]},
  confirmations_reported_by_you: 1,
  source_effectiveness: [{source_id: 'source-a', source: 'greenhouse · Example Board', jobs: 3, jobs_with_applications: 2, application_rate: 66.7}],
  company_source_effectiveness: [{source_id: 'company-source-a', source: 'Example Employer · greenhouse', jobs: 3, jobs_with_applications: 2, application_rate: 66.7}],
  source_attribution_coverage: {jobs_with_global_source: 3, jobs_without_global_source: 0, jobs_with_company_source: 3, jobs_without_company_source: 0},
  average_match: {value: 75, sample_size: 2},
  interview_rate: {value: null, numerator: 0, denominator: 0},
  rejection_rate: {value: null, numerator: 0, denominator: 0},
  salary_distribution: [{currency: 'USD', period: 'YEAR', sample_size: 2, minimum: 90000, median: 100000, maximum: 110000}],
  ats_success_rate: {value: 50, numerator: 1, denominator: 2},
  manual_intervention_rate: {value: 25, numerator: 1, denominator: 4},
  attribution_note: 'A job may appear under multiple observed sources; those associations are not causal.',
};

describe('AnalyticsDashboard', () => {
  it('shows loading and recoverable error states without stale metrics', () => {
    const loading = renderToStaticMarkup(<AnalyticsDashboard status="loading" report={report}/>);
    expect(loading).toContain('role="status"');
    expect(loading).toContain('Loading profile analytics');
    expect(loading).not.toContain('greenhouse');

    const retry = vi.fn();
    const error = renderToStaticMarkup(<AnalyticsDashboard status="error" report={report} error="Analytics unavailable" onRetry={retry}/>);
    expect(error).toContain('role="alert"');
    expect(error).toContain('Analytics unavailable');
    expect(error).toContain('Retry analytics');
  });

  it('renders metric definitions, source associations, salary groups, and unknown outcomes', () => {
    const html = renderToStaticMarkup(<AnalyticsDashboard status="ready" report={report}/>);

    expect(html).toContain('Jobs over time');
    expect(html).toContain('Applications over time');
    expect(html).toContain('Source effectiveness');
    expect(html).toContain('Company-source effectiveness');
    expect(html).toContain('Jobs with applications');
    expect(html).toContain('Average match');
    expect(html).toContain('Interview rate');
    expect(html).toContain('Rejection rate');
    expect(html).toContain('Salary distribution');
    expect(html).toContain('ATS success rate');
    expect(html).toContain('Confirmations reported by you');
    expect(html).toContain('Reports do not affect ATS success.');
    expect(html).toContain('Manual-intervention rate');
    expect(html).toContain('Not enough recorded data');
    expect(html).toContain('user-reported pipeline outcomes');
    expect(html).toContain('confirmed or unconfirmed submission outcomes');
    expect(html).toContain('greenhouse · Example Board');
    expect(html).toContain('Example Employer · greenhouse');
    expect(html).toContain('Salary values remain grouped by reported currency and pay period');
    expect(html).toContain('not causal');
  });

  it('groups high-value outcomes above activity and supporting details without changing metric meanings', () => {
    const html = renderToStaticMarkup(<AnalyticsDashboard status="ready" report={report}/>);

    const outcomes = html.indexOf('id="analytics-outcomes-heading"');
    const activity = html.indexOf('id="analytics-activity-heading"');
    const details = html.indexOf('id="analytics-details-heading"');
    expect(outcomes).toBeGreaterThanOrEqual(0);
    expect(activity).toBeGreaterThan(outcomes);
    expect(details).toBeGreaterThan(activity);

    expect(html).toContain('<h3 id="analytics-outcomes-heading" class="analytics-group-heading">Outcomes</h3>');
    expect(html).toContain('Activity and match');
    expect(html).toContain('Supporting details');
    expect(html.indexOf('Interview rate')).toBeGreaterThan(outcomes);
    expect(html.indexOf('Interview rate')).toBeLessThan(activity);
    expect(html.indexOf('Manual-intervention rate')).toBeLessThan(activity);
    expect(html.indexOf('ATS success rate')).toBeLessThan(activity);
    expect(html.indexOf('Jobs discovered')).toBeGreaterThan(activity);
    expect(html.indexOf('Average match')).toBeGreaterThan(activity);
    expect(html.indexOf('Jobs over time')).toBeGreaterThan(details);
    expect(html.indexOf('Source effectiveness')).toBeGreaterThan(details);
    expect(html.indexOf('Salary distribution')).toBeGreaterThan(details);

    expect(html).toContain('<h4>Interview rate</h4>');
    expect(html).toContain('user-reported pipeline outcomes');
    expect(html).toContain('confirmed or unconfirmed submission outcomes');
    expect(html).toContain('applications with recorded attempts');
    expect(html).toContain('Reports do not affect ATS success.');
    expect(html).toContain('analytics-timeline" aria-label="Jobs over time daily counts"');
    expect(html).toContain('analytics-timeline-bar-track" aria-hidden="true"');
  });

  it('asks for a profile before showing metrics', () => {
    const html = renderToStaticMarkup(<AnalyticsDashboard status="ready"/>);
    expect(html).toContain('Select a profile to view its analytics.');
  });

  it('keeps unattributed jobs unknown when a source report has no rows', () => {
    const withoutSources = {
      ...report,
      source_effectiveness: [],
      company_source_effectiveness: [],
      source_attribution_coverage: {
        jobs_with_global_source: 0, jobs_without_global_source: 1,
        jobs_with_company_source: 0, jobs_without_company_source: 1,
      },
    };
    const html = renderToStaticMarkup(<AnalyticsDashboard status="ready" report={withoutSources}/>);

    expect(html).toContain('Source attribution is unavailable for 1 job; effectiveness is unknown.');
    expect(html).toContain('1 unattributed');
  });

  it('uses Career Ledger layout primitives, keyboard-scrollable tables, and semantic tokens only', () => {
    const html = renderToStaticMarkup(<AnalyticsDashboard status="ready" report={report} onRetry={vi.fn()}/>);
    expect(html).toContain('analytics-summary-grid');
    expect(html).toContain('analytics-timeline-bar-fill');
    expect(html).toContain('table-scroll');
    expect(html).toContain('tabindex="0"');
    expect(html).toContain('role="region" aria-label="Scrollable source table"');
    expect(html).toContain('role="region" aria-label="Scrollable company source table"');
    expect(html).toContain('role="region" aria-label="Scrollable salary table"');
    expect(html).toContain('Last 90 days');
    expect(html).toContain('Refresh');
    expect(html).not.toContain('<h1');

    const loadingHtml = renderToStaticMarkup(<AnalyticsDashboard status="loading"/>);
    expect(loadingHtml).toContain('skeleton-rows');

    const css = readFileSync(resolve(process.cwd(), 'src/analytics.css'), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '');
    expect(css).not.toMatch(/#[0-9a-fA-F]{3,8}\b/);
    expect(css).not.toMatch(/\brgba?\(|\bhsla?\(/);
    expect(css).not.toMatch(/[\s:]-(?:clamp|min|max|var)\(/);
    expect(css).not.toMatch(/text-transform\s*:\s*uppercase/);
    expect(css).not.toContain('letter-spacing: 0.06em');
    expect(css).toContain('.analytics-group-heading {');
    expect(css).toContain('@media (max-width: 780px)');
    expect(css).toContain('.analytics-summary-items {');
    expect(css).toContain('grid-template-columns: minmax(0, 1fr);');
  });
});

let container: HTMLDivElement;
let root: Root;
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
});
afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
});

describe('AnalyticsConnected', () => {
  it('loads the encoded profile report and ignores a late response for the prior profile', async () => {
    let finishOld!: (value: AnalyticsReport) => void;
    const otherReport = {...report, profile_id: 'profile-b', jobs: {...report.jobs, total: 7}};
    const request = vi.fn((path: string) => path.includes('profile%2Fa')
      ? new Promise<AnalyticsReport>(resolve => { finishOld = resolve; })
      : Promise.resolve(otherReport));

    await act(async () => root.render(<AnalyticsConnected profileId="profile/a" request={request}/>));
    expect(container.textContent).toContain('Loading profile analytics');
    await act(async () => root.render(<AnalyticsConnected profileId="profile-b" request={request}/>));
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(request).toHaveBeenNthCalledWith(1, '/profiles/profile%2Fa/analytics?days=90');
    expect(container.textContent).toContain('7');

    await act(async () => { finishOld({...report, average_match: {value: 24, sample_size: 1}}); });
    expect(container.textContent).toContain('7');
    expect(container.textContent).not.toContain('24.0 / 100');
  });
});
