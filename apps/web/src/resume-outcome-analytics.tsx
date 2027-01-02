import React, { useEffect, useId, useRef, useState } from 'react';
import { api } from './api';
import { Button, EmptyState, ErrorState, SkeletonRows } from './ui/components';
import './analytics.css';

type OutcomeCategory = 'response' | 'screen' | 'interview' | 'offer' | 'rejected' | 'withdrawn';
type Metrics = {
  counts: Record<OutcomeCategory, number>;
  unknown: Record<OutcomeCategory, number>;
  rates: Record<OutcomeCategory, number | null>;
};
type ResumeVariant = Metrics & {
  variant_id: string;
  label?: string;
  variant_identity: 'TEXT_SHA256' | 'DOCUMENT_SCOPED';
  document_versions: number[];
  sample_size: number;
  warnings: string[];
};
type ResumeOutcomeReport = {
  profile_id: string;
  since: string | null;
  until: string | null;
  sample_size: number;
  interpretation: 'OBSERVATIONAL';
  minimum_rate_sample_size: number;
  warnings: string[];
  totals: Metrics;
  versions: ResumeVariant[];
};
type ResumeOutcomeRequest = (path: string, options: { signal: AbortSignal }) => Promise<ResumeOutcomeReport>;
type ResumeOutcomeViewState = {
  scope: string;
  status: 'idle' | 'loading' | 'ready' | 'error';
  report?: ResumeOutcomeReport;
  error?: string;
};

const defaultResumeOutcomeRequest: ResumeOutcomeRequest = (path, options) =>
  api<ResumeOutcomeReport>(path, options);

const categories: Array<{ key: OutcomeCategory; label: string }> = [
  { key: 'response', label: 'Responses' },
  { key: 'screen', label: 'Screens' },
  { key: 'interview', label: 'Interviews' },
  { key: 'offer', label: 'Offers' },
  { key: 'rejected', label: 'Rejections' },
  { key: 'withdrawn', label: 'Withdrawals' },
];

function metric(metrics: Metrics, key: OutcomeCategory, sampleSize: number, minimum: number): string {
  const rate = metrics.rates[key];
  const share = rate !== null
    ? `at least ${(rate * 100).toFixed(1)}%`
    : sampleSize < minimum ? 'rate withheld' : 'no rate';
  return `${metrics.counts[key]} observed · ${metrics.unknown[key]} unknown · ${share}`;
}

function windowBound(day: string, end: boolean): string {
  return `${day}T${end ? '23:59:59.999999' : '00:00:00'}Z`;
}

function variantLabel(variant: ResumeVariant): string {
  if (variant.label) return variant.label;
  const suffix = variant.variant_id.slice(0, 8);
  return variant.variant_identity === 'TEXT_SHA256'
    ? `Resume variant ${suffix}`
    : `Document-scoped variant ${suffix}`;
}

