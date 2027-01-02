import { useEffect, useState } from 'react';
import { api } from './api';
import { Button, EmptyState, ErrorState, SkeletonRows, StatusChip } from './ui/components';
import './analytics.css';

type FirstDiscovery = {
  source: string | null;
  sources: string[];
  observed_at: string;
  tied: boolean;
};

type AuthoritativePosting = { source: string | null; authority: string };
type ApplicationSource = { source: string | null; application_state: string };
type JobAttribution = {
  job_id: string;
  title: string;
  company: string;
  first_discovered: FirstDiscovery | null;
  authoritative_posting: AuthoritativePosting | null;
  application_source: ApplicationSource | null;
};
type SourceSpeed = {
  source: string;
  observed_jobs: number;
  first_discoveries: number;
  tied_first_discoveries: number;
  compared_jobs: number;
  median_lag_seconds: number | null;
};
type SourceAttributionData = {
  profile_id: string;
  total_jobs: number;
  sampled_jobs: number;
  truncated: boolean;
  coverage: {
    total_jobs: number;
    sampled_jobs: number;
    first_discovered: number;
    authoritative_posting: number;
    application_source: number;
  };
  fastest_discovery: {
    compared_jobs: number;
    tied_jobs: number;
    leader: string | null;
    sources: SourceSpeed[];
  };
  jobs: JobAttribution[];
};

function timeLabel(value: string): string {
  const date = new Date(value);
  return Number.isNaN(date.valueOf()) ? 'Time unavailable' : date.toLocaleString();
}

