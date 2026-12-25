// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { getByRole, queryByRole } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ProfileAIEvaluationUsage, type AIBudgetGates, type ProfileAIUsage } from './profile-ai-usage';

const { apiMock } = vi.hoisted(() => ({ apiMock: vi.fn() }));
vi.mock('./api', () => ({ api: apiMock }));

const emptyUsage = (profileId: string, overrides: Partial<ProfileAIUsage> = {}): ProfileAIUsage => ({
  profile_id: profileId, coverage: 'LATEST_COMPLETED_EVALUATION_RUNS', run_limit: 100,
  run_count: 0, has_more_runs: false, uncertain_calls_included: false,
  attempt_count: 0, sent_attempt_count: 0, fallback_attempt_count: 0,
  prompt_tokens: null, completion_tokens: null, token_provenance: 'NOT_SENT',
  estimated_cost_usd: null, cost_provenance: 'NOT_SENT', providers: [], models: [], ...overrides,
});

let container: HTMLDivElement;
let root: Root;
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  apiMock.mockReset();
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
});
afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
});
async function render(profileId: string, refreshToken = 0) {
  await act(async () => root.render(<ProfileAIEvaluationUsage profileId={profileId} refreshToken={refreshToken}/>));
}

describe('profile AI usage aggregate', () => {
  it('shows bounded coverage and distinguishes measured zero from unknown totals', async () => {
    apiMock.mockResolvedValueOnce(emptyUsage('profile-a', {
      run_count: 100, has_more_runs: true, attempt_count: 4, sent_attempt_count: 2,
      fallback_attempt_count: 1, prompt_tokens: null, completion_tokens: null,
      token_provenance: 'INCOMPLETE', estimated_cost_usd: null, cost_provenance: 'INCOMPLETE',
      providers: ['openai'], models: ['model-a'],
    }));
    await render('profile-a');
    const section = getByRole(container, 'region', { name: 'Profile AI evaluation usage' });
    expect(section.textContent).toContain('latest 100 (more runs exist)');
    expect(section.textContent).toContain('Attempts: 4 · Sent attempts: 2 · Fallback attempts: 1');
    expect(section.textContent).toContain('Prompt tokens: unavailable');
    expect(section.textContent).toContain('Estimated cost: unavailable');
    expect(section.textContent).toContain('Providers in this sample: openai');

    apiMock.mockResolvedValueOnce(emptyUsage('profile-a', {
      token_provenance: 'COMPLETE', prompt_tokens: 0, completion_tokens: 0,
      cost_provenance: 'COMPLETE', estimated_cost_usd: 0,
    }));
    await render('profile-a', 1);
    expect(getByRole(container, 'region', { name: 'Profile AI evaluation usage' }).textContent)
      .toContain('Prompt tokens: 0 · Completion tokens: 0 · Estimated cost: $0.00');
  });

  it('never presents unrecorded calls as zero or as no sent calls', async () => {
    apiMock.mockResolvedValueOnce(emptyUsage('profile-a', {
      run_count: 1, unrecorded_calls: true, token_provenance: 'INCOMPLETE', cost_provenance: 'INCOMPLETE',
    }));
    await render('profile-a');
    const text = getByRole(container, 'region', { name: 'Profile AI evaluation usage' }).textContent;
    expect(text).toContain('Attempts: unavailable · Sent attempts: unavailable · Fallback attempts: unavailable');
    expect(text).toContain('Prompt tokens: unavailable · Completion tokens: unavailable · Estimated cost: unavailable');
    expect(text).toContain('Some calls in this sample have no usage receipt.');
    expect(text).not.toContain('no sent calls');
  });

  it('clears old-profile data and ignores a late response for that profile', async () => {
    let resolveOld!: (value: ProfileAIUsage) => void;
    apiMock.mockReturnValueOnce(new Promise<ProfileAIUsage>(resolve => { resolveOld = resolve; }));
    await render('profile-old');
    const oldSignal = apiMock.mock.calls[0][1].signal as AbortSignal;
    apiMock.mockResolvedValueOnce(emptyUsage('profile-new', { run_count: 3 }));
    await render('profile-new');
    expect(oldSignal.aborted).toBe(true);
    expect(getByRole(container, 'region', { name: 'Profile AI evaluation usage' }).textContent).toContain('Completed evaluation runs: 3');
    await act(async () => resolveOld(emptyUsage('profile-old', { run_count: 99 })));
    expect(getByRole(container, 'region', { name: 'Profile AI evaluation usage' }).textContent).toContain('Completed evaluation runs: 3');
    expect(queryByRole(container, 'alert')).toBeNull();
  });

  it('aborts a replaced same-profile request and ignores its out-of-order result', async () => {
    let resolveOld!: (value: ProfileAIUsage) => void;
    apiMock.mockReturnValueOnce(new Promise<ProfileAIUsage>(resolve => { resolveOld = resolve; }));
    await render('profile-a');
    const oldSignal = apiMock.mock.calls[0][1].signal as AbortSignal;

    apiMock.mockResolvedValueOnce(emptyUsage('profile-a', { run_count: 4 }));
    await render('profile-a', 1);
    expect(oldSignal.aborted).toBe(true);
    const section = getByRole(container, 'region', { name: 'Profile AI evaluation usage' });
    expect(section.textContent).toContain('Completed evaluation runs: 4');

    await act(async () => resolveOld(emptyUsage('profile-a', { run_count: 99 })));
    expect(section.textContent).toContain('Completed evaluation runs: 4');
    expect(section.textContent).not.toContain('Completed evaluation runs: 99');
    expect(queryByRole(container, 'alert')).toBeNull();
  });

  it('aborts the active profile request on unmount', async () => {
    apiMock.mockReturnValueOnce(new Promise<ProfileAIUsage>(() => {}));
    await render('profile-a');
    const signal = apiMock.mock.calls[0][1].signal as AbortSignal;

    await act(async () => root.render(null));

    expect(signal.aborted).toBe(true);
  });

  it('hides failed or mismatched profile results instead of retaining prior totals', async () => {
    apiMock.mockResolvedValueOnce(emptyUsage('profile-a', { run_count: 8 }));
    await render('profile-a');
    apiMock.mockRejectedValueOnce(new Error('private transport detail'));
    await render('profile-b');
    expect(getByRole(container, 'alert').textContent).toContain('Profile AI usage is unavailable');
    expect(container.textContent).not.toContain('Completed evaluation runs: 8');

    apiMock.mockResolvedValueOnce(emptyUsage('different-profile', { run_count: 500 }));
    await render('profile-b', 1);
    expect(getByRole(container, 'alert').textContent).toContain('Profile AI usage is unavailable');
    expect(container.textContent).not.toContain('Completed evaluation runs: 500');
  });

  it('renders canonical task/provider ceilings and warning gates with honest scope labels', async () => {
    const budgetGates: AIBudgetGates = {
      status: 'AVAILABLE',
      warning_threshold_ratio: 0.8,
      enforcement_scope: 'PROCESS_LOCAL_ONLY',
      shared_admission_enabled: false,
      task_ceilings: [{
        task: 'job_scoring',
        ceiling_usd: 1.25,
        warning_gate_usd: 1.0,
      }],
      provider_ceilings: [{
        provider: 'openai-compatible',
        ceiling_usd: 0.75,
        warning_gate_usd: 0.6,
      }],
    };
    apiMock.mockResolvedValueOnce(emptyUsage('profile-a', { budget_gates: budgetGates }));
    await render('profile-a');

    const gatesSection = getByRole(container, 'region', { name: 'Configured AI budget warning gates' });
    expect(gatesSection.textContent).toContain('Process-local only');
    expect(gatesSection.textContent).toContain('not a shared cross-worker ledger');
    expect(gatesSection.textContent).toContain('job_scoring: ceiling $1.25 · warning gate (80%) $1.00');
    expect(gatesSection.textContent).toContain('openai-compatible: ceiling $0.75 · warning gate (80%) $0.60');
    expect(gatesSection.textContent).not.toContain('warning reached');
    expect(gatesSection.textContent).not.toContain('warning not triggered');
    expect(gatesSection.textContent).toContain("other profiles' spend");
    expect(gatesSection.textContent).toContain("only this profile's recorded evaluation receipts");
    expect(gatesSection.textContent).toContain('not live process or ledger spend or warning totals');
    expect(gatesSection.textContent).not.toContain('Live process/ledger spend and warning totals appear');

    apiMock.mockResolvedValueOnce(emptyUsage('profile-a', {
      budget_gates: {
        status: 'AVAILABLE',
        warning_threshold_ratio: 0.8,
        enforcement_scope: 'SHARED_ADMISSION_BLOCKS_LOCAL_BUDGETS',
        shared_admission_enabled: true,
        task_ceilings: [],
        provider_ceilings: [],
      },
    }));
    await render('profile-a', 1);
    expect(getByRole(container, 'region', { name: 'Configured AI budget warning gates' }).textContent)
      .toContain('local monetary ceilings block admission fail-closed');

    apiMock.mockResolvedValueOnce(emptyUsage('profile-a', {
      budget_gates: {
        status: 'AVAILABLE',
        warning_threshold_ratio: 0.8,
        enforcement_scope: 'SHARED_ADMISSION_LEDGER_BUDGETS',
        shared_admission_enabled: true,
        task_ceilings: [{
          task: 'job_scoring',
          ceiling_usd: 0.5,
          warning_gate_usd: 0.4,
        }],
        provider_ceilings: [],
      },
    }));
    await render('profile-a', 2);
    const sharedLedgerText = getByRole(container, 'region', {
      name: 'Configured AI budget warning gates',
    }).textContent;
    expect(sharedLedgerText).toContain('Shared admission ledger enforces');
    expect(sharedLedgerText).toContain('retained across RQ fork resets');
    expect(sharedLedgerText).toContain('job_scoring: ceiling $0.50 · warning gate (80%) $0.40');
  });

  it('omits alias-only, unknown, and malformed gate rows and treats missing gates as unavailable', async () => {
    apiMock.mockResolvedValueOnce(emptyUsage('profile-a', {
      budget_gates: {
        status: 'AVAILABLE',
        warning_threshold_ratio: 0.75,
        enforcement_scope: 'SHARED_CONCURRENCY_AND_RATE_ONLY',
        shared_admission_enabled: true,
        task_ceilings: [
          { task: 'unknown_secret_task', ceiling_usd: 5, warning_gate_usd: 3.75 },
          { task: 'job_scoring', ceiling_usd: Number.NaN, warning_gate_usd: 1 },
        ],
        provider_ceilings: [
          { provider: 'azure', ceiling_usd: 4, warning_gate_usd: 3.0 },
          { provider: 'private-vendor', ceiling_usd: 10, warning_gate_usd: 7.5 },
          { provider: 'azure-openai', ceiling_usd: 2, warning_gate_usd: 1.5 },
        ],
      },
    }));
    await render('profile-a');

    const gatesSection = getByRole(container, 'region', { name: 'Configured AI budget warning gates' });
    expect(gatesSection.textContent).toContain('Shared admission enforces concurrency and rate across workers only');
    expect(gatesSection.textContent).not.toContain('unknown_secret_task');
    expect(gatesSection.textContent).not.toContain('private-vendor');
    expect(gatesSection.textContent).not.toContain('job_scoring');
    expect(gatesSection.textContent).not.toContain('azure: ceiling');
    expect(gatesSection.textContent).toContain('azure-openai: ceiling $2.00 · warning gate (75%) $1.50');

    apiMock.mockResolvedValueOnce(emptyUsage('profile-a'));
    await render('profile-a', 1);
    expect(getByRole(container, 'region', { name: 'Configured AI budget warning gates' }).textContent)
      .toContain('Budget warning gates: unavailable.');
  });

  it('displays actual billed cost with USD provenance and fails closed when unavailable', async () => {
    apiMock.mockResolvedValueOnce(emptyUsage('profile-a', {
      run_count: 1,
      attempt_count: 1,
      sent_attempt_count: 1,
      actual_billed_cost_usd: 0.012345,
      actual_billed_cost_provenance: 'PROVIDER_REPORTED_USAGE_COST',
    }));
    await render('profile-a');
    expect(getByRole(container, 'region', { name: 'Profile AI evaluation usage' }).textContent)
      .toContain('Actual billed cost: $0.012345 (USD provider-reported)');

    apiMock.mockResolvedValueOnce(emptyUsage('profile-a', {
      run_count: 1,
      attempt_count: 1,
      sent_attempt_count: 1,
      actual_billed_cost_usd: null,
      actual_billed_cost_provenance: 'UNAVAILABLE',
    }));
    await render('profile-a', 1);
    expect(getByRole(container, 'region', { name: 'Profile AI evaluation usage' }).textContent)
      .toContain('Actual billed cost: unavailable (USD only; non-USD not converted)');
  });
});
