import React, { useState } from 'react';
import {
  AIJobSourceEvidence,
  AIProviderAccess,
  AIEvaluationFreshness,
  AICandidatePreview,
  AISearchProvenance,
  AIScoreDetails,
  type AICandidate,
  type AIJobEvidence,
  type AIProviderAccessInfo,
  type AISearchScope,
  type AIScoreEvidence,
} from './ai-search-provenance';
import { AIEvaluationUsageSummary, type AIEvaluationUsage } from './ai-cost-funnel';
import { CredentialConnectionFeedback } from './credential-connection-feedback';
import { DurableAIEvaluation } from './durable-ai-evaluation';
import { ConnectedLLMTelemetryDashboard } from './llm-telemetry-dashboard';
import { ProfileAIEvaluationUsage } from './profile-ai-usage';
import { Button, EmptyState, ErrorState, Field, PageHeader, SkeletonRows, StatusChip } from './ui/components';

export type AISettingsTaskKey =
  | 'job_parsing'
  | 'job_scoring'
  | 'requirement_extraction'
  | 'resume_tailoring'
  | 'cover_letters'
  | 'free_form_answers'
  | 'company_summarization';

export type AISettingsProviderChoice = 'disabled' | 'ollama' | 'openai';
export type AISettingsTaskSelection = { provider: AISettingsProviderChoice; model: string | null };
export type AISettingsTasks = Record<AISettingsTaskKey, AISettingsTaskSelection>;
export type AISettingsTaskFallback = {
  mode: 'DETERMINISTIC' | 'QUEUE_FOR_LATER' | 'UNAVAILABLE';
  description: string;
};
export type AISettingsTaskFallbacks = Partial<Record<AISettingsTaskKey, AISettingsTaskFallback>>;

export type AISettingsCredentialProvider = 'openai' | 'anthropic';
export type AISettingsProviderCredential = {
  provider: AISettingsCredentialProvider;
  configured: boolean;
  masked: string;
  created_at: string;
  updated_at: string;
  last_tested_at: string | null;
  last_test_status: 'NOT_TESTED' | 'CONNECTED' | 'FAILED';
  rotation_count: number;
};

export type AISettingsCostPolicy = {
  minimum_score: number;
  max_input_candidates: number;
  max_ai_candidates: number;
  max_document_candidates: number;
};

export type AISettingsCostPlan = {
  provider_access?: AIProviderAccessInfo | null;
  scoring_basis?: string | null;
  unscored_job_count?: number;
  fingerprint: string;
  search_scope: AISearchScope | null;
  candidates: AICandidate[];
  scanned_job_count: number;
  scored_candidate_count: number;
  unique_count: number;
  eligible_count: number;
  ai_candidate_count: number;
  document_candidate_count: number;
};

export type AISettingsEvaluation = {
  job_evidence?: AIJobEvidence | null;
  input_status?: 'CURRENT' | 'STALE' | 'UNKNOWN';
  score_evidence?: AIScoreEvidence | null;
  job_id: string;
  title: string;
  company: string;
  deterministic_score: number;
  category: 'STRONG' | 'REVIEW' | 'WEAK';
  rationale: string;
  document_reviewed?: boolean;
};

export type AISettingsEvaluationResult = {
  provider_access?: AIProviderAccessInfo | null;
  scoring_basis?: string | null;
  search_scope?: AISearchScope | null;
  usage?: AIEvaluationUsage | null;
  run_id: string;
  profile_version: string;
  policy: AISettingsCostPolicy;
  task_provider: string;
  task_model: string;
  created_at: string;
  evaluated_candidate_count: number;
  evaluations: AISettingsEvaluation[];
  document_candidate_ids: string[];
  documents_created: number;
  deterministic_matches_unchanged: boolean;
};

export type AISettingsSearchProfile = {
  id: string;
  profile_id: string;
  name: string;
};

export type AISettingsTaskRow = {
  key: AISettingsTaskKey;
  label: string;
};

