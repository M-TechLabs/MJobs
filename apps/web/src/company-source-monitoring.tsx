import React, { useState } from 'react';
import { Button, StatusChip } from './ui/components';

export type Monitoring = {
  revision: number;
  enabled: boolean;
  poll_interval: number;
  status: string;
  failure_count: number;
  last_attempt: string | null;
  next_due: string | null;
  last_error: string | null;
  operation_id: string | null;
  rediscovery_operation_id: string | null;
  operation_state?: string | null;
  rediscovery_operation_state?: string | null;
  operation_active?: boolean;
  rediscovery_active?: boolean;
  authorization: string | null;
  schedule_learning?: {
    mode: 'BASELINE' | 'PRODUCTIVE' | 'UNPRODUCTIVE';
    baseline_seconds: number;
    effective_seconds: number;
    sampled_jobs_90d: number;
    strong_matches_90d: number;
    strong_matches_180d: number;
    successful_refreshes_180d: number;
    history_span_days: number;
    reason: string;
  };
};

type Props = {
  sourceId: string;
  sourceVersion: string;
  sourceEnabled: boolean;
  supported: boolean;
  monitoring: Monitoring | null;
  busy: boolean;
  profileSelected: boolean;
  onMonitor: (pollInterval: number) => Promise<void>;
  onRun: () => Promise<void>;
};

const statusLabels: Record<string, string> = {
  IDLE: 'Idle', SCHEDULED: 'Scheduled', HEALTHY: 'Healthy', QUEUED: 'Queued', RUNNING: 'Running', COMPLETED: 'Completed',
  FAILED: 'Failed', BLOCKED: 'Blocked', REDISCOVERY_REQUIRED: 'Review required',
};
const reviewStatuses = new Set(['BLOCKED', 'REDISCOVERY_REQUIRED']);
const updateStatuses = new Set(['IDLE', 'HEALTHY', 'FAILED']);

function statusLabel(monitoring: Monitoring): string {
  if (['IDLE', 'SCHEDULED', 'QUEUED', 'RUNNING'].includes(monitoring.status) &&
      monitoring.failure_count > 0 && monitoring.failure_count < 3) {
    return 'Degraded';
  }
  return statusLabels[monitoring.status] || 'Status unavailable';
}
function displayTime(value: string | null): string {
  if (!value) return 'Not recorded';
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? 'Unknown' : parsed.toLocaleString();
}

function displayInterval(seconds: number): string {
  for (const [divisor, label] of [[86400, 'day'], [3600, 'hour'], [60, 'minute'], [1, 'second']] as const) {
    if (seconds % divisor === 0) {
      const count = seconds / divisor;
      return count + ' ' + label + (count === 1 ? '' : 's');
    }
  }
  return 'Unknown';
}

function statusChipProps(monitoring: Monitoring): {
  variant: 'current' | 'stale' | 'degraded' | 'attribute';
  icon?: 'check' | 'clock' | 'warning';
} {
  const label = statusLabel(monitoring);
  if (label === 'Healthy' || label === 'Completed') return { variant: 'current', icon: 'check' };
  if (label === 'Failed' || label === 'Blocked') return { variant: 'degraded', icon: 'warning' };
  if (label === 'Degraded' || label === 'Review required' || label === 'Queued' || label === 'Running' || label === 'Scheduled') {
    return { variant: 'stale', icon: 'clock' };
  }
  return { variant: 'attribute' };
}

