import React, { useEffect, useRef, useState } from 'react';
import { api } from './api';

type OutcomeCategory = 'response' | 'screen' | 'interview' | 'outcome';
type Metrics = {
  counts: Record<OutcomeCategory, number>;
  unknown: Record<OutcomeCategory, number>;
  rates: Record<OutcomeCategory, number | null>;
};
type ResumeVariant = Metrics & {
  variant_id: string;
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
  { key: 'outcome', label: 'Offers or other outcomes' },
];

function percent(rate: number | null): string {
  return rate === null ? 'Unknown' : `${(rate * 100).toFixed(1)}%`;
}

function windowBound(day: string, end: boolean): string {
  return `${day}T${end ? '23:59:59.999999' : '00:00:00'}Z`;
}

export function ResumeOutcomeAnalytics({ profileId, request = defaultResumeOutcomeRequest }: {
  profileId: string;
  request?: ResumeOutcomeRequest;
}) {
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

  return <section className="panel" aria-label="Resume version outcome analytics">
    <div className="toolbar"><div><h2>Resume version outcomes</h2>
      <p>Compare user-reported responses and milestones for the exact resume text associated with applications.</p>
    </div></div>
    <form className="toolbar" onSubmit={applyWindow} aria-label="Outcome time window">
      <label>From <input aria-label="Outcome window start" type="date" value={since}
        onChange={event => setSince(event.target.value)} /></label>
      <label>Through <input aria-label="Outcome window end" type="date" value={until}
        onChange={event => setUntil(event.target.value)} /></label>
      <button type="submit" className="quiet">Apply dates</button>
    </form>
    {!profileId && <p>Select a profile to view resume version outcomes.</p>}
    {loading && <p role="status">Loading resume outcome analytics…</p>}
    {error && <p role="alert">{error}</p>}
    {report && <>
      <p className="muted">{report.sample_size} application{report.sample_size === 1 ? '' : 's'} in this sample. All comparisons are observational; selection bias and sparse samples can affect these results.</p>
      {report.sample_size === 0
        ? <p>No user-reported resume versions or outcomes are available in this time window.</p>
        : <div className="table-wrap"><table>
          <thead><tr><th scope="col">Resume text</th><th scope="col">Document versions</th>
            <th scope="col">Applications</th>{categories.map(item => <th scope="col" key={item.key}>{item.label}</th>)}</tr></thead>
          <tbody>
            <tr><th scope="row">All versions</th><td>—</td><td>{report.sample_size}</td>
              {categories.map(item => <td key={item.key}>{report.totals.counts[item.key]} / {report.totals.unknown[item.key]} unknown · {percent(report.totals.rates[item.key])}</td>)}</tr>
            {report.versions.map(variant => <tr key={variant.variant_id}>
              <th scope="row">{variant.variant_identity === 'TEXT_SHA256' ? 'Matching resume text' : 'Version identity unavailable'}
                {variant.warnings.includes('SPARSE_SAMPLE') && <span className="muted"> · Sparse sample</span>}</th>
              <td>{variant.document_versions.join(', ') || 'Unknown'}</td><td>{variant.sample_size}</td>
              {categories.map(item => <td key={item.key}>{variant.counts[item.key]} / {variant.unknown[item.key]} unknown · {percent(variant.rates[item.key])}</td>)}
            </tr>)}
          </tbody>
        </table></div>}
      <p className="muted">A version is linked only when a user reports which prepared resume they used. This report does not verify employer receipt or submission. “Outcome” combines offer, rejection, and withdrawal reports.</p>
    </>}
  </section>;
}
