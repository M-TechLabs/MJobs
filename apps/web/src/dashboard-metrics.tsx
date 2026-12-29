import React, { useEffect, useRef, useState } from 'react';
import {
  loadDashboardMetrics,
  type DashboardMetricsResponse,
} from './dashboard-metrics-client';
import {
  Button,
  EmptyState,
  ErrorState,
  LedgerSection,
  SkeletonRows,
  StatusChip,
} from './ui/components';

export type { DashboardMetricsResponse } from './dashboard-metrics-client';

export type DashboardMetricsState =
  | { status: 'loading' }
  | { status: 'error' }
  | { status: 'ready'; response: DashboardMetricsResponse };

type MetricKey = keyof DashboardMetricsResponse['metrics'];
type MetricDefinition = {
  key: MetricKey;
  label: string;
  scope: 'workspace' | 'profile';
  description: string;
};

const METRICS: MetricDefinition[] = [
  { key: 'jobs_discovered_today', label: 'Jobs discovered today', scope: 'workspace',
    description: 'Distinct canonical jobs first observed today (UTC).' },
  { key: 'unique_jobs', label: 'Unique jobs', scope: 'workspace',
    description: 'Canonical jobs saved in this workspace.' },
  { key: 'duplicates_merged', label: 'Duplicates merged', scope: 'workspace',
    description: 'Additional source postings attached to canonical jobs.' },
  { key: 'new_companies', label: 'New companies', scope: 'workspace',
    description: 'Distinct companies with a discovery event today (UTC).' },
  { key: 'direct_company_sources_added', label: 'Direct company sources added', scope: 'workspace',
    description: 'Company job sources currently watched by a user.' },
  { key: 'strong_matches', label: 'Strong matches', scope: 'profile',
    description: 'Current profile-version matches scored 75 or higher.' },
  { key: 'applications_prepared', label: 'Applications prepared', scope: 'profile',
    description: 'Applications prepared inside MJobs; external application tracking records are excluded.' },
  { key: 'applications_submitted', label: 'Applications submitted', scope: 'profile',
    description: 'Applications with a user-reported APPLIED status.' },
  { key: 'confirmations_reported_by_you', label: 'Confirmations reported by you', scope: 'profile',
    description: 'One active report per application. Reports do not increase the submission count.' },
  { key: 'manual_reviews', label: 'Manual reviews', scope: 'profile',
    description: 'Applications currently awaiting review, intervention, or reconciliation.' },
  { key: 'interviews', label: 'Interviews', scope: 'profile',
    description: 'Applications with a current user-reported interview stage.' },
  { key: 'offers', label: 'Offers', scope: 'profile',
    description: 'Applications with a current user-reported offer stage.' },
];

const WORKSPACE_METRICS = METRICS.filter(metric => metric.scope === 'workspace');
const PROFILE_METRICS = METRICS.filter(metric => metric.scope === 'profile');

type DashboardMetricsPanelViewProps = {
  profileId: string;
  state: DashboardMetricsState;
  onRetry: () => void;
  onOpenProfile?: () => void;
};

function renderMetricGroup(
  title: string,
  description: string,
  items: MetricDefinition[],
  metrics: DashboardMetricsResponse['metrics'],
) {
  return <section className="dashboard-ledger-group" aria-label={title}>
    <div className="dashboard-ledger-group-head">
      <h3>{title}</h3>
      <p className="muted">{description}</p>
    </div>
    <div className="dashboard-metrics-list">
      {items.map(metric => {
        const value = metrics[metric.key];
        if (value === undefined) return null;
        const isZero = value === 0;
        const needsReview = metric.key === 'manual_reviews' && value > 0;
        const strongMatch = metric.key === 'strong_matches' && value > 0;
        return <article
          className={`dashboard-metric${isZero ? ' is-zero' : ''}${strongMatch ? ' is-highlight' : ''}`}
          key={metric.key}
          aria-label={`${metric.label}: ${value}`}
        >
          <div className="dashboard-metric-copy">
            <div className="dashboard-metric-title-row">
              <h3>{metric.label}</h3>
              <span className="dashboard-metric-scope">
                {metric.scope === 'workspace' ? 'Workspace' : 'Selected profile'}
              </span>
            </div>
            <p className="muted">{metric.description}</p>
          </div>
          <div className="dashboard-metric-end">
            {needsReview && <StatusChip variant="stale" icon="warning">Needs review</StatusChip>}
            <p className="dashboard-metric-value num">{value}</p>
          </div>
        </article>;
      })}
    </div>
  </section>;
}

