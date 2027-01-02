// @vitest-environment jsdom
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getByRole, getByText, queryByText } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { DailyReviewInbox, type DailyReviewBatch, type DailyReviewDecisionRequest } from './daily-review-inbox';

const css = readFileSync(resolve(dirname(fileURLToPath(import.meta.url)), 'daily-review-inbox.css'), 'utf8');

const batch: DailyReviewBatch = {
  profile_version: 'a'.repeat(64),
  day: '2026-12-14',
  timezone: 'America/Chicago',
  cutoff_start: '2026-12-14T06:00:00+00:00',
  cutoff_end: '2026-12-15T06:00:00+00:00',
  has_more: false,
  items: [{
    job_id: 'job-1',
    kind: 'NEW_MATCH',
    event_at: '2026-12-14T15:00:00+00:00',
    title: 'Systems Engineer',
    company: 'Fixture Co',
    match_rationale: ['Python matches approved evidence'],
    source_evidence: [{ source: 'Fixture board', url: 'https://jobs.example.invalid/1', posted_at: '2026-12-14' }],
    unknowns: ['Salary not provided'],
  }],
};

let container: HTMLDivElement;
let root: Root | null;

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  root = null;
  container.remove();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

async function render(node: React.ReactNode) {
  await act(async () => root!.render(node));
}

async function click(element: HTMLElement) {
  await act(async () => fireEvent.click(element));
}

const inbox = () => getByRole(container, 'region', { name: 'Daily matched jobs inbox' });
const props = (overrides: Partial<React.ComponentProps<typeof DailyReviewInbox>> = {}) => ({
  profileId: 'profile-a', batchProfileId: 'profile-a', batch, snoozeUntil: '2026-12-15T06:00:00+00:00',
  onDecision: vi.fn().mockResolvedValue(undefined), ...overrides,
});
const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
};

