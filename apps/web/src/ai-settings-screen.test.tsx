// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { fireEvent, within } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  AISettingsScreen,
  type AISettingsScreenProps,
  type AISettingsTaskRow,
  type AISettingsTasks,
} from './ai-settings-screen';

const TASK_ROWS: AISettingsTaskRow[] = [
  { key: 'job_parsing', label: 'Job parsing' },
  { key: 'job_scoring', label: 'Job scoring' },
  { key: 'requirement_extraction', label: 'Requirement extraction' },
  { key: 'resume_tailoring', label: 'Resume tailoring' },
  { key: 'cover_letters', label: 'Cover letters' },
  { key: 'free_form_answers', label: 'Free-form answers' },
  { key: 'company_summarization', label: 'Company summarization' },
];

const DEFAULT_TASKS: AISettingsTasks = {
  job_parsing: { provider: 'disabled', model: null },
  job_scoring: { provider: 'disabled', model: null },
  requirement_extraction: { provider: 'disabled', model: null },
  resume_tailoring: { provider: 'disabled', model: null },
  cover_letters: { provider: 'disabled', model: null },
  free_form_answers: { provider: 'disabled', model: null },
  company_summarization: { provider: 'disabled', model: null },
};

const DEFAULT_FALLBACKS = {
  job_parsing: { mode: 'DETERMINISTIC' as const, description: 'Use normalized fields supplied by parsers.' },
  job_scoring: { mode: 'DETERMINISTIC' as const, description: 'Rule-based match scores remain available.' },
  requirement_extraction: { mode: 'DETERMINISTIC' as const, description: 'Use explicit posting requirements.' },
  resume_tailoring: { mode: 'DETERMINISTIC' as const, description: 'Select approved career facts; do not add or rephrase claims.' },
  cover_letters: { mode: 'DETERMINISTIC' as const, description: 'Build a factual cover letter from approved fields.' },
  free_form_answers: { mode: 'UNAVAILABLE' as const, description: 'No new answer is generated.' },
  company_summarization: { mode: 'UNAVAILABLE' as const, description: 'No company summary is generated.' },
};

function makeProps(overrides: Partial<AISettingsScreenProps> = {}): AISettingsScreenProps {
  return {
    view: 'ai-settings',
    profileId: 'profile-1',
    profileName: 'Morgan Example',
    busy: false,
    taskRows: TASK_ROWS,
    aiTaskSettings: DEFAULT_TASKS,
    aiTaskFallbacks: DEFAULT_FALLBACKS,
    aiSettingsLoading: false,
    aiSettingsProfileId: 'profile-1',
    aiSettingsReadError: null,
    providerCredentials: [],
    credentialDrafts: { openai: '', anthropic: '' },
    providerCredentialFeedback: { openai: null, anthropic: null },
    aiCostPolicy: {
      minimum_score: 75,
      max_input_candidates: 5000,
      max_ai_candidates: 75,
      max_document_candidates: 20,
    },
    aiCostLoading: false,
    aiCostReady: true,
    aiCostPlan: null,
    aiCostHistory: [],
    aiUsageRefresh: 0,
    selectedSearchProfileId: '',
    searchProfiles: [{ id: 'search-1', profile_id: 'profile-1', name: 'Platform roles' }],
    aiDocumentReviewConsent: {},
    stamp: value => value || 'never',
    aiReviewKey: (runId, jobId) => `${runId}:${jobId}`,
    onSetAITaskProvider: vi.fn(),
    onSetAITaskModel: vi.fn(),
    onSaveAITaskSettings: vi.fn(),
    onRetryLoadAISettings: vi.fn(),
    onChangeCredentialDraft: vi.fn(),
    onSaveProviderCredential: vi.fn(),
    onTestProviderCredential: vi.fn(),
    onDeleteProviderCredential: vi.fn(),
    onSelectSearchProfile: vi.fn(),
    onSetAICostValue: vi.fn(),
    onSaveAICostPolicy: vi.fn(),
    onPreviewAICostPlan: vi.fn(),
    onEvaluationCompleted: vi.fn(),
    onToggleDocumentReviewConsent: vi.fn(),
    onConfirmDocumentReview: vi.fn(),
    onOpenReviewedDocumentCandidate: vi.fn(),
    onOpenProfile: vi.fn(),
    ...overrides,
  };
}

let host: HTMLDivElement;
let root: ReturnType<typeof createRoot>;

