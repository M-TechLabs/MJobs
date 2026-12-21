import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { ActivityLedger, type ActivityLedgerProps } from './activity-ledger';

const baseProps: ActivityLedgerProps = {
  profileId: 'profile-fixture',
  profileLabel: 'Morgan Example',
  ready: {
    checks: {
      configuration: true,
      database: true,
      queue: false,
      worker: false,
      scheduler: false,
      workers: true,
      mock: true,
    },
  },
  busy: false,
  terminalStates: new Set(['COMPLETED', 'FAILED', 'CANCELLED', 'DEAD_LETTERED', 'DISCARDED']),
  ops: [],
  deadLetters: [],
  deadLetterCount: 0,
  auditEvents: [
    {
      id: 'evt-1',
      timestamp: '2026-12-20T01:58:23Z',
      summary: 'Job match scored',
      subject: 'Data Engineer',
      company: 'Example Systems Inc.',
      type: 'MATCH_SCORED',
    },
  ],
  auditHistoryLoading: false,
  companyDiscoveryActivity: [
    { id: 'disc-1', message: 'Discovered Example Systems Inc', timestamp: '2026-12-20T01:58:00Z' },
  ],
  companyDiscoveryActivityLoading: false,
  companyDiscoveryActivityError: false,
  companyDiscoveryQueueItems: [],
  companyDiscoveryQueueCounts: { total: 0, queued: 0, running: 0, succeeded: 0, needs_review: 0, cancelled: 0, unknown: 0 },
  companyDiscoveryQueueLoading: false,
  companyDiscoveryQueueError: false,
  searchHistoryLoad: vi.fn(),
  searchProfiles: [],
  onReviewSavedSearchJobs: vi.fn(),
  onRefreshAll: vi.fn(),
  onRetryCompanyDiscoveryActivity: vi.fn(),
  onRefreshCompanyDiscoveryQueue: vi.fn(),
  onRetryDeadLetter: vi.fn(),
  onDiscardDeadLetter: vi.fn(),
  onCancelOperation: vi.fn(),
  formatStamp: value => value ?? '—',
  operationProgressSlot: <section aria-label="Saved operation progress"><h2>Background operations</h2></section>,
  workerHealthSlot: <section aria-label="Worker health"><h2>Worker health</h2></section>,
  retentionSlot: <section aria-label="Retention"><h2>Transient data retention</h2></section>,
};

describe('ActivityLedger (Career Ledger #1856)', () => {
  it('renders a single PageHeader Refresh activity control without duplicate dashboard id or Background operations headings', () => {
    const html = renderToStaticMarkup(<ActivityLedger {...baseProps} />);
    expect(html).not.toContain('id="dashboard"');
    expect(html).not.toContain('class="panel"');
    expect(html).not.toContain('class="panel ');
    expect(html.match(/Background operations/g) ?? []).toHaveLength(1);
    expect(html.match(/Refresh activity/g) ?? []).toHaveLength(1);
    expect(html).toContain('aria-label="Activity summary"');
    expect(html).toContain('3 unavailable');
  });

  it('orders user Audit history ahead of operational and retention sections', () => {
    const html = renderToStaticMarkup(<ActivityLedger {...baseProps} />);
    const auditIndex = html.indexOf('aria-label="Audit history"');
    const searchIndex = html.indexOf('Search history');
    const opsIndex = html.indexOf('aria-label="Saved operation progress"');
    const deadIndex = html.indexOf('aria-label="Dead-letter queue"');
    const serviceIndex = html.indexOf('aria-label="Service health"');
    expect(auditIndex).toBeGreaterThan(-1);
    expect(auditIndex).toBeLessThan(searchIndex);
    expect(searchIndex).toBeLessThan(opsIndex);
    expect(opsIndex).toBeLessThan(deadIndex);
    expect(deadIndex).toBeLessThan(serviceIndex);
  });

  it('renders calm EmptyState when audit history and dead-letter queue are empty', () => {
    const html = renderToStaticMarkup(<ActivityLedger {...baseProps} auditEvents={[]} />);
    expect(html).toContain('No user-facing audit history is available yet.');
    expect(html).toContain('No tasks are dead-lettered.');
    expect(html).toContain('empty-state');
  });

  it('renders SkeletonRows while audit history or readiness checks are loading', () => {
    const html = renderToStaticMarkup(<ActivityLedger {...baseProps} ready={null} auditHistoryLoading />);
    expect(html).toContain('Checking');
    expect(html).toContain('skeleton-rows');
    expect(html).toContain('Loading audit history');
  });

  it('renders All ready status chip when all service checks succeed', () => {
    const html = renderToStaticMarkup(
      <ActivityLedger {...baseProps} ready={{ checks: { configuration: true, database: true } }} />,
    );
    expect(html).toContain('All ready');
    expect(html).not.toContain('unavailable');
  });

  it('renders dead-letter operator actions with preserved .operation selector', () => {
    const html = renderToStaticMarkup(
      <ActivityLedger
        {...baseProps}
        deadLetterCount={1}
        deadLetters={[{
          id: 'dead-letter-1234567890',
          kind: 'DISCOVER',
          state: 'DEAD_LETTERED',
          attempt_count: 3,
          error: 'RETRY_LIMIT',
          last_attempt_at: '2026-12-20T01:00:00Z',
          dead_lettered_at: '2026-12-20T01:05:00Z',
          retryable: true,
        }]}
      />,
    );
    expect(html).toContain('class="operation"');
    expect(html).toContain('1 task needs operator review.');
    expect(html).toContain('Retry task');
    expect(html).toContain('Discard');
    expect(html).toContain('RETRY_LIMIT');
  });

  it('renders profile operations outside Saved operation progress to preserve the safe-projection boundary', () => {
    const html = renderToStaticMarkup(
      <ActivityLedger
        {...baseProps}
        ops={[{
          id: 'op-raw-error-1234567890',
          kind: 'DISCOVER',
          state: 'RUNNING',
          attempt_count: 1,
          updated_at: '2026-12-20T01:10:00Z',
          error: 'RAW_ERROR_BOUNDARY_CHECK',
        }]}
      />,
    );
    const savedStart = html.indexOf('aria-label="Saved operation progress"');
    const savedEnd = html.indexOf('</section>', savedStart);
    const recordedStart = html.indexOf('aria-label="Recorded operations"');
    expect(savedStart).toBeGreaterThan(-1);
    expect(recordedStart).toBeGreaterThan(savedEnd);
    expect(html.slice(savedStart, savedEnd)).not.toContain('RAW_ERROR_BOUNDARY_CHECK');
    expect(html.slice(recordedStart)).toContain('RAW_ERROR_BOUNDARY_CHECK');
  });

  it('keeps activity-screen.css strictly token-only with zero raw colors or negated CSS functions', () => {
    const css = readFileSync(fileURLToPath(new URL('./activity-screen.css', import.meta.url)), 'utf8');
    expect(css).not.toMatch(/#[0-9a-fA-F]{3,8}\b/);
    expect(css).not.toMatch(/\b(?:rgb|rgba|hsl|hsla|oklch|oklab)\s*\(/i);
    expect(css).not.toMatch(/[\s:]-(?:clamp|min|max|var)\(/);
    expect(css).toContain('.activity-audit-list li');
    expect(css).toContain('.activity-worker-list li strong');
    expect(css).toContain('overflow-wrap: anywhere');
    expect(css).toContain('word-break: break-word');
  });
});