export function ResumeOutcomeAnalytics({ profileId, request = defaultResumeOutcomeRequest }: {
  profileId: string;
  request?: ResumeOutcomeRequest;
}) {
  const startId = useId();
  const endId = useId();
  const [since, setSince] = useState('');
  const [until, setUntil] = useState('');
  const [appliedWindow, setAppliedWindow] = useState({ since: '', until: '' });
  const [view, setView] = useState<ResumeOutcomeViewState>({ scope: '', status: 'idle' });
  const generation = useRef(0);
  const scope = JSON.stringify([profileId, appliedWindow.since, appliedWindow.until]);

  useEffect(() => {
    const requestGeneration = ++generation.current;
    const controller = new AbortController();
    const isCurrent = () => generation.current === requestGeneration && !controller.signal.aborted;
    if (!profileId) {
      setView({ scope, status: 'idle' });
      return () => {
        if (generation.current === requestGeneration) generation.current += 1;
      };
    }
    const params = new URLSearchParams();
    if (appliedWindow.since) params.set('since', windowBound(appliedWindow.since, false));
    if (appliedWindow.until) params.set('until', windowBound(appliedWindow.until, true));
    const query = params.size ? `?${params.toString()}` : '';
    setView({ scope, status: 'loading' });
    void request(
      `/profiles/${encodeURIComponent(profileId)}/resume-outcomes${query}`,
      { signal: controller.signal },
    ).then(value => {
      if (!isCurrent()) return;
      if (value.profile_id !== profileId) throw new Error('Outcome analytics did not match the selected profile.');
      setView({ scope, status: 'ready', report: value });
    }).catch(reason => {
      if (isCurrent()) {
        setView({ scope, status: 'error',
          error: reason instanceof Error ? reason.message : 'Resume outcome analytics could not be loaded.' });
      }
    });
    return () => {
      controller.abort();
      if (generation.current === requestGeneration) generation.current += 1;
    };
  }, [profileId, appliedWindow, request, scope]);

  const currentView = view.scope === scope ? view : null;
  const report = currentView?.status === 'ready' ? currentView.report : null;
  const error = currentView?.status === 'error' ? currentView.error : '';
  const loading = Boolean(profileId) && (!currentView || currentView.status === 'loading');

  function applyWindow(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setAppliedWindow({ since, until });
  }

  return <section className="analytics-section" aria-label="Resume version outcome analytics">
    <header className="analytics-page-header">
      <div>
        <h2>Resume version outcomes</h2>
        <p>Compare user-reported responses and milestones for the exact resume text associated with applications.</p>
      </div>
    </header>

    <form className="analytics-filter-bar" onSubmit={applyWindow} aria-label="Outcome time window">
      <div className="analytics-filter-field">
        <label htmlFor={startId}>From</label>
        <input id={startId} aria-label="Outcome window start" type="date" value={since}
          onChange={event => setSince(event.target.value)} />
      </div>
      <div className="analytics-filter-field">
        <label htmlFor={endId}>Through</label>
        <input id={endId} aria-label="Outcome window end" type="date" value={until}
          onChange={event => setUntil(event.target.value)} />
      </div>
      <div className="analytics-filter-actions">
        <Button type="submit" variant="secondary">Apply dates</Button>
      </div>
    </form>

    {!profileId && <EmptyState
      title="No profile selected"
      reason="Select a profile to view resume version outcomes."
    />}
    {loading && <div>
      <p className="analytics-loading-label" role="status">Loading resume outcome analytics…</p>
      <SkeletonRows count={3}/>
    </div>}
    {error && <ErrorState
      title="Resume outcomes unavailable"
      problem={error}
      recovery="Check the selected date range and local service, then apply dates to retry."
    />}
    {report && <>
      <p className="analytics-coverage-line">{report.sample_size} application{report.sample_size === 1 ? '' : 's'} in this sample. All comparisons are observational; selection bias and sparse samples can affect these results.</p>
      {report.sample_size === 0
        ? <EmptyState
            title="No resume outcomes recorded"
            reason="No user-reported resume versions or outcomes are available in this time window. Reports are added from the “Resume used and outcomes” panel in an application’s details, for applications that panel supports."
          />
        : <div
            className="analytics-table-scroll table-scroll"
            role="region"
            aria-label="Scrollable resume version table"
            tabIndex={0}
          >
            <table className="analytics-table analytics-table-wide">
              <thead><tr>
                <th scope="col">Resume text</th>
                <th scope="col" className="analytics-col-num">Document versions</th>
                <th scope="col" className="analytics-col-num">Applications</th>
                {categories.map(item => <th scope="col" className="analytics-col-num" key={item.key}>{item.label}</th>)}
              </tr></thead>
              <tbody>
                <tr className="analytics-table-summary-row">
                  <th scope="row">All versions</th>
                  <td className="analytics-col-num">—</td>
                  <td className="analytics-col-num num">{report.sample_size}</td>
                  {categories.map(item => <td className="analytics-col-num num" key={item.key}>
                    {metric(report.totals, item.key, report.sample_size, report.minimum_rate_sample_size)}
                  </td>)}
                </tr>
                {report.versions.map(variant => <tr key={variant.variant_id}>
                  <th scope="row">
                    {variantLabel(variant)}
                    {variant.variant_identity !== 'TEXT_SHA256' && <span className="analytics-cell-muted"> · Version identity unavailable</span>}
                    {variant.warnings.includes('SPARSE_SAMPLE') && <span className="analytics-cell-muted"> · Sparse sample</span>}
                  </th>
                  <td className="analytics-col-num num">{variant.document_versions.join(', ') || 'Unknown'}</td>
                  <td className="analytics-col-num num">{variant.sample_size}</td>
                  {categories.map(item => <td className="analytics-col-num num" key={item.key}>
                    {metric(variant, item.key, variant.sample_size, report.minimum_rate_sample_size)}
                  </td>)}
                </tr>)}
              </tbody>
            </table>
          </div>}
      <p className="analytics-note">A version is linked only when a user reports which prepared resume they used. This report does not verify employer receipt or submission. Offers, rejections, and withdrawals appear in separate columns; an application can appear in more than one outcome column if you report multiple outcomes.</p>
      <p className="analytics-note">A percentage appears only for a sample of at least {report.minimum_rate_sample_size} applications with a reported milestone. It is a minimum, because an unreported milestone is unknown rather than negative. Dates filter both when you applied or used each resume and when each milestone was observed.</p>
    </>}
  </section>;
}
