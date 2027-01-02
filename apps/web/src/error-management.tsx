import React, { useCallback, useRef } from 'react';
import { CompanyDiscoveryRequests, type DiscoveryRequest } from './company-discovery-requests';
import type { DiscoveryActivity } from './company-activity';
import {
  Button,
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
import './error-management.css';

export type DiagnosticOperation = {
  id: string;
  entity_id: string;
  kind: string;
  state: string;
  error?: string | null;
  error_category?: string | null;
  attempt_count?: number;
  updated_at?: string | null;
  retryable?: boolean;
  retry_blocked_reason?: string | null;
  params?: Record<string, unknown>;
};

export type DiagnosticSource = {
  id: string;
  name: string;
  provider: string;
  tenant: string;
  enabled: boolean;
  health_status: string;
  last_error: string | null;
};

type CategoryKey = 'source' | 'company' | 'ats' | 'browser' | 'ai' | 'document' | 'submission';

type Category = {
  key: CategoryKey;
  name: string;
  description: string;
  profileScoped: boolean;
  operations: DiagnosticOperation[];
};

type Props = {
  profileId: string | null;
  busy: boolean;
  loading: boolean;
  loadError: boolean;
  operationMode: 'FIXTURE' | 'PERSONAL' | null;
  operations: DiagnosticOperation[];
  deadLetters: DiagnosticOperation[];
  deadLettersLoaded?: boolean;
  sources: DiagnosticSource[];
  discoveryRequests: DiscoveryRequest[];
  discoveryActivity: DiscoveryActivity[];
  onRetryOperation: (operation: DiagnosticOperation) => void;
  onDismissOperation: (operation: DiagnosticOperation) => void;
  onReviewDiscovery: (row: DiscoveryRequest, website: string, confirmCompanyIdentity: boolean,
    confirmedCompanyName: string | undefined) => Promise<void>;
  onDismissDiscovery: (row: DiscoveryRequest) => Promise<void>;
  onOpenJob: (jobId: string) => void;
  onOpenApplication: (applicationId: string) => void;
  onOpenSources: () => void;
  onRefresh: () => void;
};

const FAILURE_STATES = new Set(['FAILED', 'BLOCKED', 'DEAD_LETTERED']);
const ATS_FAILURE_CODES = new Set([
  'COMPANY_ATS_REVIEW_REQUIRED',
  'COMPANY_ATS_ENUMERATION_UNSUPPORTED',
  'COMPANY_ATS_TENANT_REVIEW_REQUIRED',
  'COMPANY_ATS_BINDING_REVIEW_REQUIRED',
]);
const ATS_FAILURE_MESSAGES = new Set([
  'The careers system needs a manual review.',
  'This careers system is not supported yet.',
]);

const GENERIC_FAILURE_DETAIL = 'Failure details are available in the related workflow.';

function isFailed(operation: DiagnosticOperation): boolean {
  return FAILURE_STATES.has(operation.state) && !!(operation.error || operation.error_category);
}

function isSafeCode(value: string | null | undefined): value is string {
  return !!value && value.length <= 80 && /^[A-Z][A-Z0-9_]*$/.test(value);
}

function codeLabel(value: string | null | undefined): string {
  return isSafeCode(value) ? value : GENERIC_FAILURE_DETAIL;
}

function formatStateLabel(state: string): string {
  const normalized = (state || '').toUpperCase();
  if (normalized === 'DEAD_LETTERED') return 'Dead-lettered';
  if (normalized === 'BLOCKED') return 'Blocked';
  if (normalized === 'FAILED') return 'Failed';
  const words = normalized.replaceAll('_', ' ').toLowerCase();
  return words ? words[0].toUpperCase() + words.slice(1) : 'Unknown';
}

function formatTimestamp(value: string | null | undefined): string {
  if (!value) return '';
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return parsed.toISOString().replace('T', ' ').slice(0, 16) + ' UTC';
}

function isCategory(operation: DiagnosticOperation, category: CategoryKey): boolean {
  const kind = operation.kind.toUpperCase();
  const code = `${operation.error_category || ''} ${operation.error || ''}`.toUpperCase();
  const atsFailure = ATS_FAILURE_CODES.has(operation.error_category?.toUpperCase() || '')
    || ATS_FAILURE_CODES.has(operation.error?.toUpperCase() || '');
  if (category === 'source') return kind.startsWith('SOURCE_') || (kind.includes('COLLECT') && !kind.startsWith('COMPANY_')) || code.includes('SOURCE_');
  if (category === 'company') return (kind.startsWith('COMPANY_') || code.includes('COMPANY_DISCOVERY')) && !atsFailure;
  if (category === 'ats') return kind.includes('ATS') || code.includes('ATS_DETECTION') || atsFailure;
  if (category === 'browser') return kind.includes('BROWSER') || kind === 'MANUAL_AUTH' || kind === 'APPLICATION_DRY_RUN'
    || code.includes('BROWSER_');
  if (category === 'ai') return kind.startsWith('AI_') || code.includes('AI_PROVIDER') || code.includes('AI_EVALUATION');
  if (category === 'document') return kind === 'PREPARE' || kind.includes('DOCUMENT') || kind.includes('RESUME_EXTRACT')
    || code.includes('DOCUMENT_');
  return kind.startsWith('APPLY_') || code.includes('SUBMISSION_');
}

function OperationFailureRow({operation, deadLetter, deadLettersLoaded, busy, onRetry, onDismiss, onOpenJob, onOpenApplication}: {
  operation: DiagnosticOperation;
  deadLetter?: DiagnosticOperation;
  deadLettersLoaded: boolean;
  busy: boolean;
  onRetry: (operation: DiagnosticOperation) => void;
  onDismiss: (operation: DiagnosticOperation) => void;
  onOpenJob: (jobId: string) => void;
  onOpenApplication: (applicationId: string) => void;
}) {
  const rawError = operation.error || operation.error_category;
  const code = codeLabel(rawError);
  const attempts = operation.attempt_count || 0;
  const jobId = operation.params?.job_id;
  const applicationId = operation.kind === 'APPLY_MOCK' ? operation.entity_id : null;
  const canRetry = !!(deadLetter && deadLettersLoaded && deadLetter.retryable === true);
  const canDismiss = !!(deadLetter && deadLettersLoaded);
  const hasActions = (typeof jobId === 'string' && jobId.length > 0) || !!applicationId || canRetry || canDismiss;

  return <RecordRow className="diagnostics-failure-row" aria-label={`${operation.kind} failure`}>
    <RecordCell className="diagnostics-cell-primary" data-label="Operation">
      <div className="diagnostics-row-title">
        <strong>{operation.kind.replaceAll('_', ' ')}</strong>
        <StatusChip variant="degraded" icon="warning">{formatStateLabel(operation.state)}</StatusChip>
      </div>
    </RecordCell>
    <RecordCell className="diagnostics-cell-code" data-label="Code and attempts">
      <div className="diagnostics-code-meta">
        {isSafeCode(rawError) ? <code className="diagnostics-code">{code}</code> : <span>{code}</span>}
        <span className="muted num">{attempts} attempt{attempts === 1 ? '' : 's'}</span>
      </div>
    </RecordCell>
    <RecordCell className="diagnostics-cell-details" data-label="Details">
      <details className="diagnostics-details">
        <summary>Inspect failure</summary>
        <dl>
          <dt>Status</dt><dd>{operation.state}</dd>
          <dt>Operation</dt><dd><code>{operation.id.slice(0, 16)}</code></dd>
          {operation.updated_at && <><dt>Last updated</dt><dd><time dateTime={operation.updated_at}>{formatTimestamp(operation.updated_at)}</time></dd></>}
          {deadLetter?.retry_blocked_reason && <><dt>Retry unavailable</dt><dd>{codeLabel(deadLetter.retry_blocked_reason)}</dd></>}
        </dl>
      </details>
    </RecordCell>
    <RecordCell className="diagnostics-cell-actions" data-label="Actions">
      {hasActions ? <div className="diagnostics-row-actions">
        {typeof jobId === 'string' && jobId.length > 0 && (
          <Button size="small" variant="secondary" disabled={busy} onClick={() => onOpenJob(jobId)}>Open Job</Button>
        )}
        {applicationId && (
          <Button size="small" variant="secondary" disabled={busy} onClick={() => onOpenApplication(applicationId)}>Open Application</Button>
        )}
        {canRetry && (
          <Button size="small" variant="primary" disabled={busy} aria-label={`Retry ${operation.kind} operation`} onClick={() => onRetry(deadLetter!)}>Retry</Button>
        )}
        {canDismiss && (
          <Button size="small" variant="quiet" disabled={busy} aria-label={`Dismiss ${operation.kind} operation`} onClick={() => onDismiss(deadLetter!)}>Dismiss</Button>
        )}
      </div> : <span className="muted diagnostics-muted-meta">Review in workflow</span>}
    </RecordCell>
  </RecordRow>;
}

export function ErrorManagementDiagnostics(props: Props) {
  const {profileId, busy, loading, loadError, operationMode, operations, deadLetters,
    deadLettersLoaded = true, sources, discoveryRequests, discoveryActivity,
    onRetryOperation, onDismissOperation, onReviewDiscovery, onDismissDiscovery,
    onOpenJob, onOpenApplication, onOpenSources, onRefresh} = props;
  const topbarCleanup = useRef<(() => void) | null>(null);
  const attachRoot = useCallback((node: HTMLDivElement | null) => {
    topbarCleanup.current?.();
    topbarCleanup.current = null;
    if (!node || typeof window === 'undefined') return;
    const topbar = document.querySelector<HTMLElement>('.app-topbar');
    if (!topbar) return;
    const syncTopbarOffset = () => {
      const position = window.getComputedStyle(topbar).position;
      if (position !== 'sticky' && position !== 'fixed') {
        node.style.removeProperty('--diagnostics-topbar-offset');
        return;
      }
      const height = Math.ceil(topbar.getBoundingClientRect().height);
      if (height > 0) node.style.setProperty('--diagnostics-topbar-offset', `${height}px`);
    };
    syncTopbarOffset();
    const observer = typeof ResizeObserver === 'function' ? new ResizeObserver(syncTopbarOffset) : null;
    observer?.observe(topbar);
    window.addEventListener('resize', syncTopbarOffset);
    topbarCleanup.current = () => {
      observer?.disconnect();
      window.removeEventListener('resize', syncTopbarOffset);
    };
  }, []);
  const failedOperations = operations.filter(isFailed);
  const deadLetterById = new Map(deadLetters.map(operation => [operation.id, operation]));
  const failedSources = sources.filter(source => source.health_status === 'FAILED' || !!source.last_error);
  const failedRequests = discoveryRequests.filter(request => ['FAILED', 'BLOCKED'].includes(request.status));
  const failedATSActivity = discoveryActivity.filter(row => row.details?.error
    && ATS_FAILURE_MESSAGES.has(row.details.error)
    && FAILURE_STATES.has(row.details.attemptState || ''));

  const categories: Category[] = [
    {key: 'source', name: 'Source failures', description: 'Collection and configured source health.', profileScoped: false, operations: failedOperations.filter(operation => isCategory(operation, 'source'))},
    {key: 'company', name: 'Company discovery failures', description: 'Company identity and public feed discovery attempts.', profileScoped: false, operations: failedOperations.filter(operation => isCategory(operation, 'company'))},
    {key: 'ats', name: 'ATS detection failures', description: 'Careers system detection errors recorded during company discovery.', profileScoped: false, operations: failedOperations.filter(operation => isCategory(operation, 'ats'))},
    {key: 'browser', name: 'Browser failures', description: 'Browser and application workflow failures.', profileScoped: true, operations: failedOperations.filter(operation => isCategory(operation, 'browser'))},
    {key: 'ai', name: 'AI errors', description: 'Profile-scoped AI evaluation failures.', profileScoped: true, operations: failedOperations.filter(operation => isCategory(operation, 'ai'))},
    {key: 'document', name: 'Document failures', description: 'Document preparation and resume extraction failures.', profileScoped: true, operations: failedOperations.filter(operation => isCategory(operation, 'document'))},
    {key: 'submission', name: 'Submission failures', description: 'Recorded local application workflow failures. External employer submission remains disabled.', profileScoped: true, operations: failedOperations.filter(operation => isCategory(operation, 'submission'))},
  ];

  const categoryEntries = categories.map(category => {
    const relatedSources = category.key === 'source' ? failedSources : [];
    const relatedRequests = category.key === 'company' ? failedRequests : [];
    const relatedATS = category.key === 'ats' ? failedATSActivity : [];
    const count = category.operations.length + relatedSources.length + relatedRequests.length + relatedATS.length;
    return {category, relatedSources, relatedRequests, relatedATS, count};
  });

  const failingEntries = categoryEntries.filter(entry => entry.count > 0);
  const healthyEntries = categoryEntries.filter(entry => entry.count === 0);
  const totalFailures = categoryEntries.reduce((sum, entry) => sum + entry.count, 0);
  const retryableCount = deadLettersLoaded
    ? failedOperations.filter(operation => deadLetterById.get(operation.id)?.retryable === true).length
    : 0;
  const monitoredEntries = categoryEntries.filter(entry =>
    entry.category.key !== 'ats'
    && (profileId || !entry.category.profileScoped),
  );
  const monitoredWorkflows = monitoredEntries.length;
  const clearMonitoredCount = monitoredEntries.filter(entry => entry.count === 0).length;
  const summaryPlaceholder = loading ? 'Loading…' : loadError ? 'Unavailable' : null;
  const activeFailuresUrgent = !summaryPlaceholder && totalFailures > 0;
  const healthyWorkflowTable = (
    <div className="diagnostics-summary-table">
      <RecordTable label="Diagnostic workflow status">
        <RecordHeader columns={['Workflow', 'Count', 'Status', 'Notes']} />
        {healthyEntries.map(({category}) => {
          const isAts = category.key === 'ats';
          const needsProfile = !profileId && category.profileScoped;
          const statusVariant = isAts || needsProfile ? 'attribute' : 'current';
          const statusLabel = isAts ? 'Not retained' : needsProfile ? 'Profile required' : 'Clear';
          const note = isAts
            ? 'The current API does not retain standalone ATS detection failures.'
            : needsProfile
              ? 'Select a profile to view saved operation failures.'
              : 'No recorded failures.';
          return <RecordRow key={category.key} className="diagnostics-summary-row" aria-label={category.name}>
            <RecordCell className="diagnostics-cell-primary" data-label="Workflow">
              <div className="diagnostics-row-copy">
                <strong>{category.name}</strong>
                <span className="muted">{category.description}</span>
              </div>
            </RecordCell>
            <RecordCell className="diagnostics-cell-count" data-label="Count">
              <span className="num">0</span>
            </RecordCell>
            <RecordCell className="diagnostics-cell-status" data-label="Status">
              <StatusChip variant={statusVariant} icon={statusVariant === 'current' ? 'check' : undefined}>
                {statusLabel}
              </StatusChip>
            </RecordCell>
            <RecordCell className="diagnostics-cell-notes" data-label="Notes">
              <span className="muted">{note}</span>
            </RecordCell>
          </RecordRow>;
        })}
      </RecordTable>
    </div>
  );

  return <div id="diagnostics" ref={attachRoot} className="diagnostics-view" aria-label="Diagnostics page">
    <PageHeader
      headingLevel={2}
      title="Error management"
      description="Review saved failures by workflow. Retry is available only for operations the server marked retryable. Dismiss keeps the operation history."
      action={<div className="diagnostics-header-actions">
        <Button variant="quiet" disabled={busy} onClick={onOpenSources}>Open Sources</Button>
        <Button variant="secondary" disabled={busy} onClick={onRefresh}>Refresh diagnostics</Button>
      </div>}
    />

    <dl className="diagnostics-scope-strip" aria-label="Diagnostics summary">
      <div className={`diagnostics-summary-stat${activeFailuresUrgent ? ' is-urgent' : ''}`}>
        <dt>Active failures</dt>
        <dd className={`num diagnostics-summary-value${activeFailuresUrgent ? ' is-degraded' : ''}`}>
          {summaryPlaceholder ?? totalFailures}
        </dd>
      </div>
      <div className="diagnostics-summary-stat">
        <dt>Retry available</dt>
        <dd className="num diagnostics-summary-value">
          {summaryPlaceholder ?? (profileId && !deadLettersLoaded ? 'Checking…' : retryableCount)}
        </dd>
      </div>
      <div className="diagnostics-summary-stat">
        <dt>Monitored workflows clear</dt>
        <dd className="num diagnostics-summary-value">{summaryPlaceholder ?? `${clearMonitoredCount} of ${monitoredWorkflows}`}</dd>
      </div>
      <div className="diagnostics-summary-stat">
        <dt>Profile scope</dt>
        <dd className="diagnostics-summary-value">{summaryPlaceholder ?? (profileId ? 'Selected' : 'None selected')}</dd>
      </div>
    </dl>

    {operationMode === 'PERSONAL' && (
      <div className="diagnostics-callout">
        <SafetyCallout>
          Company rediscovery requires review of the exact HTTPS website. Diagnostics never submits an application.
        </SafetyCallout>
      </div>
    )}

    {loadError && (
      <div className="diagnostics-callout">
        <ErrorState
          title="Diagnostic records incomplete"
          problem="Some diagnostic records could not be loaded."
          recovery="Refresh diagnostics to try again and review the available records below."
          action={<Button variant="secondary" disabled={busy} onClick={onRefresh}>Refresh diagnostics</Button>}
        />
      </div>
    )}

    {loading && (
      <div className="diagnostics-loading" role="status" aria-live="polite">
        <p className="muted">Loading diagnostics…</p>
        <SkeletonRows count={3} />
      </div>
    )}

    {profileId && !deadLettersLoaded && (
      <p className="diagnostics-status-note muted" role="status">Loading retry and dismiss availability…</p>
    )}

    {failingEntries.length > 0 && (
      <LedgerSection
        title="Needs attention"
        description="Workflows with saved recent failures or blocked attempts."
      >
        <div className="diagnostics-categories">
          {failingEntries.map(({category, relatedSources, relatedRequests, relatedATS, count}) => (
            <section className="diagnostics-category" key={category.key} aria-label={category.name}>
              <div className="diagnostics-category-head">
                <div>
                  <h3>{category.name}</h3>
                  <p className="muted">{category.description}</p>
                </div>
                <StatusChip variant="degraded" icon="warning">
                  {count} {count === 1 ? 'failure' : 'failures'}
                </StatusChip>
              </div>

              {category.operations.length > 0 && (
                <div className="diagnostics-operations-table">
                  <RecordTable label={`${category.name} operations`}>
                    <RecordHeader columns={['Operation', 'Code and attempts', 'Details', 'Actions']} />
                    {category.operations.map(operation => (
                      <OperationFailureRow
                        key={operation.id}
                        operation={operation}
                        deadLetter={deadLetterById.get(operation.id)}
                        deadLettersLoaded={deadLettersLoaded}
                        busy={busy}
                        onRetry={onRetryOperation}
                        onDismiss={onDismissOperation}
                        onOpenJob={onOpenJob}
                        onOpenApplication={onOpenApplication}
                      />
                    ))}
                  </RecordTable>
                </div>
              )}

              {relatedSources.length > 0 && (
                <div className="diagnostics-sources-table">
                  <RecordTable label="Failed sources">
                    <RecordHeader columns={['Source', 'Status', 'Error', 'Details']} />
                    {relatedSources.map(source => (
                      <RecordRow key={source.id} className="diagnostics-failure-row">
                        <RecordCell className="diagnostics-cell-primary" data-label="Source">
                          <div className="diagnostics-source-title">
                            <strong>{source.name}</strong>
                            <span className="muted">{source.provider}</span>
                          </div>
                        </RecordCell>
                        <RecordCell className="diagnostics-cell-status" data-label="Status">
                          <StatusChip variant="degraded" icon="warning">{formatStateLabel(source.health_status)}</StatusChip>
                        </RecordCell>
                        <RecordCell className="diagnostics-cell-code" data-label="Error">
                          {isSafeCode(source.last_error)
                            ? <code className="diagnostics-code">{codeLabel(source.last_error)}</code>
                            : <span>{codeLabel(source.last_error)}</span>}
                        </RecordCell>
                        <RecordCell className="diagnostics-cell-details" data-label="Details">
                          <details className="diagnostics-details">
                            <summary>Inspect source</summary>
                            <dl>
                              <dt>Source</dt><dd><code>{source.id.slice(0, 16)}</code></dd>
                              <dt>Enabled</dt><dd>{source.enabled ? 'Yes' : 'No'}</dd>
                            </dl>
                          </details>
                        </RecordCell>
                      </RecordRow>
                    ))}
                  </RecordTable>
                </div>
              )}

              {relatedRequests.length > 0 && operationMode === 'PERSONAL' && (
                <div className="diagnostics-embedded-requests">
                  <CompanyDiscoveryRequests
                    rows={relatedRequests}
                    busy={busy}
                    onReview={onReviewDiscovery}
                    onDismiss={onDismissDiscovery}
                  />
                </div>
              )}

              {relatedRequests.length > 0 && operationMode !== 'PERSONAL' && (
                <p className="diagnostics-note muted">Company rediscovery review is available in a personal workspace.</p>
              )}

              {relatedATS.length > 0 && (
                <div className="diagnostics-ats-table">
                  <RecordTable label="ATS detection activity failures">
                    <RecordHeader columns={['Company', 'Message']} />
                    {relatedATS.map(row => (
                      <RecordRow key={row.id} className="diagnostics-failure-row">
                        <RecordCell className="diagnostics-cell-primary" data-label="Company">
                          <strong>{row.details?.company || 'Company discovery'}</strong>
                        </RecordCell>
                        <RecordCell className="diagnostics-cell-notes" data-label="Message">
                          <span>{row.details?.error}</span>
                        </RecordCell>
                      </RecordRow>
                    ))}
                  </RecordTable>
                </div>
              )}
            </section>
          ))}
        </div>
      </LedgerSection>
    )}

    {!loading && !loadError && healthyEntries.length > 0 && (
      <LedgerSection
        title={failingEntries.length > 0 ? 'Other workflows' : 'Workflow health'}
        description={failingEntries.length > 0
          ? 'Workflows with no recorded recent failures.'
          : 'Recent failure status across all seven diagnostic workflows.'}
      >
        {failingEntries.length > 0
          ? <details className="diagnostics-disclosure diagnostics-health-disclosure">
              <summary>Show {healthyEntries.length} clear {healthyEntries.length === 1 ? 'workflow' : 'workflows'}</summary>
              {healthyWorkflowTable}
            </details>
          : healthyWorkflowTable}
      </LedgerSection>
    )}

    <details className="diagnostics-disclosure diagnostics-retention-disclosure">
      <summary>Record limits and retention</summary>
      <p className="diagnostics-retention-note muted">
        Operation, company request, and discovery activity lists are bounded to recent records. Older retained failures remain available in Activity and their source workflows.
      </p>
    </details>
  </div>;
}
