import React, { useEffect, useRef, useState } from 'react';
import { api } from './api';

export type ProviderTelemetry = {
  provider: string;
  active_concurrency?: number;
  concurrency_limit?: number;
  total_calls: number;
  total_tokens: number;
  total_cost_usd: number;
  unknown_usage_calls?: number;
  unknown_cost_calls?: number;
  error_rate: number;
  incomplete?: boolean;
};

export type TaskUsage = {
  total_calls: number;
  successful_calls: number;
  failed_calls: number;
  total_prompt_tokens: number;
  total_completion_tokens: number;
  total_tokens: number;
  total_cost_usd: number;
  unknown_usage_calls?: number;
  unknown_cost_calls?: number;
  avg_latency_ms: number;
  incomplete?: boolean;
};

export type AttemptRecord = {
  attempt_id: string;
  task: string;
  provider: string;
  model: string;
  latency_ms: number;
  status: 'SUCCESS' | 'FAILED' | 'RATE_LIMITED' | 'FALLBACK' | 'BUDGET_STOP';
  prompt_tokens: number | null;
  completion_tokens: number | null;
  total_tokens: number | null;
  estimated_cost: number | null;
  usage_provenance?: "PROVIDER_REPORTED" | "PARTIAL" | "UNAVAILABLE" | "NOT_SENT";
  cost_provenance?: "PRICE_TABLE_ESTIMATE" | "LOCAL_ZERO" | "UNAVAILABLE" | "NOT_SENT";
  request_sent?: boolean;
  fallback_reason?: string | null;
  error_code?: string | null;
  timestamp_utc: string;
};

export type LLMTelemetryDashboardProps = {
  totalCalls?: number;
  successfulCalls?: number;
  failedCalls?: number;
  unrecordedCalls?: boolean;
  tokenProvenance?: string;
  costProvenance?: string;
  activeConcurrency?: number;
  globalConcurrencyLimit?: number;
  totalPromptTokens?: number | null;
  totalCompletionTokens?: number | null;
  totalTokens?: number | null;
  totalCostUsd?: number | null;
  actualBilledCostUsd?: number | null;
  actualBilledCostProvenance?: string | null;
  enforcementScope?: string | null;
  unknownUsageCalls?: number;
  unknownCostCalls?: number;
  budgetCeilingUsd?: number | null;
  budgetRemainingUsd?: number | null;
  budgetWarningTriggered?: boolean;
  byProvider?: Record<string, ProviderTelemetry>;
  byTask?: Record<string, TaskUsage>;
  recentAttempts?: AttemptRecord[];
};

function TelemetryCell({ label, children, style }: {
  label: string;
  children: React.ReactNode;
  style?: React.CSSProperties;
}) {
  return (
    <td role="cell" style={style}>
      <span className="llm-telemetry-cell-label" aria-hidden="true">{label}</span>
      <span>{children}</span>
    </td>
  );
}

