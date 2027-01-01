// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getByRole, getByText, queryByRole, queryByText } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  DailyReviewInboxConnected,
  localReviewDay,
  localReviewTimezone,
} from './daily-review-inbox-connected';

const VERSION_A = 'a'.repeat(64);
const VERSION_B = 'b'.repeat(64);

function makeItem(overrides: Record<string, unknown> = {}) {
  return {
    job_id: 'job-interaction-1',
    kind: 'NEW_MATCH',
    event_at: '2026-12-27T10:00:00+00:00',
    title: 'Synthetic Interactions Engineer',
    company: 'Synthetic Interactions Co',
    match_rationale: ['Python matches approved evidence'],
    source_evidence: [
      { source: 'Synthetic board', url: 'https://jobs.example.invalid/interaction-1', posted_at: '2026-12-27' },
    ],
    unknowns: ['Compensation band not provided'],
    ...overrides,
  };
}

function makeBatch(overrides: Record<string, unknown> = {}) {
  return {
    profile_version: VERSION_A,
    day: localReviewDay(),
    timezone: localReviewTimezone(),
    cutoff_start: '2026-12-27T00:00:00+00:00',
    cutoff_end: '2026-12-27T23:59:59+00:00',
    has_more: false,
    items: [makeItem()],
    ...overrides,
  };
}

let container: HTMLDivElement;
let root: Root | null;

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  let seq = 0;
  vi.stubGlobal('crypto', { randomUUID: () => `interaction-req-${++seq}` });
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

async function render(profileId: string, request: (path: string, init?: RequestInit) => Promise<unknown>) {
  await act(async () => {
    root!.render(<DailyReviewInboxConnected profileId={profileId} request={request} />);
  });
}

async function click(element: HTMLElement) {
  await act(async () => {
    fireEvent.click(element);
  });
}

function inbox() {
  return getByRole(container, 'region', { name: 'Daily matched jobs inbox' });
}

async function flushPromises(turns = 6) {
  for (let index = 0; index < turns; index += 1) await Promise.resolve();
}

