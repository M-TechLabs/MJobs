import React, { useEffect, useState } from 'react';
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
  return `${day}T${end ? '23:59:59.999' : '00:00:00'}Z`;
}

export function ResumeOutcomeAnalytics({ profileId }: { profileId: string }) {
  const [since, setSince] = useState('');
  const [until, setUntil] = useState('');
  const [appliedWindow, setAppliedWindow] = useState({ since: '', until: '' });
  const [report, setReport] = useState<ResumeOutcomeReport | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (!profileId) {
      setReport(null);
      setLoading(false);
      setError('');
      return;
    }
    const controller = new AbortController();
    const params = new URLSearchParams();
    if (appliedWindow.since) params.set('since', windowBound(appliedWindow.since, false));
    if (appliedWindow.until) params.set('until', windowBound(appliedWindow.until, true));
    const query = params.size ? `?${params.toString()}` : '';
    setReport(null);
    setError('');
    setLoading(true);
    void api<ResumeOutcomeReport>(
      `/profiles/${encodeURIComponent(profileId)}/resume-outcomes${query}`,
      { signal: controller.signal },
    ).then(value => {
      if (value.profile_id !== profileId) throw new Error('Outcome analytics did not match the selected profile.');
      setReport(value);
    }).catch(reason => {
      if (!controller.signal.aborted) {
        setError(reason instanceof Error ? reason.message : 'Resume outcome analytics could not be loaded.');
      }
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [profileId, appliedWindow]);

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
