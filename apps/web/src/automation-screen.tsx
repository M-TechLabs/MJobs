import { AutoSubmitNotice } from './auto-submit-notice';
import React from 'react';
import { AutomationGlobalSwitches } from './automation-global-switches';
import { SourceSubmissionPolicyEditor } from './source-submission-policy';
import { Icon } from './icons';
import type { AutomationScreenProps as BaseAutomationScreenProps } from './navigation';
import {
  Button,
  EmptyState,
  ErrorState,
  LedgerSection,
  PageHeader,
  RecordCell,
  RecordHeader,
  RecordRow,
  RecordTable,
  SafetyCallout,
  SkeletonRows,
  StatusChip,
} from './ui/components';
import './automation-screen.css';
import { useLocale } from './i18n/locale-context';

export type AutomationCompanySchedule = BaseAutomationScreenProps['companySchedules'][number] & {
  /** Authoritative company mapping from source data; never derived from the source ID or name. */
  companyId?: string | null;
};
export type AutomationCompanyPauseMessage = { kind: 'alert' | 'status'; text: string };
export type AutomationScreenProps = Omit<BaseAutomationScreenProps, 'companySchedules'> & {
  /** Human-readable active profile name displayed instead of the raw profile ID. */
  profileName?: string;
  companySchedules: AutomationCompanySchedule[];
  /** Company IDs whose company-wide automation is paused (never source IDs). */
  pausedCompanyIds?: ReadonlySet<string> | ReadonlyArray<string>;
  /** Optional callback to pause or resume all automation for a company. */
  onToggleCompanyPause?: (companyId: string, paused: boolean) => void;
  /** Company ID currently updating its pause state. */
  pausingCompanyId?: string | null;
  /** Company IDs whose pause state is still loading. */
  companyPauseLoadingIds?: ReadonlySet<string> | ReadonlyArray<string>;
  /** Company IDs whose pause control is unavailable for the selected profile. */
  companyPauseUnavailableIds?: ReadonlySet<string> | ReadonlyArray<string>;
  /** Per-company pause refusal, conflict, or error messages. */
  companyPauseMessages?: Readonly<Record<string, AutomationCompanyPauseMessage>>;
};

function scheduleInterval(seconds: number | null): string {
  if (seconds === null || !Number.isSafeInteger(seconds) || seconds <= 0) {
    return 'Interval unavailable';
  }
  if (seconds % 86400 === 0) return `Every ${seconds / 86400} day${seconds === 86400 ? '' : 's'}`;
  if (seconds % 3600 === 0) return `Every ${seconds / 3600} hour${seconds === 3600 ? '' : 's'}`;
  if (seconds % 60 === 0) return `Every ${seconds / 60} minute${seconds === 60 ? '' : 's'}`;
  return `Every ${seconds} seconds`;
}

function nextDueLabel(value: string | null): string {
  if (!value) return 'Next check not scheduled';
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime())
    ? 'Next check unavailable'
    : `Next check ${parsed.toLocaleString()}`;
}

function healthVariant(status: string): 'current' | 'stale' | 'degraded' | 'attribute' {
  const normalized = status.trim().toUpperCase();
  if (['HEALTHY', 'READY', 'OK', 'SCHEDULED', 'ACTIVE'].includes(normalized)) return 'current';
  if (['DEGRADED', 'FAILED', 'ERROR', 'UNAVAILABLE'].includes(normalized)) return 'degraded';
  if (['STALE', 'PAUSED', 'RETRYING', 'BACKOFF', 'PENDING'].includes(normalized)) return 'stale';
  return 'attribute';
}

