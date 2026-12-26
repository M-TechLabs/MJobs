import React, { useId } from 'react';
import { ApplicationAdapterKnowledgePanel, type ApplicationAdapterKnowledge } from './application-adapter-knowledge';
import {
  ApplicationPreviewConfidence,
  type PreviewConfidenceApplication,
  type PreviewConfidenceDocument,
} from './application-preview-confidence';
import { BulkSelectCheckbox } from './bulk-actions';
import type { IconName } from './icons';
import { RouteDestinationExplanation, type RouteExplanationData } from './route-destination-explanation';
import { Button, EmptyState, StatusChip } from './ui/components';
import { SavedLetterClaimSources } from './company-claim-sources';
import type { MessageCatalog } from './i18n/catalog';

export type ApplicationsViewMode = 'list' | 'board';

type ApplicationStateLabels = MessageCatalog['applications']['states'];

const APPLICATION_STATE_LABEL_KEYS: Record<string, keyof ApplicationStateLabels> = {
  PREPARED: 'prepared',
  DRY_RUN_COMPLETE: 'dryRunComplete',
  READY_TO_SUBMIT: 'readyToReview',
  SUBMITTED: 'submitted',
  EXTERNALLY_APPLIED: 'externallyApplied',
  CONFIRMED: 'confirmed',
  AUTH_REQUIRED: 'authRequired',
  USER_INTERVENTION_REQUIRED: 'userInterventionRequired',
  REVIEW_REQUIRED: 'reviewRequired',
  BLOCKED: 'blocked',
  FAILED: 'failed',
  ERROR: 'failed',
  DEAD_LETTERED: 'failed',
  CANCELLED: 'cancelled',
  QUEUED: 'queued',
  RUNNING: 'inProgress',
  PREPARING: 'inProgress',
  IN_PROGRESS: 'inProgress',
  PENDING: 'inProgress',
};

export type ApplicationLedgerItem = {
  id: string;
  title: string;
  company: string;
  state: string;
  target: string;
  profile_id: string;
  route_id?: string;
  route_provider?: string | null;
  route_tenant?: string | null;
  document_version: number;
  pipeline_status?: string | null;
  external_reports?: { source: string; applied_at: string; application_url?: string; sequence: number; timestamp: string }[];
};

export type ApplicationReviewDocument = PreviewConfidenceDocument & {
  generation_context?: unknown;
  company_claims?: unknown;
  fact_ids: string[];
  files: Record<string, unknown>;
};

export type ApplicationReviewData = PreviewConfidenceApplication & {
  title?: string;
  company?: string;
  route_choices?: { route_id: string; underlying_key: string; requested_mode: string; state: string }[];
  route_explanation?: RouteExplanationData | null;
  adapter_knowledge?: ApplicationAdapterKnowledge | null;
};