export function SourceAttributionAnalytics({ profileId }: { profileId: string }) {
  const [data, setData] = useState<SourceAttributionData | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    if (!profileId) {
      setData(null);
      setLoading(false);
      setError('');
      return;
    }
    const controller = new AbortController();
    setData(null);
    setError('');
    setLoading(true);
    void api<SourceAttributionData>(
      `/analytics/source-attribution?profile_id=${encodeURIComponent(profileId)}`,
      { signal: controller.signal },
    ).then(result => {
      if (result.profile_id !== profileId) throw new Error('Analytics did not match the selected profile.');
      setData(result);
    }).catch(reason => {
      if (!controller.signal.aborted) {
        setError(reason instanceof Error ? reason.message : 'Source attribution analytics could not be loaded.');
      }
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [profileId, retry]);

  return <section className="analytics-section" aria-label="Source attribution analytics">
    <header className="analytics-page-header">
      <div>
        <h2>Source attribution</h2>
        <p>See where jobs were first observed, which saved posting was selected as authoritative, and which source matches the application route.</p>
      </div>
    </header>

    {!profileId && <EmptyState
      title="No profile selected"
      reason="Select a profile to view its application route attribution."
    />}
    {loading && <div>
      <p className="analytics-loading-label" role="status">Loading source attribution…</p>
      <SkeletonRows count={3}/>
    </div>}
    {error && <ErrorState
      title="Source attribution unavailable"
      problem={error}
      recovery="Check the local workspace connection and retry loading attribution records."
      action={<Button variant="secondary" size="small" onClick={() => setRetry(value => value + 1)}>Retry source attribution</Button>}
    />}
    {data && <>
      <p className="analytics-note">Application attribution follows the selected saved route and state. A saved state does not confirm external submission. Discovery speed compares saved observations only for jobs seen by multiple named sources; equal observation times remain ties.</p>
      {data.truncated && <p className="analytics-coverage-line" role="status">Showing a bounded sample of {data.sampled_jobs.toLocaleString()} of {data.total_jobs.toLocaleString()} jobs.</p>}

      <section aria-label="Discovery speed" className="analytics-subsection analytics-subsection-standalone">
        <div className="analytics-subsection-head">
          <h3>Discovery speed</h3>
          <StatusChip variant="attribute">{data.fastest_discovery.compared_jobs} comparable</StatusChip>
        </div>
        {data.fastest_discovery.compared_jobs === 0
          ? <p className="analytics-empty-inline">No jobs have observations from multiple named sources yet.</p>
          : <p className="analytics-note">{data.fastest_discovery.leader
              ? `${data.fastest_discovery.leader} had the most first observations across ${data.fastest_discovery.compared_jobs} comparable jobs.`
              : `No single source leads across ${data.fastest_discovery.compared_jobs} comparable jobs.`}
              {' '}{data.fastest_discovery.tied_jobs} job(s) had tied first observations.</p>}
        {data.fastest_discovery.sources.length > 0 && <div
          className="analytics-table-scroll table-scroll"
          role="region"
          aria-label="Scrollable discovery observations table"
          tabIndex={0}
        >
          <table className="analytics-table analytics-table-wide">
            <thead><tr>
              <th scope="col">Source</th>
              <th scope="col" className="analytics-col-num">Observed jobs</th>
              <th scope="col" className="analytics-col-num">First observations</th>
              <th scope="col" className="analytics-col-num">Tied first</th>
              <th scope="col" className="analytics-col-num">Compared jobs</th>
              <th scope="col" className="analytics-col-num">Median delay (minutes)</th>
            </tr></thead>
            <tbody>{data.fastest_discovery.sources.map((source, index) => <tr key={`${source.source}-${index}`}>
              <th scope="row">{source.source}</th>
              <td className="analytics-col-num num">{source.observed_jobs}</td>
              <td className="analytics-col-num num">{source.first_discoveries}</td>
              <td className="analytics-col-num num">{source.tied_first_discoveries}</td>
              <td className="analytics-col-num num">{source.compared_jobs}</td>
              <td className="analytics-col-num num">{source.median_lag_seconds === null ? 'Unknown' : Math.round(source.median_lag_seconds / 60)}</td>
            </tr>)}</tbody>
          </table>
        </div>}
      </section>

      <section className="analytics-subsection" aria-label="Per-job attribution">
        <div className="analytics-subsection-head">
          <h3>Per-job attribution</h3>
          <span className="analytics-subsection-meta num">{data.jobs.length} job{data.jobs.length === 1 ? '' : 's'} shown</span>
        </div>
        <p className="analytics-coverage-line">
          Attribution coverage in this sample: first observed <strong className="num">{data.coverage.first_discovered}</strong>, authoritative posting <strong className="num">{data.coverage.authoritative_posting}</strong>, application route source <strong className="num">{data.coverage.application_source}</strong>.
        </p>
        {data.jobs.length === 0
          ? <EmptyState
              title="No saved jobs"
              reason="No saved jobs are available for attribution."
            />
          : <div
              className="analytics-table-scroll table-scroll"
              role="region"
              aria-label="Scrollable job attribution table"
              tabIndex={0}
            >
              <table className="analytics-table analytics-table-wide">
                <thead><tr>
                  <th scope="col">Job</th>
                  <th scope="col">First discovered</th>
                  <th scope="col">Authoritative posting</th>
                  <th scope="col">Selected application route source</th>
                </tr></thead>
                <tbody>{data.jobs.map(job => <tr key={job.job_id}>
                  <th scope="row">{job.title}<span className="analytics-cell-muted"> · {job.company}</span></th>
                  <td>{job.first_discovered
                    ? <>{job.first_discovered.tied ? 'Tied: ' : ''}{job.first_discovered.source || job.first_discovered.sources.join(', ')}<span className="analytics-cell-muted"> · {timeLabel(job.first_discovered.observed_at)}</span></>
                    : <span className="status-chip status-chip-attribute">Unknown</span>}</td>
                  <td>{job.authoritative_posting
                    ? <>{job.authoritative_posting.source || 'Unknown source'} · <span className={`status-chip ${job.authoritative_posting.authority === 'VERIFIED_EMPLOYER' ? 'status-chip-current' : 'status-chip-attribute'}`}>{job.authoritative_posting.authority}</span></>
                    : <span className="status-chip status-chip-attribute">Unknown</span>}</td>
                  <td>{job.application_source
                    ? <>{job.application_source.source || 'Unknown source'} · <span className="status-chip status-chip-attribute">saved state {job.application_source.application_state}</span></>
                    : <span className="analytics-cell-muted">No saved application route</span>}</td>
                </tr>)}</tbody>
              </table>
            </div>}
      </section>
    </>}
  </section>;
}
