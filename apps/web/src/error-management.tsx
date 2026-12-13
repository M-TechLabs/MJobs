import React from 'react';
import { CompanyDiscoveryRequests, type DiscoveryRequest } from './company-discovery-requests';
import type { DiscoveryActivity } from './company-activity';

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

type Category = {
  name: string;
  description: string;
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
  onReviewDiscovery: (row: DiscoveryRequest, website: string, confirmCompanyIdentity: boolean) => Promise<void>;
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

function isFailed(operation: DiagnosticOperation): boolean {
  return FAILURE_STATES.has(operation.state) && !!(operation.error || operation.error_category);
}

function codeLabel(value: string | null | undefined): string {
  return value && value.length <= 80 && /^[A-Z][A-Z0-9_]*$/.test(value)
    ? value : 'Failure details are available in the related workflow.';
}

function isCategory(operation: DiagnosticOperation, category: string): boolean {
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

function OperationFailure({operation, deadLetter, deadLettersLoaded, busy, onRetry, onDismiss, onOpenJob, onOpenApplication}: {
  operation: DiagnosticOperation;
  deadLetter?: DiagnosticOperation;
  deadLettersLoaded: boolean;
  busy: boolean;
  onRetry: (operation: DiagnosticOperation) => void;
  onDismiss: (operation: DiagnosticOperation) => void;
  onOpenJob: (jobId: string) => void;
  onOpenApplication: (applicationId: string) => void;
}) {
  const code = codeLabel(operation.error || operation.error_category);
  const jobId = operation.params?.job_id;
  const applicationId = operation.kind === 'APPLY_MOCK' ? operation.entity_id : null;
  return <article className="operation" aria-label={`${operation.kind} failure`}>
    <div>
      <strong>{operation.kind.replaceAll('_', ' ')}</strong>
      <p>{code} · {operation.attempt_count || 0} attempt{operation.attempt_count === 1 ? '' : 's'}</p>
      <details>
        <summary>Inspect failure</summary>
        <dl>
          <dt>Status</dt><dd>{operation.state}</dd>
          <dt>Operation</dt><dd>{operation.id.slice(0, 16)}</dd>
          {operation.updated_at && <><dt>Last updated</dt><dd>{operation.updated_at}</dd></>}
          {deadLetter?.retry_blocked_reason && <><dt>Retry unavailable</dt><dd>{codeLabel(deadLetter.retry_blocked_reason)}</dd></>}
        </dl>
      </details>
    </div>
    <div className="toolbar">
      {typeof jobId === 'string' && jobId.length > 0 && <button type="button" disabled={busy} onClick={() => onOpenJob(jobId)}>Open Job</button>}
      {applicationId && <button type="button" disabled={busy} onClick={() => onOpenApplication(applicationId)}>Open Application</button>}
      {deadLetter && deadLettersLoaded && deadLetter.retryable === true && <button type="button" disabled={busy} aria-label={`Retry ${operation.kind} operation`} onClick={() => onRetry(deadLetter)}>Retry</button>}
      {deadLetter && deadLettersLoaded && <button type="button" className="quiet" disabled={busy} aria-label={`Dismiss ${operation.kind} operation`} onClick={() => onDismiss(deadLetter)}>Dismiss</button>}
    </div>
  </article>;
}

export function ErrorManagementDiagnostics(props: Props) {
  const {profileId, busy, loading, loadError, operationMode, operations, deadLetters,
    deadLettersLoaded = true, sources, discoveryRequests, discoveryActivity,
    onRetryOperation, onDismissOperation, onReviewDiscovery, onDismissDiscovery,
    onOpenJob, onOpenApplication, onOpenSources, onRefresh} = props;
  const failedOperations = operations.filter(isFailed);
  const deadLetterById = new Map(deadLetters.map(operation => [operation.id, operation]));
  const failedSources = sources.filter(source => source.health_status === 'FAILED' || !!source.last_error);
  const failedRequests = discoveryRequests.filter(request => ['FAILED', 'BLOCKED'].includes(request.status));
  const failedATSActivity = discoveryActivity.filter(row => row.details?.error
    && ATS_FAILURE_MESSAGES.has(row.details.error)
    && FAILURE_STATES.has(row.details.attemptState || ''));
  const categories: Category[] = [
    {name: 'Source failures', description: 'Collection and configured source health.', operations: failedOperations.filter(operation => isCategory(operation, 'source'))},
    {name: 'Company discovery failures', description: 'Company identity and public feed discovery attempts.', operations: failedOperations.filter(operation => isCategory(operation, 'company'))},
    {name: 'ATS detection failures', description: 'Careers system detection errors recorded during company discovery.', operations: failedOperations.filter(operation => isCategory(operation, 'ats'))},
    {name: 'Browser failures', description: 'Browser and application workflow failures.', operations: failedOperations.filter(operation => isCategory(operation, 'browser'))},
    {name: 'AI errors', description: 'Profile-scoped AI evaluation failures.', operations: failedOperations.filter(operation => isCategory(operation, 'ai'))},
    {name: 'Document failures', description: 'Document preparation and resume extraction failures.', operations: failedOperations.filter(operation => isCategory(operation, 'document'))},
    {name: 'Submission failures', description: 'Recorded local application workflow failures. External employer submission remains disabled.', operations: failedOperations.filter(operation => isCategory(operation, 'submission'))},
  ];

  return <div id="diagnostics" aria-label="Diagnostics page">
    <section className="panel">
      <h2>Error management</h2>
      <p>Review saved failures by workflow. Retry is available only for operations the server marked retryable. Dismiss keeps the operation history.</p>
      <p className="muted">Operation, company request, and discovery activity lists are bounded to recent records. Older retained failures remain available in Activity and their source workflows.</p>
      {operationMode === 'PERSONAL' && <p className="safety">Company rediscovery requires review of the exact HTTPS website. Diagnostics never submits an application.</p>}
      {loadError && <p role="alert">Some diagnostic records could not be loaded. Refresh activity and review the available records.</p>}
      {loading && <p role="status">Loading diagnostics…</p>}
      {!profileId && <p>Select a profile to view saved operation failures.</p>}
      {profileId && !deadLettersLoaded && <p role="status">Loading retry and dismiss availability…</p>}
      <div className="toolbar">
        <button type="button" className="quiet" disabled={busy} onClick={onOpenSources}>Open Sources</button>
        <button type="button" disabled={busy} onClick={onRefresh}>Refresh diagnostics</button>
      </div>
    </section>
    <div className="diagnostic-grid">
      {categories.map(category => {
        const sourceCategory = category.name === 'Source failures';
        const companyCategory = category.name === 'Company discovery failures';
        const atsCategory = category.name === 'ATS detection failures';
        const relatedSources = sourceCategory ? failedSources : [];
        const relatedRequests = companyCategory ? failedRequests : [];
        const relatedATS = atsCategory ? failedATSActivity : [];
        const hasItems = category.operations.length > 0 || relatedSources.length > 0
          || relatedRequests.length > 0 || relatedATS.length > 0;
        return <section className="panel" key={category.name} aria-label={category.name}>
          <h2>{category.name}</h2>
          <p className="muted">{category.description}</p>
          {category.operations.map(operation => <OperationFailure key={operation.id} operation={operation}
            deadLetter={deadLetterById.get(operation.id)} deadLettersLoaded={deadLettersLoaded} busy={busy}
            onRetry={onRetryOperation} onDismiss={onDismissOperation}
            onOpenJob={onOpenJob} onOpenApplication={onOpenApplication}/>)}
          {relatedSources.map(source => <article className="operation" key={source.id}>
            <div><strong>{source.name}</strong><p>{source.provider} · {source.health_status}</p>
              <p>{codeLabel(source.last_error)}</p>
              <details><summary>Inspect source</summary><dl><dt>Source</dt><dd>{source.id.slice(0, 16)}</dd><dt>Enabled</dt><dd>{source.enabled ? 'Yes' : 'No'}</dd></dl></details>
            </div>
          </article>)}
          {relatedRequests.length > 0 && operationMode === 'PERSONAL' && <CompanyDiscoveryRequests rows={relatedRequests}
            busy={busy} onReview={onReviewDiscovery} onDismiss={onDismissDiscovery}/>}
          {relatedRequests.length > 0 && operationMode !== 'PERSONAL' && <p>Company rediscovery review is available in a personal workspace.</p>}
          {relatedATS.map(row => <article className="operation" key={row.id}>
            <div><strong>{row.details?.company || 'Company discovery'}</strong><p>{row.details?.error}</p></div>
          </article>)}
          {!hasItems && <p className="empty">{atsCategory
            ? 'The current API does not retain standalone ATS detection failures.'
            : profileId || sourceCategory || companyCategory ? 'No recorded failures.' : 'Select a profile to view saved operation failures.'}</p>}
        </section>;
      })}
    </div>
  </div>;
}