const TASK_HINTS: Record<AISettingsTaskKey, string> = {
  job_parsing: 'Extracts structured fields from captured postings.',
  job_scoring: 'Advisory match review; OpenAI uses this profile’s saved key when available.',
  requirement_extraction: 'Separates required and preferred qualifications.',
  resume_tailoring: 'Orders approved career facts without inventing claims.',
  cover_letters: 'Drafts factual letters from approved profile facts.',
  free_form_answers: 'Screening answer drafts remain strictly review-gated.',
  company_summarization: 'Company overview synthesis from captured sources.',
};

const PROVIDER_LABELS: Record<AISettingsCredentialProvider, string> = {
  openai: 'OpenAI',
  anthropic: 'Anthropic',
};

function validateCostField(
  value: number,
  min: number,
  max: number,
  label: string,
): string | undefined {
  if (!Number.isFinite(value) || !Number.isInteger(value)) {
    return `${label} must be a whole number.`;
  }
  if (value < min || value > max) {
    return `${label} must be between ${min.toLocaleString()} and ${max.toLocaleString()}.`;
  }
  return undefined;
}

function modelInputError(selection: AISettingsTaskSelection): string | undefined {
  if (selection.provider === 'disabled') return undefined;
  const trimmed = (selection.model || '').trim();
  if (!trimmed) return undefined;
  const lower = trimmed.toLowerCase();
  if (['sk-', 'sk_', 'ghp_', 'gho_', 'hf_'].some(prefix => lower.startsWith(prefix))) {
    return 'Enter a model ID, not an API key or secret token.';
  }
  return undefined;
}

function evaluationChipLabel(category: AISettingsEvaluation['category']): string {
  if (category === 'STRONG') return 'Strong fit';
  if (category === 'REVIEW') return 'Needs review';
  return 'Weak fit';
}

function evaluationChipVariant(category: AISettingsEvaluation['category']): 'current' | 'stale' | 'attribute' {
  if (category === 'STRONG') return 'current';
  if (category === 'REVIEW') return 'stale';
  return 'attribute';
}

function credentialChip(credential?: AISettingsProviderCredential): {
  variant: 'current' | 'stale' | 'degraded' | 'attribute';
  icon: 'check' | 'warning' | 'clock' | undefined;
  label: string;
} {
  if (!credential) {
    return { variant: 'attribute', icon: undefined, label: 'Not configured' };
  }
  if (credential.last_test_status === 'CONNECTED') {
    return { variant: 'current', icon: 'check', label: 'Connected' };
  }
  if (credential.last_test_status === 'FAILED') {
    return { variant: 'degraded', icon: 'warning', label: 'Check failed' };
  }
  return { variant: 'stale', icon: 'clock', label: 'Not tested' };
}

function fallbackChipVariant(mode?: AISettingsTaskFallback['mode']): 'current' | 'stale' | 'attribute' {
  if (mode === 'DETERMINISTIC') return 'current';
  if (mode === 'QUEUE_FOR_LATER') return 'stale';
  return 'attribute';
}

export interface AISettingsScreenProps {
  view: 'settings' | 'ai-settings';
  profileId: string;
  profileName: string;
  busy: boolean;
  taskRows: AISettingsTaskRow[];
  aiTaskSettings: AISettingsTasks;
  aiTaskFallbacks: AISettingsTaskFallbacks;
  aiSettingsLoading: boolean;
  aiSettingsProfileId: string;
  aiSettingsReadError: { profileId: string; message: string } | null;
  providerCredentials: AISettingsProviderCredential[];
  credentialDrafts: Record<AISettingsCredentialProvider, string>;
  providerCredentialFeedback: Record<AISettingsCredentialProvider, { status: 'CONNECTED' | 'FAILED'; code: string | null } | null>;
  aiCostPolicy: AISettingsCostPolicy;
  aiCostLoading: boolean;
  aiCostReady: boolean;
  aiCostPlan: AISettingsCostPlan | null;
  aiCostHistory: AISettingsEvaluationResult[];
  aiUsageRefresh: number;
  selectedSearchProfileId: string;
  searchProfiles: AISettingsSearchProfile[];
  aiDocumentReviewConsent: Record<string, boolean>;
  stamp: (value: string | null | undefined) => string;
  aiReviewKey: (runId: string, jobId: string) => string;
  onSetAITaskProvider: (task: AISettingsTaskKey, value: AISettingsProviderChoice) => void;
  onSetAITaskModel: (task: AISettingsTaskKey, value: string) => void;
  onSaveAITaskSettings: () => void;
  onRetryLoadAISettings?: () => void;
  onChangeCredentialDraft: (provider: AISettingsCredentialProvider, value: string) => void;
  onSaveProviderCredential: (provider: AISettingsCredentialProvider) => void;
  onTestProviderCredential: (provider: AISettingsCredentialProvider) => void;
  onDeleteProviderCredential: (provider: AISettingsCredentialProvider) => void;
  onSelectSearchProfile: (searchId: string) => void;
  onSetAICostValue: <K extends keyof AISettingsCostPolicy>(key: K, value: number) => void;
  onSaveAICostPolicy: () => void;
  onPreviewAICostPlan: () => void;
  onEvaluationCompleted: () => void;
  onToggleDocumentReviewConsent: (key: string, checked: boolean) => void;
  onConfirmDocumentReview: (run: AISettingsEvaluationResult, item: AISettingsEvaluation) => void;
  onOpenReviewedDocumentCandidate: (run: AISettingsEvaluationResult, item: AISettingsEvaluation) => void;
  onOpenProfile?: () => void;
}

