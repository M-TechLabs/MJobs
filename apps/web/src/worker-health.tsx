import React, {useCallback, useEffect, useRef, useState} from 'react';
import {api} from './api';
import {Button, EmptyState, ErrorState, SkeletonRows, StatusChip} from './ui/components';

export type WorkerHealthQueue = {
  name: string;
  worker_heartbeat: string | null;
  active_workers: number;
  stale_workers: number;
  running_tasks: number;
  queue_depth: number;
  failed_tasks: number;
  average_duration_seconds: number | null;
};

export type WorkerHealthWorker = {
  name: string;
  queues: string[];
  state: string;
  heartbeat: string | null;
  stale: boolean;
};

export type WorkerHealthSnapshot = {
  observed_at: string;
  workers: WorkerHealthWorker[];
  queues: WorkerHealthQueue[];
};

type WorkerHealthPanelProps = {
  health: WorkerHealthSnapshot | null;
  loading: boolean;
  error: boolean;
  onRefresh?: () => void | Promise<void>;
};

function displayTime(value: string | null): string {
  if (!value) return 'Not recorded';
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? 'Unknown' : parsed.toLocaleString();
}

function displayDuration(value: number | null): string {
  if (value === null || !Number.isFinite(value) || value < 0) return 'No completed tasks';
  if (value < 60) return `${Number.isInteger(value) ? value : value.toFixed(1)}s`;
  const minutes = value / 60;
  return `${Number.isInteger(minutes) ? minutes : minutes.toFixed(1)}m`;
}

export function WorkerHealthPanel({health, loading, error, onRefresh}: WorkerHealthPanelProps) {
  const staleWorkers = health?.workers.filter(worker => worker.stale) || [];

  return <section className="activity-section worker-health" aria-label="Worker health" aria-busy={loading}>
    <div className="activity-section-head">
      <div>
        <h2>Worker health</h2>
        <p>Queue and worker heartbeat summaries update every 15 seconds. Average duration uses up to 100 recent completed tasks.</p>
      </div>
      {onRefresh && <div className="activity-section-action">
        <Button type="button" variant="quiet" size="small" disabled={loading}
          onClick={() => void onRefresh()}>Refresh worker health</Button>
      </div>}
    </div>

    {loading && !health && <div role="status"><SkeletonRows count={2} /><p className="activity-section-note">Loading worker health…</p></div>}
    {error && <ErrorState
      title="Worker health unavailable"
      problem="Worker health could not be loaded. Refresh to try again."
      recovery="Queue and worker heartbeats will update automatically when services respond."
      action={onRefresh ? <Button type="button" variant="quiet" size="small" disabled={loading} onClick={() => void onRefresh()}>Retry</Button> : undefined}
    />}

    {health && <>
      <p className="activity-inline-meta">Observed: <time>{displayTime(health.observed_at)}</time></p>
      <div className="table-scroll activity-table-wrap" role="region" aria-label="Scrollable worker queue health" tabIndex={0}>
        <table aria-label="Worker queue health">
          <thead><tr>
            <th scope="col">Queue</th>
            <th scope="col">Worker heartbeat</th>
            <th scope="col">Running tasks</th>
            <th scope="col">Queue depth</th>
            <th scope="col">Failed tasks</th>
            <th scope="col">Average duration</th>
          </tr></thead>
          <tbody>{health.queues.map(queue => <tr key={queue.name}>
            <th scope="row">{queue.name}</th>
            <td>{displayTime(queue.worker_heartbeat)}{queue.stale_workers > 0 && <> <StatusChip variant="degraded" icon="warning">Stale</StatusChip></>}</td>
            <td>{queue.running_tasks}</td>
            <td>{queue.queue_depth}</td>
            <td>{queue.failed_tasks}</td>
            <td>{displayDuration(queue.average_duration_seconds)}</td>
          </tr>)}</tbody>
        </table>
      </div>

      <h3 className="activity-worker-subheading">Worker processes</h3>
      {staleWorkers.length > 0 && <p className="activity-notice" role="status">
        {staleWorkers.length} worker heartbeat{staleWorkers.length === 1 ? ' is' : 's are'} stale.
      </p>}
      {health.workers.length === 0 ? <EmptyState title="No workers registered" reason="No workers are currently registered." /> : <ul className="activity-worker-list" aria-label="Worker processes">
        {health.workers.map(worker => <li key={`${worker.name}:${worker.queues.join(',')}`}>
          <strong>{worker.name}</strong>
          <p>{worker.state} · {worker.queues.length ? worker.queues.join(', ') : 'No configured queue'} · Worker heartbeat: {displayTime(worker.heartbeat)}</p>
          {worker.stale && <p className="error-text">This worker heartbeat is stale.</p>}
        </li>)}
      </ul>}
    </>}
  </section>;
}

export function WorkerHealthConnected({refreshSignal = 0, showRefresh = true}: {refreshSignal?: number; showRefresh?: boolean} = {}) {
  const [health, setHealth] = useState<WorkerHealthSnapshot | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(false);
  const mounted = useRef(false);
  const requestInFlight = useRef(false);

  const refresh = useCallback(async () => {
    if (requestInFlight.current) return;
    requestInFlight.current = true;
    if (mounted.current) setLoading(true);
    try {
      const result = await api<WorkerHealthSnapshot>('/worker-health');
      if (mounted.current) {
        setHealth(result);
        setError(false);
      }
    } catch {
      if (mounted.current) {
        setHealth(null);
        setError(true);
      }
    } finally {
      requestInFlight.current = false;
      if (mounted.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    mounted.current = true;
    void refresh();
    const timer = setInterval(() => void refresh(), 15_000);
    return () => {
      mounted.current = false;
      clearInterval(timer);
    };
  }, [refresh, refreshSignal]);

  return <WorkerHealthPanel health={health} loading={loading} error={error} onRefresh={showRefresh ? refresh : undefined}/>;
}
