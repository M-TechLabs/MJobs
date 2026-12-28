import React from 'react';
import type {DiagnosticRequest} from './browser-diagnostic-action';
import {BrowserDiagnosticAction} from './browser-diagnostic-action';
import {EmptyState, ErrorState, SkeletonRows, StatusChip} from './ui/components';

/** Safe projection of the proposed GET /operations response. Raw params and provider payloads are intentionally absent. */
export type OperationProgressRecord = {
  operation_id: string;
  operation_type: string;
  entity_id: string;
  job_id?: string;
  job_label?: string;
  state: string;
  current_step?: string | null;
  progress?: number | null;
  started_at?: string | null;
  updated_at?: string | null;
  completed_at?: string | null;
  next_attempt_at?: string | null;
  retry_count?: number | null;
  recovery_summary?: string | null;
  error_category?: string | null;
  preparation_priority?: { tier: number; effective_tier: number; queue_priority: string;
    enqueued_at: string; aging_interval_seconds: number; basis: string;
    timestamp_source?: string; timestamp_kind?: string; timestamp_state?: string } | null;
  collection_budget?: {
    stop_reason: string;
    budget_consumed_ms: number;
    max_pages: number;
    pages_consumed: number;
    collection_result: { code: string; observed_count: number | null; tail_matches: boolean | null } | null;
  };
  browser_diagnostic_available?: boolean;
};

export type OperationProgressProps = {
  operations: OperationProgressRecord[];
  /** Profile-scoped job labels supplied by the current workspace readback. */
  jobLabels?: Readonly<Record<string, string>>;
  loading?: boolean;
  error?: unknown;
  recovered?: boolean;
};

const OPERATION_TYPES: Record<string, string> = {
  AI_EVALUATE: 'AI evaluation',
  AI_EVALUATE_QUEUED: 'AI evaluation',
  APPLY_MOCK: 'Mock application',
  APPLICATION_DRY_RUN: 'Application dry run',
  APPLICATION_FORM_REVIEW: 'Application form review',
  BACKUP: 'Backup',
  BROWSER_COLLECTION_DIAGNOSTIC: 'Browser collection diagnostic',
  COMPANY_DISCOVER: 'Company discovery',
  COMPANY_SOURCE_REFRESH: 'Company source refresh',
  DEDUPE_JOB: 'Duplicate grouping',
  DISCOVER_COMPANY: 'Company discovery',
  DISCOVER: 'Discovery',
  DOCUMENT_GENERATE: 'Document generation',
  DOCUMENT_GENERATION: 'Document generation',
  ENUMERATE_COMPANY: 'Employer openings',
  GENERATE_COVER_LETTER: 'Cover letter generation',
  GENERATE_RESUME: 'Resume generation',
  MANUAL_AUTH: 'Manual sign-in',
  PARSE_JOB: 'Job parsing',
  PREPARE: 'Document preparation',
  PREPARE_APPLICATION: 'Application preparation',
  RESTORE: 'Restore',
  RESUME_EXTRACT: 'Resume extraction',
  RESUME_EXTRACT_QUEUED: 'Resume extraction',
  SCORE_JOB: 'Job scoring',
  SEARCH_SOURCE: 'Source search',
  SUBMIT_APPLICATION: 'Application submission',
  UPLOADED_RESUME_COMPARE: 'Resume comparison',
  UPLOADED_RESUME_COMPARE_QUEUED: 'Resume comparison',
  VALIDATE_COMPANY_SOURCE: 'Company source validation',
};

const STATES: Record<string, { label: string; tone: 'normal' | 'success' | 'attention' }> = {
  BLOCKED: { label: 'Blocked', tone: 'attention' },
  CANCELLED: { label: 'Cancelled', tone: 'normal' },
  COMPLETED: { label: 'Completed', tone: 'success' },
  DEAD_LETTERED: { label: 'Needs attention', tone: 'attention' },
  DISCARDED: { label: 'Discarded', tone: 'normal' },
  FAILED: { label: 'Failed', tone: 'attention' },
  QUEUED: { label: 'Queued', tone: 'normal' },
  RECOVERED: { label: 'Recovered', tone: 'success' },
  RUNNING: { label: 'In progress', tone: 'normal' },
};

const RECOVERY_SUMMARIES: Record<string, string> = {
  RESUME: 'Recovery requests continuation from saved progress.',
  RETRY: 'A retry is planned.',
  RECONCILE: 'Outcome reconciliation is required before continuing.',
  MANUAL_REVIEW: 'Manual review is required before continuing.',
  MANUAL_ACTION_REQUIRED: 'Manual recovery is required.',
  NONE: 'No recovery action is available.',
  RESUMED_AFTER_RESTART: 'The operation resumed after an interruption.',
  RETRY_BLOCKED: 'Retry is blocked pending review.',
  SAFE_TO_RETRY: 'A safe retry is available.',
};