export function DashboardMetricsPanelView({
  profileId, state, onRetry, onOpenProfile,
}: DashboardMetricsPanelViewProps) {
  if (!profileId) {
    return <LedgerSection
      title="Dashboard metrics"
      description="Workspace totals and outcomes reported for the selected profile."
    >
      <EmptyState
        title="No profile selected"
        reason="Select a profile to view profile-scoped metrics."
        action={onOpenProfile ? <Button variant="secondary" onClick={onOpenProfile}>Set up profile</Button> : undefined}
      />
    </LedgerSection>;
  }

  if (state.status === 'ready' && state.response.profile_id !== profileId) {
    return <LedgerSection
      title="Dashboard metrics"
      description="Workspace totals and outcomes reported for the selected profile."
    >
      <ErrorState
        title="Dashboard metrics unavailable"
        problem="Could not load dashboard metrics. Try again."
        recovery="Confirm the active profile is available and local services are running, then retry."
        action={<Button variant="secondary" aria-label="Retry loading dashboard metrics" onClick={onRetry}>Retry</Button>}
      />
    </LedgerSection>;
  }

  return <LedgerSection
    title="Dashboard metrics"
    description="Workspace totals and outcomes reported for the selected profile."
    action={<Button variant="secondary" onClick={onRetry}>Refresh metrics</Button>}
  >
    {state.status === 'loading'
      ? <SkeletonRows count={4} />
      : state.status === 'error'
        ? <ErrorState
          title="Dashboard metrics unavailable"
          problem="Could not load dashboard metrics. Try again."
          recovery="Check that local services are running, then retry."
          action={<Button variant="secondary" aria-label="Retry loading dashboard metrics" onClick={onRetry}>Retry</Button>}
        />
        : <>
          <p className="dashboard-provenance-note muted">
            As of <span className="num">{state.response.as_of_date_utc} (UTC)</span>. Submission, interview, and offer totals use your reported application statuses; local MOCK confirmations are excluded.
          </p>
          <div className="dashboard-metrics-grid" aria-label="Dashboard metrics">
            {renderMetricGroup(
              'Workspace totals',
              'Shared across every profile in this local workspace.',
              WORKSPACE_METRICS,
              state.response.metrics,
            )}
            {renderMetricGroup(
              'Selected profile outcomes',
              'Scoped to the active profile version and your reported statuses.',
              PROFILE_METRICS,
              state.response.metrics,
            )}
          </div>
        </>}
  </LedgerSection>;
}

type DashboardMetricsViewProps = {
  profileId: string;
  loadMetrics?: (profileId: string) => Promise<DashboardMetricsResponse>;
  onOpenProfile?: () => void;
};

export function DashboardMetricsView({
  profileId, loadMetrics = loadDashboardMetrics, onOpenProfile,
}: DashboardMetricsViewProps) {
  const [state, setState] = useState<DashboardMetricsState>({ status: 'loading' });
  const [retryVersion, setRetryVersion] = useState(0);
  const sequence = useRef(0);
  const loadMetricsRef = useRef(loadMetrics);
  loadMetricsRef.current = loadMetrics;

  useEffect(() => {
    const requestSequence = ++sequence.current;
    let active = true;
    if (!profileId) {
      setState({ status: 'loading' });
      return () => { active = false; };
    }
    setState({ status: 'loading' });
    void loadMetricsRef.current(profileId)
      .then(response => {
        if (active && requestSequence === sequence.current) setState({ status: 'ready', response });
      })
      .catch(() => {
        if (active && requestSequence === sequence.current) setState({ status: 'error' });
      });
    return () => {
      active = false;
      if (requestSequence === sequence.current) sequence.current += 1;
    };
  }, [profileId, retryVersion]);

  const visibleState = state.status === 'ready' && state.response.profile_id !== profileId
    ? { status: 'loading' as const }
    : state;

  return <DashboardMetricsPanelView
    profileId={profileId}
    state={visibleState}
    onRetry={() => setRetryVersion(value => value + 1)}
    onOpenProfile={onOpenProfile}
  />;
}
