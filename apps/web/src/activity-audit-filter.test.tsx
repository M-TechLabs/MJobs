// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, within } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActivityLedger, type ActivityLedgerProps } from './activity-ledger';

const events: ActivityLedgerProps['auditEvents'] = [
  { id: 'evt-1', timestamp: '2026-12-20T01:00:00Z', summary: 'Job match scored', subject: 'Data Engineer', company: 'Example Systems Inc.', type: 'MATCH_SCORED' },
  { id: 'evt-2', timestamp: '2026-12-20T02:00:00Z', summary: 'Company discovered for this profile', subject: 'Profile', company: 'Northwind Example', type: 'COMPANY_DISCOVERED' },
  { id: 'evt-3', timestamp: '2026-12-20T03:00:00Z', summary: "Job added to this profile's search", subject: 'Platform Engineer', company: 'Harborlight Systems', type: 'JOB_DISCOVERED' },
];

const props: ActivityLedgerProps = {
  profileId: 'profile-fixture',
  profileLabel: 'Morgan Example',
  ready: { checks: { configuration: true, database: true } },
  busy: false,
  terminalStates: new Set(['COMPLETED', 'FAILED', 'CANCELLED', 'DEAD_LETTERED', 'DISCARDED']),
  ops: [],
  deadLetters: [],
  deadLetterCount: 0,
  auditEvents: events,
  auditHistoryLoading: false,
  companyDiscoveryActivity: [],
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

describe('Activity audit filtering', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    container = document.createElement('div');
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });

  it('filters rendered audit events by query and type, reports counts, and clears back to the recorded list', async () => {
    await act(async () => {
      root.render(<ActivityLedger {...props} />);
    });
    expect(container.querySelectorAll('[data-audit-event-id]')).toHaveLength(3);
    expect(container.querySelector('ol[aria-label="Audit history"]')).not.toBeNull();
    const search = container.querySelector<HTMLInputElement>('#activity-audit-query')!;
    const type = container.querySelector<HTMLSelectElement>('#activity-audit-type')!;

    await act(async () => {
      fireEvent.change(type, { target: { value: 'COMPANY_DISCOVERED' } });
    });
    expect([...container.querySelectorAll('[data-audit-event-id]')].map(row => row.getAttribute('data-audit-event-id'))).toEqual(['evt-2']);
    expect(container.textContent).toContain('Showing 1 of 3 audit events.');
    expect(container.textContent).toContain('recorded audit history is unchanged');

    await act(async () => {
      fireEvent.change(type, { target: { value: 'all' } });
      fireEvent.change(search, { target: { value: 'harborlight' } });
    });
    expect([...container.querySelectorAll('[data-audit-event-id]')].map(row => row.getAttribute('data-audit-event-id'))).toEqual(['evt-3']);
    expect(container.textContent).toContain('Showing 1 of 3 audit events.');

    await act(async () => {
      fireEvent.click(within(container).getByRole('button', { name: 'Clear filters' }));
    });
    expect(container.querySelectorAll('[data-audit-event-id]')).toHaveLength(3);
    expect(search.value).toBe('');
    expect(type.value).toBe('all');

    await act(async () => {
      fireEvent.change(search, { target: { value: 'does-not-match' } });
    });
    expect(container.querySelectorAll('[data-audit-event-id]')).toHaveLength(0);
    expect(container.textContent).toContain('No audit events match this filter');
    await act(async () => {
      fireEvent.click(within(container).getByRole('button', { name: 'Clear audit filters' }));
    });
    expect(container.querySelectorAll('[data-audit-event-id]')).toHaveLength(3);
  });
});