const ERROR_SUMMARIES: Record<string, string> = {
  NETWORK_ERROR: 'The network connection failed.',
  RATE_LIMITED: 'The source rate limit was reached.',
  SOURCE_CHANGED: 'The source changed.',
  SOURCE_BLOCKED: 'The source blocked the request.',
  AUTH_REQUIRED: 'Sign-in is required.',
  CAPTCHA_REQUIRED: 'A CAPTCHA requires your attention.',
  ATS_UNSUPPORTED: 'The application system is not supported.',
  FORM_CHANGED: 'The application form changed.',
  FIELD_UNKNOWN: 'An application field needs review.',
  UPLOAD_FAILED: 'A document upload failed.',
  VALIDATION_FAILED: 'Validation failed.',
  JOB_CLOSED: 'The job is closed.',
  SUBMISSION_UNCONFIRMED: 'Submission could not be confirmed.',
  AI_ERROR: 'The AI operation failed.',
  DOCUMENT_ERROR: 'Document preparation failed.',
};

const SAFE_STEPS: Record<string, string> = {
  COMPLETED: 'Completed',
  DETECT_FORM: 'Detecting application form',
  EVALUATING_CANDIDATES: 'Evaluating candidates',
  FETCHING_POSTINGS: 'Fetching postings',
  FETCH_SOURCE: 'Fetching source',
  FILL_CONTACT: 'Filling contact details',
  FINALIZING: 'Finalizing',
  MANUAL_AUTH_NAVIGATE: 'Opening sign-in page',
  MANUAL_AUTH_WAIT: 'Waiting for sign-in',
  NAVIGATE: 'Opening page',
  NORMALIZING: 'Normalizing results',
  PAUSED: 'Paused',
  PERSISTING: 'Saving results',
  PREPARING: 'Preparing',
  QUEUED: 'Queued',
  RECOVERING: 'Recovering',
  RENDERING: 'Rendering',
  RETRYING: 'Retrying',
  RETRY_WAIT: 'Waiting to retry',
  RUNNING: 'In progress',
  UPLOAD_RESUME: 'Uploading resume',
  UPLOAD_SUPPORTING_DOCUMENTS: 'Uploading supporting documents',
  VALIDATE: 'Validating',
  VALIDATING: 'Validating',
  WAITING_FOR_CAPACITY: 'Waiting for capacity',
  CONNECT_SOURCE: 'Connecting to source',
};

const COLLECTION_STOPS: Record<string, string> = {
  SUCCESS_ARTIFACT_VERIFIED: 'Collection finished with validated results',
  OUTPUT_EMPTY: 'Collection stopped because the source returned no postings',
  COMPLETED: 'Collection finished',
  COUNT_MISMATCH: 'Collection stopped because the result count differed',
  COUNT_UNKNOWN: 'Collection stopped because the result count was unknown',
  TAIL_MISMATCH: 'Collection stopped because the final result did not match',
  STRUCTURE_INVALID: 'Collection stopped because results did not meet the required structure',
  SOURCE_CHANGED: 'Collection stopped because the source changed',
  PAGE_BUDGET_EXHAUSTED: 'Collection stopped at its page limit',
  OPERATION_TIMEOUT: 'Collection stopped when its time limit was reached',
  OPERATION_CONTROL_UNAVAILABLE: 'Collection stopped because operation control was unavailable',
  CANCEL_REQUESTED: 'Collection was cancelled',
  NETWORK_ERROR: 'The browser or source connection failed',
  SOURCE_UNAVAILABLE: 'The source was unavailable',
  SOURCE_PAYLOAD_INVALID: 'The source response could not be validated',
  SOURCE_PAYLOAD_LIMIT: 'The source response exceeded its size limit',
  PAGE_BUDGET_REQUIRED: 'Browser collection needs a page limit',
  COLLECTION_CONTRACT_REQUIRED: 'Collection validation settings are required',
  SOURCE_BLOCKED: 'Collection blocked a disallowed request',
  SOURCE_ROUTE_IDENTITY_CONFLICT: 'Collection found conflicting posting routes',
  SOURCE_DISABLED: 'Collection stopped because the source is disabled',
  SOURCE_BACKOFF: 'Collection stopped while the source is backing off',
  SOURCE_COOLDOWN: 'Collection stopped during source cooldown',
  SOURCE_NO_VALID_JOBS: 'Collection stopped because no valid postings were returned',
  SOURCE_INVALID_JOB: 'Collection stopped because a posting was invalid',
  SOURCE_DUPLICATE_JOB_ID: 'Collection stopped because posting identities conflicted',
  COMPANY_SOURCE_DISABLED: 'Collection stopped because the company source is disabled',
  COMPANY_ATS_JOB_TENANT_MISMATCH: 'Collection stopped because the employer account did not match',
  COMPANY_ATS_BINDING_REVIEW_REQUIRED: 'Collection stopped for source binding review',
  SOURCE_COMPANY_IDENTITY_REVIEW_REQUIRED: 'Collection stopped for company identity review',
  SOURCE_COMPANY_IDENTITY_CONFLICT: 'Collection stopped because company identities conflicted',
  CANCELLED: 'Collection was cancelled',
  FAILED: 'Collection failed',
  BLOCKED: 'Collection was blocked for review',
};
const TERMINAL_COLLECTION_STATES = new Set([
  'COMPLETED', 'FAILED', 'BLOCKED', 'CANCELLED', 'DEAD_LETTERED', 'DISCARDED',
]);

