import React from 'react';
import { Button, EmptyState, ErrorState, SkeletonRows, StatusChip } from './ui/components';

export type CompanyDiscoveryQueueState = 'QUEUED' | 'RUNNING' | 'SUCCEEDED' | 'NEEDS_REVIEW' | 'CANCELLED' | 'UNKNOWN';

export type CompanyDiscoveryQueueItem = {
  request_id: string;
  company: string;
  state: CompanyDiscoveryQueueState;
  priority: string;
  updated_at: string | null;
  attempt_count: number;
};

export type CompanyDiscoveryQueueCounts = {
  total: number;
  queued: number;
  running: number;
  succeeded: number;
  needs_review: number;
  cancelled: number;
  unknown: number;
};

export type CompanyDiscoveryQueueProps = {
  profileId: string;
  items: CompanyDiscoveryQueueItem[];
  counts: CompanyDiscoveryQueueCounts;
  loading: boolean;
  error: boolean;
  onRefresh?: () => void | Promise<void>;
};

const stateLabels: Record<CompanyDiscoveryQueueState, string> = {
  QUEUED: 'Queued',
  RUNNING: 'Running',
  SUCCEEDED: 'Completed',
  NEEDS_REVIEW: 'Needs review',
  CANCELLED: 'Cancelled',
  UNKNOWN: 'Status unavailable',
};

const countLabels: Array<[keyof CompanyDiscoveryQueueCounts, string]> = [
  ['total', 'Total'],
  ['queued', 'Queued'],
  ['running', 'Running'],
  ['succeeded', 'Succeeded'],
  ['needs_review', 'Needs review'],
  ['cancelled', 'Cancelled'],
  ['unknown', 'Unknown'],
];

const stateChips: Record<CompanyDiscoveryQueueState, 'current' | 'stale' | 'degraded' | 'attribute'> = {
  QUEUED: 'attribute',
  RUNNING: 'attribute',
  SUCCEEDED: 'current',
  NEEDS_REVIEW: 'degraded',
  CANCELLED: 'stale',
  UNKNOWN: 'stale',
};

function displayTime(value: string | null): string {
  if (!value) return 'Not recorded';
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? 'Unknown' : parsed.toLocaleString();
}

export function CompanyDiscoveryQueue({
  profileId,
  items,
  counts,
  loading,
  error,
  onRefresh,
}: CompanyDiscoveryQueueProps) {
  if (!profileId) return <section className="activity-section company-discovery-queue" aria-label="Company discovery queue">
    <div className="activity-section-head"><div><h3>Company discovery</h3></div></div>
    <EmptyState title="No profile selected" reason="Select a profile to view company discovery activity." />
  </section>;

  return <section className="activity-section company-discovery-queue" aria-label="Company discovery queue" aria-busy={loading}>
    <div className="activity-section-head">
      <div>
        <h3>Company discovery</h3>
        <p>Company source discovery runs in a separate queue, so it does not hold up job imports.</p>
      </div>
      {onRefresh && <div className="activity-section-action">
        <Button type="button" variant="quiet" size="small" disabled={loading} onClick={() => void onRefresh()}>Refresh company discovery</Button>
      </div>}
    </div>

    <dl className="activity-count-strip" aria-label="Company discovery counts">
      {countLabels.map(([key, label]) => <div key={key}>
        <dt>{label}</dt><dd>{counts[key]}</dd>
      </div>)}
    </dl>

    {loading && <div role="status"><SkeletonRows count={2} /><p className="activity-section-note">Loading company discovery activity…</p></div>}
    {error && <ErrorState
      title="Discovery queue unavailable"
      problem="Company discovery activity could not be loaded."
      recovery="Refresh to try again."
      action={onRefresh ? <Button type="button" variant="quiet" size="small" disabled={loading} onClick={() => void onRefresh()}>Retry</Button> : undefined}
    />}
    {!loading && !error && items.length === 0 && counts.total === 0 && <EmptyState title="Queue is clear" reason="No company discoveries are queued for this profile." />}
    {!loading && !error && items.length === 0 && counts.total > 0 && <EmptyState title="No recent requests" reason="No recent company discovery requests are available for this profile." />}

    {items.length > 0 && <ul className="activity-queue-list" aria-label="Company discovery requests">
      {items.map(item => <li key={item.request_id}>
        <div>
          <strong>{item.company}</strong>
          <p><StatusChip variant={stateChips[item.state] || 'stale'} icon={item.state === 'NEEDS_REVIEW' ? 'warning' : item.state === 'SUCCEEDED' ? 'check' : undefined}>{stateLabels[item.state] || 'Status unavailable'}</StatusChip> · {item.priority === 'HIGH' ? 'High priority' : 'Standard priority'}</p>
          <p>Updated: <time>{displayTime(item.updated_at)}</time> · {item.attempt_count} attempt{item.attempt_count === 1 ? '' : 's'}</p>
          {item.state === 'NEEDS_REVIEW' && <p>This discovery needs review before continuing.</p>}
        </div>
      </li>)}
    </ul>}
  </section>;
}