export function applicationStateMeta(state: string, stateLabels?: ApplicationStateLabels): {
  label: string;
  variant: 'current' | 'stale' | 'degraded' | 'attribute';
  icon?: IconName;
} {
  const normalized = (state || '').trim().toUpperCase();
  const localized = (fallback: string) => {
    if (!stateLabels) return fallback;
    const key = APPLICATION_STATE_LABEL_KEYS[normalized];
    return key ? stateLabels[key] : stateLabels.unknown;
  };
  if (['PREPARED', 'DRY_RUN_COMPLETE', 'READY_TO_SUBMIT', 'SUBMITTED', 'EXTERNALLY_APPLIED', 'CONFIRMED'].includes(normalized)) {
    const label = normalized === 'EXTERNALLY_APPLIED'
      ? 'Externally applied'
      : normalized === 'DRY_RUN_COMPLETE'
        ? 'Dry run complete'
        : normalized === 'READY_TO_SUBMIT'
          ? 'Ready to review'
          : normalized === 'SUBMITTED'
            ? 'Submitted'
            : normalized === 'CONFIRMED'
              ? 'Confirmed'
              : 'Prepared';
    return { label: localized(label), variant: 'current', icon: 'check' };
  }
  if (['AUTH_REQUIRED', 'USER_INTERVENTION_REQUIRED', 'REVIEW_REQUIRED', 'BLOCKED'].includes(normalized)) {
    const label = normalized === 'AUTH_REQUIRED'
      ? 'Needs sign-in'
      : normalized === 'USER_INTERVENTION_REQUIRED'
        ? 'Needs action'
        : normalized === 'BLOCKED'
          ? 'Blocked'
          : 'Needs review';
    return { label: localized(label), variant: 'degraded', icon: 'warning' };
  }
  if (['FAILED', 'ERROR', 'CANCELLED', 'DEAD_LETTERED'].includes(normalized)) {
    const label = normalized === 'CANCELLED' ? 'Cancelled' : 'Failed';
    return { label: localized(label), variant: 'degraded', icon: 'warning' };
  }
  if (['QUEUED', 'RUNNING', 'PREPARING', 'IN_PROGRESS', 'PENDING'].includes(normalized)) {
    const label = normalized === 'QUEUED' ? 'Queued' : 'In progress';
    return { label: localized(label), variant: 'stale', icon: 'clock' };
  }
  const fallback = normalized
    ? normalized
      .split('_')
      .filter(Boolean)
      .map((part, index) => (index === 0 ? part[0] + part.slice(1).toLowerCase() : part.toLowerCase()))
      .join(' ') || 'Unknown state'
    : 'Unknown state';
  return {
    label: localized(fallback),
    variant: 'attribute',
  };
}

export function applicationOriginLabel(application: Pick<ApplicationLedgerItem, 'target' | 'external_reports'>): string {
  if (application.target === 'MOCK') return 'Fictional mock';
  if ((application.external_reports?.length || 0) > 0) return 'Externally reported';
  return 'Manual only';
}

export function applicationChannelLabel(application: Pick<ApplicationLedgerItem, 'route_provider' | 'route_tenant'>): string | null {
  if (!application.route_provider) return null;
  const provider = application.route_provider.replace(/[-_]+/g, ' ').replace(/\b\w/g, letter => letter.toUpperCase());
  return application.route_tenant ? `${provider} · ${application.route_tenant}` : provider;
}

export function ApplicationsScopeStrip({
  applications,
  viewMode,
  onViewModeChange,
}: {
  applications: readonly ApplicationLedgerItem[];
  viewMode: ApplicationsViewMode;
  onViewModeChange: (mode: ApplicationsViewMode) => void;
}) {
  const needsAttentionCount = applications.filter(app =>
    ['AUTH_REQUIRED', 'USER_INTERVENTION_REQUIRED', 'REVIEW_REQUIRED', 'BLOCKED', 'FAILED'].includes((app.state || '').toUpperCase()),
  ).length;
  const preparedCount = applications.filter(app =>
    ['PREPARED', 'DRY_RUN_COMPLETE', 'READY_TO_SUBMIT', 'CONFIRMED'].includes((app.state || '').toUpperCase()),
  ).length;
  const externalCount = applications.filter(app => (app.external_reports?.length || 0) > 0).length;

  return (
    <div className="app-scope-bar">
      <dl className="app-scope-strip" aria-label="Application ledger summary">
        <div>
          <dt>Logged</dt>
          <dd className="num">{applications.length}</dd>
        </div>
        <div>
          <dt>Needs attention</dt>
          <dd className={`num${needsAttentionCount > 0 ? ' is-accent' : ''}`}>{needsAttentionCount}</dd>
        </div>
        <div>
          <dt>Prepared</dt>
          <dd className="num">{preparedCount}</dd>
        </div>
        <div>
          <dt>Externally reported</dt>
          <dd className="num">{externalCount}</dd>
        </div>
      </dl>
      <div className="app-view-toggle" role="group" aria-label="Application layout view">
        <button
          type="button"
          className={`app-view-btn${viewMode === 'list' ? ' is-active' : ''}`}
          aria-pressed={viewMode === 'list'}
          onClick={() => onViewModeChange('list')}
        >
          List view
        </button>
        <button
          type="button"
          className={`app-view-btn${viewMode === 'board' ? ' is-active' : ''}`}
          aria-pressed={viewMode === 'board'}
          onClick={() => onViewModeChange('board')}
        >
          Board view
        </button>
      </div>
    </div>
  );
}

