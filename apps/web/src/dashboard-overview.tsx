import React from 'react';
import { DashboardMetricsView } from './dashboard-metrics';
import type { DashboardMetricsResponse } from './dashboard-metrics-client';
import { formatJobSalarySummary, type JobSalaryData } from './job-salary';
import {
  Button,
  EmptyState,
  LedgerSection,
  PageHeader,
  RecordCell,
  RecordHeader,
  RecordRow,
  RecordTable,
  StatusChip,
} from './ui/components';

export type DashboardJobItem = JobSalaryData & {
  id: string;
  title: string;
  company: string;
  provider: string;
  location: string;
  remote_type: string;
  match_score: number | null;
  posting_sources?: string[];
  attributes?: JobSalaryData['attributes'] & {
    fictional?: boolean;
    captured_at?: string;
    last_collected_at?: string;
  };
};

export type DashboardSourceItem = {
  id: string;
  provider: string;
  name: string;
  enabled: boolean;
  health_status: string;
  jobs_seen: number;
  last_error: string | null;
  last_success: string | null;
  collection_snapshot?: {
    captured_at: string;
    new_postings: number;
    duplicates: number;
    rejected: number;
    partial: boolean;
  } | null;
};

type DashboardOverviewProps = {
  profileId: string;
  profileName: string;
  jobs: DashboardJobItem[];
  applicationsCount: number;
  reviewQueueCount: number;
  sources: DashboardSourceItem[];
  loadMetrics?: (profileId: string) => Promise<DashboardMetricsResponse>;
  onOpenJobs: () => void;
  onOpenJob: (jobId: string) => void;
  onOpenReviewQueue: () => void;
  onOpenSources: () => void;
  onOpenProfile: () => void;
};

function formatDateLabel(value?: string | null): string {
  if (!value) return 'Not yet recorded';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toISOString().slice(0, 10);
}

function workArrangementLabel(remoteType: string): string {
  const normalized = (remoteType || '').toUpperCase();
  if (normalized.startsWith('REMOTE')) return 'Remote';
  if (normalized === 'HYBRID') return 'Hybrid';
  if (normalized === 'ONSITE') return 'On site';
  return 'Arrangement unlisted';
}

function gradeForScore(score: number | null): { level: 0 | 1 | 2 | 3; label: string } | null {
  if (score === null || !Number.isFinite(score)) return null;
  if (score >= 75) return { level: 3, label: 'Strong match' };
  if (score >= 50) return { level: 2, label: 'Good match' };
  return { level: 1, label: 'Needs work' };
}

function sourceStatusInfo(source: DashboardSourceItem): {
  variant: 'current' | 'stale' | 'degraded' | 'attribute';
  icon?: 'check' | 'clock' | 'warning';
  label: string;
} {
  if (!source.enabled) return { variant: 'attribute', label: 'Paused' };
  const status = (source.health_status || '').toUpperCase();
  if (source.last_error || ['DEGRADED', 'ERROR', 'FAILING', 'FAILED', 'UNHEALTHY'].includes(status)) {
    return { variant: 'degraded', icon: 'warning', label: 'Degraded' };
  }
  if (['STALE', 'BACKOFF', 'DELAYED'].includes(status)) {
    return { variant: 'stale', icon: 'clock', label: 'Stale' };
  }
  if (source.last_success || ['HEALTHY', 'OK', 'READY'].includes(status)) {
    return { variant: 'current', icon: 'check', label: 'Current' };
  }
  return { variant: 'attribute', label: 'Not run yet' };
}

function formatSourceOrigin(raw: string): string {
  const trimmed = (raw || '').trim();
  if (!trimmed) return 'Saved record';
  if (trimmed.toLowerCase() === 'manual') return 'Manual capture';
  if (/^https?:\/\//i.test(trimmed)) {
    try {
      const parsed = new URL(trimmed);
      return parsed.hostname || trimmed;
    } catch {
      return trimmed;
    }
  }
  return trimmed;
}

function sourceSummaryLabel(job: DashboardJobItem): string {
  const origin = formatSourceOrigin(job.posting_sources?.[0] || job.provider || 'Saved record');
  const when = job.attributes?.last_collected_at || job.attributes?.captured_at;
  return when ? `${origin}, ${formatDateLabel(when)}` : origin;
}