describe('daily review inbox interaction gaps (#461)', () => {
  it.each(['readback unavailable', 'item still present', 'mismatched receipt'])(
    'does not issue an alternate decision after an unconfirmed write: %s', async failure => {
    const request = vi.fn((_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        return Promise.resolve({
          status: failure === 'mismatched receipt' ? 'SNOOZED' : 'REVIEWED',
          snooze_until: null,
          timestamp: new Date().toISOString(),
        });
      }
      const writes = request.mock.calls.filter(([, options]) => options?.method === 'PUT');
      return writes.length && failure === 'readback unavailable'
        ? Promise.reject(new Error('synthetic readback unavailable')) : Promise.resolve(makeBatch());
    });
    await render('profile-a', request);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    expect(getByText(container, 'The review choice could not be confirmed after it was sent.')).toBeTruthy();
    expect(queryByText(container, 'The review choice could not be saved. Try again.')).toBeNull();
    expect(container.querySelectorAll('[role="alert"]')).toHaveLength(1);
    await click(getByRole(inbox(), 'button', { name: 'Refresh daily inbox' }));
    await click(getByRole(inbox(), 'button', { name: 'Snooze' }));
    expect(request.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(1);
  });

  it('keeps a pending decision owned across refresh and ignores a late stale refresh batch', async () => {
    const batch = makeBatch();
    let resolvePut!: (value: unknown) => void;
    const pendingPut = new Promise<unknown>(resolve => { resolvePut = resolve; });
    let writeSignal: AbortSignal | undefined;
    let resolveRefresh!: (value: unknown) => void;
    const pendingRefresh = new Promise<unknown>(resolve => { resolveRefresh = resolve; });
    let getCount = 0;
    const request = vi.fn((_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        writeSignal = init.signal ?? undefined;
        return pendingPut;
      }
      getCount += 1;
      if (getCount === 1) return Promise.resolve(batch);
      if (getCount === 2) return pendingRefresh;
      return Promise.resolve({ ...batch, items: [] });
    });

    await render('profile-a', request);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    expect(writeSignal?.aborted).toBe(false);

    await click(getByRole(inbox(), 'button', { name: 'Refresh daily inbox' }));
    expect(getCount).toBe(2);
    expect(writeSignal?.aborted).toBe(false);

    await act(async () => {
      resolvePut({ status: 'REVIEWED', snooze_until: null, timestamp: new Date().toISOString() });
      await flushPromises();
    });
    expect(getCount).toBe(3);
    expect(getByText(inbox(), 'No new matched jobs or review items in this daily window.')).toBeTruthy();
    expect(queryByRole(inbox(), 'alert')).toBeNull();

    await act(async () => {
      resolveRefresh(batch);
      await flushPromises();
    });
    expect(getByText(inbox(), 'No new matched jobs or review items in this daily window.')).toBeTruthy();
    expect(queryByText(inbox(), 'Synthetic Interactions Engineer')).toBeNull();
  });

  it('keeps a pending decision busy and its retry identity when refresh settles first and the write fails', async () => {
    const batch = makeBatch();
    let resolveRefresh!: (value: unknown) => void;
    const pendingRefresh = new Promise<unknown>(resolve => { resolveRefresh = resolve; });
    let rejectPut!: (error: unknown) => void;
    const pendingPut = new Promise<unknown>((_resolve, reject) => { rejectPut = reject; });
    let getCount = 0;
    const request = vi.fn((_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') return pendingPut;
      getCount += 1;
      if (getCount === 1) return Promise.resolve(batch);
      if (getCount === 2) return pendingRefresh;
      return Promise.resolve(batch);
    });

    await render('profile-a', request);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    expect(getByRole(inbox(), 'button', { name: 'Mark reviewed' }).getAttribute('aria-busy')).toBe('true');

    await click(getByRole(inbox(), 'button', { name: 'Refresh daily inbox' }));
    expect(getCount).toBe(2);
    await act(async () => {
      resolveRefresh(batch);
      await flushPromises();
    });

    expect(getByText(inbox(), 'Synthetic Interactions Engineer')).toBeTruthy();
    expect(getByRole(inbox(), 'button', { name: 'Mark reviewed' }).getAttribute('aria-busy')).toBe('true');
    expect(getByRole(inbox(), 'button', { name: 'Snooze' }).getAttribute('aria-disabled')).toBe('true');

    await act(async () => {
      rejectPut(new Error('temporary synthetic write failure'));
      await flushPromises();
    });
    expect(getByRole(inbox(), 'alert').textContent).toContain('The review choice could not be saved. Try again.');
    expect(getByText(inbox(), 'Synthetic Interactions Engineer')).toBeTruthy();

    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    const writes = request.mock.calls.filter(([, init]) => init?.method === 'PUT');
    expect(writes).toHaveLength(2);
    expect(JSON.parse(String(writes[0][1]?.body)).request_id).toBe(
      JSON.parse(String(writes[1][1]?.body)).request_id,
    );
  });

  it('fails closed on an inverted cutoff window or a has_more batch without items', async () => {
    const cases = [
      {
        label: 'inverted cutoff',
        value: makeBatch({
          cutoff_start: '2026-12-27T23:59:59+00:00',
          cutoff_end: '2026-12-27T00:00:00+00:00',
        }),
      },
      {
        label: 'has_more without items',
        value: makeBatch({ has_more: true, items: [] }),
      },
    ];
    for (const testCase of cases) {
      const request = vi.fn(async (): Promise<unknown> => testCase.value);
      await render('profile-a', request);
      const region = inbox();
      expect(getByText(region, 'Daily inbox unavailable'), testCase.label).toBeTruthy();
      expect(getByRole(region, 'alert').textContent, testCase.label).toContain(
        'Daily matched jobs could not be loaded. Retry the request.',
      );
      expect(queryByText(region, 'Synthetic Interactions Engineer'), testCase.label).toBeNull();
      await render('', request);
    }
  });

  it('rejects a batch that explicitly carries a different profile_id but accepts the matching one', async () => {
    const foreign = makeBatch({ profile_id: 'other-profile' });
    const foreignRequest = vi.fn(async (): Promise<unknown> => foreign);
    await render('profile-a', foreignRequest);
    const foreignRegion = inbox();
    expect(getByText(foreignRegion, 'Daily inbox unavailable')).toBeTruthy();
    expect(queryByText(foreignRegion, 'Synthetic Interactions Engineer')).toBeNull();

    const selected = makeBatch({ profile_id: 'profile-a' });
    const selectedRequest = vi.fn(async (): Promise<unknown> => selected);
    await render('profile-a', selectedRequest);
    expect(getByText(inbox(), 'Synthetic Interactions Engineer')).toBeTruthy();
  });

  it('fails closed for an invalid selected profile without throwing or issuing requests', async () => {
    const request = vi.fn(async (): Promise<unknown> => makeBatch());
    for (const invalidProfile of [' profile-a ', 'bad/profile', 'bad\nprofile', '.', '..', 'x'.repeat(129)]) {
      await render(invalidProfile, request);
      const region = inbox();
      expect(getByRole(region, 'alert').textContent, invalidProfile).toContain(
        'The selected profile is not valid for the daily inbox.',
      );
      expect(queryByText(region, 'Synthetic Interactions Engineer'), invalidProfile).toBeNull();
      await render('', request);
    }
    expect(request).not.toHaveBeenCalled();
  });

  it('recovers from an initial load failure when Retry is clicked', async () => {
    let failing = true;
    const batch = makeBatch();
    const request = vi.fn(async (): Promise<unknown> => {
      if (failing) throw new Error('temporary synthetic failure');
      return batch;
    });
    await render('profile-a', request);
    const region = inbox();
    expect(getByText(region, 'Daily inbox unavailable')).toBeTruthy();
    failing = false;
    await click(getByRole(region, 'button', { name: 'Retry' }));
    expect(getByText(inbox(), 'Synthetic Interactions Engineer')).toBeTruthy();
    expect(request).toHaveBeenCalledTimes(2);
  });

  it('retains timeout uncertainty when Reload batch returns the same profile version', async () => {
    const batch = makeBatch();
    let getCount = 0;
    const request = vi.fn(async (_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        throw Object.assign(new Error('synthetic timeout'), { code: 'REQUEST_TIMEOUT' });
      }
      getCount += 1;
      return getCount === 1 ? batch : { ...batch, items: [] };
    });

    await render('profile-a', request);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    expect(getByRole(container, 'alert').textContent).toContain(
      'The review choice timed out before confirmation.',
    );

    await click(getByRole(container, 'button', { name: 'Reload batch' }));
    await act(async () => { await flushPromises(); });
    expect(getCount).toBe(2);
    expect(getByText(inbox(), 'No new matched jobs or review items in this daily window.')).toBeTruthy();
    expect(getByRole(container, 'alert').textContent).toContain('The review choice timed out before confirmation.');
  });

  it('keeps the retry request identity after Reload batch retains a timeout', async () => {
    const batch = makeBatch();
    let getCount = 0;
    let putCount = 0;
    const request = vi.fn((_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        putCount += 1;
        if (putCount === 1) {
          return Promise.reject(Object.assign(new Error('synthetic timeout'), { code: 'REQUEST_TIMEOUT' }));
        }
        return Promise.resolve({
          status: 'REVIEWED',
          snooze_until: null,
          timestamp: new Date().toISOString(),
        });
      }
      getCount += 1;
      return Promise.resolve(getCount === 3 ? { ...batch, items: [] } : { ...batch });
    });

    await render('profile-a', request);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    expect(getByRole(container, 'alert').textContent).toContain(
      'The review choice timed out before confirmation.',
    );

    await click(getByRole(container, 'button', { name: 'Reload batch' }));
    await act(async () => { await flushPromises(); });
    expect(getCount).toBe(2);
    expect(getByText(inbox(), 'Synthetic Interactions Engineer')).toBeTruthy();
    expect(getByRole(container, 'alert').textContent).toContain('The review choice timed out before confirmation.');

    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    await act(async () => { await flushPromises(); });
    const writes = request.mock.calls.filter(([, init]) => init?.method === 'PUT');
    expect(writes).toHaveLength(2);
    expect(JSON.parse(String(writes[0][1]?.body)).request_id).toBe(
      JSON.parse(String(writes[1][1]?.body)).request_id,
    );
    expect(getByText(inbox(), 'No new matched jobs or review items in this daily window.')).toBeTruthy();
  });

  it('reconciles a deferred refresh after a failed decision instead of leaving the stale batch', async () => {
    const stale = makeBatch({
      profile_version: VERSION_A,
      items: [makeItem({ job_id: 'job-stale-1', title: 'Stale Deferred Engineer' })],
    });
    const refreshed = makeBatch({
      profile_version: VERSION_B,
      items: [makeItem({ job_id: 'job-refreshed-1', title: 'Refreshed Deferred Engineer' })],
    });
    let resolveRefresh!: (value: unknown) => void;
    const pendingRefresh = new Promise<unknown>(resolve => { resolveRefresh = resolve; });
    let rejectPut!: (reason?: unknown) => void;
    const pendingPut = new Promise<unknown>((_resolve, reject) => { rejectPut = reject; });
    let getCount = 0;
    const request = vi.fn((_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') return pendingPut;
      getCount += 1;
      if (getCount === 1) return Promise.resolve(stale);
      if (getCount === 2) return pendingRefresh;
      return Promise.resolve(refreshed);
    });

    await render('profile-a', request);
    expect(getByText(inbox(), 'Stale Deferred Engineer')).toBeTruthy();
    await click(getByRole(inbox(), 'button', { name: 'Refresh daily inbox' }));
    expect(getCount).toBe(2);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));

    await act(async () => {
      resolveRefresh(refreshed);
      await flushPromises();
    });
    expect(getByText(inbox(), 'Stale Deferred Engineer')).toBeTruthy();
    expect(queryByText(inbox(), 'Refreshed Deferred Engineer')).toBeNull();

    await act(async () => {
      rejectPut(new Error('synthetic deferred decision failure'));
      await flushPromises();
    });
    expect(getCount).toBe(3);
    expect(getByText(inbox(), 'Refreshed Deferred Engineer')).toBeTruthy();
    expect(queryByText(inbox(), 'Stale Deferred Engineer')).toBeNull();
    expect(inbox().textContent).toContain(`Batch version ${VERSION_B}`);
  });

  it('surfaces the refresh failure warning when a deferred refresh and the decision both fail', async () => {
    const batch = makeBatch();
    let rejectRefresh!: (reason?: unknown) => void;
    const pendingRefresh = new Promise<unknown>((_resolve, reject) => { rejectRefresh = reject; });
    let rejectPut!: (reason?: unknown) => void;
    const pendingPut = new Promise<unknown>((_resolve, reject) => { rejectPut = reject; });
    let getCount = 0;
    const request = vi.fn((_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') return pendingPut;
      getCount += 1;
      if (getCount === 1) return Promise.resolve(batch);
      if (getCount === 2) return pendingRefresh;
      return Promise.reject(new Error('synthetic retry refresh failure'));
    });

    await render('profile-a', request);
    await click(getByRole(inbox(), 'button', { name: 'Refresh daily inbox' }));
    expect(getCount).toBe(2);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    await act(async () => {
      rejectRefresh(new Error('synthetic deferred refresh failure'));
      await flushPromises();
    });
    expect(queryByText(container, 'Daily matched jobs could not be refreshed. Retry the request.')).toBeNull();

    await act(async () => {
      rejectPut(new Error('synthetic failed decision'));
      await flushPromises();
    });
    expect(getCount).toBe(3);
    expect(getByRole(inbox(), 'alert').textContent).toContain(
      'The review choice could not be saved. Try again.',
    );
    const alertTexts = Array.from(container.querySelectorAll('[role="alert"]'))
      .map(element => element.textContent ?? '');
    expect(alertTexts.some(text => text.includes(
      'Daily matched jobs could not be refreshed. Retry the request.',
    ))).toBe(true);
    expect(getByText(inbox(), 'Synthetic Interactions Engineer')).toBeTruthy();
  });

  it('preserves an ordinary decision error when a deferred same-version refresh returns identical items', async () => {
    const batch = makeBatch();
    let resolveRefresh!: (value: unknown) => void;
    const pendingRefresh = new Promise<unknown>(resolve => { resolveRefresh = resolve; });
    let rejectPut!: (reason?: unknown) => void;
    const pendingPut = new Promise<unknown>((_resolve, reject) => { rejectPut = reject; });
    let getCount = 0;
    let putCount = 0;
    const request = vi.fn((_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        putCount += 1;
        if (putCount === 1) return pendingPut;
        return Promise.resolve({
          status: 'REVIEWED',
          snooze_until: null,
          timestamp: new Date().toISOString(),
        });
      }
      getCount += 1;
      if (getCount === 1) return Promise.resolve(batch);
      if (getCount === 2) return pendingRefresh;
      if (getCount === 3) return Promise.resolve(makeBatch());
      return Promise.resolve(makeBatch({ items: [] }));
    });

    await render('profile-a', request);
    await click(getByRole(inbox(), 'button', { name: 'Refresh daily inbox' }));
    expect(getCount).toBe(2);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));

    await act(async () => {
      resolveRefresh(makeBatch());
      await flushPromises();
    });
    await act(async () => {
      rejectPut(new Error('synthetic ordinary failure'));
      await flushPromises();
    });

    expect(getCount).toBe(3);
    expect(getByRole(inbox(), 'alert').textContent).toContain(
      'The review choice could not be saved. Try again.',
    );
    expect(container.querySelectorAll('[role="alert"]')).toHaveLength(1);
    expect(getByText(inbox(), 'Synthetic Interactions Engineer')).toBeTruthy();

    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    await act(async () => { await flushPromises(); });
    const writes = request.mock.calls.filter(([, init]) => init?.method === 'PUT');
    expect(writes).toHaveLength(2);
    expect(JSON.parse(String(writes[0][1]?.body)).request_id).toBe(
      JSON.parse(String(writes[1][1]?.body)).request_id,
    );
    expect(getByText(inbox(), 'No new matched jobs or review items in this daily window.')).toBeTruthy();
    expect(queryByRole(container, 'alert')).toBeNull();
  });

  it('preserves ordinary decision error and reconciles items across a changed same-version refresh', async () => {
    const initial = makeBatch();
    const updated = makeBatch({
      items: [
        makeItem(),
        makeItem({ job_id: 'job-interaction-2', title: 'Newly Matched Same-Version Engineer' }),
      ],
    });
    let resolveRefresh!: (value: unknown) => void;
    const pendingRefresh = new Promise<unknown>(resolve => { resolveRefresh = resolve; });
    let rejectPut!: (reason?: unknown) => void;
    const pendingPut = new Promise<unknown>((_resolve, reject) => { rejectPut = reject; });
    let getCount = 0;
    let putCount = 0;
    const request = vi.fn((_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        putCount += 1;
        if (putCount === 1) return pendingPut;
        return Promise.resolve({
          status: 'REVIEWED',
          snooze_until: null,
          timestamp: new Date().toISOString(),
        });
      }
      getCount += 1;
      if (getCount === 1) return Promise.resolve(initial);
      if (getCount === 2) return pendingRefresh;
      if (getCount === 3) return Promise.resolve(updated);
      return Promise.resolve(makeBatch({ items: [updated.items[1]] }));
    });

    await render('profile-a', request);
    await click(getByRole(inbox(), 'button', { name: 'Refresh daily inbox' }));
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    await act(async () => {
      resolveRefresh(updated);
      await flushPromises();
    });
    await act(async () => {
      rejectPut(new Error('synthetic ordinary failure'));
      await flushPromises();
    });

    expect(getCount).toBe(3);
    expect(getByText(inbox(), 'Synthetic Interactions Engineer')).toBeTruthy();
    expect(getByText(inbox(), 'Newly Matched Same-Version Engineer')).toBeTruthy();
    const alerts = container.querySelectorAll('[role="alert"]');
    expect(alerts).toHaveLength(1);
    expect(alerts[0].textContent).toContain('The review choice could not be saved. Try again.');

    const firstArticle = getByRole(inbox(), 'article', {
      name: 'Synthetic Interactions Engineer at Synthetic Interactions Co',
    });
    await click(getByRole(firstArticle, 'button', { name: 'Mark reviewed' }));
    await act(async () => { await flushPromises(); });
    const writes = request.mock.calls.filter(([, init]) => init?.method === 'PUT');
    expect(writes).toHaveLength(2);
    expect(JSON.parse(String(writes[0][1]?.body)).request_id).toBe(
      JSON.parse(String(writes[1][1]?.body)).request_id,
    );
    expect(queryByText(inbox(), 'Synthetic Interactions Engineer')).toBeNull();
    expect(getByText(inbox(), 'Newly Matched Same-Version Engineer')).toBeTruthy();
    expect(queryByRole(container, 'alert')).toBeNull();
  });

  it('preserves stale-profile and timeout guidance across same-version refresh until resolved or reloaded', async () => {
    const staleBatch = makeBatch();
    let getCount = 0;
    const staleRequest = vi.fn((_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        return Promise.reject(Object.assign(new Error('stale'), { code: 'DAILY_REVIEW_PROFILE_STALE' }));
      }
      getCount += 1;
      if (getCount === 1) return Promise.resolve(staleBatch);
      if (getCount === 2) return Promise.resolve(makeBatch());
      return Promise.resolve(makeBatch({ profile_version: VERSION_B, items: [] }));
    });

    await render('profile-a', staleRequest);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    expect(getByRole(inbox(), 'alert').textContent).toContain(
      'The active profile changed after this batch loaded, so the review choice was not saved.',
    );

    await click(getByRole(inbox(), 'button', { name: 'Refresh daily inbox' }));
    await act(async () => { await flushPromises(); });
    expect(getCount).toBe(2);
    expect(container.querySelectorAll('[role="alert"]')).toHaveLength(1);
    expect(getByRole(inbox(), 'alert').textContent).toContain(
      'The active profile changed after this batch loaded, so the review choice was not saved.',
    );

    await click(getByRole(inbox(), 'button', { name: 'Reload batch' }));
    await act(async () => { await flushPromises(); });
    expect(getCount).toBe(3);
    expect(queryByRole(container, 'alert')).toBeNull();
    expect(inbox().textContent).toContain(`Batch version ${VERSION_B}`);

    await render('', staleRequest);

    let timeoutGetCount = 0;
    const updatedWithSameItem = makeBatch({
      items: [makeItem({ title: 'Updated Timeout Engineer' })],
    });
    const timeoutRequest = vi.fn((_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        return Promise.reject(Object.assign(new Error('timeout'), { code: 'REQUEST_TIMEOUT' }));
      }
      timeoutGetCount += 1;
      if (timeoutGetCount === 1) return Promise.resolve(makeBatch());
      if (timeoutGetCount === 2) return Promise.resolve(updatedWithSameItem);
      return Promise.resolve(makeBatch({ items: [] }));
    });

    await render('profile-a', timeoutRequest);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    expect(getByRole(container, 'alert').textContent).toContain(
      'The review choice timed out before confirmation.',
    );

    await click(getByRole(inbox(), 'button', { name: 'Refresh daily inbox' }));
    await act(async () => { await flushPromises(); });
    expect(timeoutGetCount).toBe(2);
    expect(getByText(inbox(), 'Updated Timeout Engineer')).toBeTruthy();
    const timeoutAlerts = container.querySelectorAll('[role="alert"]');
    expect(timeoutAlerts).toHaveLength(1);
    expect(timeoutAlerts[0].textContent).toContain(
      'The review choice timed out before confirmation.',
    );

    await click(getByRole(container, 'button', { name: 'Reload batch' }));
    await act(async () => { await flushPromises(); });
    expect(timeoutGetCount).toBe(3);
    expect(getByText(inbox(), 'No new matched jobs or review items in this daily window.')).toBeTruthy();
    expect(getByRole(container, 'alert').textContent).toContain('The review choice timed out before confirmation.');
    await click(getByRole(container, 'button', { name: /^Dismiss notice —/ }));
    expect(queryByRole(container, 'alert')).toBeNull();
  });

  it('retains timeout guidance when refresh and reload omit the acted item until dismissal', async () => {
    let getCount = 0;
    const request = vi.fn((_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        return Promise.reject(Object.assign(new Error('timeout'), { code: 'REQUEST_TIMEOUT' }));
      }
      getCount += 1;
      return Promise.resolve(getCount === 1 ? makeBatch() : makeBatch({ items: [] }));
    });

    await render('profile-a', request);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    expect(getByRole(container, 'alert').textContent).toContain(
      'The review choice timed out before confirmation.',
    );

    await click(getByRole(inbox(), 'button', { name: 'Refresh daily inbox' }));
    await act(async () => { await flushPromises(); });
    expect(getCount).toBe(2);
    expect(getByText(inbox(), 'No new matched jobs or review items in this daily window.')).toBeTruthy();
    expect(getByRole(container, 'alert').textContent).toContain('The review choice timed out before confirmation.');
    await click(getByRole(container, 'button', { name: 'Reload batch' }));
    await act(async () => { await flushPromises(); });
    expect(getByRole(container, 'alert').textContent).toContain('The review choice timed out before confirmation.');
    await click(getByRole(container, 'button', { name: /^Dismiss notice —/ }));
    expect(queryByRole(container, 'alert')).toBeNull();
  });

  it('clears an ordinary decision error on same-version refresh when the acted item disappears', async () => {
    let getCount = 0;
    const remaining = makeItem({ job_id: 'job-interaction-2', title: 'Remaining Same-Version Engineer' });
    const request = vi.fn((_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        return Promise.reject(new Error('synthetic transient failure'));
      }
      getCount += 1;
      return Promise.resolve(
        getCount === 1
          ? makeBatch({ items: [makeItem(), remaining] })
          : makeBatch({ items: [remaining] }),
      );
    });

    await render('profile-a', request);
    const firstArticle = getByRole(inbox(), 'article', {
      name: 'Synthetic Interactions Engineer at Synthetic Interactions Co',
    });
    await click(getByRole(firstArticle, 'button', { name: 'Mark reviewed' }));
    expect(getByRole(inbox(), 'alert').textContent).toContain(
      'The review choice could not be saved. Try again.',
    );

    await click(getByRole(inbox(), 'button', { name: 'Refresh daily inbox' }));
    await act(async () => { await flushPromises(); });
    expect(getCount).toBe(2);
    expect(queryByText(inbox(), 'Synthetic Interactions Engineer')).toBeNull();
    expect(getByText(inbox(), 'Remaining Same-Version Engineer')).toBeTruthy();
    expect(queryByRole(container, 'alert')).toBeNull();
  });

  it('retains timeout uncertainty when a bounded refresh omits the acted item', async () => {
    let getCount = 0;
    const request = vi.fn((_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') return Promise.reject(Object.assign(new Error('timeout'), { code: 'REQUEST_TIMEOUT' }));
      getCount += 1;
      const items = Array.from({ length: 25 }, (_, i) => makeItem({ job_id: `new-${i}`, title: `New role ${i}` }));
      return Promise.resolve(getCount === 1 ? makeBatch() : makeBatch({ items, has_more: true }));
    });
    await render('profile-a', request);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    expect(getByRole(container, 'alert').textContent).toContain('The review choice timed out before confirmation.');
    await click(getByRole(inbox(), 'button', { name: 'Refresh daily inbox' }));
    await act(async () => { await flushPromises(); });
    expect(getByRole(container, 'alert').textContent).toContain('The review choice timed out before confirmation.');
  });

  it.each(['timeout', 'success'])('does not issue an alternate snooze after review timeout when it would %s', async outcome => {
    const request = vi.fn((_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method !== 'PUT') return Promise.resolve(makeBatch());
      const writes = request.mock.calls.filter(([, options]) => options?.method === 'PUT');
      if (writes.length === 1 || outcome === 'timeout') {
        return Promise.reject(Object.assign(new Error('timeout'), { code: 'REQUEST_TIMEOUT' }));
      }
      return Promise.resolve({ status: 'SNOOZED', snooze_until: JSON.parse(String(init.body)).snooze_until, timestamp: new Date().toISOString() });
    });
    await render('profile-a', request);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    await click(getByRole(inbox(), 'button', { name: 'Snooze' }));
    expect(request.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(1);
    expect(getByText(container, 'The review choice timed out before confirmation.')).toBeTruthy();
  });

  it('allows another item to be reviewed without clearing the first timeout', async () => {
    const second = makeItem({ job_id: 'job-independent', title: 'Independent Engineer' });
    let gets = 0;
    const request = vi.fn((_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        if (_path.includes('job-independent')) return Promise.resolve({ status: 'REVIEWED', snooze_until: null, timestamp: new Date().toISOString() });
        return Promise.reject(Object.assign(new Error('timeout'), { code: 'REQUEST_TIMEOUT' }));
      }
      gets += 1;
      return Promise.resolve(makeBatch({ items: gets === 1 ? [makeItem(), second] : [makeItem()] }));
    });
    await render('profile-a', request);
    const first = getByRole(inbox(), 'article', { name: 'Synthetic Interactions Engineer at Synthetic Interactions Co' });
    await click(getByRole(first, 'button', { name: 'Mark reviewed' }));
    const other = getByRole(inbox(), 'article', { name: 'Independent Engineer at Synthetic Interactions Co' });
    await click(getByRole(other, 'button', { name: 'Mark reviewed' }));
    await act(async () => { await flushPromises(); });
    expect(request.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(2);
    expect(queryByText(inbox(), 'Independent Engineer')).toBeNull();
    expect(getByText(container, 'The review choice timed out before confirmation.')).toBeTruthy();
  });

  it('retains separate timeouts for independent items and blocks alternate writes for each', async () => {
    const second = makeItem({ job_id: 'job-independent', title: 'Independent Engineer' });
    const request = vi.fn((_path: string, init?: RequestInit): Promise<unknown> =>
      init?.method === 'PUT'
        ? Promise.reject(Object.assign(new Error('timeout'), { code: 'REQUEST_TIMEOUT' }))
        : Promise.resolve(makeBatch({ items: [makeItem(), second] })));
    await render('profile-a', request);
    const first = getByRole(inbox(), 'article', { name: 'Synthetic Interactions Engineer at Synthetic Interactions Co' });
    const other = getByRole(inbox(), 'article', { name: 'Independent Engineer at Synthetic Interactions Co' });
    await click(getByRole(first, 'button', { name: 'Mark reviewed' }));
    await click(getByRole(other, 'button', { name: 'Mark reviewed' }));
    expect(request.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(2);
    expect(container.querySelectorAll('[role="alert"]')).toHaveLength(2);
    await click(getByRole(other, 'button', { name: 'Snooze' }));
    expect(request.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(2);
  });

  it('identifies each timed-out item and action and dismisses only the selected notice', async () => {
    const second = makeItem({ job_id: 'job-independent', title: 'Independent Engineer' });
    const request = vi.fn((_path: string, init?: RequestInit): Promise<unknown> =>
      init?.method === 'PUT'
        ? Promise.reject(Object.assign(new Error('timeout'), { code: 'REQUEST_TIMEOUT' }))
        : Promise.resolve(makeBatch({ items: [makeItem(), second] })));
    await render('profile-a', request);
    const first = getByRole(inbox(), 'article', { name: 'Synthetic Interactions Engineer at Synthetic Interactions Co' });
    const other = getByRole(inbox(), 'article', { name: 'Independent Engineer at Synthetic Interactions Co' });
    await click(getByRole(first, 'button', { name: 'Mark reviewed' }));
    await click(getByRole(other, 'button', { name: 'Snooze' }));
    const firstContext = 'Mark reviewed: Synthetic Interactions Engineer at Synthetic Interactions Co (job-interaction-1)';
    const secondContext = 'Snooze: Independent Engineer at Synthetic Interactions Co (job-independent)';
    expect(getByRole(container, 'heading', { name: `Decision outcome unknown — ${firstContext}` })).toBeTruthy();
    expect(getByRole(container, 'heading', { name: `Decision outcome unknown — ${secondContext}` })).toBeTruthy();
    await click(getByRole(container, 'button', { name: `Dismiss notice — ${secondContext}` }));
    expect(queryByRole(container, 'heading', { name: `Decision outcome unknown — ${secondContext}` })).toBeNull();
    expect(getByRole(container, 'heading', { name: `Decision outcome unknown — ${firstContext}` })).toBeTruthy();
    await click(getByRole(first, 'button', { name: 'Snooze' }));
    expect(request.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(2);
  });

  it('retains a decision error when the candidate scan is truncated and omits the item', async () => {
    let getCount = 0;
    const request = vi.fn((_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') return Promise.reject(new Error('synthetic failure'));
      getCount += 1;
      return Promise.resolve(getCount === 1 ? makeBatch() : makeBatch({ items: [], candidate_scan_truncated: true }));
    });
    await render('profile-a', request);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    await click(getByRole(inbox(), 'button', { name: 'Refresh daily inbox' }));
    await act(async () => { await flushPromises(); });
    expect(getByRole(container, 'alert').textContent).toContain('The review choice could not be saved. Try again.');
  });

  it('retains timeout uncertainty when a refresh changes the profile version', async () => {
    let getCount = 0;
    const request = vi.fn((_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') return Promise.reject(Object.assign(new Error('timeout'), { code: 'REQUEST_TIMEOUT' }));
      getCount += 1;
      return Promise.resolve(getCount === 1 ? makeBatch() : makeBatch({ items: [], profile_version: VERSION_B }));
    });
    await render('profile-a', request);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    await click(getByRole(inbox(), 'button', { name: 'Refresh daily inbox' }));
    await act(async () => { await flushPromises(); });
    expect(getByRole(container, 'alert').textContent).toContain('The review choice timed out before confirmation.');
  });

  it('describes an initial timeout as an unknown outcome', async () => {
    const request = vi.fn((_path: string, init?: RequestInit): Promise<unknown> =>
      init?.method === 'PUT'
        ? Promise.reject(Object.assign(new Error('timeout'), { code: 'REQUEST_TIMEOUT' }))
        : Promise.resolve(makeBatch()));
    await render('profile-a', request);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    const alert = getByRole(container, 'alert');
    expect(alert.textContent).toContain('Decision outcome unknown');
    expect(alert.textContent).not.toContain('Decision not saved');
  });

  it('does not issue a fresh decision after an uncertain write and profile version change', async () => {
    let getCount = 0;
    const request = vi.fn((_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') return Promise.reject(Object.assign(new Error('timeout'), { code: 'REQUEST_TIMEOUT' }));
      getCount += 1;
      return Promise.resolve(getCount === 1 ? makeBatch() : makeBatch({ profile_version: VERSION_B }));
    });
    await render('profile-a', request);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    await click(getByRole(inbox(), 'button', { name: 'Refresh daily inbox' }));
    await act(async () => { await flushPromises(); });
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    expect(request.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(1);
    expect(getByText(container, 'The review choice timed out before confirmation.')).toBeTruthy();
  });

  it('fails closed on a timezone-naive item event_at timestamp', async () => {
    const request = vi.fn(async (): Promise<unknown> => makeBatch({
      items: [makeItem({ event_at: '2026-12-27T10:00:00' })],
    }));

    await render('profile-a', request);
    const region = inbox();
    expect(getByText(region, 'Daily inbox unavailable')).toBeTruthy();
    expect(queryByText(region, 'Synthetic Interactions Engineer')).toBeNull();
  });
});
