// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getByRole, getByText, queryByText } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { DailyReviewInbox, type DailyReviewBatch, type DailyReviewDecisionRequest } from './daily-review-inbox';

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
    expect(getByRole(inbox(), 'button', { name: 'Mark reviewed' }).hasAttribute('disabled')).toBe(true);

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
    expect(getByRole(inbox(), 'button', { name: 'Mark reviewed' }).hasAttribute('disabled')).toBe(false);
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
});
