import React, { useEffect, useRef, useState } from 'react';
import { api } from './api';

export type AIBudgetTaskGate = {
  task: string;
  ceiling_usd: number;
  warning_gate_usd: number;
};

export type AIBudgetProviderGate = {
  provider: string;
  ceiling_usd: number;
  warning_gate_usd: number;
};

export type AIBudgetGates = {
  status: string;
  warning_threshold_ratio: number | null;
  enforcement_scope: string;
  shared_admission_enabled: boolean;
  task_ceilings: AIBudgetTaskGate[];
  provider_ceilings: AIBudgetProviderGate[];
};

export type ProfileAIUsage = {
  profile_id: string;
  coverage: string;
  run_limit: number;
  run_count: number;
  has_more_runs: boolean;
  uncertain_calls_included: boolean;
  unrecorded_calls?: boolean;
  attempt_count: number;
  sent_attempt_count: number;
  fallback_attempt_count: number;
  prompt_tokens: number | null;
  completion_tokens: number | null;
  token_provenance: string;
  estimated_cost_usd: number | null;
  cost_provenance: string;
  actual_billed_cost_usd?: number | null;
  actual_billed_cost_provenance?: string;
  providers: string[];
  models: string[];
  budget_gates?: AIBudgetGates | null;
};

const KNOWN_AI_TASKS = new Set([
  'job_parsing',
  'job_scoring',
  'requirement_extraction',
  'resume_tailoring',
  'cover_letters',
  'free_form_answers',
  'company_summarization',
  'skill_gap_learning_plan',
]);

const KNOWN_AI_PROVIDERS = new Set([
  'ollama',
  'openai',
  'openai-compatible',
  'local',
  'azure-openai',
]);

const ENFORCEMENT_SCOPE_LABELS: Record<string, string> = {
  PROCESS_LOCAL_ONLY:
    'Process-local only (configured ceilings and warning gates apply per process; separate worker processes enforce their own local ceilings, not a shared cross-worker ledger).',
  SHARED_CONCURRENCY_AND_RATE_ONLY:
    'Shared admission enforces concurrency and rate across workers only; monetary budget ceilings and warning gates remain process-local (not a shared cross-worker ledger).',
  SHARED_ADMISSION_BLOCKS_LOCAL_BUDGETS:
    'Shared admission is active for concurrency and rate, so local monetary ceilings block admission fail-closed (monetary spend is not shared across workers).',
  SHARED_ADMISSION_LEDGER_BUDGETS:
    'Shared admission ledger enforces concurrency, rate, and monetary budget ceilings and warning gates across worker processes, with spend and warning state retained across RQ fork resets.',
};

function count(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
}

function cost(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0;
}

function positiveFinite(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value > 0;
}

function validWarningRatio(value: unknown): value is number {
  return positiveFinite(value) && value < 1;
}

function formatUsd(value: number): string {
  return new Intl.NumberFormat(undefined, { style: 'currency', currency: 'USD', maximumFractionDigits: 6 }).format(value);
}

function shownCount(value: unknown): string {
  return count(value) ? value.toLocaleString() : 'unavailable';
}

function shownAttempts(value: unknown, unrecorded: unknown): string {
  if (unrecorded !== true) return shownCount(value);
  return count(value) && value > 0 ? `at least ${value.toLocaleString()}` : 'unavailable';
}

function shownTokens(value: unknown, provenance: unknown, sentAttempts: unknown): string {
  if (provenance === 'NOT_SENT' && sentAttempts === 0) return '0 (no sent calls)';
  return provenance === 'COMPLETE' && count(value) ? value.toLocaleString() : 'unavailable';
}

function shownCost(value: unknown, provenance: unknown, sentAttempts: unknown): string {
  if (provenance === 'NOT_SENT' && sentAttempts === 0) return '$0.000000 (no sent calls)';
  if (provenance !== 'COMPLETE' || !cost(value)) return 'unavailable';
  return formatUsd(value);
}

