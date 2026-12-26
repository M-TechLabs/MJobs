import React, { useEffect, useMemo, useState } from 'react';
import { CompanyDiscoveryActivity } from './company-discovery-activity';
import {
  CompanyDiscoveryQueue,
  type CompanyDiscoveryQueueCounts,
  type CompanyDiscoveryQueueItem,
} from './company-discovery-queue';
import type { DiscoveryActivity } from './company-activity';
import { DocumentGenerationFailure } from './document-generation-failure';
import { RetentionActivity } from './feature-connections';
import { OperationProgressConnected } from './operation-progress-connected';
import { SearchHistoryPanel, type SearchHistoryPanelProps } from './search-history-panel';
import { Button, EmptyState, PageHeader, SkeletonRows, StatusChip } from './ui/components';
import { WorkerHealthConnected } from './worker-health';
import './activity-screen.css';

export type ActivityAuditEvent = {
  id: string;
  timestamp: string;
  summary: string;
  subject?: string;
  company?: string;
  type: string;
};

export type ActivityOperation = {
  id: string;
  kind: string;
  state: string;
  attempt_count: number;
  updated_at?: string | null;
  last_attempt_at?: string | null;
  dead_lettered_at?: string | null;
  error?: string | null;
  retryable?: boolean;
  retry_blocked_reason?: string | null;
  cancel_requested?: boolean;
};

export type ActivityReadiness = {
  checks: Record<string, boolean>;
} | null;

export type ActivityLedgerProps = {
  profileId: string;
  profileLabel?: string;
  ready: ActivityReadiness;
  busy: boolean;
  terminalStates: ReadonlySet<string>;
  ops: ActivityOperation[];
  deadLetters: ActivityOperation[];
  deadLetterCount: number;
  auditEvents: ActivityAuditEvent[];
  auditHistoryLoading: boolean;
  companyDiscoveryActivity: DiscoveryActivity[];
  companyDiscoveryActivityLoading: boolean;
  companyDiscoveryActivityError: boolean;
  companyDiscoveryQueueItems: CompanyDiscoveryQueueItem[];
  companyDiscoveryQueueCounts: CompanyDiscoveryQueueCounts;
  companyDiscoveryQueueLoading: boolean;
  companyDiscoveryQueueError: boolean;
  searchHistoryLoad: SearchHistoryPanelProps['loadHistory'];
  searchProfiles: SearchHistoryPanelProps['searchProfiles'];
  onReviewSavedSearchJobs: SearchHistoryPanelProps['onReviewJobs'];
  onRefreshAll: () => void;
  onRetryCompanyDiscoveryActivity: () => void;
  onRefreshCompanyDiscoveryQueue: () => void | Promise<void>;
  onRetryDeadLetter: (operation: ActivityOperation) => void;
  onDiscardDeadLetter: (operation: ActivityOperation) => void;
  onCancelOperation: (operation: ActivityOperation) => void;
  formatStamp: (value: string | null | undefined) => string;
  /** Optional injection hooks for isolated tests. */
  operationProgressSlot?: React.ReactNode;
  workerHealthSlot?: React.ReactNode;
  retentionSlot?: React.ReactNode;
};

function serviceSummary(ready: ActivityReadiness): { variant: 'current' | 'degraded' | 'stale'; label: string } {
  if (!ready) return { variant: 'stale', label: 'Checking' };
  const values = Object.values(ready.checks);
  if (values.length === 0) return { variant: 'stale', label: 'Unknown' };
  const degraded = values.filter(ok => !ok).length;
  return degraded === 0
    ? { variant: 'current', label: 'All ready' }
    : { variant: 'degraded', label: `${degraded} unavailable` };
}

export function filterAuditEvents(
  events: ActivityAuditEvent[],
  query: string,
  type: string,
): ActivityAuditEvent[] {
  const needle = query.trim().toLowerCase();
  return events.filter(event => {
    if (type !== 'all' && event.type !== type) return false;
    if (!needle) return true;
    return [event.summary, event.subject ?? '', event.company ?? '', event.type]
      .some(value => value.toLowerCase().includes(needle));
  });
}

