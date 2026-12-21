/** Honest read-only source health summary (MJ-REQ-181).
 *
 * Some requested metrics are not yet persisted per source. Never infer counts,
 * durations, or scheduling guarantees from unrelated job-search operations.
 */
import React from 'react';
import type { CompanySourceView } from './company-sources';
import { Button, EmptyState, ErrorState, LedgerSection, SkeletonRows, StatusChip } from './ui/components';
import { sourceHealthChipVariant } from './sources-overview';

export type GlobalSourceHealth = {
  id: string;
  name: string;
  provider: string;
  strategy: string;
  enabled: boolean;
  health_status: string;
  last_success: string | null;
  last_attempt?: string | null;
  last_error?: string | null;
  consecutive_failures?: number;
  backoff_until?: string | null;
  jobs_seen: number;
  source_policy_schedule?: {
    state: 'PAUSED' | 'ACTIVE_QUEUED' | 'ACTIVE_RUNNING' | 'NO_ELIGIBLE_PROFILE'
      | 'ELIGIBLE_NOW' | 'ELIGIBLE_AFTER' | 'UNKNOWN_OTHER_SCHEDULE';
    eligible_after: string | null;
  } | null;
  collection_snapshot?: {
    captured_at: string;
    new_postings: number;
    duplicates: number;
    rejected: number;
    partial: boolean;
    duration_ms?: number | null;
    scope: 'OBSERVED_BATCH';
  } | null;
};

export type CompanySourceHealth = Pick<CompanySourceView,
  'id' | 'company_name' | 'provider' | 'ats_provider' | 'collection_strategy' | 'enabled' |
  'status' | 'jobs_found' | 'relevant_jobs' | 'priority' | 'profile_id' |
  'last_checked' | 'last_success' | 'next_check' | 'monitoring'>;

export type CompanySourcesPagination = {
  totalCount: number | null;
  pageNumber: number;
  hasMore: boolean;
  loading: boolean;
  busy?: boolean;
  pageError?: string;
  canRetryPage?: boolean;
  retryPageLabel?: string;
  onPreviousPage?: () => void;
  onNextPage?: () => void;
  onRetryPage?: () => void;
};

type Props = {
  globalSources: GlobalSourceHealth[];
  companySources: CompanySourceHealth[];
  companyPagination?: CompanySourcesPagination;
};

type HealthRow = {
  id: string;
  name: string;
  type: string;
  strategy: string;
  health: string;
  lastSuccess: string;
  lastFailure: string;
  jobsSeen: string;
  newJobs: string;
  duplicates: string;
  countsAsOf: string;
  duration: string;
  nextRun: string;
};

const unrecorded = 'Not recorded';

function timestamp(value: string | null | undefined): string {
  if (!value) return unrecorded;
  const parsed = new Date(value);
  if (!Number.isFinite(parsed.valueOf())) return unrecorded;
  return parsed.toISOString().slice(0, 16).replace('T', ' ') + ' UTC';
}

function count(value: number | null | undefined): string {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
    ? String(value) : unrecorded;
}

function durationMs(value: number | null | undefined): string {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
    ? `${value} ms` : unrecorded;
}

function sourceNextRun(source: GlobalSourceHealth): string {
  const schedule = source.source_policy_schedule;
  switch (schedule?.state) {
    case 'PAUSED':
      return 'Paused';
    case 'ACTIVE_QUEUED':
      return 'Collection queued';
    case 'ACTIVE_RUNNING':
      return 'Collection running';
    case 'NO_ELIGIBLE_PROFILE':
      return 'No eligible search profile';
    case 'ELIGIBLE_NOW':
      return 'Eligible now';
    case 'ELIGIBLE_AFTER': {
      const eligible = timestamp(schedule.eligible_after);
      if (eligible !== unrecorded) return 'Eligible after ' + eligible;
    }
  }
  if (!source.enabled) return 'Paused';
  return 'Schedule not exposed';
}

function globalRows(sources: GlobalSourceHealth[]): HealthRow[] {
  return sources.map(source => {
    const snapshot = source.collection_snapshot;
    const partialSuffix = snapshot?.partial
      ? ` (partial observed batch; ${count(snapshot.rejected)} rejected)` : '';
    return ({
      id: source.id,
      name: source.name,
      type: 'Global',
      strategy: source.strategy || unrecorded,
      health: source.enabled ? (source.health_status || 'Unknown') : 'Disabled',
      lastSuccess: timestamp(source.last_success),
      lastFailure: source.consecutive_failures && source.consecutive_failures > 0
        ? timestamp(source.last_attempt) : unrecorded,
      jobsSeen: count(source.jobs_seen),
      newJobs: snapshot ? count(snapshot.new_postings) + partialSuffix : unrecorded,
      duplicates: snapshot ? count(snapshot.duplicates) + partialSuffix : unrecorded,
      countsAsOf: timestamp(snapshot?.captured_at),
      duration: snapshot ? durationMs(snapshot.duration_ms) : unrecorded,
      nextRun: sourceNextRun(source),
    });
  });
}

