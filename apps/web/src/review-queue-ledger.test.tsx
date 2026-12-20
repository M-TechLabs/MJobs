// @vitest-environment jsdom
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getAllByRole, getByRole, queryByRole } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApplicationReviewQueue, type ReviewQueueApplication } from './application-review-queue';
import { DailyReviewInbox, type DailyReviewBatch } from './daily-review-inbox';
import { DailyReviewInboxConnected, localReviewDay, localReviewTimezone } from './daily-review-inbox-connected';

const css = readFileSync(resolve(dirname(fileURLToPath(import.meta.url)), 'review-queue.css'), 'utf8');

const baseBatch: DailyReviewBatch = {
  profile_version: 'a'.repeat(64),
  day: '2026-12-20',
  timezone: 'America/Chicago',
  cutoff_start: '2026-12-20T06:00:00+00:00',
  cutoff_end: '2026-12-21T06:00:00+00:00',
  has_more: false,
  items: [
    {
      job_id: 'job-new',
      kind: 'NEW_MATCH',
      event_at: '2026-12-20T14:00:00+00:00',
      title: 'Backend Engineer',
      company: 'Northstar Metrics',
      match_rationale: ['Python'],
      source_evidence: [{ source: 'manual', posted_at: null }],
      unknowns: ['Source date unknown'],
    },
    {
      job_id: 'job-change',
      kind: 'MATERIAL_CHANGE',
      event_at: '2026-12-20T15:00:00+00:00',
      title: 'Platform Engineer',
      company: 'Cedar Labs',
      match_rationale: ['Linux'],
      source_evidence: [{ source: 'Example board', url: 'https://jobs.example.invalid/2', posted_at: '2026-12-20' }],
      unknowns: [],
    },
    {
      job_id: 'job-attn',
      kind: 'ATTENTION',
      event_at: '2026-12-20T16:00:00+00:00',
      title: 'Data Engineer',
      company: 'Example Systems',
      match_rationale: ['SQL'],
      source_evidence: [],
      unknowns: ['Salary unlisted'],
    },
  ],
};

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
  vi.restoreAllMocks();
});

async function render(node: React.ReactNode) {
  await act(async () => root.render(node));
}