function collectionBudget(value: unknown): OperationProgressRecord['collection_budget'] | null {
  if (!value || typeof value !== 'object') return null;
  const budget = value as Record<string, unknown>;
  if (!Object.prototype.hasOwnProperty.call(COLLECTION_STOPS, String(budget.stop_reason))) return null;
  const safeInt = (input: unknown, max: number) => Number.isSafeInteger(input)
    && typeof input === 'number' && input >= 0 && input <= max;
  const maxPages = budget.max_pages;
  if (!safeInt(budget.budget_consumed_ms, 660_000)
    || !safeInt(maxPages, 100) || (maxPages as number) < 1
    || !safeInt(budget.pages_consumed, maxPages as number)) return null;
  if (budget.collection_result === null) {
    return {
      stop_reason: String(budget.stop_reason), budget_consumed_ms: budget.budget_consumed_ms as number,
      max_pages: budget.max_pages as number, pages_consumed: budget.pages_consumed as number,
      collection_result: null,
    };
  }
  if (!budget.collection_result || typeof budget.collection_result !== 'object') return null;
  const result = budget.collection_result as Record<string, unknown>;
  const codes = ['OUTPUT_VALID', 'OUTPUT_EMPTY', 'COUNT_MISMATCH', 'COUNT_UNKNOWN', 'TAIL_MISMATCH', 'STRUCTURE_INVALID'];
  if (typeof result.code !== 'string' || !codes.includes(result.code)) return null;
  const nullableCount = result.observed_count === null
    && ['COUNT_UNKNOWN', 'STRUCTURE_INVALID'].includes(result.code);
  if ((!nullableCount && !safeInt(result.observed_count, 100_000))
    || (result.tail_matches !== null && typeof result.tail_matches !== 'boolean')
    || (result.code === 'TAIL_MISMATCH' && result.tail_matches !== false)
    || (result.code === 'OUTPUT_VALID' && result.tail_matches === false)
    || (['COUNT_MISMATCH', 'COUNT_UNKNOWN', 'STRUCTURE_INVALID', 'OUTPUT_EMPTY'].includes(result.code)
      && result.tail_matches !== null)
    || (result.code === 'COUNT_UNKNOWN' && result.observed_count !== null)
    || (result.code === 'OUTPUT_EMPTY' && result.observed_count !== 0)) return null;
  return {
    stop_reason: String(budget.stop_reason), budget_consumed_ms: budget.budget_consumed_ms as number,
    max_pages: budget.max_pages as number, pages_consumed: budget.pages_consumed as number,
    collection_result: { code: result.code, observed_count: nullableCount ? null : result.observed_count as number,
      tail_matches: result.tail_matches as boolean | null },
  };
}

function code(value: unknown): string | null {
  return typeof value === 'string' && /^[A-Z][A-Z0-9_]{0,63}$/.test(value) ? value : null;
}

export function operationTypeLabel(value: unknown): string {
  const safeCode = code(value);
  return safeCode ? OPERATION_TYPES[safeCode] || 'Background operation' : 'Background operation';
}

export function operationStepLabel(value: unknown): string {
  const safeCode = code(value);
  return safeCode ? SAFE_STEPS[safeCode] || 'Progress step unavailable' : 'Progress step unavailable';
}

function entityLabel(value: unknown): string {
  if (typeof value !== 'string') return 'Unavailable';
  const normalized = value.trim();
  const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
  const namedId = /^(profile|application|search-profile|resume|source|company|job)-[A-Za-z0-9_-]{1,64}$/i;
  return uuid.test(normalized) || namedId.test(normalized) ? normalized : 'Unavailable';
}