export function AISettingsScreen(props: AISettingsScreenProps) {
  const {
    view,
    profileId,
    profileName,
    busy,
    taskRows,
    aiTaskSettings,
    aiTaskFallbacks,
    aiSettingsLoading,
    aiSettingsProfileId,
    aiSettingsReadError,
    providerCredentials,
    credentialDrafts,
    providerCredentialFeedback,
    aiCostPolicy,
    aiCostLoading,
    aiCostReady,
    aiCostPlan,
    aiCostHistory,
    aiUsageRefresh,
    selectedSearchProfileId,
    searchProfiles,
    aiDocumentReviewConsent,
    stamp,
    aiReviewKey,
    onSetAITaskProvider,
    onSetAITaskModel,
    onSaveAITaskSettings,
    onRetryLoadAISettings,
    onChangeCredentialDraft,
    onSaveProviderCredential,
    onTestProviderCredential,
    onDeleteProviderCredential,
    onSelectSearchProfile,
    onSetAICostValue,
    onSaveAICostPolicy,
    onPreviewAICostPlan,
    onEvaluationCompleted,
    onToggleDocumentReviewConsent,
    onConfirmDocumentReview,
    onOpenReviewedDocumentCandidate,
    onOpenProfile,
  } = props;

  const [costTouched, setCostTouched] = useState<Partial<Record<keyof AISettingsCostPolicy, boolean>>>({});

  const settingsLocked = busy || !profileId || aiSettingsLoading || aiSettingsProfileId !== profileId;
  const costLocked = busy || !profileId || aiCostLoading || !aiCostReady;
  const hasSettingsReadError = !!profileId && aiSettingsReadError?.profileId === profileId;
  const enabledTaskCount = taskRows.filter(({ key }) => aiTaskSettings[key]?.provider !== 'disabled').length;
  const savedCredentialCount = providerCredentials.length;
  const maxDocumentAllowed = Math.min(20, Math.max(0, Number.isFinite(aiCostPolicy.max_ai_candidates) ? aiCostPolicy.max_ai_candidates : 0));

  const costErrors = {
    minimum_score: costTouched.minimum_score
      ? validateCostField(aiCostPolicy.minimum_score, 0, 100, 'Minimum deterministic score')
      : undefined,
    max_input_candidates: costTouched.max_input_candidates
      ? validateCostField(aiCostPolicy.max_input_candidates, 1, 100000, 'Maximum jobs scanned')
      : undefined,
    max_ai_candidates: costTouched.max_ai_candidates
      ? validateCostField(aiCostPolicy.max_ai_candidates, 0, 75, 'Maximum AI candidates')
      : undefined,
    max_document_candidates: costTouched.max_document_candidates
      ? validateCostField(aiCostPolicy.max_document_candidates, 0, maxDocumentAllowed, 'Maximum document candidates')
      : undefined,
  };

  const hasTaskModelError = taskRows.some(({ key }) => !!modelInputError(aiTaskSettings[key]));
  const profileSearchProfiles = searchProfiles.filter(search => search.profile_id === profileId);

  const pageTitle = view === 'settings' ? 'Workspace & AI settings' : 'AI task & cost settings';
  const pageDescription =
    view === 'settings'
      ? 'Per-profile AI model routing, encrypted credentials, and deterministic cost caps. Profile backups and data export live on Profile.'
      : 'All tasks start disabled and saving never makes a model call. Evaluation runs only when you explicitly request it.';

  return (
    <div className="ai-settings-screen">
      <PageHeader
        headingLevel={2}
        title={pageTitle}
        description={pageDescription}
        action={
          onOpenProfile ? (
            <Button variant="secondary" onClick={onOpenProfile}>
              {view === 'settings' ? 'Profile & backups' : 'Open Profile'}
            </Button>
          ) : undefined
        }
      />

      <dl className="ai-settings-scope-strip" aria-label="Settings scope summary">
        <div>
          <dt>Active profile</dt>
          <dd>{profileId ? profileName || 'Selected profile' : 'None selected'}</dd>
        </div>
        <div>
          <dt>AI tasks enabled</dt>
          <dd className="num">{profileId ? `${enabledTaskCount} of ${taskRows.length}` : '—'}</dd>
        </div>
        <div>
          <dt>Saved credentials</dt>
          <dd className="num">{profileId ? `${savedCredentialCount} of 2` : '—'}</dd>
        </div>
        <div>
          <dt>Score threshold</dt>
          <dd className="num">{profileId ? (aiCostLoading ? 'Loading…' : `≥ ${aiCostPolicy.minimum_score}`) : '—'}</dd>
        </div>
        <div>
          <dt>External apply</dt>
          <dd>OFF · Review only</dd>
        </div>
      </dl>

      {!profileId && (
        <EmptyState
          title="Select a profile to configure settings"
          reason="AI task choices, encrypted provider credentials, and cost limits are isolated per profile."
          action={onOpenProfile ? <Button variant="primary" onClick={onOpenProfile}>Set up profile</Button> : undefined}
        />
      )}

      {/* Region 1: AI task configuration */}
      <section className="ledger-section ai-settings-section" aria-label="AI task settings">
        <div className="ledger-section-heading">
          <div>
            <h2>AI task configuration</h2>
            <p>
              Choose a provider and model independently for each task and profile. Ollama uses the configured loopback-only local service. Saving a selection does not make a model call.
            </p>
          </div>
          <div className="ledger-section-action">
            <Button
              variant="primary"
              type="button"
              disabled={settingsLocked || hasTaskModelError}
              onClick={onSaveAITaskSettings}
            >
              Save AI task settings
            </Button>
          </div>
        </div>

        {!profileId && (
          <p className="muted ai-settings-inline-note">Select a profile to view and save its AI settings.</p>
        )}

        {aiSettingsLoading && (
          <div className="ai-settings-loading">
            <p role="status" className="muted">Loading AI task settings…</p>
            <SkeletonRows count={3} />
          </div>
        )}

        {hasSettingsReadError && aiSettingsReadError && (
          <ErrorState
            title="Could not load AI task settings"
            problem={aiSettingsReadError.message}
            recovery="Check Local services and reload this profile’s saved settings before making changes. Editing stays locked to protect existing choices."
            action={onRetryLoadAISettings ? <Button variant="secondary" onClick={onRetryLoadAISettings}>Reload settings</Button> : undefined}
          />
        )}

        <div className="ai-task-settings">
          {taskRows.map(({ key, label }) => {
            const selection = aiTaskSettings[key];
            const fallback = aiTaskFallbacks[key];
            const providerId = `ai-task-${key}-provider`;
            const modelId = `ai-task-${key}-model`;
            const modelError = modelInputError(selection);
            const isEnabled = selection.provider !== 'disabled';

            return (
              <fieldset className="ai-task-row" key={key}>
                <legend className="ai-task-legend">{label}</legend>
                <div className="ai-task-row-layout">
                  <div className="ai-task-row-meta">
                    <p className="ai-task-description">{TASK_HINTS[key]}</p>
                    <div className="ai-task-row-status">
                      <StatusChip variant={isEnabled ? 'current' : 'attribute'} icon={isEnabled ? 'check' : undefined}>
                        {isEnabled ? (selection.provider === 'ollama' ? 'Local Ollama' : 'OpenAI') : 'Disabled'}
                      </StatusChip>
                      {fallback && (
                        <span className="muted ai-task-fallback-inline">
                          Fallback: {fallback.mode.replaceAll('_', ' ').toLowerCase()}
                        </span>
                      )}
                    </div>
                  </div>

                  <div className="ai-task-row-controls two-col">
                    <Field
                      id={providerId}
                      label={`${label} provider`}
                      hint={
                        key === 'job_scoring' || selection.provider === 'openai'
                          ? 'Disabled, local Ollama, or OpenAI.'
                          : 'Disabled or local Ollama.'
                      }
                    >
                      <select
                        aria-label={`${label} provider`}
                        disabled={settingsLocked}
                        value={selection.provider}
                        onChange={event => onSetAITaskProvider(key, event.target.value as AISettingsProviderChoice)}
                      >
                        <option value="disabled">Disabled</option>
                        <option value="ollama">Ollama (local)</option>
                        {(key === 'job_scoring' || selection.provider === 'openai') && (
                          <option value="openai">OpenAI</option>
                        )}
                      </select>
                    </Field>

                    <Field
                      id={modelId}
                      label={`${label} model`}
                      hint={
                        isEnabled
                          ? selection.provider === 'openai'
                            ? 'Uses this profile’s saved key when available.'
                            : 'Must match a model available on loopback Ollama.'
                          : 'Select a provider to enter a model ID.'
                      }
                      error={modelError}
                    >
                      <input
                        aria-label={`${label} model`}
                        maxLength={128}
                        disabled={settingsLocked || !isEnabled}
                        value={selection.model || ''}
                        onChange={event => onSetAITaskModel(key, event.target.value)}
                        placeholder={selection.provider === 'openai' ? 'Enter the OpenAI model ID' : 'For example, llama3.2:3b'}
                      />
                    </Field>
                  </div>
                </div>
              </fieldset>
            );
          })}
        </div>

        <section className="ai-fallback-modes" aria-label="No-AI fallback modes">
          <div className="ai-subsection-head">
            <h3>No-AI fallback modes</h3>
            <p className="muted">
              Explicit behaviors when a task has no usable AI provider. Deterministic paths never invent career claims; unavailable tasks stay unavailable.
            </p>
          </div>
          <ul className="ai-fallback-list">
            {taskRows.map(({ key, label }) => {
              const fallback = aiTaskFallbacks[key];
              return (
                <li key={key} className="ai-fallback-item" aria-label={`${label} no-AI behavior`}>
                  <span className="ai-fallback-task">{label}</span>
                  <StatusChip variant={fallbackChipVariant(fallback?.mode)}>
                    {fallback ? fallback.mode.replaceAll('_', ' ') : 'Loading'}
                  </StatusChip>
                  <span className="ai-fallback-desc muted">
                    {fallback ? ` — ${fallback.description}` : ''}
                  </span>
                </li>
              );
            })}
          </ul>
        </section>
      </section>

      {/* Region 2: Provider credentials */}
      <section className="ledger-section ai-settings-section" aria-label="Provider credentials">
        <div className="ledger-section-heading">
          <div>
            <h2>Provider credentials</h2>
            <p>
              Store optional OpenAI or Anthropic keys for this profile. Keys are encrypted with the server-only key from the private project .env file and never shown again. Saving does not enable inference.
            </p>
          </div>
        </div>

        {!profileId && (
          <p className="muted ai-settings-inline-note">Select a profile before managing provider credentials.</p>
        )}

        <div className="ai-credentials-list">
          {(['openai', 'anthropic'] as AISettingsCredentialProvider[]).map(provider => {
            const credential = providerCredentials.find(item => item.provider === provider);
            const label = PROVIDER_LABELS[provider];
            const chip = credentialChip(credential);
            const feedback = providerCredentialFeedback[provider];
            const inputId = `provider-credential-${provider}`;

            return (
              <fieldset className="ai-credential-group" key={provider}>
                <legend className="ai-credential-legend">{label}</legend>

                <div className="ai-credential-status-row">
                  <p aria-live="polite" className="ai-credential-meta">
                    {credential
                      ? `Configured · ${credential.masked} · rotated ${credential.rotation_count} time${credential.rotation_count === 1 ? '' : 's'} · last check: ${credential.last_test_status === 'NOT_TESTED' ? 'not tested' : credential.last_test_status.toLowerCase()} (${stamp(credential.last_tested_at)})`
                      : 'No credential saved for this profile.'}
                  </p>
                  <StatusChip variant={chip.variant} icon={chip.icon}>
                    {chip.label}
                  </StatusChip>
                </div>

                {feedback && (
                  <div className={`ai-credential-feedback ${feedback.status === 'CONNECTED' ? 'is-connected' : 'is-failed'}`}>
                    <CredentialConnectionFeedback {...feedback} />
                  </div>
                )}

                <div className="ai-credential-input-row">
                  <Field
                    id={inputId}
                    label={credential ? 'Replace or rotate credential' : 'Provider credential'}
                    hint="Test connection sends one bounded authentication GET with no prompt, job, or profile data."
                  >
                    <input
                      aria-label={`${label} credential`}
                      type="password"
                      autoComplete="new-password"
                      spellCheck={false}
                      maxLength={16384}
                      disabled={busy || !profileId}
                      value={credentialDrafts[provider]}
                      onChange={event => onChangeCredentialDraft(provider, event.target.value)}
                      placeholder={credential ? 'Enter a new key to rotate' : `Paste ${label} API key`}
                    />
                  </Field>
                </div>

                <div className="ai-credential-actions">
                  <div className="ai-action-group">
                    <Button
                      variant="primary"
                      type="button"
                      disabled={busy || !profileId || !credentialDrafts[provider]}
                      onClick={() => onSaveProviderCredential(provider)}
                    >
                      {credential ? 'Rotate credential' : 'Save credential'}
                    </Button>
                    <Button
                      variant="secondary"
                      type="button"
                      disabled={busy || !profileId || !credential}
                      onClick={() => onTestProviderCredential(provider)}
                    >
                      Test connection
                    </Button>
                  </div>
                  <Button
                    variant="danger"
                    type="button"
                    disabled={busy || !profileId || !credential}
                    onClick={() => onDeleteProviderCredential(provider)}
                  >
                    Delete credential
                  </Button>
                </div>
              </fieldset>
            );
          })}
        </div>
      </section>

      {/* Region 3: AI cost controls */}
      <section className="ledger-section ai-settings-section" aria-label="AI cost controls">
        <div className="ledger-section-heading">
          <div>
            <h2>AI cost controls</h2>
            <p>
              Bound the deterministic funnel before any model or document work. Defaults scan up to 5,000 jobs, require a score of 75, cap AI candidates at 75, and cap reviewed-document candidates at 20.
            </p>
          </div>
          <div className="ledger-section-action">
            <Button
              variant="secondary"
              type="button"
              disabled={costLocked}
              onClick={onPreviewAICostPlan}
            >
              Preview AI work plan
            </Button>
            <Button
              variant="primary"
              type="button"
              disabled={costLocked}
              onClick={onSaveAICostPolicy}
            >
              Save AI cost policy
            </Button>
          </div>
        </div>

        {aiCostLoading && (
          <div className="ai-settings-loading">
            <p role="status" className="muted">Loading AI cost policy…</p>
            <SkeletonRows count={2} />
          </div>
        )}

        <div className="ai-cost-form">
          <div className="ai-cost-search-row">
            <Field
              id="ai-candidate-search"
              label="AI candidate search"
              hint="Preview uses this saved search’s weights and filters, or stored profile scores when unselected. Preview makes no model calls."
            >
              <select
                aria-label="AI candidate search"
                value={selectedSearchProfileId}
                disabled={busy || !profileId}
                onChange={event => onSelectSearchProfile(event.currentTarget.value)}
              >
                <option value="">All profile candidates</option>
                {profileSearchProfiles.map(search => (
                  <option key={search.id} value={search.id}>{search.name}</option>
                ))}
              </select>
            </Field>
          </div>

          <div className="ai-cost-grid">
            <Field
              id="ai-cost-min-score"
              label="Minimum deterministic score"
              hint="Whole number, 0 to 100."
              error={costErrors.minimum_score}
            >
              <input
                aria-label="Minimum deterministic score"
                type="number"
                min="0"
                max="100"
                step="1"
                disabled={costLocked}
                value={aiCostPolicy.minimum_score}
                onChange={event => {
                  setCostTouched(current => ({ ...current, minimum_score: true }));
                  onSetAICostValue('minimum_score', Number(event.target.value));
                }}
              />
            </Field>

            <Field
              id="ai-cost-max-scanned"
              label="Maximum jobs scanned"
              hint="1 to 100,000 jobs."
              error={costErrors.max_input_candidates}
            >
              <input
                aria-label="Maximum jobs scanned"
                type="number"
                min="1"
                max="100000"
                step="1"
                disabled={costLocked}
                value={aiCostPolicy.max_input_candidates}
                onChange={event => {
                  setCostTouched(current => ({ ...current, max_input_candidates: true }));
                  onSetAICostValue('max_input_candidates', Number(event.target.value));
                }}
              />
            </Field>

            <Field
              id="ai-cost-max-ai"
              label="Maximum AI candidates"
              hint="Cap per evaluation run (0 to 75)."
              error={costErrors.max_ai_candidates}
            >
              <input
                aria-label="Maximum AI candidates"
                type="number"
                min="0"
                max="75"
                step="1"
                disabled={costLocked}
                value={aiCostPolicy.max_ai_candidates}
                onChange={event => {
                  setCostTouched(current => ({ ...current, max_ai_candidates: true }));
                  onSetAICostValue('max_ai_candidates', Number(event.target.value));
                }}
              />
            </Field>

            <Field
              id="ai-cost-max-docs"
              label="Maximum document candidates"
              hint={`Up to ${maxDocumentAllowed} (cannot exceed AI cap or 20).`}
              error={costErrors.max_document_candidates}
            >
              <input
                aria-label="Maximum document candidates"
                type="number"
                min="0"
                max={Math.min(20, aiCostPolicy.max_ai_candidates)}
                step="1"
                disabled={costLocked}
                value={aiCostPolicy.max_document_candidates}
                onChange={event => {
                  setCostTouched(current => ({ ...current, max_document_candidates: true }));
                  onSetAICostValue('max_document_candidates', Number(event.target.value));
                }}
              />
            </Field>
          </div>
        </div>

        <p className="muted ai-cost-policy-note">
          Evaluation runs only after you request it, uses the saved job-scoring provider, and creates no documents. Saved filters, hidden jobs, and blacklisted employers are respected for a selected search.
        </p>

        {aiCostPlan && (
          <div className="ai-cost-plan-summary">
            <p aria-live="polite" className="ai-cost-plan-counts num">
              {aiCostPlan.scanned_job_count} jobs scanned · {aiCostPlan.eligible_count} eligible · {aiCostPlan.ai_candidate_count} AI {aiCostPlan.ai_candidate_count === 1 ? 'candidate' : 'candidates'} · {aiCostPlan.document_candidate_count} reviewed-document candidates
            </p>
            <AICandidatePreview
              providerAccess={aiCostPlan.provider_access}
              scope={aiCostPlan.search_scope}
              basis={aiCostPlan.scoring_basis}
              unscoredCount={aiCostPlan.unscored_job_count}
              candidates={aiCostPlan.candidates}
            />
          </div>
        )}

        <div className="ai-subsection">
          <DurableAIEvaluation
            key={`${profileId}:${selectedSearchProfileId}:${aiCostPlan?.fingerprint || ''}`}
            profileId={profileId}
            searchProfileId={selectedSearchProfileId || undefined}
            previewFingerprint={aiCostPlan?.fingerprint}
            canEvaluate={!busy && !!profileId && !!aiCostPlan?.ai_candidate_count}
            onCompleted={onEvaluationCompleted}
          />
        </div>

        <div className="ai-subsection">
          <ProfileAIEvaluationUsage profileId={profileId} refreshToken={aiUsageRefresh} />
        </div>

        <div className="ai-subsection">
          <ConnectedLLMTelemetryDashboard profileId={profileId} refreshToken={aiUsageRefresh} />
        </div>

        <section className="ai-subsection ai-evaluation-history" aria-label="AI evaluation history">
          <div className="ai-subsection-head">
            <h3>AI evaluation history</h3>
          </div>
          {!aiCostHistory.length ? (
            <EmptyState
              title="No saved evaluations"
              reason="No saved AI evaluations for this profile."
            />
          ) : (
            aiCostHistory.map(run => (
              <section className="ai-evaluation-run" aria-label="AI evaluation results" key={run.run_id}>
                <div className="ai-subsection-head">
                  <h3>AI evaluations for review</h3>
                  <p className="muted">
                    Saved <time className="num">{stamp(run.created_at)}</time> · profile version{' '}
                    <span className="num">{run.profile_version.slice(0, 12)}</span> · {run.task_provider}/{run.task_model} · score threshold{' '}
                    <span className="num">{run.policy.minimum_score}</span>
                  </p>
                </div>

                <AISearchProvenance scope={run.search_scope} basis={run.scoring_basis} />
                <AIProviderAccess value={run.provider_access} />
                <p role="status" className="ai-evaluation-run-status">
                  {run.evaluated_candidate_count} candidates evaluated. These advisory results do not change deterministic matches. {run.documents_created} documents created.
                </p>
                <AIEvaluationUsageSummary usage={run.usage} />

                <div className="ai-evaluation-list">
                  {run.evaluations.map(item => {
                    const key = aiReviewKey(run.run_id, item.job_id);
                    const capReached =
                      run.policy.max_document_candidates === 0 ||
                      run.evaluations.filter(candidate => candidate.document_reviewed).length >= run.policy.max_document_candidates;

                    return (
                      <article className="ai-evaluation" key={item.job_id}>
                        <div className="ai-evaluation-head">
                          <h4>{item.title} · {item.company}</h4>
                          <StatusChip variant={evaluationChipVariant(item.category)}>
                            {evaluationChipLabel(item.category)}
                          </StatusChip>
                        </div>
                        <AIScoreDetails value={item.score_evidence} />
                        <p>
                          <strong>{item.category}</strong> — {item.rationale}
                        </p>
                        <AIJobSourceEvidence value={item.job_evidence} />
                        <p className="muted num">
                          Deterministic score: {item.deterministic_score} · Job ID: {item.job_id}
                        </p>
                        {item.input_status !== 'CURRENT' ? (
                          <AIEvaluationFreshness status={item.input_status} />
                        ) : item.document_reviewed ? (
                          <div className="ai-evaluation-action">
                            <Button
                              variant="secondary"
                              type="button"
                              disabled={busy || !profileId}
                              onClick={() => onOpenReviewedDocumentCandidate(run, item)}
                            >
                              Prepare reviewed documents
                            </Button>
                          </div>
                        ) : (
                          <div className="ai-evaluation-review">
                            <label className="consent">
                              <input
                                aria-label="I reviewed this AI result and approve document preparation"
                                type="checkbox"
                                disabled={busy || !profileId || capReached}
                                checked={!!aiDocumentReviewConsent[key]}
                                onChange={event => onToggleDocumentReviewConsent(key, event.target.checked)}
                              />
                              I reviewed this AI result and approve document preparation
                            </label>
                            <Button
                              variant="secondary"
                              type="button"
                              disabled={busy || !profileId || !aiDocumentReviewConsent[key] || capReached}
                              onClick={() => onConfirmDocumentReview(run, item)}
                            >
                              Confirm review and open job
                            </Button>
                          </div>
                        )}
                      </article>
                    );
                  })}
                </div>
              </section>
            ))
          )}
        </section>

        <p className="muted ai-cost-footer-note">
          Provider calls can incur cost. Evaluation is an explicit action, follows the saved per-profile threshold and candidate limits, and creates no documents. Document preparation requires a separate review and confirm action; it uses the existing factual workflow and never submits an application.
        </p>
      </section>
    </div>
  );
}
