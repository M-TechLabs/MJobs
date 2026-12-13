import React from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {describe, expect, it, vi} from 'vitest';
import {WorkerHealthPanel, type WorkerHealthSnapshot} from './worker-health';

const snapshot: WorkerHealthSnapshot = {
  observed_at: '2026-12-06T12:00:00Z',
  workers: [
    {name: 'worker-a', queues: ['mjobs-ai'], state: 'busy', heartbeat: '2026-12-06T11:59:30Z', stale: false},
    {name: 'worker-b', queues: ['mjobs-document'], state: 'idle', heartbeat: '2026-12-06T11:50:00Z', stale: true},
    {name: 'worker-c', queues: [], state: 'unknown', heartbeat: null, stale: true},
  ],
  queues: [
    {name: 'mjobs-ai', worker_heartbeat: '2026-12-06T11:59:30Z', active_workers: 1, stale_workers: 0,
      running_tasks: 2, queue_depth: 7, failed_tasks: 3, average_duration_seconds: 6},
    {name: 'mjobs-document', worker_heartbeat: '2026-12-06T11:50:00Z', active_workers: 0, stale_workers: 1,
      running_tasks: 0, queue_depth: 0, failed_tasks: 0, average_duration_seconds: null},
  ],
};

const render = (overrides: Partial<React.ComponentProps<typeof WorkerHealthPanel>> = {}) => renderToStaticMarkup(
  <WorkerHealthPanel health={snapshot} loading={false} error={false} {...overrides}/>,
);

describe('worker health', () => {
  it('shows queue metrics, heartbeat times, and stale workers', () => {
    const html = render();
    for (const value of [
      'Worker heartbeat', 'Running tasks', 'Queue depth', 'Failed tasks', 'Average duration',
      'mjobs-ai', 'worker-a', '6s', '7', '3', 'worker-b', 'Stale',
      'This worker heartbeat is stale.', 'mjobs-document', 'No completed tasks',
      'worker-c', 'unknown · No configured queue · Worker heartbeat: Not recorded',
    ]) expect(html).toContain(value);
    expect(html).not.toContain('worker-a</strong><p class="error-text">');
  });

  it('shows a loading message without presenting zero metrics as real data', () => {
    const html = render({health:null, loading:true});
    expect(html).toContain('Loading worker health');
    expect(html).not.toContain('mjobs-ai');
    expect(html).not.toContain('Queue depth</th><td>0');
  });

  it('shows a generic unavailable state without leaking backend details', () => {
    const html = render({health:null, error:true});
    expect(html).toContain('Worker health could not be loaded. Refresh to try again.');
    for (const value of ['redis://private-worker-host', 'password=secret']) expect(html).not.toContain(value);
  });

  it('offers an explicit refresh action only when a callback is supplied', () => {
    expect(render()).not.toContain('Refresh worker health');
    expect(render({onRefresh:vi.fn()})).toContain('Refresh worker health');
  });
});