export function CompanySourceMonitoring({sourceId, sourceVersion, sourceEnabled, supported, monitoring, busy, profileSelected, onMonitor, onRun}: Props) {
  const intervalAuthority = JSON.stringify([sourceId, sourceVersion, monitoring?.revision ?? null, monitoring?.poll_interval ?? null]);
  const defaultIntervalMinutes = monitoring?.poll_interval ? Math.max(5, Math.round(monitoring.poll_interval / 60)) : 60;
  const [intervalDraft, setIntervalDraft] = useState(() => ({authority: intervalAuthority, minutes: defaultIntervalMinutes}));
  const intervalMinutes = intervalDraft.authority === intervalAuthority
    ? intervalDraft.minutes : defaultIntervalMinutes;
  const canReview = !monitoring || updateStatuses.has(monitoring.status) || reviewStatuses.has(monitoring.status);
  const initialReview = !monitoring || reviewStatuses.has(monitoring.status);
  const canRun = !!monitoring?.enabled && ['IDLE', 'HEALTHY', 'FAILED'].includes(monitoring.status)
    && sourceEnabled && supported && profileSelected && !busy;
  const submit = (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    void onMonitor(intervalMinutes * 60);
  };
  void sourceVersion;
  if (!supported) return <section className="source-monitoring" aria-label="Source monitoring">
    <h4>Source monitoring</h4><p className="muted">Monitoring is not supported for this source.</p>
  </section>;
  const chip = monitoring ? statusChipProps(monitoring) : null;
  return <section className="source-monitoring" aria-label="Source monitoring">
    <div className="toolbar"><div><h4>Source monitoring</h4><p>Bounded public read checks can refresh this reviewed source. Review does not verify employer identity.</p></div>
      {monitoring && chip && <StatusChip variant={chip.variant} icon={chip.icon}>{statusLabel(monitoring)}</StatusChip>}</div>
    {!sourceEnabled && <p className="alert">Enable the existing source before monitoring can run.</p>}
    {monitoring && <dl><div><dt>Last attempt</dt><dd>{displayTime(monitoring.last_attempt)}</dd></div><div><dt>Next check</dt><dd>{displayTime(monitoring.next_due)}</dd></div>{monitoring.failure_count > 0 && <div><dt>Consecutive failures</dt><dd>{monitoring.failure_count}{monitoring.failure_count >= 3 ? ' (automatic retries stopped)' : ' (retry scheduled)'}</dd></div>}</dl>}
    {monitoring?.schedule_learning && <p className="muted" data-testid="source-schedule-learning">
      <strong>Learned schedule</strong> · After a successful check, the estimated interval is {displayInterval(monitoring.schedule_learning.effective_seconds)} before jitter.
      {' '}Your configured interval is {displayInterval(monitoring.schedule_learning.baseline_seconds)}. {monitoring.schedule_learning.reason}
    </p>}
    {monitoring?.rediscovery_active && <p role="status">{monitoring.rediscovery_operation_state === 'RUNNING' ? 'Employer-source rediscovery is running.' : 'Employer-source rediscovery is queued.'} The saved source and its settings remain unchanged until you review any findings.</p>}
    {monitoring?.last_error && <p className="error-text">{monitoring.last_error}</p>}
    {canReview && <form onSubmit={submit}><label>Check interval (minutes)<input id={`company-source-monitoring-interval-${sourceId}`} type="number" min={5} max={10080} required value={intervalMinutes} disabled={busy} onChange={event => setIntervalDraft({authority: intervalAuthority, minutes: Number(event.target.value)})} /></label>
      <Button type="submit" variant="secondary" disabled={busy || !sourceEnabled}>{initialReview ? 'Monitor this reviewed source' : 'Update monitoring'}</Button>
      <p className="muted">The existing source must be enabled. Monitoring reads public pages within their access rules; it does not authorize submission.</p>
    </form>}
    {!canReview && monitoring && <p className="muted">Monitoring is active or awaiting its next durable check.</p>}
    {canRun && <Button type="button" variant="quiet" onClick={() => void onRun()}>Run now</Button>}
    {monitoring && ['IDLE', 'HEALTHY', 'FAILED'].includes(monitoring.status) && !canRun && sourceEnabled && profileSelected && !busy && <p className="muted">Run now is available when monitoring is enabled.</p>}
  </section>;
}
