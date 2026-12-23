// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getByRole, getByText, queryByText } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { DailyReviewInboxConnected, localReviewDay, nextLocalMidnight } from './daily-review-inbox-connected';

const version = 'a'.repeat(64);
const payload = (overrides: Record<string, unknown> = {}) => ({
  profile_version: version, day: localReviewDay(), timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC',
  cutoff_start: '2026-12-14T00:00:00+00:00', cutoff_end: '2026-12-14T12:00:00+00:00', has_more: false,
  items: [{ job_id: 'job-1', kind: 'NEW_MATCH', event_at: '2026-12-14T10:00:00+00:00',
    title: 'Fixture engineer', company: 'Fixture Co', match_rationale: ['Skills match'],
    source_evidence: [{ source: 'Board', url: 'javascript:alert(1)', posted_at: null }], unknowns: [] }],
  ...overrides,
});

let container: HTMLDivElement;
let root: Root | null;

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('crypto', { randomUUID: () => 'request-id-1' });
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
  vi.useRealTimers();
});

async function render(profileId: string, request: (path: string, init?: RequestInit) => Promise<unknown>) {
  await act(async () => root!.render(<DailyReviewInboxConnected profileId={profileId} request={request} />));
}

async function click(element: HTMLElement) { await act(async () => fireEvent.click(element)); }