function shownBilledCost(value: unknown, provenance: unknown, sentAttempts: unknown): string {
  if (provenance === 'NO_RECORDED_PROVIDER_ATTEMPT') return 'none recorded';
  if (provenance === 'NOT_SENT' && sentAttempts === 0) return '$0.000000 (no sent calls)';
  if (provenance === 'PROVIDER_REPORTED_USAGE_COST' && cost(value)) return `${formatUsd(value)} (USD provider-reported)`;
  return 'unavailable (USD only; non-USD not converted)';
}

type SanitizedGateRow = {
  name: string;
  ceiling_usd: number;
  warning_gate_usd: number;
};

type ParsedBudgetGates = {
  warning_threshold_ratio: number;
  enforcement_scope: string;
  task_ceilings: SanitizedGateRow[];
  provider_ceilings: SanitizedGateRow[];
};

function sanitizeGateRows(rows: unknown, key: 'task' | 'provider', allowed: Set<string>): SanitizedGateRow[] {
  if (!Array.isArray(rows)) return [];
  const result: SanitizedGateRow[] = [];
  const seen = new Set<string>();
  for (const row of rows) {
    if (!row || typeof row !== 'object') continue;
    const record = row as Record<string, unknown>;
    const name = record[key];
    if (typeof name !== 'string' || !allowed.has(name) || seen.has(name)) continue;
    if (!positiveFinite(record.ceiling_usd) || !positiveFinite(record.warning_gate_usd)) continue;
    seen.add(name);
    result.push({
      name,
      ceiling_usd: record.ceiling_usd,
      warning_gate_usd: record.warning_gate_usd,
    });
  }
  return result;
}

function parseBudgetGates(raw: unknown): ParsedBudgetGates | null {
  if (!raw || typeof raw !== 'object') return null;
  const gates = raw as Record<string, unknown>;
  if (gates.status !== 'AVAILABLE') return null;
  if (!validWarningRatio(gates.warning_threshold_ratio)) return null;
  if (typeof gates.shared_admission_enabled !== 'boolean') return null;
  if (typeof gates.enforcement_scope !== 'string' || !(gates.enforcement_scope in ENFORCEMENT_SCOPE_LABELS)) {
    return null;
  }
  if (!Array.isArray(gates.task_ceilings) || !Array.isArray(gates.provider_ceilings)) return null;
  return {
    warning_threshold_ratio: gates.warning_threshold_ratio,
    enforcement_scope: gates.enforcement_scope,
    task_ceilings: sanitizeGateRows(gates.task_ceilings, 'task', KNOWN_AI_TASKS),
    provider_ceilings: sanitizeGateRows(gates.provider_ceilings, 'provider', KNOWN_AI_PROVIDERS),
  };
}

function BudgetGateList({ label, rows, thresholdPct }: { label: string; rows: SanitizedGateRow[]; thresholdPct: string }) {
  if (rows.length === 0) return null;
  return <ul aria-label={label}>
    {rows.map(row => <li key={row.name}>
      {row.name}: ceiling {formatUsd(row.ceiling_usd)} · warning gate ({thresholdPct}) {formatUsd(row.warning_gate_usd)}
    </li>)}
  </ul>;
}