export function DashboardOverview({
  profileId,
  profileName,
  jobs,
  applicationsCount,
  reviewQueueCount,
  sources,
  loadMetrics,
  onOpenJobs,
  onOpenJob,
  onOpenReviewQueue,
  onOpenSources,
  onOpenProfile,
}: DashboardOverviewProps) {
  const enabledSourcesCount = sources.filter(source => source.enabled).length;

  const primaryAction = reviewQueueCount > 0
    ? { label: `Review queue (${reviewQueueCount})`, onClick: onOpenReviewQueue }
    : !profileId
      ? { label: 'Set up profile', onClick: onOpenProfile }
      : jobs.length > 0
        ? { label: 'Open jobs', onClick: onOpenJobs }
        : { label: 'Manage sources', onClick: onOpenSources };

  const nextJobs = [...jobs]
    .sort((left, right) => {
      const leftScore = typeof left.match_score === 'number' && Number.isFinite(left.match_score)
        ? left.match_score : -1;
      const rightScore = typeof right.match_score === 'number' && Number.isFinite(right.match_score)
        ? right.match_score : -1;
      return rightScore - leftScore;
    })
    .slice(0, 5);

  const recentSources = [...sources]
    .sort((left, right) => {
      if (left.enabled !== right.enabled) return left.enabled ? -1 : 1;
      const leftTime = left.collection_snapshot?.captured_at || left.last_success || '';
      const rightTime = right.collection_snapshot?.captured_at || right.last_success || '';
      return rightTime.localeCompare(leftTime);
    })
    .slice(0, 5);

  return <div className="dashboard-overview">
    <PageHeader
      headingLevel={2}
      title="Dashboard overview"
      description={profileId
        ? `Workspace totals alongside outcomes and matches for ${profileName || 'the selected profile'}.`
        : 'Workspace counts only. Select a profile to see match scores and profile-scoped outcomes.'}
      action={<Button variant="primary" onClick={primaryAction.onClick}>{primaryAction.label}</Button>}
    />

    <dl className="dashboard-scope-strip" aria-label="Workspace and profile scope summary">
      <div>
        <dt>Active profile</dt>
        <dd>{profileId ? (profileName || 'Selected') : 'None selected'}</dd>
      </div>
      <div>
        <dt>{profileId ? 'Visible jobs (profile)' : 'Visible jobs (workspace)'}</dt>
        <dd className="num">{jobs.length}</dd>
      </div>
      <div>
        <dt>Applications</dt>
        <dd className="num">{applicationsCount}</dd>
      </div>
      <div>
        <dt>Awaiting review</dt>
        <dd className="num">{reviewQueueCount}</dd>
      </div>
      <div>
        <dt>Enabled sources</dt>
        <dd className="num">{enabledSourcesCount}</dd>
      </div>
    </dl>

    <DashboardMetricsView
      profileId={profileId}
      loadMetrics={loadMetrics}
    />

    <LedgerSection
      title="Next in this search"
      description={profileId
        ? 'Highest-ranked roles from your current jobs list. Open a row to review evidence and details.'
        : 'Roles currently loaded in this workspace. Select a profile to rank them against approved facts.'}
      action={jobs.length > 0 ? <Button variant="quiet" onClick={onOpenJobs}>Open all jobs</Button> : undefined}
    >
      {nextJobs.length === 0
        ? <EmptyState
          title="No jobs loaded yet"
          reason="Enable a source or capture a job manually to populate your search ledger."
          action={<Button variant="secondary" onClick={onOpenJobs}>Open jobs</Button>}
        />
        : <RecordTable label="Next roles to review">
          <RecordHeader columns={['Role and company', 'Match', 'Pay', 'Source']} />
          {nextJobs.map(job => {
            const grade = gradeForScore(job.match_score);
            const salary = formatJobSalarySummary(job);
            return <RecordRow key={job.id}>
              <RecordCell className="dashboard-cell-primary">
                <button
                  type="button"
                  className="dashboard-record-action"
                  onClick={() => onOpenJob(job.id)}
                >
                  <strong>{job.title}</strong>
                  <span className="dashboard-record-meta">
                    {job.company}, {workArrangementLabel(job.remote_type)}
                  </span>
                </button>
              </RecordCell>
              <RecordCell>
                {grade
                  ? <StatusChip variant="grade" gradeLevel={grade.level}>{grade.label}</StatusChip>
                  : <StatusChip variant="attribute">Not scored</StatusChip>}
              </RecordCell>
              <RecordCell>
                <span className="dashboard-cell-pay num">{salary || 'Pay not listed'}</span>
              </RecordCell>
              <RecordCell>
                <span className="dashboard-cell-source muted">{sourceSummaryLabel(job)}</span>
              </RecordCell>
            </RecordRow>;
          })}
        </RecordTable>}
    </LedgerSection>

    <LedgerSection
      title="Recent source activity"
      description="Latest status and observed batch counts from configured discovery sources."
      action={sources.length > 0 ? <Button variant="quiet" onClick={onOpenSources}>Manage sources</Button> : undefined}
    >
      {recentSources.length === 0
        ? <EmptyState
          title="No sources configured yet"
          reason="Add or enable an authorized source to track collection status and observed postings."
          action={<Button variant="secondary" onClick={onOpenSources}>Manage sources</Button>}
        />
        : <RecordTable label="Recent source activity">
          <RecordHeader columns={['Source', 'Status', 'Observed', 'Last check']} />
          {recentSources.map(source => {
            const status = sourceStatusInfo(source);
            const snapshot = source.collection_snapshot;
            const lastCheck = snapshot?.captured_at || source.last_success;
            return <RecordRow key={source.id}>
              <RecordCell className="dashboard-cell-primary">
                <div className="dashboard-source-title">
                  <strong>{source.name}</strong>
                  <span className="muted">{source.provider}</span>
                </div>
              </RecordCell>
              <RecordCell>
                <StatusChip variant={status.variant} icon={status.icon}>{status.label}</StatusChip>
              </RecordCell>
              <RecordCell>
                <span className="num">
                  {snapshot
                    ? `${snapshot.new_postings} new, ${snapshot.duplicates} duplicate${snapshot.partial ? ' (partial)' : ''}`
                    : `${source.jobs_seen} jobs seen`}
                </span>
              </RecordCell>
              <RecordCell>
                <time className="muted num" dateTime={lastCheck || undefined}>
                  {formatDateLabel(lastCheck)}
                </time>
              </RecordCell>
            </RecordRow>;
          })}
        </RecordTable>}
    </LedgerSection>
  </div>;
}
