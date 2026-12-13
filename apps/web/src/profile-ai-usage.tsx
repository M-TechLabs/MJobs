import React, { useEffect, useRef, useState } from 'react';
import { api } from './api';

export type ProfileAIUsage = {
  profile_id: string;
  coverage: string;
  run_limit: number;
  run_count: number;
  has_more_runs: boolean;
  uncertain_calls_included: boolean;
  attempt_count: number;
  sent_attempt_count: number;
  fallback_attempt_count: number;
  prompt_tokens: number | null;
  completion_tokens: number | null;
  token_provenance: string;
  estimated_cost_usd: number | null;
  cost_provenance: string;
  providers: string[];
  models: string[];
};

function count(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
}

function cost(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0;
}

function shownCount(value: unknown): string {
  return count(value) ? value.toLocaleString() : 'unavailable';
}

function shownTokens(value: unknown, provenance: unknown, sentAttempts: unknown): string {
  if (provenance === 'NOT_SENT' && sentAttempts === 0) return '0 (no sent calls)';
  return provenance === 'COMPLETE' && count(value) ? value.toLocaleString() : 'unavailable';
}

function shownCost(value: unknown, provenance: unknown, sentAttempts: unknown): string {
  if (provenance === 'NOT_SENT' && sentAttempts === 0) return '$0.000000 (no sent calls)';
  if (provenance !== 'COMPLETE' || !cost(value)) return 'unavailable';
  return new Intl.NumberFormat(undefined, { style: 'currency', currency: 'USD', maximumFractionDigits: 6 }).format(value);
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
  return <section aria-label="Profile AI evaluation usage">
    <h3>Profile AI usage</h3>
    {loading && <p role="status">Loading profile AI usage…</p>}
    {!profileId && <p className="muted">Select a profile to view its AI usage.</p>}
    {error && <p role="alert">Profile AI usage is unavailable. Refresh the view to try again.</p>}
    {usage && <>
      <p className="muted">Completed evaluation runs: {shownCount(usage.run_count)} of the latest {shownCount(usage.run_limit)}{usage.has_more_runs ? ' (more runs exist)' : ''}. Coverage excludes uncertain calls.</p>
      <p aria-label="Profile AI usage totals" className="muted">
        Attempts: {shownCount(usage.attempt_count)} · Sent attempts: {shownCount(usage.sent_attempt_count)} · Fallback attempts: {shownCount(usage.fallback_attempt_count)}
        {' · '}Prompt tokens: {shownTokens(usage.prompt_tokens, usage.token_provenance, usage.sent_attempt_count)}
        {' · '}Completion tokens: {shownTokens(usage.completion_tokens, usage.token_provenance, usage.sent_attempt_count)}
        {' · '}Estimated cost: {shownCost(usage.estimated_cost_usd, usage.cost_provenance, usage.sent_attempt_count)}
      </p>
      {usage.providers.length > 0 && <p className="muted">Providers in this sample: {usage.providers.join(', ')}</p>}
      {usage.models.length > 0 && <p className="muted">Models in this sample: {usage.models.join(', ')}</p>}
    </>}
  </section>;
}