export function ProfileAIEvaluationUsage({ profileId, refreshToken = 0 }: { profileId: string; refreshToken?: number }) {
  const [result, setResult] = useState<ProfileAIUsage | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(false);
  const requestSequence = useRef(0);

  useEffect(() => {
    const sequence = ++requestSequence.current;
    let active = true;
    setResult(null);
    setError(false);
    if (!profileId) {
      setLoading(false);
      return () => { active = false; };
    }
    const controller = new AbortController();
    setLoading(true);
    void api<ProfileAIUsage>(`/profiles/${encodeURIComponent(profileId)}/ai-cost-plan/usage`, {
      signal: controller.signal,
    })
      .then(value => {
        const valid = value.profile_id === profileId
          && value.coverage === 'LATEST_COMPLETED_EVALUATION_RUNS'
          && count(value.run_limit) && value.run_limit >= 1 && value.run_limit <= 100
          && count(value.run_count) && value.run_count <= value.run_limit
          && typeof value.has_more_runs === 'boolean'
          && value.uncertain_calls_included === false
          && Array.isArray(value.providers) && Array.isArray(value.models);
        if (active && sequence === requestSequence.current && valid) setResult(value);
        else if (active && sequence === requestSequence.current) setError(true);
      })
      .catch(() => {
        if (active && !controller.signal.aborted && sequence === requestSequence.current) setError(true);
      })
      .finally(() => {
        if (active && sequence === requestSequence.current) setLoading(false);
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [profileId, refreshToken]);

  const usage = result?.profile_id === profileId ? result : null;
  const gates = usage ? parseBudgetGates(usage.budget_gates) : null;
  const thresholdPct = gates ? `${Number((gates.warning_threshold_ratio * 100).toFixed(2))}%` : null;
  return <section aria-label="Profile AI evaluation usage">
    <h3>Profile AI usage</h3>
    {loading && <p role="status">Loading profile AI usage…</p>}
    {!profileId && <p className="muted">Select a profile to view its AI usage.</p>}
    {error && <p role="alert">Profile AI usage is unavailable. Refresh the view to try again.</p>}
    {usage && <>
      <p className="muted">Completed evaluation runs: {shownCount(usage.run_count)} of the latest {shownCount(usage.run_limit)}{usage.has_more_runs ? ' (more runs exist)' : ''}. Coverage excludes uncertain calls.{usage.unrecorded_calls === true ? ' Some calls in this sample have no usage receipt.' : ''}</p>
      <p aria-label="Profile AI usage totals" className="muted">
        Attempts: {shownAttempts(usage.attempt_count, usage.unrecorded_calls)} · Sent attempts: {shownAttempts(usage.sent_attempt_count, usage.unrecorded_calls)} · Fallback attempts: {shownAttempts(usage.fallback_attempt_count, usage.unrecorded_calls)}
        {' · '}Prompt tokens: {shownTokens(usage.prompt_tokens, usage.token_provenance, usage.sent_attempt_count)}
        {' · '}Completion tokens: {shownTokens(usage.completion_tokens, usage.token_provenance, usage.sent_attempt_count)}
        {' · '}Estimated cost: {shownCost(usage.estimated_cost_usd, usage.cost_provenance, usage.sent_attempt_count)}
        {' · '}Actual billed cost: {shownBilledCost(usage.actual_billed_cost_usd, usage.actual_billed_cost_provenance, usage.sent_attempt_count)}
      </p>
      {usage.providers.length > 0 && <p className="muted">Providers in this sample: {usage.providers.join(', ')}</p>}
      {usage.models.length > 0 && <p className="muted">Models in this sample: {usage.models.join(', ')}</p>}
      <section aria-label="Configured AI budget warning gates">
        <h4>Configured AI budget warning gates</h4>
        {!gates || !thresholdPct ? (
          <p className="muted">Budget warning gates: unavailable.</p>
        ) : (
          <>
            <p className="muted">Enforcement scope: {ENFORCEMENT_SCOPE_LABELS[gates.enforcement_scope]}</p>
            {gates.task_ceilings.length === 0 && gates.provider_ceilings.length === 0 ? (
              <p className="muted">
                No task or provider budget ceilings configured in this API process. Warning threshold when configured: {thresholdPct}.
              </p>
            ) : (
              <>
                <BudgetGateList label="Task budget warning gates" rows={gates.task_ceilings} thresholdPct={thresholdPct} />
                <BudgetGateList label="Provider budget warning gates" rows={gates.provider_ceilings} thresholdPct={thresholdPct} />
              </>
            )}
            <p className="muted">
              Scope note: configured ceilings and warning gates reflect server configuration only, not profile-scoped spend or other profiles&apos; spend. The LLM Telemetry dashboard below shows only this profile&apos;s recorded evaluation receipts, not live process or ledger spend or warning totals.
            </p>
          </>
        )}
      </section>
    </>}
  </section>;
}