function companyRows(sources: CompanySourceHealth[]): HealthRow[] {
  return sources.map(source => ({
    id: source.id,
    name: source.company_name,
    type: 'Company',
    strategy: source.collection_strategy || unrecorded,
    health: source.enabled ? (source.status || 'Unknown') : 'Disabled',
    lastSuccess: timestamp(source.last_success),
    lastFailure: source.monitoring?.status === 'FAILED'
      ? timestamp(source.monitoring.last_attempt) : unrecorded,
    jobsSeen: count(source.jobs_found) === unrecorded
      ? unrecorded : count(source.jobs_found) + ' (currently found)',
    newJobs: count(source.monitoring?.new_postings),
    duplicates: count(source.monitoring?.duplicates),
    countsAsOf: unrecorded,
    duration: durationMs(source.monitoring?.duration_ms),
    nextRun: !source.enabled || source.monitoring?.enabled === false ? 'Paused'
      : source.next_check ? timestamp(source.next_check)
      : source.monitoring?.next_due ? timestamp(source.monitoring.next_due)
      : 'Not scheduled',
  }));
}

/** MJ-REQ-182: one truthful company row per enrolled direct-employer source. */
type CompanyHealthRow = {
  id: string;
  company: string;
  ats: string;
  priority: string;
  jobs: string;
  relevantJobs: string;
  lastValidation: string;
  lastCollection: string;
  consecutiveFailures: string;
};

function companyHealthRows(sources: CompanySourceHealth[]): CompanyHealthRow[] {
  return sources.map(source => ({
    id: source.id,
    company: source.company_name || unrecorded,
    ats: source.ats_provider || unrecorded,
    priority: source.priority || unrecorded,
    jobs: count(source.jobs_found),
    // Relevance is tied to an evaluated applicant profile; do not display
    // a deceptive zero if no profile has been selected.
    relevantJobs: source.profile_id ? count(source.relevant_jobs) : 'Select a profile',
    lastValidation: timestamp(source.last_checked),
    lastCollection: timestamp(source.last_success),
    // Monitoring is optional. Absence of a monitor is not zero failures.
    consecutiveFailures: source.monitoring
      ? count(source.monitoring.failure_count) : 'Not monitored',
  }));
}

const companyColumns = [
  ['company', 'Company'], ['ats', 'ATS'], ['priority', 'Priority'],
  ['jobs', 'Jobs'], ['relevantJobs', 'Relevant Jobs'],
  ['lastValidation', 'Last Validation'], ['lastCollection', 'Last Collection'],
  ['consecutiveFailures', 'Consecutive Failures'],
] as const;

const columns = [
  ['name', 'Source'], ['type', 'Type'], ['strategy', 'Strategy'],
  ['health', 'Health'], ['lastSuccess', 'Last Success'],
  ['lastFailure', 'Last Failure'], ['jobsSeen', 'Jobs Seen'],
  ['newJobs', 'New Jobs'], ['duplicates', 'Duplicates'], ['countsAsOf', 'Count Snapshot'],
  ['duration', 'Duration'], ['nextRun', 'Next Run'],
] as const;

function HealthTable({label, rows, empty}: {label: string; rows: HealthRow[]; empty: string}) {
  return <section className="sources-health-group" aria-label={label + ' health'}>
    <h3>{label}</h3>
    {rows.length === 0 ? <EmptyState title={label} reason={empty} /> :
      <div className="sources-health-table-wrap table-scroll" tabIndex={0}>
        <table aria-label={label + ' health table'}>
          <thead><tr>{columns.map(([, title]) =>
            <th key={title} scope="col">{title}</th>)}</tr></thead>
          <tbody>{rows.map(row =>
            <tr key={row.id}>{columns.map(([key]) => {
              if (key === 'health') {
                const enabled = row.health !== 'Disabled';
                const chip = sourceHealthChipVariant(enabled, row.health);
                return <td key={key}><StatusChip variant={chip.variant} icon={chip.icon}>{row[key]}</StatusChip></td>;
              }
              return <td key={key}>{row[key]}</td>;
            })}</tr>)}</tbody>
        </table>
      </div>}
  </section>;
}

function CompanyHealthTable({sources, empty}: {sources: CompanySourceHealth[]; empty: string}) {
  const rows = companyHealthRows(sources);
  return <section className="sources-health-group" aria-label="Company health">
    <h3>Company health dashboard</h3>
    {rows.length === 0 ? <EmptyState title="Company health dashboard" reason={empty} /> :
      <div className="sources-health-table-wrap table-scroll" tabIndex={0}>
        <table aria-label="Company health dashboard table">
          <thead><tr>{companyColumns.map(([, title]) =>
            <th key={title} scope="col">{title}</th>)}</tr></thead>
          <tbody>{rows.map(row =>
            <tr key={row.id}>{companyColumns.map(([key]) =>
              <td key={key}>{row[key]}</td>)}</tr>)}</tbody>
        </table>
      </div>}
    <p className="muted sources-health-note">Jobs are currently discovered postings. Relevant Jobs count distinct current-profile
      matches rated Possible Match or stronger (score 60+); Last Validation records source validation, Last Collection records
      the last successful collection. Consecutive Failures reflect configured monitoring,
      not an estimate from unrelated operations.</p>
  </section>;
}