export function LLMTelemetryDashboard({
  totalCalls = 0,
  successfulCalls = 0,
  failedCalls = 0,
  unrecordedCalls = false,
  tokenProvenance,
  costProvenance,
  activeConcurrency,
  globalConcurrencyLimit,
  totalPromptTokens = 0,
  totalCompletionTokens = 0,
  totalTokens = 0,
  totalCostUsd = 0.0,
  actualBilledCostUsd = null,
  actualBilledCostProvenance = null,
  enforcementScope = null,
  unknownUsageCalls = 0,
  unknownCostCalls = 0,
  budgetCeilingUsd = null,
  budgetRemainingUsd = null,
  budgetWarningTriggered = false,
  byProvider = {},
  byTask = {},
  recentAttempts = [],
}: LLMTelemetryDashboardProps) {
  const [selectedTab, setSelectedTab] = useState<'OVERVIEW' | 'PROVIDERS' | 'TASKS' | 'ATTEMPTS'>('OVERVIEW');

  const isTokensIncomplete = unrecordedCalls || totalTokens == null || totalPromptTokens == null || totalCompletionTokens == null || tokenProvenance === 'INCOMPLETE';
  const isCostIncomplete = unrecordedCalls || totalCostUsd == null || costProvenance === 'INCOMPLETE';
  const showConcurrency = typeof activeConcurrency === 'number' && typeof globalConcurrencyLimit === 'number';
  const showProviderConcurrency = Object.values(byProvider).some(
    (p) => typeof p.active_concurrency === 'number' && typeof p.concurrency_limit === 'number'
  );
  const successRate = totalCalls > 0 ? (successfulCalls / totalCalls) * 100 : 100;
  const budgetUsagePercent =
    budgetCeilingUsd != null && budgetCeilingUsd > 0 && totalCostUsd != null
      ? Math.min(100, (totalCostUsd / budgetCeilingUsd) * 100)
      : 0;

  return (
    <section
      className="panel llm-telemetry-dashboard-panel"
      role="region"
      aria-label="LLM Telemetry and Cost Dashboard"
      data-testid="llm-telemetry-panel"
    >
      <div className="toolbar">
        <div>
          <span className="eyebrow">AI TELEMETRY & COST MONITOR (MJ-REF-015)</span>
          <h3>LLM Token, Cost & Concurrency Telemetry</h3>
        </div>
        <div style={{ display: 'flex', gap: '0.5rem', alignItems: 'center' }}>
          {budgetWarningTriggered && (
            <span
              className="tag warn"
              data-testid="budget-warning-tag"
              title="Budget warning threshold reached (>80%)"
            >
              ⚠️ Budget Warning
            </span>
          )}
          <span
            className={`status ${budgetWarningTriggered || unknownCostCalls > 0 || isCostIncomplete || isTokensIncomplete ? 'warn' : 'good'}`}
            data-testid="total-cost-status"
          >
            {isCostIncomplete
              ? 'Cost: incomplete'
              : `Known cost: $${totalCostUsd.toFixed(4)}`}
          </span>
        </div>
      </div>

      {unrecordedCalls && (
        <p role="status" className="description" data-testid="unrecorded-calls-warning">
          Incomplete: one or more completed runs have no usage receipt. Totals that include unrecorded calls are marked incomplete.
        </p>
      )}

      <p className="description">
        Recorded AI attempts show provider, model, latency, known token use, and estimated cost.
        Unknown usage or pricing is labeled below. Prompt text and candidate PII are not stored here.
        {actualBilledCostProvenance && (
          <>
            {' '}Actual billed cost:{' '}
            {actualBilledCostProvenance === 'PROVIDER_REPORTED_USAGE_COST' && typeof actualBilledCostUsd === 'number' && Number.isFinite(actualBilledCostUsd)
              ? `$${actualBilledCostUsd.toFixed(6)} (USD provider-reported)`
              : actualBilledCostProvenance === 'NO_RECORDED_PROVIDER_ATTEMPT'
                ? 'none recorded'
                : 'unavailable (USD only; non-USD not converted)'}
            .
          </>
        )}
        {enforcementScope && (
          <> Scope: {enforcementScope}.</>
        )}
      </p>

      {/* KPI Cards */}
      <div
        className="kpi-grid"
        style={{
          display: 'grid',
          gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))',
          gap: '0.75rem',
          marginBottom: '1rem',
        }}
      >
        {/* Cost & Budget */}
        <div
          className="kpi-card"
          style={{
            padding: '0.75rem',
            backgroundColor: budgetWarningTriggered ? 'var(--warning-bg)' : 'var(--surface-subtle)',
            border: budgetWarningTriggered ? '1px solid var(--warning-bg)' : '1px solid var(--border)',
            borderRadius: '6px',
          }}
        >
          <span style={{ fontSize: '0.75rem', fontWeight: 600, color: 'var(--muted)' }}>
            KNOWN ESTIMATED SPEND
          </span>
          <div style={{ fontSize: '1.25rem', fontWeight: 700, margin: '0.25rem 0' }} data-testid="kpi-total-cost">
            {totalCostUsd == null
              ? `Incomplete${unknownCostCalls > 0 ? ` (${unknownCostCalls} unknown)` : ''}`
              : `${unrecordedCalls || costProvenance === 'INCOMPLETE' ? 'Incomplete · ' : ''}$${totalCostUsd.toFixed(4)}${unknownCostCalls > 0 ? ` + ${unknownCostCalls} unknown` : ""}`}
          </div>
          <div style={{ fontSize: '0.75rem', color: 'var(--muted)' }}>
            {budgetCeilingUsd != null
              ? `Budget: $${budgetCeilingUsd.toFixed(2)} ($${(budgetRemainingUsd ?? 0).toFixed(2)} ${unknownCostCalls > 0 ? "known-cost headroom; unknown costs excluded" : "left"})`
              : null}
          </div>
          {budgetCeilingUsd != null && (
            <div
              style={{
                width: '100%',
                height: '6px',
                backgroundColor: 'var(--surface-subtle)',
                borderRadius: '3px',
                overflow: 'hidden',
                marginTop: '0.4rem',
              }}
            >
              <div
                style={{
                  width: `${budgetUsagePercent}%`,
                  height: '100%',
                  backgroundColor: budgetUsagePercent >= 80 ? 'var(--warning)' : 'var(--info)',
                }}
              />
            </div>
          )}
        </div>

        {/* Tokens */}
        <div
          className="kpi-card"
          style={{
            padding: '0.75rem',
            backgroundColor: 'var(--surface-subtle)',
            border: '1px solid var(--border)',
            borderRadius: '6px',
          }}
        >
          <span style={{ fontSize: '0.75rem', fontWeight: 600, color: 'var(--muted)' }}>
            TOKEN CONSUMPTION
          </span>
          <div style={{ fontSize: '1.25rem', fontWeight: 700, margin: '0.25rem 0' }} data-testid="kpi-total-tokens">
            {totalTokens == null
              ? `Incomplete${unknownUsageCalls > 0 ? ` (${unknownUsageCalls} unknown)` : ''}`
              : `${unrecordedCalls || tokenProvenance === 'INCOMPLETE' ? 'Incomplete · ' : ''}${totalTokens.toLocaleString()}${unknownUsageCalls > 0 ? ` + ${unknownUsageCalls} unknown calls` : ""}`}
          </div>
          <span style={{ fontSize: '0.75rem', color: 'var(--muted)' }}>
            Prompt: {totalPromptTokens == null || unrecordedCalls ? 'incomplete' : totalPromptTokens.toLocaleString()} • Completion: {totalCompletionTokens == null || unrecordedCalls ? 'incomplete' : totalCompletionTokens.toLocaleString()}
          </span>
        </div>

        {/* Concurrency */}
        {showConcurrency && (
          <div
            className="kpi-card"
            style={{
              padding: '0.75rem',
              backgroundColor: 'var(--surface-subtle)',
              border: '1px solid var(--border)',
              borderRadius: '6px',
            }}
          >
            <span style={{ fontSize: '0.75rem', fontWeight: 600, color: 'var(--muted)' }}>
              ACTIVE CONCURRENCY
            </span>
            <div style={{ fontSize: '1.25rem', fontWeight: 700, margin: '0.25rem 0' }} data-testid="kpi-concurrency">
              {activeConcurrency} / {globalConcurrencyLimit}
            </div>
            <span style={{ fontSize: '0.75rem', color: 'var(--muted)' }}>
              Global slot saturation: {((activeConcurrency / Math.max(1, globalConcurrencyLimit)) * 100).toFixed(0)}%
            </span>
          </div>
        )}

        {/* Reliability */}
        <div
          className="kpi-card"
          style={{
            padding: '0.75rem',
            backgroundColor: 'var(--surface-subtle)',
            border: '1px solid var(--border)',
            borderRadius: '6px',
          }}
        >
          <span style={{ fontSize: '0.75rem', fontWeight: 600, color: 'var(--muted)' }}>
            REQUEST SUCCESS RATE
          </span>
          <div style={{ fontSize: '1.25rem', fontWeight: 700, margin: '0.25rem 0' }} data-testid="kpi-success-rate">
            {unrecordedCalls ? 'Incomplete' : `${successRate.toFixed(1)}%`}
          </div>
          <span style={{ fontSize: '0.75rem', color: 'var(--muted)' }}>
            {unrecordedCalls
              ? totalCalls > 0
                ? `at least ${successfulCalls} succeeded • at least ${failedCalls} failed (incomplete)`
                : 'unavailable (unrecorded calls)'
              : `${successfulCalls} succeeded • ${failedCalls} failed`}
          </span>
        </div>
      </div>

      {/* Tabs */}
      <div
        className="tab-bar"
        role="tablist"
        style={{ display: 'flex', flexWrap: 'wrap', gap: '0.5rem', marginBottom: '1rem' }}
      >
        {(['OVERVIEW', 'PROVIDERS', 'TASKS', 'ATTEMPTS'] as const).map((tab) => (
          <button
            key={tab}
            type="button"
            role="tab"
            aria-selected={selectedTab === tab}
            onClick={() => setSelectedTab(tab)}
            style={{
              padding: '0.4rem 0.8rem',
              borderRadius: '4px',
              border: selectedTab === tab ? '1px solid var(--info)' : '1px solid var(--border)',
              backgroundColor: selectedTab === tab ? 'var(--info)' : 'var(--surface)',
              color: selectedTab === tab ? 'var(--surface)' : 'var(--text)',
              fontWeight: 600,
              fontSize: '0.8125rem',
              cursor: 'pointer',
            }}
          >
            {tab.charAt(0) + tab.slice(1).toLowerCase()}
          </button>
        ))}
      </div>

      {/* Tab 1: Providers Breakdown */}
      {(selectedTab === 'OVERVIEW' || selectedTab === 'PROVIDERS') && (
        <div style={{ marginBottom: '1.5rem' }}>
          <h4>Provider Concurrency & Cost</h4>
          <div className="llm-telemetry-table-region" role="region" aria-label="Provider concurrency and cost">
            <table className="table llm-telemetry-table" role="table" style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.875rem' }}>
              <thead role="rowgroup">
                <tr role="row" style={{ borderBottom: '2px solid var(--surface-subtle)', textAlign: 'left' }}>
                  <th scope="col" role="columnheader" style={{ padding: '0.5rem' }}>Provider</th>
                  {showProviderConcurrency && <th scope="col" role="columnheader" style={{ padding: '0.5rem' }}>Active / Limit</th>}
                  <th scope="col" role="columnheader" style={{ padding: '0.5rem' }}>Total Calls</th>
                  <th scope="col" role="columnheader" style={{ padding: '0.5rem' }}>Total Tokens</th>
                  <th scope="col" role="columnheader" style={{ padding: '0.5rem' }}>Total Cost</th>
                  <th scope="col" role="columnheader" style={{ padding: '0.5rem' }}>Error Rate</th>
                </tr>
              </thead>
              <tbody role="rowgroup">
                {Object.keys(byProvider).length === 0 ? (
                  <tr role="row">
                    <td role="cell" colSpan={showProviderConcurrency ? 6 : 5} style={{ padding: '1rem', textAlign: 'center', color: 'var(--muted)' }}>
                      {unrecordedCalls ? 'Incomplete: one or more completed runs have no usage receipt.' : 'No provider activity recorded yet.'}
                    </td>
                  </tr>
                ) : (
                  Object.values(byProvider).map((p) => {
                    const rowIncomplete = Boolean(p.incomplete || unrecordedCalls);
                    return (
                    <tr role="row" key={p.provider} style={{ borderBottom: '1px solid var(--surface-subtle)' }}>
                      <TelemetryCell label="Provider" style={{fontWeight: 600}}>{p.provider}</TelemetryCell>
                      {showProviderConcurrency && (
                        <TelemetryCell label="Active / Limit">
                          {typeof p.active_concurrency === 'number' && typeof p.concurrency_limit === 'number'
                            ? `${p.active_concurrency} / ${p.concurrency_limit}`
                            : '—'}
                        </TelemetryCell>
                      )}
                      <TelemetryCell label="Total Calls">{rowIncomplete ? `at least ${p.total_calls} (incomplete)` : p.total_calls}</TelemetryCell>
                      <TelemetryCell label="Total Tokens">{p.total_tokens.toLocaleString()}{rowIncomplete ? ' (incomplete)' : p.unknown_usage_calls ? ` + ${p.unknown_usage_calls} unknown` : ""}</TelemetryCell>
                      <TelemetryCell label="Total Cost">${p.total_cost_usd.toFixed(4)}{rowIncomplete ? ' (incomplete)' : p.unknown_cost_calls ? ` + ${p.unknown_cost_calls} unknown` : ""}</TelemetryCell>
                      <TelemetryCell label="Error Rate">
                        <span className={`status ${rowIncomplete ? 'warn' : p.error_rate === 0 ? 'good' : 'bad'}`}>
                          {rowIncomplete ? 'incomplete' : `${(p.error_rate * 100).toFixed(1)}%`}
                        </span>
                      </TelemetryCell>
                    </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Tab 2: Task Usage */}
      {(selectedTab === 'OVERVIEW' || selectedTab === 'TASKS') && (
        <div style={{ marginBottom: '1.5rem' }}>
          <h4>Task-Level Resource Consumption</h4>
          <div className="llm-telemetry-table-region" role="region" aria-label="Task-level resource consumption">
            <table className="table llm-telemetry-table" role="table" style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.875rem' }}>
              <thead role="rowgroup">
                <tr role="row" style={{ borderBottom: '2px solid var(--surface-subtle)', textAlign: 'left' }}>
                  <th scope="col" role="columnheader" style={{ padding: '0.5rem' }}>Task</th>
                  <th scope="col" role="columnheader" style={{ padding: '0.5rem' }}>Calls</th>
                  <th scope="col" role="columnheader" style={{ padding: '0.5rem' }}>Total Tokens</th>
                  <th scope="col" role="columnheader" style={{ padding: '0.5rem' }}>Cost</th>
                  <th scope="col" role="columnheader" style={{ padding: '0.5rem' }}>Avg Latency</th>
                </tr>
              </thead>
              <tbody role="rowgroup">
                {Object.keys(byTask).length === 0 ? (
                  <tr role="row">
                    <td role="cell" colSpan={5} style={{ padding: '1rem', textAlign: 'center', color: 'var(--muted)' }}>
                      {unrecordedCalls ? 'Incomplete: one or more completed runs have no usage receipt.' : 'No task telemetry recorded.'}
                    </td>
                  </tr>
                ) : (
                  Object.entries(byTask).map(([taskName, t]) => {
                    const rowIncomplete = Boolean(t.incomplete || unrecordedCalls);
                    return (
                    <tr role="row" key={taskName} style={{ borderBottom: '1px solid var(--surface-subtle)' }}>
                      <TelemetryCell label="Task" style={{fontWeight: 600}}>{taskName}</TelemetryCell>
                      <TelemetryCell label="Calls">
                        {rowIncomplete ? `at least ${t.successful_calls}/${t.total_calls} ok (incomplete)` : `${t.successful_calls}/${t.total_calls} ok`}
                      </TelemetryCell>
                      <TelemetryCell label="Total Tokens">{t.total_tokens.toLocaleString()}{rowIncomplete ? ' (incomplete)' : t.unknown_usage_calls ? ` + ${t.unknown_usage_calls} unknown` : ""}</TelemetryCell>
                      <TelemetryCell label="Cost">${t.total_cost_usd.toFixed(4)}{rowIncomplete ? ' (incomplete)' : t.unknown_cost_calls ? ` + ${t.unknown_cost_calls} unknown` : ""}</TelemetryCell>
                      <TelemetryCell label="Avg Latency">{t.avg_latency_ms.toFixed(0)} ms</TelemetryCell>
                    </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Tab 3: Recent Attempts & Fallback Chain */}
      {(selectedTab === 'OVERVIEW' || selectedTab === 'ATTEMPTS') && (
        <div>
          <h4>Recent Provider Attempt Chains & Fallbacks</h4>
          <div className="llm-telemetry-table-region" role="region" aria-label="Recent provider attempts">
            <table className="table llm-telemetry-table" role="table" style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.8125rem' }}>
              <thead role="rowgroup">
                <tr role="row" style={{ borderBottom: '2px solid var(--surface-subtle)', textAlign: 'left' }}>
                  <th scope="col" role="columnheader" style={{ padding: '0.5rem' }}>Task</th>
                  <th scope="col" role="columnheader" style={{ padding: '0.5rem' }}>Provider / Model</th>
                  <th scope="col" role="columnheader" style={{ padding: '0.5rem' }}>Latency</th>
                  <th scope="col" role="columnheader" style={{ padding: '0.5rem' }}>Status</th>
                  <th scope="col" role="columnheader" style={{ padding: '0.5rem' }}>Tokens</th>
                  <th scope="col" role="columnheader" style={{ padding: '0.5rem' }}>Cost</th>
                  <th scope="col" role="columnheader" style={{ padding: '0.5rem' }}>Fallback Details</th>
                </tr>
              </thead>
              <tbody role="rowgroup">
                {recentAttempts.length === 0 ? (
                  <tr role="row">
                    <td role="cell" colSpan={7} style={{ padding: '1rem', textAlign: 'center', color: 'var(--muted)' }}>
                      {unrecordedCalls ? 'Incomplete: one or more completed runs have no usage receipt.' : 'No recent attempts.'}
                    </td>
                  </tr>
                ) : (
                  recentAttempts.slice(-10).map((a) => (
                    <tr role="row" key={a.attempt_id} style={{ borderBottom: '1px solid var(--surface-subtle)' }}>
                      <TelemetryCell label="Task" style={{fontWeight: 500}}>{a.task}</TelemetryCell>
                      <TelemetryCell label="Provider / Model">
                        {a.provider} ({a.model})
                      </TelemetryCell>
                      <TelemetryCell label="Latency">{a.latency_ms.toFixed(0)} ms</TelemetryCell>
                      <TelemetryCell label="Status">
                        <span className={`status ${a.status === 'SUCCESS' ? 'good' : a.status === 'FALLBACK' ? 'warn' : 'bad'}`}>
                          {a.status}
                        </span>
                      </TelemetryCell>
                      <TelemetryCell label="Tokens">{a.request_sent === false ? "Not sent" : a.total_tokens ?? "Unknown"}</TelemetryCell>
                      <TelemetryCell label="Cost">{a.request_sent === false ? "Not sent" : a.estimated_cost == null ? "Unknown" : `$${a.estimated_cost.toFixed(4)}`}</TelemetryCell>
                      <TelemetryCell label="Fallback Details" style={{color: 'var(--muted)'}}>
                        {a.fallback_reason || a.error_code || '—'}
                      </TelemetryCell>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>
      )}

      <div
        className="footer-privacy-note"
        style={{
          marginTop: '1rem',
          padding: '0.5rem 0.75rem',
          backgroundColor: 'var(--surface-subtle)',
          borderRadius: '4px',
          fontSize: '0.75rem',
          color: 'var(--text)',
        }}
      >
        🔒 <strong>Privacy Assured:</strong> Telemetry metrics record only token counts, latencies, error codes, and cost estimations. Prompt content, personal information, and user facts are never stored in telemetry records.
      </div>
    </section>
  );
}

export type TelemetrySummaryResponse = {
  status: string;
  profile_id: string;
  unrecorded_calls?: boolean;
  token_provenance?: string;
  cost_provenance?: string;
  total_calls: number;
  successful_calls: number;
  failed_calls: number;
  total_prompt_tokens: number | null;
  total_completion_tokens: number | null;
  total_tokens: number | null;
  total_cost_usd: number | null;
  actual_billed_cost_usd?: number | null;
  actual_billed_cost_provenance?: string | null;
  unknown_usage_calls: number;
  unknown_cost_calls: number;
  by_provider: Record<string, ProviderTelemetry>;
  by_task: Record<string, TaskUsage>;
  recent_attempts: AttemptRecord[];
};

export function ConnectedLLMTelemetryDashboard({
  profileId,
  refreshToken = 0,
}: {
  profileId: string;
  refreshToken?: number;
}) {
  const [summary, setSummary] = useState<TelemetrySummaryResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(false);
  const requestSequence = useRef(0);

  useEffect(() => {
    const sequence = ++requestSequence.current;
    let active = true;
    setSummary(null);
    setError(false);
    if (!profileId) {
      setLoading(false);
      return () => { active = false; };
    }
    const controller = new AbortController();
    setLoading(true);
    void api<TelemetrySummaryResponse>(
      `/profiles/${encodeURIComponent(profileId)}/ai-telemetry/summary`,
      { signal: controller.signal },
    )
      .then(value => {
        if (!active || sequence !== requestSequence.current) return;
        if (value && value.status === 'AVAILABLE' && value.profile_id === profileId) {
          setSummary(value);
        } else {
          setSummary(null);
          setError(true);
        }
      })
      .catch(() => {
        if (active && !controller.signal.aborted && sequence === requestSequence.current) {
          setSummary(null);
          setError(true);
        }
      })
      .finally(() => {
        if (active && sequence === requestSequence.current) {
          setLoading(false);
        }
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [profileId, refreshToken]);

  if (!profileId) {
    return <p className="muted">Select a profile to view its LLM telemetry.</p>;
  }
  if (loading && !summary) {
    return <p role="status" className="muted">Loading LLM telemetry…</p>;
  }
  if (error || !summary || summary.profile_id !== profileId) {
    return <p role="alert" className="muted">LLM telemetry summary is unavailable.</p>;
  }

  return (
    <LLMTelemetryDashboard
      totalCalls={summary.total_calls}
      successfulCalls={summary.successful_calls}
      failedCalls={summary.failed_calls}
      unrecordedCalls={summary.unrecorded_calls === true}
      tokenProvenance={summary.token_provenance}
      costProvenance={summary.cost_provenance}
      totalPromptTokens={summary.total_prompt_tokens}
      totalCompletionTokens={summary.total_completion_tokens}
      totalTokens={summary.total_tokens}
      totalCostUsd={summary.total_cost_usd}
      actualBilledCostUsd={summary.actual_billed_cost_usd ?? null}
      actualBilledCostProvenance={summary.actual_billed_cost_provenance ?? null}
      unknownUsageCalls={summary.unknown_usage_calls}
      unknownCostCalls={summary.unknown_cost_calls}
      byProvider={summary.by_provider}
      byTask={summary.by_task}
      recentAttempts={summary.recent_attempts}
    />
  );
}