describe('Review Queue Career Ledger (#1843)', () => {
  it('uses semantic tokens only in review-queue.css with no negated CSS functions', () => {
    const declarations = css.replace(/\/\*[\s\S]*?\*\//g, '');
    expect(declarations).not.toMatch(/#[0-9A-Fa-f]{3,8}\b/);
    expect(declarations).not.toMatch(/\brgba?\s*\(/i);
    expect(declarations).not.toMatch(/\bhsla?\s*\(/i);
    expect(declarations).not.toMatch(/[\s:]-(?:clamp|min|max|var)\(/);
    expect(css).toContain('var(--color-border)');
    expect(css).toContain('var(--color-surface)');
    expect(css).toContain('var(--height-control-touch)');
    expect(css).toContain('@media (max-width: 780px)');
  });

  it('renders ApplicationReviewQueue with h2 heading, StatusChips, overflow chip, and primary action button', async () => {
    const app: ReviewQueueApplication = {
      id: 'app-multi',
      profile_id: 'morgan',
      title: 'Data Engineer',
      company: 'Example Systems',
      review_blockers: [
        { category: 'LOGIN', label: 'Login required', explanation: 'Sign in needed.', action: 'Open review.' },
        { category: 'CAPTCHA', label: 'CAPTCHA needed', explanation: 'Challenge recorded.', action: 'Open review.' },
        { category: 'DOCUMENT_VALIDATION', label: 'Document check', explanation: 'Resume mismatch.', action: 'Open review.' },
      ],
    };

    await render(<ApplicationReviewQueue profileId="morgan" applications={[app]} onReview={vi.fn()} />);
    const region = getByRole(container, 'region', { name: 'Application review queue' });
    expect(getByRole(region, 'heading', { level: 2, name: 'Applications needing review' })).toBeTruthy();
    expect(queryByRole(region, 'heading', { level: 1 })).toBeNull();
    expect(region.querySelector('.review-queue-count.is-attention')?.textContent).toBe('1 known blocker');
    expect(region.querySelector('.status-chip-stale')?.textContent).toContain('Login required');
    expect(region.querySelector('.status-chip-degraded')?.textContent).toContain('CAPTCHA needed');
    expect(region.querySelector('.status-chip-attribute')?.textContent).toContain('+1 more');
    const reviewBtn = getByRole(region, 'button', { name: 'Review application: Data Engineer at Example Systems' });
    expect(reviewBtn.className).toContain('ui-button-primary');
    expect(region.textContent).not.toMatch(/\b(Submit|Continue|Save answer)\b/);
  });

  it('renders EmptyState, ErrorState, and single status skeleton rows for ApplicationReviewQueue', async () => {
    await render(<ApplicationReviewQueue profileId="" applications={[]} onReview={vi.fn()} />);
    expect(container.querySelector('.empty-state')?.textContent).toContain('Select a profile to view its applications needing review.');

    await render(<ApplicationReviewQueue profileId="morgan" applications={[]} onReview={vi.fn()} loading />);
    const statuses = getAllByRole(container, 'status');
    expect(statuses).toHaveLength(1);
    expect(statuses[0].textContent).toContain('Loading saved application review details…');
    expect(statuses[0].querySelectorAll('.skeleton-row')).toHaveLength(3);

    await render(<ApplicationReviewQueue profileId="morgan" applications={[]} onReview={vi.fn()} loadError />);
    expect(getByRole(container, 'alert').className).toContain('error-state');
    expect(container.querySelector('.empty-state')?.textContent).toContain('queue is incomplete');
  });

  it('renders DailyReviewInbox with StatusChips, secondary/quiet buttons, headerAction, and EmptyState', async () => {
    const onRefresh = vi.fn();
    await render(<DailyReviewInbox
      profileId="morgan"
      batchProfileId="morgan"
      batch={baseBatch}
      snoozeUntil="2026-12-21T06:00:00+00:00"
      onDecision={vi.fn().mockResolvedValue(undefined)}
      headerAction={<button type="button" onClick={onRefresh}>Refresh daily inbox</button>}
    />);
    const region = getByRole(container, 'region', { name: 'Daily matched jobs inbox' });
    expect(getAllByRole(region, 'article')).toHaveLength(3);
    expect(region.querySelector('.status-chip-current')?.textContent).toContain('New match');
    expect(region.querySelector('.status-chip-stale')?.textContent).toContain('Material change');
    expect(region.querySelector('.status-chip-degraded')?.textContent).toContain('Needs attention');
    expect(region.querySelector('.daily-inbox-actions .ui-button-secondary')?.textContent).toBe('Mark reviewed');
    expect(region.querySelector('.daily-inbox-actions .ui-button-quiet')?.textContent).toBe('Snooze');
    fireEvent.click(getByRole(region, 'button', { name: 'Refresh daily inbox' }));
    expect(onRefresh).toHaveBeenCalledOnce();

    await render(<DailyReviewInbox
      profileId="morgan"
      batchProfileId="morgan"
      batch={{ ...baseBatch, items: [] }}
      snoozeUntil="2026-12-21T06:00:00+00:00"
      onDecision={vi.fn().mockResolvedValue(undefined)}
    />);
    expect(container.querySelector('.empty-state')?.textContent).toContain('No new matched jobs or review items in this daily window.');
  });

  it('renders connected DailyReviewInbox ErrorState with retry and loading skeleton', async () => {
    const connectedBatch = { ...baseBatch, day: localReviewDay(), timezone: localReviewTimezone() };
    const request = vi.fn().mockRejectedValueOnce(new Error('offline')).mockResolvedValueOnce(connectedBatch);
    await render(<DailyReviewInboxConnected profileId="morgan" request={request} />);
    expect(getByRole(container, 'alert').className).toContain('error-state');
    await act(async () => { fireEvent.click(getByRole(container, 'button', { name: 'Retry' })); });
    expect(request).toHaveBeenCalledTimes(2);
    expect(getAllByRole(container, 'article')).toHaveLength(3);
  });
});