function ApplicationLedgerRow({
  application,
  selected,
  bulkSelected,
  bulkDisabled,
  onToggleBulk,
  onActivate,
}: {
  application: ApplicationLedgerItem;
  selected: boolean;
  bulkSelected: boolean;
  bulkDisabled: boolean;
  onToggleBulk: (selected: boolean) => void;
  onActivate: () => void;
}) {
  const rowId = useId();
  const titleId = `${rowId}-title`;
  const companyId = `${rowId}-company`;
  const metaId = `${rowId}-meta`;
  const state = applicationStateMeta(application.state);
  const origin = applicationOriginLabel(application);
  const channel = applicationChannelLabel(application);

  return (
    <div
      className={`app-ledger-row${selected ? ' is-selected' : ''}`}
      role="row"
      aria-current={selected || undefined}
    >
      <div className="app-ledger-check" role="cell">
        <BulkSelectCheckbox
          id={application.id}
          label={`${application.company} ${application.title}`}
          selected={bulkSelected}
          disabled={bulkDisabled}
          onChange={(_, next) => onToggleBulk(next)}
        />
      </div>
      <div className="app-ledger-main-cell" role="cell">
        <button
          type="button"
          className={`job-card app-ledger-row-btn${selected ? ' selected' : ''}`}
          aria-labelledby={`${companyId} ${titleId}`}
          aria-describedby={metaId}
          onClick={onActivate}
        >
          <span className="app-ledger-cell-role">
            <span className="app-ledger-title" id={titleId}>{application.title}</span>
            <span className="app-ledger-company" id={companyId}>{application.company}</span>
          </span>
          <span className="app-ledger-cell-status" id={metaId}>
            <StatusChip variant={state.variant} icon={state.icon}>{state.label}</StatusChip>
            <span className="app-ledger-origin">{origin}</span>
            {channel && <span className="app-ledger-channel">Channel: {channel}</span>}
            <span className="app-ledger-ref num">{application.state} · documents v{application.document_version}</span>
          </span>
        </button>
      </div>
    </div>
  );
}