export function AutomationScreen({
  profileId,
  profileName,
  busy = false,
  schedulerReady,
  queueDepth,
  pendingApplications,
  dailySubmissionCount,
  countScope,
  externalSubmissionEnabled,
  limits,
  sourceSchedules,
  savedSearchSchedules,
  companySchedules,
  companySchedulesPagination,
  pausedCompanyIds,
  onToggleCompanyPause,
  pausingCompanyId = null,
  companyPauseLoadingIds,
  companyPauseUnavailableIds,
  companyPauseMessages,
  onRefresh,
}: AutomationScreenProps) {
  const { t } = useLocale();
  const copy = t.automation;
  const pausedCompanySet = React.useMemo(
    () => (pausedCompanyIds ? new Set(pausedCompanyIds) : new Set<string>()),
    [pausedCompanyIds],
  );
  const pauseLoadingSet = React.useMemo(
    () => (companyPauseLoadingIds ? new Set(companyPauseLoadingIds) : new Set<string>()),
    [companyPauseLoadingIds],
  );
  const pauseUnavailableSet = React.useMemo(
    () => (companyPauseUnavailableIds ? new Set(companyPauseUnavailableIds) : new Set<string>()),
    [companyPauseUnavailableIds],
  );
  const schedulerLabel = schedulerReady === null
    ? copy.schedulerUnavailable
    : schedulerReady
      ? copy.schedulerReady
      : copy.schedulerNotReady;
  const schedulerClass = schedulerReady === true
    ? 'automation-metric-badge is-ready'
    : schedulerReady === false
      ? 'automation-metric-badge is-warning'
      : 'automation-metric-badge is-unavailable';

  const submissionLabel = externalSubmissionEnabled === false
    ? copy.off
    : externalSubmissionEnabled === true
      ? copy.enabled
      : copy.unavailable;
  const submissionClass = externalSubmissionEnabled === false
    ? 'automation-metric-badge is-safety'
    : externalSubmissionEnabled === true
      ? 'automation-metric-badge is-warning'
      : 'automation-metric-badge is-unavailable';

  const dailyCount = dailySubmissionCount === null ? copy.unavailable : dailySubmissionCount;
  const showCompanyPagination = Boolean(
    companySchedulesPagination && (
      companySchedulesPagination.pageNumber > 1 ||
      companySchedulesPagination.hasMore ||
      companySchedulesPagination.loading ||
      companySchedulesPagination.pageError ||
      (typeof companySchedulesPagination.totalCount === 'number' &&
        companySchedulesPagination.totalCount > companySchedulesPagination.pageRowCount)
    ),
  );
  const companyHasOtherPages = Boolean(
    companySchedulesPagination &&
    typeof companySchedulesPagination.totalCount === 'number' &&
    (companySchedulesPagination.totalCount > companySchedulesPagination.pageRowCount ||
      companySchedulesPagination.pageNumber > 1 ||
      companySchedulesPagination.hasMore),
  );

  return (
    <section
      id="automation"
      className="automation-ledger"
      aria-label={copy.title}
    >
      <PageHeader
        headingLevel={2}
        title={copy.title}
        description={copy.description}
        action={onRefresh && (
          <Button variant="secondary" disabled={busy} onClick={onRefresh}>
            {copy.refreshStatus}
          </Button>
        )}
      />

      <div className="automation-safety">
        <SafetyCallout>
          <div className="automation-safety-body">
            <div className="automation-safety-copy">
              <AutoSubmitNotice />
              <span>{copy.scheduleSafety}</span>
            </div>
            <StatusChip
              variant={externalSubmissionEnabled === true ? 'stale' : 'safety'}
              icon={externalSubmissionEnabled === true ? 'warning' : 'shield'}
            >
              {externalSubmissionEnabled === false
                ? copy.submissionOff
                : externalSubmissionEnabled === true
                  ? copy.submissionEnabled
                  : copy.submissionUnavailable}
            </StatusChip>
          </div>
        </SafetyCallout>
      </div>

      <div className="automation-status-block">
        <dl className="automation-scope-strip" aria-label="Automation status and counts">
          <div className="automation-scope-item">
            <dt>Global automation state</dt>
            <dd className={schedulerClass}>{schedulerLabel}</dd>
          </div>
          <div className="automation-scope-item">
            <dt>External application submission</dt>
            <dd className={submissionClass}>{submissionLabel}</dd>
          </div>
          <div className="automation-scope-item">
            <dt>Durable queue depth</dt>
            <dd className={queueDepth ? 'num' : 'automation-metric-badge is-unavailable'}>
              {queueDepth
                ? `${queueDepth.total} (${queueDepth.queued} queued, ${queueDepth.running} running)`
                : 'Unavailable'}
            </dd>
          </div>
          <div className="automation-scope-item">
            <dt>Pending applications</dt>
            <dd className={pendingApplications === null ? 'automation-metric-badge is-unavailable' : 'num'}>
              {pendingApplications === null ? 'Unavailable' : pendingApplications}
            </dd>
          </div>
          <div className="automation-scope-item">
            <dt>Daily submission count (rolling 24 hours, UTC)</dt>
            <dd className={dailySubmissionCount === null ? 'automation-metric-badge is-unavailable' : 'num'}>
              {dailyCount}
            </dd>
          </div>
        </dl>
        <details className="automation-disclosure automation-scope-disclosure">
          <summary>
            <Icon name="chevron" size={16} className="automation-disclosure-icon" />
            <span>Count scope and definitions</span>
          </summary>
          <div className="automation-scope-notes">
            <p>Queue depth, pending applications, and daily submission count cover the {countScope}.</p>
            <p>Daily count includes only real submissions with a confirmed receipt. Mock and user-reported applications are excluded; unavailable means the saved evidence could not establish an exact count.</p>
          </div>
        </details>
      </div>

      <div className="automation-primary-grid">
        <div className="automation-primary-main">
          <AutomationGlobalSwitches
            profileId={profileId}
            profileName={profileName}
            disabled={busy}
          />

          <SourceSubmissionPolicyEditor
            profileId={profileId}
            profileName={profileName}
            disabled={busy}
          />
        </div>

        <div className="automation-side-column">
          <LedgerSection
            title="Limits"
            description="Safety caps enforced for automated preparation and receipts."
          >
            <dl className="automation-limits-list" aria-label="Automation limits">
              <div className="automation-limit-row">
                <dt>Hourly limit</dt>
                <dd>
                  {limits
                    ? <span className="num">{limits.hourly}</span>
                    : <StatusChip variant="degraded" icon="warning">Unavailable</StatusChip>}
                </dd>
              </div>
              <div className="automation-limit-row">
                <dt>Daily limit</dt>
                <dd>
                  {limits
                    ? <span className="num">{limits.daily}</span>
                    : <StatusChip variant="degraded" icon="warning">Unavailable</StatusChip>}
                </dd>
              </div>
              <div className="automation-limit-row">
                <dt>Per-company limit</dt>
                <dd>
                  {limits
                    ? <span className="num">{limits.company}</span>
                    : <StatusChip variant="degraded" icon="warning">Unavailable</StatusChip>}
                </dd>
              </div>
            </dl>
          </LedgerSection>

          <details className="automation-disclosure automation-rules-disclosure">
            <summary>
              <span className="automation-disclosure-copy">
                <span className="automation-disclosure-title">Automation rules</span>
                <span className="automation-disclosure-hint">
                  Guardrails applied to every scheduled run.
                </span>
              </span>
              <Icon name="chevron" size={16} className="automation-disclosure-icon" />
            </summary>
            <ul className="automation-rules-list" aria-label="Automation rules">
              <li>
                <Icon name="clock" size={16} />
                <span>Scheduled discovery queues bounded local work and does not submit applications.</span>
              </li>
              <li>
                <Icon name="sources" size={16} />
                <span>Company discovery runs only for enabled, supported sources with current authorization.</span>
              </li>
              <li>
                <Icon name="shield" size={16} />
                <span>External submission is disabled; schedules cannot bypass user review or approved profile facts.</span>
              </li>
            </ul>
          </details>
        </div>
      </div>

      <LedgerSection
        title="Source schedule"
        description="Polling intervals for global sources and reusable saved searches."
      >
        <div className="automation-schedules-stack">
          <div className="automation-subsection">
            <div className="automation-subsection-header">
              <h3>Scheduled sources</h3>
              <span className="automation-subsection-count num">
                {sourceSchedules.length} {sourceSchedules.length === 1 ? 'source' : 'sources'}
              </span>
            </div>
            {sourceSchedules.length === 0 ? (
              <div className="automation-empty">
                <EmptyState
                  title="No scheduled sources"
                  reason="No scheduled sources are available."
                />
              </div>
            ) : (
              <div className="automation-table-wrap automation-table-sources">
                <RecordTable label="Source schedule">
                  <RecordHeader columns={['Source', 'Status', 'Health', 'Cadence']} />
                  {sourceSchedules.map(schedule => (
                    <RecordRow key={schedule.id}>
                      <RecordCell className="is-primary">{schedule.name}</RecordCell>
                      <RecordCell>
                        <span className="automation-cell-label">Status</span>
                        <StatusChip
                          variant={schedule.enabled ? 'current' : 'stale'}
                          icon={schedule.enabled ? 'check' : 'clock'}
                        >
                          {schedule.enabled ? 'Enabled' : 'Paused'}
                        </StatusChip>
                      </RecordCell>
                      <RecordCell>
                        <span className="automation-cell-label">Health</span>
                        <StatusChip variant={healthVariant(schedule.status)}>
                          {schedule.status}
                        </StatusChip>
                      </RecordCell>
                      <RecordCell>
                        <span className="automation-cell-label">Cadence</span>
                        <span className="automation-cadence-text">
                          {scheduleInterval(schedule.intervalSeconds)}
                        </span>
                      </RecordCell>
                    </RecordRow>
                  ))}
                </RecordTable>
              </div>
            )}
          </div>

          <div className="automation-subsection">
            <div className="automation-subsection-header">
              <h3>Saved search cadence</h3>
              <span className="automation-subsection-count num">
                {savedSearchSchedules.length} {savedSearchSchedules.length === 1 ? 'schedule' : 'schedules'}
              </span>
            </div>
            {savedSearchSchedules.length === 0 ? (
              <div className="automation-empty">
                <EmptyState
                  title="No saved search schedules"
                  reason="No saved search schedules are available."
                />
              </div>
            ) : (
              <div className="automation-table-wrap automation-table-saved-searches">
                <RecordTable label="Saved search cadence">
                  <RecordHeader columns={['Saved search', 'Status', 'Cadence']} />
                  {savedSearchSchedules.map(schedule => (
                    <RecordRow key={schedule.id}>
                      <RecordCell className="is-primary">{schedule.name}</RecordCell>
                      <RecordCell>
                        <span className="automation-cell-label">Status</span>
                        <StatusChip
                          variant={schedule.enabled ? 'current' : 'stale'}
                          icon={schedule.enabled ? 'check' : 'clock'}
                        >
                          {schedule.enabled ? 'Enabled' : 'Paused'}
                        </StatusChip>
                      </RecordCell>
                      <RecordCell>
                        <span className="automation-cell-label">Cadence</span>
                        <span className="automation-cadence-text">
                          {scheduleInterval(schedule.intervalSeconds)}
                        </span>
                      </RecordCell>
                    </RecordRow>
                  ))}
                </RecordTable>
              </div>
            )}
          </div>
        </div>
      </LedgerSection>

      <LedgerSection
        title="Company discovery schedule"
        description={companySchedulesPagination
          ? `Showing schedules from Page ${companySchedulesPagination.pageNumber} (${companySchedulesPagination.pageRowCount} of ${typeof companySchedulesPagination.totalCount === 'number' ? companySchedulesPagination.totalCount : companySchedulesPagination.pageRowCount} total enrolled company sources).`
          : 'Monitoring cadence and next due check for enrolled company sources.'}
      >
        {onToggleCompanyPause && (
          <p className="automation-company-pause-scope" role="note">
            Company-wide pause stops every source and queued automation for this company across
            associated profiles. Source-level pauses, monitoring settings, personal limits, and
            reminders stay unchanged. External submission remains OFF and every application still
            requires manual review.
          </p>
        )}
        {companySchedulesPagination?.loading ? (
          <div className="automation-loading-box">
            <SkeletonRows count={3} />
            <p className="automation-loading-copy" role="status" aria-live="polite">
              Loading company sources page…
            </p>
          </div>
        ) : companySchedules.length === 0 ? (
          <div className="automation-empty">
            <EmptyState
              title="No company discovery schedules"
              reason={companyHasOtherPages
                ? `No company discovery schedules are configured on this page (${companySchedulesPagination?.totalCount} total enrolled company sources).`
                : 'No company discovery schedules are configured.'}
            />
          </div>
        ) : (
          <div
            className={`automation-table-wrap automation-table-companies${onToggleCompanyPause ? ' has-actions' : ''}`}
          >
            <RecordTable label="Company discovery schedule">
              <RecordHeader
                columns={onToggleCompanyPause
                  ? ['Company', 'Status', 'State', 'Cadence', 'Next check', 'Action']
                  : ['Company', 'Status', 'State', 'Cadence', 'Next check']}
              />
              {companySchedules.map(schedule => {
                const companyId = typeof schedule.companyId === 'string' &&
                  schedule.companyId.length > 0 && schedule.companyId.length <= 128 &&
                  schedule.companyId === schedule.companyId.trim()
                  ? schedule.companyId
                  : null;
                const companyPaused = companyId !== null && pausedCompanySet.has(companyId);
                const companyPauseLoading = companyId !== null && pauseLoadingSet.has(companyId);
                const companyPauseUnavailable = companyId !== null && pauseUnavailableSet.has(companyId);
                const companyPauseMessage = companyId !== null ? companyPauseMessages?.[companyId] : undefined;
                return (
                <RecordRow key={schedule.id}>
                  <RecordCell className="is-primary">{schedule.companyName}</RecordCell>
                  <RecordCell>
                    <span className="automation-cell-label">Status</span>
                    <StatusChip
                      variant={schedule.enabled && !companyPaused ? 'current' : 'stale'}
                      icon={schedule.enabled && !companyPaused ? 'check' : 'clock'}
                    >
                      {companyPaused
                        ? 'Company paused'
                        : schedule.enabled
                          ? 'Enabled'
                          : 'Paused'}
                    </StatusChip>
                  </RecordCell>
                  <RecordCell>
                    <span className="automation-cell-label">State</span>
                    <StatusChip variant={healthVariant(companyPaused ? 'PAUSED' : schedule.status)}>
                      {companyPaused ? 'PAUSED' : schedule.status}
                    </StatusChip>
                  </RecordCell>
                  <RecordCell>
                    <span className="automation-cell-label">Cadence</span>
                    <span className="automation-cadence-text">
                      {scheduleInterval(schedule.intervalSeconds)}
                    </span>
                  </RecordCell>
                  <RecordCell>
                    <span className="automation-cell-label">Next check</span>
                    <span className="automation-due-text">
                      {nextDueLabel(schedule.nextDue)}
                    </span>
                  </RecordCell>
                  {onToggleCompanyPause && (
                    <RecordCell className="automation-company-action">
                      <span className="automation-cell-label">Action</span>
                      {companyId !== null && !companyPauseUnavailable ? (
                        <Button
                          variant="secondary"
                          size="small"
                          disabled={busy || companyPauseLoading || pausingCompanyId === companyId}
                          loading={pausingCompanyId === companyId}
                          aria-label={companyPaused
                            ? `Resume all automation for ${schedule.companyName}`
                            : `Pause all automation for ${schedule.companyName}`}
                          onClick={() => onToggleCompanyPause(companyId, !companyPaused)}
                        >
                          {companyPaused ? 'Resume company' : 'Pause company'}
                        </Button>
                      ) : (
                        <span className="automation-company-unavailable">
                          {companyId !== null ? 'Unavailable for this profile' : 'Company ID unavailable'}
                        </span>
                      )}
                      {companyPauseMessage && (
                        <p
                          className={`automation-company-pause-message is-${companyPauseMessage.kind}`}
                          role={companyPauseMessage.kind}
                        >
                          {companyPauseMessage.text}
                        </p>
                      )}
                    </RecordCell>
                  )}
                </RecordRow>
                );
              })}
            </RecordTable>
          </div>
        )}

        {showCompanyPagination && companySchedulesPagination && (
          <div
            className="automation-pagination"
            role="region"
            aria-label="Company schedule pagination"
          >
            {companySchedulesPagination.pageError && (
              <ErrorState
                title="Could not load company sources page"
                problem={companySchedulesPagination.pageError}
                recovery="Retry the page or refresh automation status."
                action={companySchedulesPagination.canRetryPage && companySchedulesPagination.onRetryPage
                  ? (
                    <Button
                      variant="secondary"
                      size="small"
                      disabled={Boolean(companySchedulesPagination.busy || companySchedulesPagination.loading)}
                      onClick={companySchedulesPagination.onRetryPage}
                    >
                      {companySchedulesPagination.retryPageLabel || 'Retry page'}
                    </Button>
                  )
                  : undefined}
              />
            )}
            <div className="automation-pagination-bar">
              <p className="automation-pagination-status" role="status" aria-live="polite">
                Page {companySchedulesPagination.pageNumber} · showing {companySchedulesPagination.pageRowCount}
                {typeof companySchedulesPagination.totalCount === 'number'
                  ? ` of ${companySchedulesPagination.totalCount}`
                  : ''} sources
              </p>
              <div className="automation-pagination-actions">
                {companySchedulesPagination.pageNumber > 1 && companySchedulesPagination.onPreviousPage && (
                  <Button
                    variant="secondary"
                    size="small"
                    disabled={Boolean(companySchedulesPagination.busy || companySchedulesPagination.loading)}
                    onClick={companySchedulesPagination.onPreviousPage}
                  >
                    Previous
                  </Button>
                )}
                {companySchedulesPagination.canRetryPage &&
                  companySchedulesPagination.onRetryPage &&
                  !companySchedulesPagination.pageError && (
                    <Button
                      variant="secondary"
                      size="small"
                      disabled={Boolean(companySchedulesPagination.busy || companySchedulesPagination.loading)}
                      onClick={companySchedulesPagination.onRetryPage}
                    >
                      {companySchedulesPagination.retryPageLabel || 'Retry page'}
                    </Button>
                  )}
                {companySchedulesPagination.hasMore && companySchedulesPagination.onNextPage && (
                  <Button
                    variant="secondary"
                    size="small"
                    loading={companySchedulesPagination.loading}
                    disabled={Boolean(companySchedulesPagination.busy || companySchedulesPagination.loading)}
                    onClick={companySchedulesPagination.onNextPage}
                  >
                    {companySchedulesPagination.loading ? 'Loading…' : 'Next'}
                  </Button>
                )}
              </div>
            </div>
          </div>
        )}
      </LedgerSection>
    </section>
  );
}
