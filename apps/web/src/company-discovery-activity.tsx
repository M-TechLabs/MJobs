import React from 'react';
import type { DiscoveryActivity } from './company-activity';
import { Icon } from './icons';
import { EmptyState, SkeletonRows } from './ui/components';

type Props = {
  rows: DiscoveryActivity[];
  loading: boolean;
  error: boolean;
  onRetry?: () => void;
};

function activityDate(value: string | null): {dateTime: string; label: string} | null {
  if (!value) return null;
  const parsed = new Date(value);
  if (!Number.isFinite(parsed.getTime())) return null;
  return {
    dateTime: parsed.toISOString(),
    label: new Intl.DateTimeFormat(undefined, {dateStyle: 'medium', timeStyle: 'short'}).format(parsed),
  };
}

/** Presents source activity already normalized by the caller; it never fetches or interprets event payloads. */
export function CompanyDiscoveryActivity({rows, loading, error, onRetry}: Props) {
  return <section className="activity-section" aria-labelledby="company-discovery-activity-heading" aria-busy={loading}>
    <div className="activity-section-head"><div>
      <h2 id="company-discovery-activity-heading">Company discovery activity</h2>
      <p>Recent recorded changes to discovered companies and their job sources.</p>
    </div></div>
    {loading && <div role="status"><SkeletonRows count={2} /><p className="activity-section-note">Loading company discovery activity…</p></div>}
    {!loading && error && <section className="error-state" role="alert">
      <Icon name="warning" size={20} />
      <div>
        <h2>Discovery activity unavailable</h2>
        <p>Company discovery activity could not be loaded. Try again.</p>
        <p className="error-state-recovery">Retry once local services are available.</p>
        {onRetry && <div className="error-state-actions">
          <button type="button" className="ui-button ui-button-quiet ui-button-small" onClick={onRetry}>Retry activity</button>
        </div>}
      </div>
    </section>}
    {!loading && !error && rows.length === 0 && <EmptyState title="No discovery activity yet" reason="No company discovery activity has been recorded yet." />}
    {!loading && rows.length > 0 && <ol className="activity-discovery-list" aria-label="Company discovery activity">
      {rows.map(row => {
        const date = activityDate(row.timestamp);
        return <li key={row.id}>
          {date ? <time dateTime={date.dateTime}>{date.label}</time> : <span className="muted">Date unavailable</span>}
          {' · '}{row.message}{row.origin && !row.message.endsWith(` from ${row.origin}`)
            ? ` from ${row.origin}` : ''}
          {row.details && <details>
            <summary>Discovery details for {row.details.company || 'this company'}</summary>
            <dl>
              {row.details.triggers.length > 0 && <div><dt>Why it was discovered</dt><dd>{row.details.triggers.join(' · ')}</dd></div>}
              {row.details.attemptState && <div><dt>Attempt status</dt><dd>{row.details.attemptState}</dd></div>}
              {row.details.attemptCount !== null && <div><dt>Attempts</dt><dd>{row.details.attemptCount}</dd></div>}
              {row.details.atsProvider && <div><dt>Detected careers system</dt><dd>{row.details.atsProvider}</dd></div>}
              {row.details.confidence !== null && row.details.confidenceBasis && <div><dt>Confidence</dt><dd>{Math.round(row.details.confidence * 100)}% confidence ({row.details.confidenceBasis})</dd></div>}
              {row.details.evidence.length > 0 && <div><dt>Verified evidence</dt><dd>{row.details.evidence.join(' · ')}</dd></div>}
              {row.details.sourceCreated !== null && <div><dt>Employer source</dt><dd>{row.details.sourceCreated ? 'A company source was recorded.' : 'No company source was confirmed.'}</dd></div>}
              {row.details.results && <div><dt>Discovery results</dt><dd>{[
                row.details.results.jobsEnumerated !== null ? `${row.details.results.jobsEnumerated} openings checked` : null,
                row.details.results.jobsImported !== null ? `${row.details.results.jobsImported} openings added` : null,
                row.details.results.matchedJobs !== null ? `${row.details.results.matchedJobs} match this profile` : null,
              ].filter(Boolean).join(' · ')}</dd></div>}
              {row.details.error && <div><dt>What needs attention</dt><dd>{row.details.error}</dd></div>}
            </dl>
          </details>}
        </li>;
      })}
    </ol>}
  </section>;
}