export function ApplicationsPipelineList({
  applications,
  stages,
  stageLabel,
  viewMode,
  selectedApplicationId,
  selectedBulkIds,
  bulkDisabled,
  onToggleBulk,
  onSelectApplication,
  onLogExternal,
}: {
  applications: readonly ApplicationLedgerItem[];
  stages: readonly string[];
  stageLabel: (stage: string | null | undefined) => string;
  viewMode: ApplicationsViewMode;
  selectedApplicationId?: string | null;
  selectedBulkIds: readonly string[];
  bulkDisabled: boolean;
  onToggleBulk: (id: string, selected: boolean) => void;
  onSelectApplication: (id: string) => void;
  onLogExternal?: () => void;
}) {
  const stageGroups = [
    { key: '__NONE__', label: stageLabel(null), rows: applications.filter(app => !app.pipeline_status) },
    ...stages.map(stage => ({
      key: stage,
      label: stageLabel(stage),
      rows: applications.filter(app => app.pipeline_status === stage),
    })),
  ];
  const populatedGroups = stageGroups.filter(group => group.rows.length > 0);
  const emptyStageCount = stageGroups.length - populatedGroups.length;

  return (
    <section className="application-pipeline app-ledger-list" aria-label="Application pipeline">
      <div className="app-list-head">
        <h2>{applications.length} logged application{applications.length === 1 ? '' : 's'}</h2>
        <p>Stages below are manual reports. They do not verify activity on an employer’s site.</p>
      </div>

      {applications.length === 0 ? (
        <EmptyState
          title="No applications logged yet"
          reason="Record an external application or prepare documents for a job to start its history here."
          action={onLogExternal ? <Button variant="secondary" onClick={onLogExternal}>Log external application</Button> : undefined}
        />
      ) : viewMode === 'board' ? (
        <>
          <div className="pipeline-columns app-board-columns">
            {populatedGroups.map(group => (
              <section className="pipeline-column app-board-column" key={group.key} aria-label={group.label}>
                <h3 className="app-stage-header">
                  <span>{group.label}</span>
                  <span className="count-badge num">{group.rows.length}</span>
                </h3>
                {group.rows.map(application => {
                  const state = applicationStateMeta(application.state);
                  const origin = applicationOriginLabel(application);
                  const channel = applicationChannelLabel(application);
                  const selected = selectedApplicationId === application.id;
                  return (
                    <div className="bulk-selectable-card app-board-card-wrap" key={application.id}>
                      <BulkSelectCheckbox
                        id={application.id}
                        label={`${application.company} ${application.title}`}
                        selected={selectedBulkIds.includes(application.id)}
                        disabled={bulkDisabled}
                        onChange={(_, next) => onToggleBulk(application.id, next)}
                      />
                      <button
                        type="button"
                        className={`job-card app-board-card${selected ? ' selected' : ''}`}
                        aria-label={`${application.company} ${application.title}`}
                        aria-current={selected || undefined}
                        onClick={() => onSelectApplication(application.id)}
                      >
                        <span className="card-top">
                          <span className="app-ledger-company">{application.company}</span>
                          <span className="tag">{origin}</span>
                        </span>
                        <span className="app-ledger-title">{application.title}</span>
                        {channel && <span className="app-ledger-channel">Channel: {channel}</span>}
                        <span className="app-board-card-foot">
                          <StatusChip variant={state.variant} icon={state.icon}>{state.label}</StatusChip>
                          <span className="app-ledger-ref num">{application.state} · documents v{application.document_version}</span>
                        </span>
                      </button>
                    </div>
                  );
                })}
              </section>
            ))}
          </div>
          {emptyStageCount > 0 && (
            <p className="app-empty-stages-note muted">
              {emptyStageCount} stage{emptyStageCount === 1 ? '' : 's'} with no logged applications are hidden from the board.
            </p>
          )}
        </>
      ) : (
        <div className="app-ledger-groups">
          {populatedGroups.map(group => (
            <section className="app-ledger-stage" key={group.key} aria-label={group.label}>
              <h3 className="app-stage-header">
                <span>{group.label}</span>
                <span className="count-badge num">{group.rows.length}</span>
              </h3>
              <div className="record-table app-ledger-table" role="table" aria-label={`${group.label} applications`}>
                <div className="record-row record-header app-ledger-header" role="row">
                  <div className="record-cell app-ledger-header-check" role="columnheader">Select</div>
                  <div className="record-cell app-ledger-header-main" role="columnheader">Role, status, and origin</div>
                </div>
                {group.rows.map(application => (
                  <ApplicationLedgerRow
                    key={application.id}
                    application={application}
                    selected={selectedApplicationId === application.id}
                    bulkSelected={selectedBulkIds.includes(application.id)}
                    bulkDisabled={bulkDisabled}
                    onToggleBulk={next => onToggleBulk(application.id, next)}
                    onActivate={() => onSelectApplication(application.id)}
                  />
                ))}
              </div>
            </section>
          ))}
        </div>
      )}
    </section>
  );
}