export function ActivityLedger({
  profileId,
  profileLabel,
  ready,
  busy,
  terminalStates,
  ops,
  deadLetters,
  deadLetterCount,
  auditEvents,
  auditHistoryLoading,
  companyDiscoveryActivity,
  companyDiscoveryActivityLoading,
  companyDiscoveryActivityError,
  companyDiscoveryQueueItems,
  companyDiscoveryQueueCounts,
  companyDiscoveryQueueLoading,
  companyDiscoveryQueueError,
  searchHistoryLoad,
  searchProfiles,
  onReviewSavedSearchJobs,
  onRefreshAll,
  onRetryCompanyDiscoveryActivity,
  onRefreshCompanyDiscoveryQueue,
  onRetryDeadLetter,
  onDiscardDeadLetter,
  onCancelOperation,
  formatStamp,
  operationProgressSlot,
  workerHealthSlot,
  retentionSlot,
}: ActivityLedgerProps) {
  const [refreshSignal, setRefreshSignal] = useState(0);
  const [auditQuery, setAuditQuery] = useState('');
  const [auditType, setAuditType] = useState('all');
  const service = serviceSummary(ready);
  const activeOpsCount = ops.filter(op => !terminalStates.has(op.state)).length;
  const auditTypes = useMemo(
    () => Array.from(new Set(auditEvents.map(event => event.type))).sort(),
    [auditEvents],
  );
  const filteredAuditEvents = useMemo(
    () => filterAuditEvents(auditEvents, auditQuery, auditType),
    [auditEvents, auditQuery, auditType],
  );
  const auditFiltering = auditQuery.trim().length > 0 || auditType !== 'all';

  useEffect(() => {
    setAuditQuery('');
    setAuditType('all');
  }, [profileId]);

  useEffect(() => {
    if (auditType !== 'all' && !auditTypes.includes(auditType)) setAuditType('all');
  }, [auditTypes, auditType]);

  function clearAuditFilters() {
    setAuditQuery('');
    setAuditType('all');
  }

  function handleRefreshAll() {
    setRefreshSignal(value => value + 1);
    onRefreshAll();
  }

  const profileOpsList = ops.length > 0 ? (
    <div className="activity-profile-ops" aria-label="Profile operation records">
      <h3 className="activity-sublist-heading">Recorded operations ({ops.length})</h3>
      {ops.map(op => (
        <div className="operation" key={op.id}>
          <div>
            <strong>{op.kind}</strong>
            <p>{op.state} · {op.attempt_count} attempt(s) · {formatStamp(op.updated_at)}</p>
            {op.error && <p className="error-text">{op.error}</p>}
            <code>{op.id.slice(0, 16)}</code>
          </div>
          {!terminalStates.has(op.state) && (
            <div className="activity-operation-actions">
              <Button
                type="button"
                variant="secondary"
                size="small"
                onClick={() => onCancelOperation(op)}
              >
                {op.cancel_requested ? 'Cancellation requested' : 'Cancel'}
              </Button>
            </div>
          )}
        </div>
      ))}
    </div>
  ) : null;

  return (
    <div className="activity-ledger" id="activity-ledger">
      <div className="activity-header-stack">
        <PageHeader
          headingLevel={2}
          title="Activity"
          description="Review saved history, background work, and local system status."
          action={
            <Button type="button" variant="secondary" disabled={busy} onClick={handleRefreshAll}>
              Refresh activity
            </Button>
          }
        />

        <dl className="activity-scope-strip" aria-label="Activity summary">
          <div>
            <dt>Profile</dt>
            <dd>{profileLabel || (profileId ? profileId : 'None selected')}</dd>
          </div>
          <div>
            <dt>Services</dt>
            <dd>
              <StatusChip
                variant={service.variant}
                icon={service.variant === 'current' ? 'check' : service.variant === 'degraded' ? 'warning' : undefined}
              >
                {service.label}
              </StatusChip>
            </dd>
          </div>
          <div>
            <dt>Audit events</dt>
            <dd>{profileId ? auditEvents.length : '—'}</dd>
          </div>
          <div>
            <dt>Active work</dt>
            <dd>{profileId ? activeOpsCount : '—'}</dd>
          </div>
          <div>
            <dt>Dead letters</dt>
            <dd>{profileId ? deadLetterCount : '—'}</dd>
          </div>
        </dl>

        <nav className="activity-jump-nav" aria-label="Activity sections">
          <a href="#activity-history">History</a>
          <a href="#activity-operations">Operations</a>
          <a href="#activity-system">System &amp; retention</a>
        </nav>
      </div>

      <section className="activity-band" id="activity-history" aria-labelledby="activity-history-band-heading">
        <div className="activity-band-heading">
          <h3 id="activity-history-band-heading">History</h3>
          <p>Profile-scoped audit trail, read-only search runs, and employer discovery activity.</p>
        </div>

        <section className="activity-section" aria-label="Audit history" aria-busy={auditHistoryLoading}>
          <div className="activity-section-head">
            <div>
              <h2>Audit history</h2>
              <p>History summaries are profile-scoped. Employer receipt is never inferred from a local or mock event.</p>
            </div>
            {profileId && auditEvents.length > 0 && (
              <div className="activity-section-action">
                <StatusChip variant="attribute">{auditEvents.length} recorded</StatusChip>
              </div>
            )}
          </div>
          {!profileId ? (
            <EmptyState title="No profile selected" reason="Select a profile to view its history." />
          ) : auditHistoryLoading ? (
            <div role="status">
              <SkeletonRows count={4} />
              <p className="activity-section-note">Loading audit history…</p>
            </div>
          ) : auditEvents.length > 0 ? (
            <>
              <div className="activity-audit-tools">
                <div className="activity-audit-filters" role="search" aria-label="Filter audit history">
                  <label className="activity-filter-field" htmlFor="activity-audit-query">
                    <span>Search audit events</span>
                    <input
                      id="activity-audit-query"
                      type="search"
                      value={auditQuery}
                      placeholder="Summary, subject, or company"
                      autoComplete="off"
                      onChange={event => setAuditQuery(event.target.value)}
                    />
                  </label>
                  <label className="activity-filter-field" htmlFor="activity-audit-type">
                    <span>Event type</span>
                    <select
                      id="activity-audit-type"
                      value={auditType}
                      onChange={event => setAuditType(event.target.value)}
                    >
                      <option value="all">All event types</option>
                      {auditTypes.map(type => <option key={type} value={type}>{type}</option>)}
                    </select>
                  </label>
                  {auditFiltering && (
                    <Button type="button" variant="quiet" size="small" onClick={clearAuditFilters}>
                      Clear filters
                    </Button>
                  )}
                </div>
                {auditFiltering && (
                  <p className="activity-audit-count" role="status" aria-live="polite">
                    Showing {filteredAuditEvents.length} of {auditEvents.length} audit events. Filters affect this view only; recorded audit history is unchanged.
                  </p>
                )}
              </div>
              {filteredAuditEvents.length > 0 ? (
                <div
                  className="activity-audit-scroll"
                  role="region"
                  aria-label="Scrollable audit history"
                  tabIndex={0}
                >
                  <ol className="activity-audit-list" aria-label="Audit history">
                    {filteredAuditEvents.map(event => (
                      <li key={event.id} data-audit-event-id={event.id}>
                        <time>{formatStamp(event.timestamp)}</time>
                        <span className="activity-audit-sep"> · </span>
                        <span className="activity-audit-summary">
                          <strong>{event.summary}</strong>
                          {event.subject && event.subject !== 'Profile' ? ` · ${event.subject}` : ''}
                          {event.company ? ` at ${event.company}` : ''}
                        </span>
                        <span className="activity-audit-sep"> · </span>
                        <span className="activity-audit-type">{event.type}</span>
                      </li>
                    ))}
                  </ol>
                </div>
              ) : (
                <EmptyState
                  title="No audit events match this filter"
                  reason="Adjust or clear the filter to view recorded audit events."
                  action={
                    <Button type="button" variant="quiet" size="small" onClick={clearAuditFilters}>
                      Clear audit filters
                    </Button>
                  }
                />
              )}
            </>
          ) : (
            <EmptyState title="No audit events yet" reason="No user-facing audit history is available yet." />
          )}
        </section>

        {profileId ? (
          <SearchHistoryPanel
            profileId={profileId}
            loadHistory={searchHistoryLoad}
            searchProfiles={searchProfiles}
            onReviewJobs={onReviewSavedSearchJobs}
          />
        ) : (
          <section className="activity-section" aria-label="Search history">
            <div className="activity-section-head"><div><h2>Search history</h2></div></div>
            <EmptyState title="No profile selected" reason="Choose a profile to view its search history." />
          </section>
        )}

        <div className="activity-two-col">
          {!profileId ? (
            <section className="activity-section" aria-label="Company discovery activity">
              <div className="activity-section-head"><div><h2>Company discovery activity</h2></div></div>
              <EmptyState title="No profile selected" reason="Select a profile to view company discovery activity." />
            </section>
          ) : (
            <CompanyDiscoveryActivity
              rows={companyDiscoveryActivity}
              loading={companyDiscoveryActivityLoading}
              error={companyDiscoveryActivityError}
              onRetry={onRetryCompanyDiscoveryActivity}
            />
          )}

          <CompanyDiscoveryQueue
            profileId={profileId}
            items={companyDiscoveryQueueItems}
            counts={companyDiscoveryQueueCounts}
            loading={companyDiscoveryQueueLoading}
            error={companyDiscoveryQueueError}
            onRefresh={profileId ? onRefreshCompanyDiscoveryQueue : undefined}
          />
        </div>
      </section>

      <section className="activity-band" id="activity-operations" aria-labelledby="activity-operations-band-heading">
        <div className="activity-band-heading">
          <h3 id="activity-operations-band-heading">Operations</h3>
          <p>Durable background work and failed tasks requiring explicit operator review.</p>
        </div>

        {operationProgressSlot ?? (
          <OperationProgressConnected
            profileId={profileId || null}
            refreshSignal={refreshSignal}
          />
        )}

        {profileOpsList && (
          <section className="activity-section" aria-label="Recorded operations">
            {profileOpsList}
          </section>
        )}

        <section className="activity-section" aria-label="Dead-letter queue">
          <div className="activity-section-head">
            <div>
              <h2>Dead-letter queue</h2>
              <p>{deadLetterCount} task{deadLetterCount === 1 ? '' : 's'} {deadLetterCount === 1 ? 'needs' : 'need'} operator review.</p>
            </div>
            {profileId && deadLetterCount > 0 && (
              <div className="activity-section-action">
                <StatusChip variant="degraded" icon="warning">{deadLetterCount} need review</StatusChip>
              </div>
            )}
          </div>
          {!profileId ? (
            <EmptyState title="No profile selected" reason="Select a profile to view its dead-lettered tasks." />
          ) : deadLetters.length > 0 ? (
            <div>
              {deadLetters.map(op => (
                <div className="operation" key={op.id}>
                  <div>
                    <strong>{op.kind}</strong>
                    <p>{op.error || 'No failure reason recorded'} · {op.attempt_count} attempt(s)</p>
                    <p>Last attempt: {formatStamp(op.last_attempt_at)} · Dead-lettered: {formatStamp(op.dead_lettered_at)}</p>
                    {op.error === 'DOCUMENT_GENERATION_FAILED' && <DocumentGenerationFailure />}
                    {op.retry_blocked_reason && <p className="activity-notice">Retry unavailable: {op.retry_blocked_reason}</p>}
                    <code>{op.id.slice(0, 16)}</code>
                  </div>
                  <div className="activity-operation-actions">
                    <Button
                      type="button"
                      variant="secondary"
                      size="small"
                      disabled={busy || op.retryable === false}
                      onClick={() => onRetryDeadLetter(op)}
                    >
                      Retry task
                    </Button>
                    <Button
                      type="button"
                      variant="quiet"
                      size="small"
                      disabled={busy}
                      onClick={() => onDiscardDeadLetter(op)}
                    >
                      Discard
                    </Button>
                  </div>
                </div>
              ))}
              {deadLetterCount > deadLetters.length && (
                <p className="activity-section-note">Showing the 100 most recent tasks. The count includes all matching tasks.</p>
              )}
            </div>
          ) : (
            <EmptyState title="Dead-letter queue is clear" reason="No tasks are dead-lettered." />
          )}
        </section>
      </section>

      <section className="activity-band" id="activity-system" aria-labelledby="activity-system-band-heading">
        <div className="activity-band-heading">
          <h3 id="activity-system-band-heading">System &amp; retention</h3>
          <p>Local service checks, worker queues, and operator-configured transient cleanup rules.</p>
        </div>

        <div className="activity-two-col">
          <section className="activity-section" aria-label="Service health">
            <div className="activity-section-head">
              <div>
                <h2>Service health</h2>
                <p>Queued work is durable. A browser interruption before submission requires review; uncertain submission outcomes require reconciliation.</p>
              </div>
            </div>
            {ready ? (
              <ul className="activity-service-grid" aria-label="Service checks">
                {Object.entries(ready.checks).map(([name, ok]) => (
                  <li key={name}>
                    <span className="activity-service-name">{name}</span>
                    <StatusChip variant={ok ? 'current' : 'degraded'} icon={ok ? 'check' : 'warning'}>
                      {ok ? 'Ready' : 'Unavailable'}
                    </StatusChip>
                  </li>
                ))}
              </ul>
            ) : (
              <SkeletonRows count={2} />
            )}
          </section>

          {workerHealthSlot ?? <WorkerHealthConnected refreshSignal={refreshSignal} showRefresh={false} />}
        </div>

        <div className="activity-two-col">
          {retentionSlot ?? <RetentionActivity refreshSignal={refreshSignal} />}
        </div>
      </section>
    </div>
  );
}
