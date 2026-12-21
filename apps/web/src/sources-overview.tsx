import React from 'react';
import { Button, LedgerSection, PageHeader, RecordRow, StatusChip } from './ui/components';
import type { IconName } from './icons';

export type SourcesOverviewSummary = {
  publicSourcesCount: number;
  enabledPublicSourcesCount: number;
  companySourcesCount: number;
  candidateCount: number;
  searchProfileCount: number;
  hasProfile: boolean;
  onAddSource: () => void;
};

export function sourceHealthChipVariant(
  enabled: boolean,
  status: string | null | undefined,
): { variant: 'current' | 'stale' | 'degraded' | 'attribute'; icon: IconName; label: string } {
  if (!enabled) {
    return { variant: 'attribute', icon: 'warning', label: 'Disabled' };
  }
  const normalized = (status || '').trim().toUpperCase();
  if (normalized === 'HEALTHY' || normalized === 'OK' || normalized === 'ACTIVE') {
    return { variant: 'current', icon: 'check', label: 'Healthy' };
  }
  if (normalized === 'FAILED' || normalized === 'ERROR' || normalized === 'BLOCKED') {
    return { variant: 'degraded', icon: 'warning', label: normalized === 'BLOCKED' ? 'Blocked' : 'Failed' };
  }
  if (normalized === 'DEGRADED' || normalized === 'BACKOFF' || normalized === 'STALE' || normalized === 'REDISCOVERY_REQUIRED') {
    return {
      variant: 'stale',
      icon: 'warning',
      label: normalized === 'REDISCOVERY_REQUIRED' ? 'Rediscovery needed' : normalized.charAt(0) + normalized.slice(1).toLowerCase(),
    };
  }
  return {
    variant: 'attribute',
    icon: 'service',
    label: normalized ? normalized.charAt(0) + normalized.slice(1).toLowerCase().replaceAll('_', ' ') : 'Unknown',
  };
}

export function candidateStateChipVariant(
  state: string,
): { variant: 'current' | 'stale' | 'degraded' | 'attribute'; icon: IconName; label: string } {
  switch (state) {
    case 'INTEGRATED':
      return { variant: 'current', icon: 'check', label: 'Integrated' };
    case 'INTEGRATION_QUEUED':
      return { variant: 'current', icon: 'clock', label: 'Integration queued' };
    case 'NEEDS_REVIEW':
      return { variant: 'stale', icon: 'warning', label: 'Needs review' };
    case 'BLOCKED':
      return { variant: 'degraded', icon: 'warning', label: 'Blocked' };
    case 'REJECTED':
      return { variant: 'attribute', icon: 'close', label: 'Rejected' };
    default:
      return { variant: 'attribute', icon: 'search', label: 'Discovered' };
  }
}

export function SourcesOverviewHeader({
  publicSourcesCount,
  enabledPublicSourcesCount,
  companySourcesCount,
  candidateCount,
  searchProfileCount,
  hasProfile,
  onAddSource,
}: SourcesOverviewSummary) {
  return (
    <div className="sources-overview">
      <PageHeader
        headingLevel={2}
        title="Sources overview"
        description={
          hasProfile
            ? 'Enroll authorized public job boards, monitor source health, and review discovered candidate sites.'
            : 'Enroll authorized public job boards and select a career profile to track company sources and searches.'
        }
        action={
          <Button variant="primary" type="button" onClick={onAddSource}>
            Add source
          </Button>
        }
      />
      <dl className="sources-scope-strip" aria-label="Sources summary">
        <div>
          <dt>Public feeds</dt>
          <dd className="num">
            {enabledPublicSourcesCount} enabled / {publicSourcesCount} total
          </dd>
        </div>
        <div>
          <dt>Company sources</dt>
          <dd className="num">{companySourcesCount}</dd>
        </div>
        <div>
          <dt>Candidate queue</dt>
          <dd className="num">{candidateCount}</dd>
        </div>
        <div>
          <dt>Saved searches</dt>
          <dd className="num">{searchProfileCount}</dd>
        </div>
      </dl>
    </div>
  );
}