function timestamp(label: string, value: unknown) {
  if (typeof value !== 'string' || !value.trim()) return null;
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return null;
  return <div><dt>{label}</dt><dd><time dateTime={date.toISOString()}>{date.toLocaleString()}</time></dd></div>;
}

function progressValue(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 100 ? Math.round(value) : null;
}

function recoverySummary(value: unknown): string | null {
  if (typeof value !== 'string' || !value) return null;
  // The public producer emits ACTION or ACTION: REASON_CODE. Validate the
  // entire bounded value; reasons are opaque and must never become UI copy.
  const match = value.length <= 130
    ? /^([A-Z][A-Z0-9_]{0,63})(?:: [A-Z][A-Z0-9_]{0,63})?$/.exec(value) : null;
  const action = match?.[0] === value ? match[1] : null;
  return (action && RECOVERY_SUMMARIES[action]) || 'Recovery details are available.';
}

function retryCount(value: unknown): number | null {
  return Number.isSafeInteger(value) && typeof value === 'number' && value >= 0 && value <= 1_000_000 ? value : null;
}

function preparationBasis(priority: NonNullable<OperationProgressRecord['preparation_priority']>): string {
  // Older snapshots reported POSTING_AGE unconditionally. Require the saved
  // provenance before describing their date evidence, and never render raw codes.
  if (priority.timestamp_state === 'FUTURE') {
    return 'The saved date was in the future when queued, so recency was unknown.';
  }
  if (priority.timestamp_state === 'INVALID') {
    return 'The saved date could not be validated when queued, so recency was unknown.';
  }
  if (priority.timestamp_state === 'KNOWN') {
    if (priority.timestamp_kind === 'POSTED'
      && (priority.timestamp_source === 'attributes.reported_posted_at' || priority.timestamp_source === 'job.posted_at')
      && priority.basis === 'APPROVED_SKILL_EVIDENCE_AND_POSTING_AGE') {
      return 'Approved skill evidence and reported posting age determined the initial order.';
    }
    if (priority.timestamp_kind === 'FIRST_SEEN' && priority.timestamp_source === 'attributes.first_seen_at'
      && priority.basis === 'APPROVED_SKILL_EVIDENCE_AND_FIRST_SEEN_RECENCY') {
      return 'Approved skill evidence and first-seen recency determined the initial order. The publication date was unknown when queued.';
    }
    if (priority.timestamp_kind === 'CREATED' && priority.timestamp_source === 'job.created_at'
      && priority.basis === 'APPROVED_SKILL_EVIDENCE_AND_RECORD_CREATION_RECENCY') {
      return 'Approved skill evidence and local record age determined the initial order. The publication date was unknown when queued.';
    }
  }
  return 'Date evidence for the initial order is unknown.';
}