describe('Daily matched jobs inbox', () => {
  it('shows cutoff and evidence and sends only the selected job decision', async () => {
    const onDecision = vi.fn().mockResolvedValue(undefined);
    await render(<DailyReviewInbox {...props({ onDecision })} />);

    expect(inbox().textContent).toContain('2026-12-14 · America/Chicago');
    expect(inbox().textContent).toContain(batch.cutoff_start);
    expect(inbox().textContent).toContain(batch.cutoff_end);
    expect(getByText(inbox(), 'Python matches approved evidence')).toBeTruthy();
    expect(getByRole(inbox(), 'link', { name: 'Fixture board' }).getAttribute('href'))
      .toBe('https://jobs.example.invalid/1');
    expect(inbox().textContent).toContain('posted 2026-12-14');
    expect(getByText(inbox(), 'Salary not provided')).toBeTruthy();
    expect(inbox().textContent).toContain('Reviewing this inbox never submits an application.');

    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    await click(getByRole(inbox(), 'button', { name: 'Snooze' }));
    expect(onDecision).toHaveBeenCalledTimes(2);
    expect(onDecision.mock.calls[0]).toEqual(['profile-a', 'job-1', {
      status: 'REVIEWED', request_id: expect.any(String), expected_profile_version: batch.profile_version,
      day: batch.day, timezone: batch.timezone,
    }]);
    expect(onDecision.mock.calls[1]).toEqual(['profile-a', 'job-1', {
      status: 'SNOOZED', request_id: expect.any(String), expected_profile_version: batch.profile_version,
      day: batch.day, timezone: batch.timezone, snooze_until: '2026-12-15T06:00:00+00:00',
    }]);
    expect((onDecision.mock.calls[0][2] as DailyReviewDecisionRequest).request_id).toMatch(/.+/);
  });

  it('shows a deterministic empty batch without a more-items notice', async () => {
    await render(<DailyReviewInbox {...props({ batch: { ...batch, items: [], has_more: false } })} />);
    expect(getByText(inbox(), 'No new matched jobs or review items in this daily window.')).toBeTruthy();
    expect(queryByText(inbox(), 'More items are available beyond this bounded batch.')).toBeNull();
  });

  it('keeps the choice available and reports persistence failure', async () => {
    const onDecision = vi.fn().mockRejectedValue(new Error('synthetic store unavailable'));
    await render(<DailyReviewInbox {...props({ onDecision })} />);

    await click(getByRole(inbox(), 'button', { name: 'Snooze' }));
    expect(getByRole(inbox(), 'alert').textContent)
      .toContain('The review choice could not be saved. Try again.');
    expect(getByRole(inbox(), 'button', { name: 'Snooze' }).hasAttribute('disabled')).toBe(false);
    expect(onDecision.mock.calls[0][0]).toBe('profile-a');
    expect(onDecision.mock.calls[0][1]).toBe('job-1');
    expect(onDecision.mock.calls[0][2]).toMatchObject({ status: 'SNOOZED', expected_profile_version: batch.profile_version });
  });

  it('switches visible profile and batch version while an older success is pending', async () => {
    const oldWrite = deferred<void>();
    const onDecision = vi.fn()
      .mockReturnValueOnce(oldWrite.promise)
      .mockResolvedValueOnce(undefined);
    const newerBatch = {
      ...batch, profile_version: 'b'.repeat(64), day: '2026-12-15',
      items: batch.items.map(item => ({ ...item, job_id: 'job-2', title: 'New profile role' })),
    };
    await render(<DailyReviewInbox {...props({ onDecision })} />);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    expect(getByRole(inbox(), 'button', { name: 'Mark reviewed' }).getAttribute('aria-disabled')).toBe('true');

    await render(<DailyReviewInbox {...props({ profileId: 'profile-b', batchProfileId: 'profile-b', batch: newerBatch, onDecision })} />);
    expect(inbox().textContent).toContain('Profile profile-b · Batch version ' + 'b'.repeat(64));
    expect(getByText(inbox(), 'New profile role')).toBeTruthy();
    expect(queryByText(inbox(), 'Systems Engineer')).toBeNull();
    await click(getByRole(inbox(), 'button', { name: 'Snooze' }));
    expect(onDecision.mock.calls[0]).toEqual(['profile-a', 'job-1', expect.objectContaining({
      status: 'REVIEWED', expected_profile_version: 'a'.repeat(64), day: batch.day,
    })]);
    expect(onDecision.mock.calls[1]).toEqual(['profile-b', 'job-2', expect.objectContaining({
      status: 'SNOOZED', expected_profile_version: 'b'.repeat(64), day: '2026-12-15',
    })]);

    await act(async () => oldWrite.resolve());
    expect(getByText(inbox(), 'New profile role')).toBeTruthy();
    expect(queryByText(inbox(), 'The review choice could not be saved. Try again.')).toBeNull();
    expect(getByRole(inbox(), 'button', { name: 'Mark reviewed' }).getAttribute('aria-disabled')).toBeNull();
  });

  it('does not surface an old-profile rejection after a scope switch', async () => {
    const oldWrite = deferred<void>();
    const onDecision = vi.fn().mockReturnValueOnce(oldWrite.promise).mockResolvedValue(undefined);
    await render(<DailyReviewInbox {...props({ onDecision })} />);
    await click(getByRole(inbox(), 'button', { name: 'Snooze' }));
    const newerBatch = { ...batch, profile_version: 'c'.repeat(64), items: [] };
    await render(<DailyReviewInbox {...props({ profileId: 'profile-c', batchProfileId: 'profile-c', batch: newerBatch, onDecision })} />);
    expect(getByText(inbox(), 'No new matched jobs or review items in this daily window.')).toBeTruthy();
    await act(async () => oldWrite.reject(new Error('synthetic stale write failure')));
    expect(queryByText(inbox(), 'The review choice could not be saved. Try again.')).toBeNull();
    expect(getByText(inbox(), 'No new matched jobs or review items in this daily window.')).toBeTruthy();
    expect(onDecision.mock.calls[0]).toEqual(['profile-a', 'job-1', expect.objectContaining({
      expected_profile_version: 'a'.repeat(64), status: 'SNOOZED',
    })]);
  });

  it('invalidates pending writes across same-profile A-B-A day and timezone changes', async () => {
    const oldDayWrite = deferred<void>();
    const oldTimezoneWrite = deferred<void>();
    const onDecision = vi.fn()
      .mockReturnValueOnce(oldDayWrite.promise)
      .mockReturnValueOnce(oldTimezoneWrite.promise);
    await render(<DailyReviewInbox {...props({ onDecision })} />);

    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    const nextDay = {
      ...batch, day: '2026-12-15',
      cutoff_start: '2026-12-15T06:00:00+00:00', cutoff_end: '2026-12-16T06:00:00+00:00',
      items: batch.items.map(item => ({ ...item, job_id: 'day-job', title: 'Next day synthetic role' })),
    };
    await render(<DailyReviewInbox {...props({ batch: nextDay, onDecision })} />);
    expect(getByText(inbox(), 'Next day synthetic role')).toBeTruthy();
    await render(<DailyReviewInbox {...props({ onDecision })} />);
    expect(onDecision.mock.calls).toEqual([['profile-a', 'job-1', {
      status: 'REVIEWED', request_id: expect.any(String), expected_profile_version: 'a'.repeat(64),
      day: '2026-12-14', timezone: 'America/Chicago',
    }]]);
    await act(async () => oldDayWrite.resolve());
    expect(queryByText(inbox(), 'The review choice could not be saved. Try again.')).toBeNull();
    expect(getByText(inbox(), 'Systems Engineer')).toBeTruthy();
    await click(getByRole(inbox(), 'button', { name: 'Snooze' }));
    expect(onDecision.mock.calls).toHaveLength(2);
    const alternateTimezone = {
      ...batch, timezone: 'America/Denver',
      cutoff_start: '2026-12-14T07:00:00+00:00', cutoff_end: '2026-12-15T07:00:00+00:00',
      items: batch.items.map(item => ({ ...item, job_id: 'timezone-job', title: 'Timezone synthetic role' })),
    };
    await render(<DailyReviewInbox {...props({ batch: alternateTimezone, onDecision })} />);
    expect(getByText(inbox(), 'Timezone synthetic role')).toBeTruthy();
    expect(onDecision.mock.calls[1]).toEqual(['profile-a', 'job-1', {
      status: 'SNOOZED', request_id: expect.any(String), expected_profile_version: 'a'.repeat(64),
      day: '2026-12-14', timezone: 'America/Chicago', snooze_until: '2026-12-15T06:00:00+00:00',
    }]);
    await render(<DailyReviewInbox {...props({ onDecision })} />);
    await act(async () => oldTimezoneWrite.reject(new Error('synthetic stale timezone failure')));
    expect(queryByText(inbox(), 'The review choice could not be saved. Try again.')).toBeNull();
    expect(getByText(inbox(), 'Systems Engineer')).toBeTruthy();
    expect(onDecision.mock.calls).toHaveLength(2);
  });

  it('ignores a deferred rejection after the inbox unmounts', async () => {
    const pendingWrite = deferred<void>();
    const onDecision = vi.fn().mockReturnValue(pendingWrite.promise);
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    await render(<DailyReviewInbox {...props({ onDecision })} />);
    await click(getByRole(inbox(), 'button', { name: 'Snooze' }));
    await act(async () => root!.unmount());
    root = null;

    await act(async () => pendingWrite.reject(new Error('synthetic completion after unmount')));
    expect(container.textContent).toBe('');
    expect(consoleError).not.toHaveBeenCalled();
    expect(onDecision.mock.calls[0]).toEqual(['profile-a', 'job-1', expect.objectContaining({
      status: 'SNOOZED', request_id: expect.any(String), expected_profile_version: 'a'.repeat(64),
      day: '2026-12-14', timezone: 'America/Chicago', snooze_until: '2026-12-15T06:00:00+00:00',
    })]);
  });

  it('hides a batch whose request profile differs from the selected profile', async () => {
    await render(<DailyReviewInbox {...props({ profileId: 'profile-b' })} />);
    expect(getByRole(inbox(), 'status').textContent).toContain('Loading daily matched jobs');
    expect(queryByText(inbox(), 'Systems Engineer')).toBeNull();
    expect(queryByText(inbox(), 'Profile profile-b')).toBeNull();
  });

  it('shows item count badge, kind summary, and announces busy and saved states', async () => {
    const pending = deferred<void>();
    const onDecision = vi.fn().mockReturnValueOnce(pending.promise).mockResolvedValueOnce(undefined);
    const mixedBatch: DailyReviewBatch = {
      ...batch,
      has_more: true,
      items: [
        batch.items[0],
        { ...batch.items[0], job_id: 'job-2', kind: 'MATERIAL_CHANGE', title: 'Platform Engineer' },
        { ...batch.items[0], job_id: 'job-3', kind: 'ATTENTION', title: 'Data Engineer' },
      ],
    };
    await render(<DailyReviewInbox {...props({ batch: mixedBatch, onDecision })} />);
    expect(inbox().querySelector('.review-queue-count')?.textContent).toBe('3 shown');
    expect(getByText(inbox(), '1 new match, 1 material change, 1 needs attention')).toBeTruthy();

    const firstArticle = getByRole(inbox(), 'article', { name: 'Systems Engineer at Fixture Co' });
    const markBtn = getByRole(firstArticle, 'button', { name: 'Mark reviewed' });
    const snoozeBtn = getByRole(firstArticle, 'button', { name: 'Snooze' });
    markBtn.focus();
    await click(markBtn);
    expect(markBtn.getAttribute('aria-busy')).toBe('true');
    expect(snoozeBtn.getAttribute('aria-busy')).toBeNull();
    expect(snoozeBtn.getAttribute('aria-disabled')).toBe('true');
    expect(snoozeBtn.hasAttribute('disabled')).toBe(false);
    expect(markBtn.hasAttribute('disabled')).toBe(false);
    expect(document.activeElement).toBe(markBtn);

    await act(async () => pending.resolve());
    expect(markBtn.getAttribute('aria-busy')).toBeNull();
    expect(getByRole(inbox(), 'status').textContent).toBe('Marked Systems Engineer as reviewed.');

    await click(snoozeBtn);
    expect(getByRole(inbox(), 'status').textContent).toBe('Snoozed Systems Engineer until the next local review day.');
  });

  it('shows targeted recovery guidance and reload action for stale/conflict/timeout errors', async () => {
    const onRefresh = vi.fn();
    const cases: Array<{ code: string; expected: string }> = [
      { code: 'DAILY_REVIEW_PROFILE_STALE', expected: 'The active profile changed after this batch loaded' },
      { code: 'DAILY_REVIEW_JOB_NOT_SELECTED', expected: 'This item is no longer in the current daily batch' },
      { code: 'DAILY_REVIEW_REQUEST_CONFLICT', expected: 'This decision request conflicted with a previously saved choice' },
      { code: 'REQUEST_TIMEOUT', expected: 'The review choice timed out before confirmation' },
    ];
    for (const testCase of cases) {
      const error = Object.assign(new Error('synthetic'), { code: testCase.code });
      const onDecision = vi.fn().mockRejectedValueOnce(error);
      await render(<DailyReviewInbox {...props({ onDecision, onRefresh })} />);
      await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
      expect(getByRole(inbox(), 'alert').textContent).toContain(testCase.expected);
      await click(getByRole(inbox(), 'button', { name: 'Reload batch' }));
    }
    expect(onRefresh).toHaveBeenCalledTimes(cases.length);
  });
  it('moves focus to the next item after a saved decision removes the acted item', async () => {
    const twoItems: DailyReviewBatch = {
      ...batch,
      items: [batch.items[0], { ...batch.items[0], job_id: 'job-2', kind: 'MATERIAL_CHANGE', title: 'Platform Engineer' }],
    };
    const onDecision = vi.fn().mockResolvedValue(undefined);
    await render(<DailyReviewInbox {...props({ batch: twoItems, onDecision })} />);
    await click(getByRole(inbox(), 'article', { name: 'Systems Engineer at Fixture Co' }).querySelector('button')!);
    expect(onDecision).toHaveBeenCalledTimes(1);
    const remaining: DailyReviewBatch = { ...twoItems, items: [twoItems.items[1]] };
    await render(<DailyReviewInbox {...props({ batch: remaining, onDecision })} />);
    expect(document.activeElement?.textContent).toBe('Mark reviewed');
    expect(document.activeElement?.closest('article')?.getAttribute('aria-label')).toBe('Platform Engineer at Fixture Co');
  });

  it('moves focus to the inbox heading when the last item is snoozed', async () => {
    const onDecision = vi.fn().mockResolvedValue(undefined);
    await render(<DailyReviewInbox {...props({ onDecision })} />);
    const snooze = getByRole(inbox(), 'article', { name: 'Systems Engineer at Fixture Co' }).querySelectorAll('button')[1];
    snooze.focus();
    await click(snooze);
    expect(document.activeElement).toBe(snooze);
    expect(onDecision).toHaveBeenCalledTimes(1);
    await render(<DailyReviewInbox {...props({ batch: { ...batch, items: [] }, onDecision })} />);
    expect(document.activeElement?.tagName).toBe('H2');
    expect(document.activeElement?.textContent).toBe('Daily matched jobs');
  });

  it('keeps focus on the acted control while saving and after a failed save', async () => {
    const pending = deferred<void>();
    const onDecision = vi.fn()
      .mockReturnValueOnce(pending.promise)
      .mockRejectedValueOnce(Object.assign(new Error('synthetic'), { code: 'REQUEST_TIMEOUT' }));
    await render(<DailyReviewInbox {...props({ onDecision })} />);
    const markBtn = getByRole(inbox(), 'button', { name: 'Mark reviewed' });
    markBtn.focus();
    await click(markBtn);
    expect(document.activeElement).toBe(markBtn);
    await act(async () => pending.reject(Object.assign(new Error('synthetic'), { code: 'REQUEST_TIMEOUT' })));
    expect(getByRole(inbox(), 'alert').textContent).toContain('The review choice timed out before confirmation.');
    expect(document.activeElement).toBe(markBtn);
    await click(markBtn);
    expect(onDecision).toHaveBeenCalledTimes(2);
  });

  it('keeps focus on the acted control while the item stays in the batch', async () => {
    const onDecision = vi.fn().mockResolvedValue(undefined);
    await render(<DailyReviewInbox {...props({ onDecision })} />);
    const markBtn = getByRole(inbox(), 'button', { name: 'Mark reviewed' });
    markBtn.focus();
    await click(markBtn);
    expect(getByRole(inbox(), 'status').textContent).toBe('Marked Systems Engineer as reviewed.');
    expect(document.activeElement).toBe(markBtn);
    expect(document.activeElement?.tagName).toBe('BUTTON');
  });

  it('keeps desktop supporting rationale visible without a disclosure control', async () => {
    vi.stubGlobal('matchMedia', vi.fn((query: string) => ({
      matches: false, media: query, onchange: null,
      addEventListener: vi.fn(), removeEventListener: vi.fn(),
      addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(),
    })));
    await render(<DailyReviewInbox {...props()} />);
    expect(queryByText(inbox(), 'Show supporting rationale')).toBeNull();
    expect(queryByText(inbox(), 'Hide supporting rationale')).toBeNull();
    const evidence = inbox().querySelector<HTMLElement>('.daily-inbox-evidence');
    expect(evidence?.hidden).toBe(false);
    expect(getByRole(inbox(), 'link', { name: 'Fixture board' })).toBeTruthy();
    expect(getByText(inbox(), 'Python matches approved evidence')).toBeTruthy();
  });

  it('keeps mobile supporting rationale on demand with keyboard focus and retained evidence', async () => {
    const onDecision = vi.fn().mockResolvedValue(undefined);
    const listeners: Array<() => void> = [];
    vi.stubGlobal('matchMedia', vi.fn((query: string) => ({
      matches: query === '(max-width: 780px)', media: query, onchange: null,
      addEventListener: vi.fn((_event: string, listener: () => void) => listeners.push(listener)),
      removeEventListener: vi.fn(),
      addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(),
    })));
    await render(<DailyReviewInbox {...props({ onDecision })} />);
    const evidence = inbox().querySelector<HTMLElement>('.daily-inbox-evidence');
    const toggle = getByRole(inbox(), 'button', { name: 'Show supporting rationale' });
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(toggle.getAttribute('aria-controls')).toBe(evidence?.id);
    expect(evidence?.hidden).toBe(true);
    expect(evidence?.textContent).toContain('Python matches approved evidence');
    expect(evidence?.textContent).toContain('Fixture board');
    expect(evidence?.textContent).toContain('posted 2026-12-14');
    expect(evidence?.textContent).toContain('Salary not provided');
    expect(evidence?.querySelector('a')?.getAttribute('href')).toBe('https://jobs.example.invalid/1');
    expect(inbox().textContent).toContain('2026-12-14 · America/Chicago');
    expect(inbox().textContent).toContain(batch.cutoff_start);
    expect(inbox().textContent).toContain(batch.cutoff_end);
    expect(inbox().textContent).toContain('Reviewing this inbox never submits an application.');

    toggle.focus();
    await click(toggle);
    expect(document.activeElement).toBe(toggle);
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(toggle.textContent).toContain('Hide supporting rationale');
    expect(evidence?.hidden).toBe(false);
    expect(getByRole(inbox(), 'link', { name: 'Fixture board' })).toBeTruthy();
    expect(onDecision).not.toHaveBeenCalled();

    await click(toggle);
    expect(document.activeElement).toBe(toggle);
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(evidence?.hidden).toBe(true);
    expect(onDecision).not.toHaveBeenCalled();
  });

  it('preserves decision payload, busy state, and manual-only semantics on mobile', async () => {
    const pending = deferred<void>();
    const onDecision = vi.fn().mockReturnValueOnce(pending.promise);
    vi.stubGlobal('matchMedia', vi.fn((query: string) => ({
      matches: query === '(max-width: 780px)', media: query, onchange: null,
      addEventListener: vi.fn(), removeEventListener: vi.fn(),
      addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(),
    })));
    await render(<DailyReviewInbox {...props({ onDecision })} />);
    const snooze = getByRole(inbox(), 'button', { name: 'Snooze' });
    snooze.focus();
    await click(snooze);
    expect(onDecision).toHaveBeenCalledWith('profile-a', 'job-1', {
      status: 'SNOOZED', request_id: expect.any(String), expected_profile_version: batch.profile_version,
      day: batch.day, timezone: batch.timezone, snooze_until: '2026-12-15T06:00:00+00:00',
    });
    expect(snooze.getAttribute('aria-busy')).toBe('true');
    expect(snooze.hasAttribute('disabled')).toBe(false);
    expect(document.activeElement).toBe(snooze);
    expect(inbox().textContent).toContain('Reviewing this inbox never submits an application.');
    await act(async () => pending.resolve());
    expect(getByRole(inbox(), 'status').textContent)
      .toBe('Snoozed Systems Engineer until the next local review day.');
  });

  it('uses scoped semantic-token CSS with no raw colors or shared overrides', () => {
    const declarations = css.replace(/\/\*[\s\S]*?\*\//g, '');
    expect(declarations).not.toMatch(/#[0-9A-Fa-f]{3,8}\b/);
    expect(declarations).not.toMatch(/\brgba?\s*\(/i);
    expect(declarations).not.toMatch(/\bhsla?\s*\(/i);
    expect(declarations).not.toMatch(/[\s:]-(?:clamp|min|max|var)\(/);
    const selectors = declarations.split('\n').map(line => line.trim()).filter(line => line.startsWith('.'));
    expect(selectors.length).toBeGreaterThan(10);
    expect(selectors.every(line => line.startsWith('.daily-review-inbox'))).toBe(true);
    expect(declarations).toContain('var(--color-surface)');
    expect(declarations).toContain('var(--color-bg)');
    expect(declarations).toContain('var(--color-focus)');
    expect(declarations).toContain('var(--height-control-touch)');
    expect(declarations).toContain('.daily-inbox-evidence[hidden]');
    expect(declarations).toContain('@media (max-width: 780px)');
    expect(declarations).toContain('@media (prefers-reduced-motion: reduce)');
  });
});