describe('connected daily review inbox', () => {
  it('uses browser-local day/timezone, persists the exact decision, and reads the batch back', async () => {
    const batch = payload({ candidate_scan_truncated: true });
    let gets = 0;
    const request = vi.fn(async (_path: string, init?: RequestInit): Promise<unknown> => {
      if (!init?.method) {
        gets += 1;
        return gets === 1 ? batch : { ...batch, items: [] };
      }
      return { status: 'SNOOZED', snooze_until: nextLocalMidnight(), timestamp: new Date().toISOString() };
    });
    await render('profile-a', request);
    const region = getByRole(container, 'region', { name: 'Daily matched jobs inbox' });
    expect(getByText(region, 'Fixture engineer')).toBeTruthy();
    expect(getByText(region, 'This inbox checked the first 500 scored jobs.')).toBeTruthy();
    expect(queryByText(region, 'Board')?.tagName).toBe('LI');
    expect(region.querySelector('a')).toBeNull();
    await click(getByRole(region, 'button', { name: 'Snooze' }));

    expect(request).toHaveBeenCalledTimes(3);
    expect(request.mock.calls[0][0]).toContain(`/profiles/profile-a/daily-review-inbox?day=${localReviewDay()}`);
    expect(request.mock.calls[0][0]).toContain(`timezone=${encodeURIComponent(batch.timezone as string)}`);
    const write = request.mock.calls[1];
    expect(write[0]).toBe('/profiles/profile-a/daily-review-inbox/job-1/decision');
    expect(write[1]?.method).toBe('PUT');
    expect(JSON.parse(String(write[1]?.body))).toEqual({
      status: 'SNOOZED', request_id: 'request-id-1', expected_profile_version: version,
      day: localReviewDay(), timezone: batch.timezone, snooze_until: nextLocalMidnight(),
    });
    expect(request.mock.calls[2][0]).toContain('/daily-review-inbox?');
    expect(queryByText(region, 'Fixture engineer')).toBeNull();
  });

  it('retains the same request id when write may have committed but readback fails', async () => {
    const batch = payload();
    let readCount = 0;
    const request = vi.fn(async (_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') return { status: 'REVIEWED', snooze_until: null, timestamp: new Date().toISOString() };
      readCount += 1;
      if (readCount === 2) throw new Error('temporary readback failure');
      return batch;
    });
    await render('profile-a', request);
    const region = getByRole(container, 'region', { name: 'Daily matched jobs inbox' });
    await click(getByRole(region, 'button', { name: 'Mark reviewed' }));
    expect(getByRole(region, 'alert')).toBeTruthy();
    await click(getByRole(region, 'button', { name: 'Mark reviewed' }));
    const writes = request.mock.calls.filter(([, init]) => init?.method === 'PUT');
    expect(writes).toHaveLength(2);
    expect(JSON.parse(String(writes[0][1]?.body)).request_id).toBe('request-id-1');
    expect(JSON.parse(String(writes[1][1]?.body)).request_id).toBe('request-id-1');
  });

  it('does not let an old profile fetch replace the newly selected profile', async () => {
    let resolveOld!: (value: unknown) => void;
    const old = new Promise<unknown>(resolve => { resolveOld = resolve; });
    const request = vi.fn((path: string) => path.startsWith('/profiles/old/') ? old : Promise.resolve(payload({
      profile_version: 'b'.repeat(64), items: [{ ...((payload().items as unknown[])[0] as object), job_id: 'new-job', title: 'New profile job' }],
    })));
    await render('old', request);
    await render('new', request);
    expect(getByText(container, 'New profile job')).toBeTruthy();
    await act(async () => resolveOld(payload()));
    expect(getByText(container, 'New profile job')).toBeTruthy();
    expect(queryByText(container, 'Fixture engineer')).toBeNull();
  });

  it('aborts a pending decision on profile transition and skips its followup GET', async () => {
    let resolveWrite!: (value: unknown) => void;
    let writeSignal: AbortSignal | undefined;
    const pendingWrite = new Promise<unknown>(resolve => { resolveWrite = resolve; });
    const request = vi.fn((path: string, init?: RequestInit): Promise<unknown> => {
      if (!init?.method) return Promise.resolve(payload({
        profile_version: path.includes('/profiles/other/') ? 'b'.repeat(64) : version,
        items: path.includes('/profiles/other/') ? [] : payload().items,
      }));
      writeSignal = init.signal ?? undefined;
      return pendingWrite;
    });
    await render('profile-a', request);
    const region = getByRole(container, 'region', { name: 'Daily matched jobs inbox' });
    await click(getByRole(region, 'button', { name: 'Mark reviewed' }));
    expect(writeSignal?.aborted).toBe(false);

    await render('other', request);
    expect(writeSignal?.aborted).toBe(true);
    await act(async () => resolveWrite({ status: 'REVIEWED', snooze_until: null, timestamp: new Date().toISOString() }));
    const currentRegion = getByRole(container, 'region', { name: 'Daily matched jobs inbox' });
    expect(currentRegion.textContent).toContain(`Profile other · Batch version ${'b'.repeat(64)}`);
    expect(currentRegion.textContent).toContain('No new matched jobs or review items in this daily window.');
    expect(queryByText(currentRegion, 'Fixture engineer')).toBeNull();
    expect(request.mock.calls).toHaveLength(3);
    expect(request.mock.calls.filter(([path, init]) => path.startsWith('/profiles/profile-a/') && !init?.method))
      .toHaveLength(1);
    expect(request.mock.calls.filter(([path, init]) => path.startsWith('/profiles/other/') && !init?.method))
      .toHaveLength(1);
    expect(request.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(1);
  });

  it('aborts an owned pending decision on unmount and performs no post-write readback', async () => {
    let resolveWrite!: (value: unknown) => void;
    let writeSignal: AbortSignal | undefined;
    const pendingWrite = new Promise<unknown>(resolve => { resolveWrite = resolve; });
    const request = vi.fn((_path: string, init?: RequestInit): Promise<unknown> => {
      if (!init?.method) return Promise.resolve(payload());
      writeSignal = init.signal ?? undefined;
      return pendingWrite;
    });
    await render('profile-a', request);
    const region = getByRole(container, 'region', { name: 'Daily matched jobs inbox' });
    await click(getByRole(region, 'button', { name: 'Mark reviewed' }));
    await act(async () => root!.unmount());
    root = null;
    expect(writeSignal?.aborted).toBe(true);
    await act(async () => resolveWrite({ status: 'REVIEWED', snooze_until: null, timestamp: new Date().toISOString() }));
    expect(request.mock.calls.filter(([, init]) => !init?.method)).toHaveLength(1);
  });

  it('computes next midnight from local calendar arithmetic across month boundaries', () => {
    const now = new Date(2026, 11, 31, 19, 30, 0, 0);
    const expected = new Date(2027, 0, 1, 0, 0, 0, 0).toISOString();
    expect(localReviewDay(now)).toBe('2026-12-31');
    expect(nextLocalMidnight(now)).toBe(expected);
  });

  it('accepts null source evidence URLs emitted when a posting has no source_url', async () => {
    const baseItem = (payload().items as Record<string, unknown>[])[0];
    const batch = payload({
      items: [{
        ...baseItem,
        source_evidence: [{ source: 'Manual capture', url: null, posted_at: null }],
      }],
    });
    const request = vi.fn(async (): Promise<unknown> => batch);
    await render('profile-a', request);
    const region = getByRole(container, 'region', { name: 'Daily matched jobs inbox' });
    expect(getByText(region, 'Fixture engineer')).toBeTruthy();
    expect(getByText(region, 'Manual capture').tagName).toBe('LI');
    expect(region.querySelector('a')).toBeNull();
  });

  it('surfaces stale-profile recovery and reloads the batch when Reload batch is clicked', async () => {
    const staleBatch = payload();
    const freshVersion = 'c'.repeat(64);
    const freshBatch = payload({ profile_version: freshVersion, items: [] });
    let gets = 0;
    const request = vi.fn(async (_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        throw Object.assign(new Error('stale'), { status: 409, code: 'DAILY_REVIEW_PROFILE_STALE' });
      }
      gets += 1;
      return gets === 1 ? staleBatch : freshBatch;
    });
    await render('profile-a', request);
    const region = getByRole(container, 'region', { name: 'Daily matched jobs inbox' });
    await click(getByRole(region, 'button', { name: 'Mark reviewed' }));
    expect(getByRole(region, 'alert').textContent).toContain('The active profile changed after this batch loaded');
    await click(getByRole(region, 'button', { name: 'Reload batch' }));
    expect(gets).toBe(2);
    expect(getByRole(container, 'region', { name: 'Daily matched jobs inbox' }).textContent)
      .toContain(`Batch version ${freshVersion}`);
    expect(getByText(container, 'No new matched jobs or review items in this daily window.')).toBeTruthy();
  });
});