function OperationCard({ operation, jobLabels, profileId, diagnosticRequest }: { operation: OperationProgressRecord; jobLabels?: Readonly<Record<string, string>>; profileId?: string; diagnosticRequest?:DiagnosticRequest }) {
  const priority = operation.operation_type === 'PREPARE' ? operation.preparation_priority : null;
  const priorityLabels = ['Highest', 'High', 'Normal', 'Deferred', 'Low', 'Unknown evidence'];
  const priorityValid = priority && Number.isInteger(priority.tier) && priority.tier >= 0 && priority.tier <= 5
    && Number.isInteger(priority.effective_tier) && priority.effective_tier >= 0 && priority.effective_tier <= 5;
  const stateCode = code(operation.state);
  const state = (stateCode && STATES[stateCode]) || { label: 'Status unavailable', tone: 'normal' as const };
  const percent = progressValue(operation.progress);
  const retries = retryCount(operation.retry_count);
  const summary = recoverySummary(operation.recovery_summary);
  const budget = operation.operation_type === 'DISCOVER' && stateCode !== null
    && TERMINAL_COLLECTION_STATES.has(stateCode)
    ? collectionBudget(operation.collection_budget) : null;
  const needsAttention = state.tone === 'attention';
  const category = operation.error_category;
  const errorSummary = typeof category === 'string' && Object.hasOwn(ERROR_SUMMARIES, category)
    ? ERROR_SUMMARIES[category] : null;
  const discarded = stateCode === 'DISCARDED';

  return <article className="activity-operation-card" aria-label={`${operationTypeLabel(operation.operation_type)} operation`}>
    <div className="activity-operation-card-head">
      <div>
        <h3>{operationTypeLabel(operation.operation_type)}</h3>
        <p>Entity: <code>{operation.operation_type === 'PREPARE'
          ? (operation.job_id && (operation.job_label || jobLabels?.[operation.job_id])) || 'Unavailable'
          : entityLabel(operation.entity_id)}</code></p>
      </div>
      <span aria-label={`Operation status: ${state.label}`}>
        <StatusChip variant={state.tone === 'attention' ? 'degraded' : state.tone === 'success' ? 'current' : 'attribute'}
          icon={state.tone === 'attention' ? 'warning' : state.tone === 'success' ? 'check' : undefined}>
          {state.label}
        </StatusChip>
      </span>
    </div>

    {needsAttention && <p role="alert" className="error-text">This operation needs attention. Review the recovery summary before taking action.</p>}
    {(needsAttention || discarded) && errorSummary && <p><strong>Reason:</strong> {errorSummary}</p>}
    {discarded && <p role="status">This operation was discarded. Its saved failure record remains available.</p>}
    {stateCode === 'RECOVERED' && <p role="status">The saved operation state was recovered.</p>}

    <p>Current step: <strong>{operationStepLabel(operation.current_step)}</strong></p>
    {percent === null
      ? <p aria-label="Progress not reported">Progress not reported</p>
      : <div>
        <label>Progress: {percent}% <progress max={100} value={percent}>{percent}%</progress></label>
      </div>}

    <dl>
      {timestamp('Started', operation.started_at)}
      {timestamp('Last updated', operation.updated_at)}
      {timestamp('Completed', operation.completed_at)}
      {stateCode === 'QUEUED' && timestamp('Next retry', operation.next_attempt_at)}
      <div><dt>Retry attempts</dt><dd>{retries === null ? 'Not reported' : retries}</dd></div>
    </dl>
    {priorityValid && <div>
      <p><strong>Preparation priority:</strong> {priorityLabels[priority.tier]}</p>
      <p>{preparationBasis(priority)}</p>
      <p>This priority sets the internal processing order for document preparation.</p>
      {operation.state === 'QUEUED' && <p>{priority.effective_tier < priority.tier ? 'Promoted while waiting. ' : ''}
        Waiting work moves up one tier each hour. Running work is not interrupted.</p>}
    </div>}
    {summary && !discarded && <p><strong>Recovery:</strong> {summary}</p>}
    {budget && <section className="activity-operation-budget" aria-label="Collection budget summary">
      <p><strong>{COLLECTION_STOPS[budget.stop_reason]}</strong></p>
      <p>Pages collected: {budget.pages_consumed} of {budget.max_pages}</p>
      <p>Collection and finalization time: {budget.budget_consumed_ms} ms</p>
      {budget.collection_result?.observed_count !== null && budget.collection_result
        && <p>Observed results: {budget.collection_result.observed_count}</p>}
    </section>}
    {operation.browser_diagnostic_available === true && profileId
      && operation.operation_type === 'DISCOVER' && <BrowserDiagnosticAction profileId={profileId} parentOperationId={operation.operation_id} request={diagnosticRequest} />}
  </article>;
}

export function OperationProgress({ operations, jobLabels, loading = false, error, recovered = false, profileId, diagnosticRequest, headerAction }: OperationProgressProps & {profileId?:string;diagnosticRequest?:DiagnosticRequest;headerAction?:React.ReactNode}) {
  return <div className="activity-ops-inner" aria-labelledby="operation-progress-title">
    <div className="activity-section-head">
      <div>
        <h2 id="operation-progress-title">Background operations</h2>
        <p>Progress is saved independently of the page request.</p>
      </div>
      {headerAction && <div className="activity-section-action">{headerAction}</div>}
    </div>
    {loading && <div role="status" aria-live="polite"><SkeletonRows count={2} /><p className="activity-section-note">Loading operations…</p></div>}
    {!loading && Boolean(error) && <ErrorState
      title="Operations unavailable"
      problem="Operations could not be loaded."
      recovery="Try refreshing this view to read saved progress."
    />}
    {!loading && !error && recovered && operations.length > 0 && <p role="status" className="activity-notice">Saved operations were recovered. Their latest recorded state is shown below.</p>}
    {!loading && !error && operations.length === 0 && <EmptyState title="No background operations" reason="No operations to show." />}
    {!loading && !error && operations.length > 0 && <div className="activity-ops-list" aria-label="Operation list">
      {operations.map(operation => <OperationCard key={operation.operation_id} operation={operation} jobLabels={jobLabels} profileId={profileId} diagnosticRequest={diagnosticRequest} />)}
    </div>}
  </div>;
}