export function ApplicationReviewLedger({
  application,
  documents,
  answerExportText,
  issues,
  profileId,
}: {
  application: ApplicationReviewData;
  documents: ApplicationReviewDocument[];
  answerExportText: { documentId: string; text: string | null } | null;
  issues: string[];
  profileId: string;
}) {
  const latest = (kind: string) =>
    documents
      .filter(document => document.kind === kind)
      .sort((left, right) => right.version - left.version)[0];
  const resume = latest('resume');
  const letter = latest('cover-letter');
  const exports = documents
    .filter(document => document.kind === 'application-answer-export')
    .sort((left, right) => right.version - left.version);
  const route = application.route_choices?.find(choice => choice.route_id === application.route_id);

  return (
    <section className="app-review-section" aria-label="Application review">
      <h3>Application review</h3>
      <p className="muted app-review-intro">
        This screen reads the saved application and document history. Viewing or reloading it does not open an employer site, start automation, or submit anything.
      </p>
      <dl className="app-review-dl">
        <dt>Job</dt>
        <dd>{application.title || 'UNKNOWN'}</dd>
        <dt>Company</dt>
        <dd>{application.company || 'UNKNOWN'}</dd>
        <dt>Route</dt>
        <dd>
          {route
            ? `${application.adapter_knowledge?.provider || 'UNKNOWN'}${application.adapter_knowledge?.tenant_identifier ? ' · ' + application.adapter_knowledge.tenant_identifier : ''} · ${route.requested_mode} · ${route.state}`
            : 'UNKNOWN — no saved route choice is available.'}
        </dd>
        {application.route_explanation && <>
          <dt>Why these sources map here</dt>
          <dd>
            <RouteDestinationExplanation
              explanation={application.route_explanation}
              variant="application"
            />
          </dd>
        </>}
        <dt>Resume</dt>
        <dd>
          {resume
            ? `Saved version ${resume.version} · ${resume.fact_ids.length} source facts · files ${Object.keys(resume.files).join(', ') || 'UNKNOWN'}`
            : 'UNKNOWN — no resume document is saved.'}
          {resume?.missing_fact_ids?.length ? ` · Missing sources: ${resume.missing_fact_ids.join(', ')}` : ''}
        </dd>
        <dt>Cover letter</dt>
        <dd>
          <p className="app-review-meta-line">
            {letter?.preview_text
              ? `Validated saved preview · version ${letter.version}`
              : letter?.preview_error
                ? 'BLOCKED — ' + letter.preview_error
                : 'UNKNOWN — no validated cover-letter preview is available.'}
            {letter?.avoid_list_error ? ' · BLOCKED — ' + letter.avoid_list_error : ''}
          </p>
          {letter?.preview_text && (
            <pre className="app-document-preview" aria-label="Saved cover letter preview">
              {letter.preview_text}
            </pre>
          )}
          {letter?.preview_text && <SavedLetterClaimSources letter={letter} />}
        </dd>
        <dt>All answers</dt>
        <dd>
          {answerExportText?.text ? (
            <>
              <p className="app-review-meta-line">
                Reviewed export version {exports[0]?.version || 'UNKNOWN'} · read from saved TXT document.
              </p>
              <pre className="app-document-preview" aria-label="Saved application answers">
                {answerExportText.text}
              </pre>
            </>
          ) : exports.length ? (
            'UNKNOWN — the saved answer export could not be read back.'
          ) : (
            'UNKNOWN — no reviewed answer export is saved.'
          )}
        </dd>
        <dt>Outstanding issues</dt>
        <dd>
          <ul className="app-review-issues" aria-label="Outstanding application issues">
            {issues.map((issue, index) => <li key={index}>{issue}</li>)}
          </ul>
        </dd>
        <ApplicationPreviewConfidence
          application={application}
          documents={documents}
          answerExportText={answerExportText}
          expectedProfileId={profileId}
        />
      </dl>
      <ApplicationAdapterKnowledgePanel knowledge={application.adapter_knowledge ?? undefined} />
    </section>
  );
}