export type EnrolledPublicSourceRowProps = {
  id: string;
  name: string;
  provider: string;
  tenant: string;
  strategy: string;
  enabled: boolean;
  healthStatus: string;
  jobsSeen: number;
  pollIntervalSeconds: number;
  requestTimeoutSeconds: number;
  rateLimit: number;
  concurrency: number;
  jitterSeconds: number;
  capabilities?: string[];
  lastSuccessLabel: string;
  backoffUntilLabel?: string | null;
  lastError?: string | null;
  busy: boolean;
  hasProfile: boolean;
  onCollect: () => void;
  onToggleEnabled: () => void;
};

export function EnrolledPublicSourceRow({
  name,
  provider,
  tenant,
  strategy,
  enabled,
  healthStatus,
  jobsSeen,
  pollIntervalSeconds,
  requestTimeoutSeconds,
  rateLimit,
  concurrency,
  jitterSeconds,
  capabilities,
  lastSuccessLabel,
  backoffUntilLabel,
  lastError,
  busy,
  hasProfile,
  onCollect,
  onToggleEnabled,
}: EnrolledPublicSourceRowProps) {
  const chip = sourceHealthChipVariant(enabled, healthStatus);
  return (
    <RecordRow className="sources-enrolled-row">
      <div className="sources-enrolled-main">
        <div className="sources-enrolled-title-line">
          <h3>{name}</h3>
          <StatusChip variant={chip.variant} icon={chip.icon}>
            {chip.label}
          </StatusChip>
        </div>
        <p className="sources-enrolled-meta">
          <span>
            {provider} / {tenant}
          </span>
          <span className="num">{jobsSeen} jobs collected</span>
          <span>Last success: {lastSuccessLabel}</span>
        </p>
        <details className="sources-inline-details">
          <summary>Cadence and capabilities</summary>
          <p className="muted">
            {strategy} · every {pollIntervalSeconds / 60} min · timeout {requestTimeoutSeconds}s · rate {rateLimit}/min · concurrency {concurrency} · jitter ≤ {jitterSeconds}s
          </p>
          <p className="muted">
            Capabilities: {capabilities?.length ? capabilities.join(', ') : 'Not declared'}
          </p>
          {provider === 'arbeitnow' && (
            <p className="muted">
              <a href="https://www.arbeitnow.com/" target="_blank" rel="noopener noreferrer">
                Jobs supplied by Arbeitnow
              </a>
              . Latest public page only; coverage is incomplete. Remote labels do not confirm country eligibility.
            </p>
          )}
          {provider === 'usajobs' && (
            <p className="muted">
              <a href="https://www.usajobs.gov/" target="_blank" rel="noopener noreferrer">
                USAJOBS federal announcements
              </a>
              . Unofficial MJobs integration; not operated or endorsed by OPM. Recent federal IT jobs only: up to 25 announcements from a seven-day opening window. Coverage is incomplete. Telework eligibility does not establish fully remote work.
            </p>
          )}
          {provider === 'yubhub' && (
            <p className="muted">
              <a href="https://yubhub.co" target="_blank" rel="noopener noreferrer">
                Data by YubHub
              </a>
              . Fixed public search for up to 10 US remote backend engineering jobs. No login, employer verification, or application submission.
            </p>
          )}
        </details>
        {backoffUntilLabel && (
          <p className="alert sources-backoff-alert" role="status">
            Backoff until {backoffUntilLabel}
            {lastError ? `: ${lastError}` : ''}
          </p>
        )}
      </div>
      <div className="sources-enrolled-actions">
        <Button type="button" size="small" disabled={busy || !hasProfile || !enabled} onClick={onCollect}>
          Collect now
        </Button>
        <Button type="button" variant="quiet" size="small" disabled={busy} onClick={onToggleEnabled}>
          {enabled ? 'Disable' : 'Enable'}
        </Button>
      </div>
    </RecordRow>
  );
}

export function SourcesSectionAnchor({
  id,
  title,
  description,
  action,
  children,
}: {
  id?: string;
  title: string;
  description?: string;
  action?: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <div id={id} className="sources-section-anchor">
      <LedgerSection title={title} description={description} action={action}>
        {children}
      </LedgerSection>
    </div>
  );
}