beforeEach(() => {
  host = document.createElement('div');
  document.body.append(host);
  root = createRoot(host);
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/ai-cost-plan/operations')) {
        return new Response(JSON.stringify({ profile_id: 'profile-1', operations: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/ai-cost-plan/usage')) {
        return new Response(
          JSON.stringify({
            profile_id: 'profile-1',
            coverage: 'LATEST_COMPLETED_EVALUATION_RUNS',
            run_limit: 100,
            run_count: 0,
            has_more_runs: false,
            uncertain_calls_included: false,
            attempt_count: 0,
            sent_attempt_count: 0,
            fallback_attempt_count: 0,
            prompt_tokens: 0,
            completion_tokens: 0,
            token_provenance: 'NOT_SENT',
            estimated_cost_usd: 0,
            cost_provenance: 'NOT_SENT',
            providers: [],
            models: [],
            budget_gates: null,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
    }),
  );
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.unstubAllGlobals();
});

describe('AISettingsScreen (Career Ledger #1842)', () => {
  it('renders contextual headers, scope summary, and Profile & backups action for Settings view', () => {
    const onOpenProfile = vi.fn();
    act(() => root.render(<AISettingsScreen {...makeProps({ view: 'settings', onOpenProfile })} />));

    expect(within(host).getByRole('heading', { level: 2, name: 'Workspace & AI settings' })).toBeTruthy();
    const scope = within(host).getByLabelText('Settings scope summary');
    expect(scope.textContent).toContain('Morgan Example');
    expect(scope.textContent).toContain('0 of 7');
    expect(scope.textContent).toContain('OFF · Review only');

    fireEvent.click(within(host).getByRole('button', { name: 'Profile & backups' }));
    expect(onOpenProfile).toHaveBeenCalledOnce();
  });

  it('preserves seven task fieldsets, fallback region contracts, and inline secret-prefix validation', () => {
    const onSave = vi.fn();
    const tasks: AISettingsTasks = {
      ...DEFAULT_TASKS,
      job_scoring: { provider: 'ollama', model: 'sk-should-not-pass' },
    };
    act(() => root.render(<AISettingsScreen {...makeProps({ aiTaskSettings: tasks, onSaveAITaskSettings: onSave })} />));

    const region = within(host).getByRole('region', { name: 'AI task settings' });
    expect(region.querySelectorAll('.ai-task-settings fieldset')).toHaveLength(7);

    const modelInput = within(region).getByLabelText('Job scoring model');
    expect(modelInput.getAttribute('aria-invalid')).toBe('true');
    expect(region.textContent).toContain('Enter a model ID, not an API key or secret token.');
    expect((within(region).getByRole('button', { name: 'Save AI task settings' }) as HTMLButtonElement).disabled).toBe(true);

    const fallbacks = within(region).getByRole('region', { name: 'No-AI fallback modes' });
    expect(fallbacks.querySelectorAll('li')).toHaveLength(7);
    expect(fallbacks.querySelector('[aria-label="Job scoring no-AI behavior"]')?.textContent).toContain('DETERMINISTIC');
    expect(fallbacks.querySelector('[aria-label="Free-form answers no-AI behavior"]')?.textContent).toContain('UNAVAILABLE');
  });

  it('renders EmptyState for no-profile and ErrorState with retry on settings read failure', () => {
    act(() => root.render(<AISettingsScreen {...makeProps({ profileId: '', aiSettingsProfileId: '', aiCostReady: false })} />));
    expect(within(host).getByRole('heading', { name: 'Select a profile to configure settings' })).toBeTruthy();

    const onRetry = vi.fn();
    act(() =>
      root.render(
        <AISettingsScreen
          {...makeProps({
            aiSettingsProfileId: '',
            aiSettingsReadError: { profileId: 'profile-1', message: 'Request rejected (503)' },
            onRetryLoadAISettings: onRetry,
          })}
        />,
      ),
    );
    const alert = within(host).getByRole('alert');
    expect(alert.textContent).toContain('Request rejected (503)');
    fireEvent.click(within(alert).getByRole('button', { name: 'Reload settings' }));
    expect(onRetry).toHaveBeenCalledOnce();
  });

  it('renders loading SkeletonRows cleanly for AI task settings and cost policy', () => {
    act(() =>
      root.render(
        <AISettingsScreen
          {...makeProps({
            aiSettingsLoading: true,
            aiCostLoading: true,
            aiCostReady: false,
          })}
        />,
      ),
    );
    expect(within(host).getByText('Loading AI task settings…')).toBeTruthy();
    expect(within(host).getByText('Loading AI cost policy…')).toBeTruthy();
    expect(within(host).getAllByRole('status', { name: 'Loading records' })).toHaveLength(2);
  });

  it('renders provider credential metadata, feedback, and scoped Save/Test/Delete actions', () => {
    const onTest = vi.fn();
    const onDelete = vi.fn();
    const onSave = vi.fn();
    act(() =>
      root.render(
        <AISettingsScreen
          {...makeProps({
            providerCredentials: [
              {
                provider: 'openai',
                configured: true,
                masked: '********abcd',
                created_at: '2026-12-19T12:00:00Z',
                updated_at: '2026-12-19T12:00:00Z',
                last_tested_at: '2026-12-20T09:00:00Z',
                last_test_status: 'FAILED',
                rotation_count: 1,
              },
            ],
            credentialDrafts: { openai: 'synthetic-key', anthropic: '' },
            providerCredentialFeedback: {
              openai: { status: 'FAILED', code: 'CREDENTIAL_PROVIDER_TIMEOUT' },
              anthropic: null,
            },
            onSaveProviderCredential: onSave,
            onTestProviderCredential: onTest,
            onDeleteProviderCredential: onDelete,
          })}
        />,
      ),
    );

    const credentials = within(host).getByRole('region', { name: 'Provider credentials' });
    const openai = within(credentials).getByRole('group', { name: 'OpenAI' });
    expect(openai.textContent).toContain('Configured · ********abcd · rotated 1 time');
    expect(within(openai).getByRole('alert').textContent).toContain('timed out');
    expect(within(openai).getByText('Check failed')).toBeTruthy();

    fireEvent.click(within(openai).getByRole('button', { name: 'Rotate credential' }));
    fireEvent.click(within(openai).getByRole('button', { name: 'Test connection' }));
    fireEvent.click(within(openai).getByRole('button', { name: 'Delete credential' }));
    expect(onSave).toHaveBeenCalledWith('openai');
    expect(onTest).toHaveBeenCalledWith('openai');
    expect(onDelete).toHaveBeenCalledWith('openai');
    expect(within(openai).getByRole('button', { name: 'Delete credential' }).className).toContain('ui-button-danger');
  });

  it('validates cost policy inline and preserves evaluation empty and consent states', () => {
    const onToggle = vi.fn();
    const onConfirm = vi.fn();
    const onSetCost = vi.fn();
    act(() => root.render(<AISettingsScreen {...makeProps({ onSetAICostValue: onSetCost })} />));

    const history = within(host).getByRole('region', { name: 'AI evaluation history' });
    expect(within(history).getByText('No saved AI evaluations for this profile.')).toBeTruthy();

    const minScore = within(host).getByLabelText('Minimum deterministic score');
    fireEvent.change(minScore, { target: { value: '120' } });
    expect(onSetCost).toHaveBeenCalledWith('minimum_score', 120);

    act(() =>
      root.render(
        <AISettingsScreen
          {...makeProps({
            aiCostPolicy: {
              minimum_score: 120,
              max_input_candidates: 5000,
              max_ai_candidates: 75,
              max_document_candidates: 20,
            },
            aiCostHistory: [
              {
                run_id: 'run-1',
                profile_version: 'abcdef1234567890',
                policy: {
                  minimum_score: 75,
                  max_input_candidates: 5000,
                  max_ai_candidates: 75,
                  max_document_candidates: 1,
                },
                task_provider: 'ollama',
                task_model: 'llama3.2:3b',
                created_at: '2026-12-20T10:00:00Z',
                evaluated_candidate_count: 1,
                document_candidate_ids: [],
                documents_created: 0,
                deterministic_matches_unchanged: true,
                evaluations: [
                  {
                    job_id: 'job-1',
                    title: 'Platform Engineer',
                    company: 'Northstar Metrics',
                    deterministic_score: 88,
                    category: 'REVIEW',
                    rationale: 'Verify distributed systems scope.',
                    input_status: 'CURRENT',
                    document_reviewed: false,
                  },
                ],
              },
            ],
            onToggleDocumentReviewConsent: onToggle,
            onConfirmDocumentReview: onConfirm,
          })}
        />,
      ),
    );

    expect(within(host).getByLabelText('Minimum deterministic score').getAttribute('aria-invalid')).toBe('true');
    const results = within(host).getByRole('region', { name: 'AI evaluation results' });
    const confirmBtn = within(results).getByRole('button', { name: 'Confirm review and open job' }) as HTMLButtonElement;
    expect(confirmBtn.disabled).toBe(true);
    fireEvent.click(within(results).getByLabelText('I reviewed this AI result and approve document preparation'));
    expect(onToggle).toHaveBeenCalledWith('run-1:job-1', true);
  });
});