export function SourceHealthDashboard({globalSources, companySources, companyPagination}: Props) {
  const pageNumber = companyPagination?.pageNumber ?? 1;
  const totalCount = companyPagination?.totalCount ?? null;
  const hasMore = companyPagination?.hasMore ?? false;
  const loading = companyPagination?.loading ?? false;
  const controlsDisabled = Boolean(companyPagination?.busy || loading);
  const pageError = companyPagination?.pageError ?? '';
  const showPagination = Boolean(
    companyPagination && (
      pageNumber > 1 || hasMore || loading || pageError
      || (typeof totalCount === 'number' && totalCount > companySources.length)
    ),
  );
  const hasOtherPages = pageNumber > 1 || hasMore || (typeof totalCount === 'number' && totalCount > companySources.length);
  const emptyCompanySources = hasOtherPages && typeof totalCount === 'number'
    ? `No company sources on this page (${totalCount} total enrolled).`
    : 'No company sources enrolled.';
  const emptyCompanyHealth = hasOtherPages && typeof totalCount === 'number'
    ? `No direct employer sources on this page (${totalCount} total enrolled).`
    : 'No direct employer sources enrolled.';
  return <LedgerSection
    title="Source health dashboard"
    description="Read-only snapshot from configured sources. Unmeasured fields are not zero. For global sources, Next Run shows policy eligibility or current collection activity. For company sources, it shows the recorded next check. Dispatch can occur on a later scheduler tick."
  >
    <div className="sources-health-dashboard" aria-label="Source health dashboard">
      <HealthTable label="Global Sources" rows={globalRows(globalSources)}
        empty="No global sources configured."/>
      {companyPagination && (
        <p className="muted sources-health-note" role="status">
          Company source tables show Page {pageNumber} ({companySources.length} of {typeof totalCount === 'number' ? totalCount : companySources.length} total enrolled).
        </p>
      )}
      <HealthTable label="Company Sources" rows={companyRows(companySources)}
        empty={emptyCompanySources}/>
      <CompanyHealthTable sources={companySources} empty={emptyCompanyHealth}/>
      {showPagination && companyPagination && (
        <div className="sources-pagination" role="region" aria-label="Source health company pagination">
          {pageError && (
            <ErrorState
              title="Could not load company sources page"
              problem={pageError}
              recovery="Retry loading this page or switch pages."
              action={companyPagination.canRetryPage && companyPagination.onRetryPage ? (
                <Button type="button" size="small" disabled={controlsDisabled} onClick={companyPagination.onRetryPage}>
                  {companyPagination.retryPageLabel || 'Retry page'}
                </Button>
              ) : undefined}
            />
          )}
          {loading && <><SkeletonRows count={2} /><p className="muted" role="status" aria-live="polite">Loading company sources page…</p></>}
          <div className="sources-pagination-bar">
            {pageNumber > 1 && companyPagination.onPreviousPage && (
              <Button type="button" size="small" disabled={controlsDisabled} onClick={companyPagination.onPreviousPage}>Previous</Button>
            )}
            <p className="num" role="status" aria-live="polite">
              Page {pageNumber} · showing {companySources.length}{typeof totalCount === 'number' ? ` of ${totalCount}` : ''} sources
            </p>
            {!pageError && companyPagination.canRetryPage && companyPagination.onRetryPage && (
              <Button type="button" size="small" disabled={controlsDisabled} onClick={companyPagination.onRetryPage}>
                {companyPagination.retryPageLabel || 'Retry page'}
              </Button>
            )}
            {hasMore && companyPagination.onNextPage && (
              <Button type="button" size="small" disabled={controlsDisabled} onClick={companyPagination.onNextPage}>
                {loading ? 'Loading…' : 'Next'}
              </Button>
            )}
          </div>
        </div>
      )}
      <details className="sources-inline-details sources-health-methodology">
        <summary>How health metrics are measured</summary>
        <p className="muted">Global Jobs Seen is the configured collector counter; company Jobs Seen
          shows currently discovered jobs only. For Global Sources, New Jobs, Duplicates, and Duration come from the
          latest qualifying observed global batch: New Jobs means newly persisted source posting identities,
          Duplicates means exact same-batch repeats, and Duration measures observed collection and ingestion time
          through the snapshot. Partial batches include their rejected count; these are
          not profile match totals or full-feed totals. For Company Sources, New Jobs, Duplicates, and Duration
          cover the last successful monitored refresh and import in observed batch scope only; these are not
          profile match totals or full-feed totals, and unpreserved parser repeats or missing history stay unknown.
          Failed or unqualified runs preserve the prior evidence.</p>
      </details>
    </div>
  </LedgerSection>;
}
