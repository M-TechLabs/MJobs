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

function makeItem(overrides: Record<string, unknown> = {}) {
  return {
    job_id: 'job-mounted-1',
    kind: 'NEW_MATCH',
    event_at: '2026-12-27T10:00:00+00:00',
    title: 'Synthetic Mounted Engineer',
    company: 'Synthetic Mounted Co',
    match_rationale: ['Python matches approved evidence'],
    source_evidence: [
      { source: 'Synthetic board', url: 'https://jobs.example.invalid/mounted-1', posted_at: '2026-12-27' },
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
  vi.stubGlobal('crypto', { randomUUID: () => `mounted-req-${++seq}` });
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

async function flushPromises(turns = 8) {
  for (let index = 0; index < turns; index += 1) await Promise.resolve();
}

describe('daily review inbox mounted caller checks (#461)', () => {
  it('keeps the mounted batch and refresh focus on refresh failure and recovers through Retry', async () => {
    const batch = makeBatch();
    const refreshed = makeBatch({
      items: [makeItem({ job_id: 'job-mounted-2', title: 'Refreshed Mounted Engineer' })],
    });
    let rejectRefresh!: (reason?: unknown) => void;
    const pendingRefresh = new Promise<unknown>((_resolve, reject) => { rejectRefresh = reject; });
    let getCount = 0;
    const request = vi.fn((_path: string, init?: RequestInit): Promise<unknown> => {
      expect(init?.method ?? 'GET').toBe('GET');
      getCount += 1;
      if (getCount === 1) return Promise.resolve(batch);
      if (getCount === 2) return pendingRefresh;
      return Promise.resolve(refreshed);
    });

    await render('profile-a', request);
    const refreshButton = getByRole(inbox(), 'button', { name: 'Refresh daily inbox' });
    refreshButton.focus();
    await click(refreshButton);
    expect(getCount).toBe(2);
    expect(getByText(inbox(), 'Synthetic Mounted Engineer')).toBeTruthy();
    expect(document.activeElement).toBe(refreshButton);

    await act(async () => {
      rejectRefresh(new Error('synthetic refresh failure'));
      await flushPromises();
    });
    expect(getByText(inbox(), 'Synthetic Mounted Engineer')).toBeTruthy();
    expect(queryByText(container, 'Refreshed Mounted Engineer')).toBeNull();
    expect(document.activeElement).toBe(refreshButton);
    const refreshAlert = getByRole(container, 'alert');
    expect(refreshAlert.textContent).toContain('Daily matched jobs could not be refreshed. Retry the request.');

    await click(getByRole(refreshAlert, 'button', { name: 'Retry' }));
    await act(async () => { await flushPromises(); });
    expect(getCount).toBe(3);
    expect(getByText(inbox(), 'Refreshed Mounted Engineer')).toBeTruthy();
    expect(queryByText(container, 'Synthetic Mounted Engineer')).toBeNull();
    expect(queryByRole(container, 'alert')).toBeNull();
  });

  it('keeps a pending decision owned when a refresh fails before the write fails', async () => {
    const batch = makeBatch();
    let rejectRefresh!: (reason?: unknown) => void;
    const pendingRefresh = new Promise<unknown>((_resolve, reject) => { rejectRefresh = reject; });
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
      return Promise.resolve({ ...batch, items: [] });
    });

    await render('profile-a', request);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    expect(getByRole(inbox(), 'button', { name: 'Mark reviewed' }).getAttribute('aria-busy')).toBe('true');
    await click(getByRole(inbox(), 'button', { name: 'Refresh daily inbox' }));
    expect(getCount).toBe(2);

    await act(async () => {
      rejectRefresh(new Error('synthetic refresh failure'));
      await flushPromises();
    });
    expect(getByText(inbox(), 'Synthetic Mounted Engineer')).toBeTruthy();
    expect(getByRole(inbox(), 'button', { name: 'Mark reviewed' }).getAttribute('aria-busy')).toBe('true');
    expect(getByRole(inbox(), 'button', { name: 'Snooze' }).getAttribute('aria-disabled')).toBe('true');
    expect(getByRole(container, 'alert').textContent).toContain(
      'Daily matched jobs could not be refreshed. Retry the request.',
    );

    await act(async () => {
      rejectPut(new Error('temporary synthetic write failure'));
      await flushPromises();
    });
    expect(getByRole(inbox(), 'alert').textContent).toContain(
      'The review choice could not be saved. Try again.',
    );
    expect(getByText(inbox(), 'Synthetic Mounted Engineer')).toBeTruthy();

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

  it('encodes selected profile and job route segments for ordinary reads and writes', async () => {
    const profileId = 'team alpha+100%é';
    const jobId = 'job/with space?#é';
    const batch = makeBatch({
      items: [makeItem({ job_id: jobId, title: 'Encoded Route Role' })],
    });
    let getCount = 0;
    const request = vi.fn((_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        return Promise.resolve({
          status: 'REVIEWED',
          snooze_until: null,
          timestamp: new Date().toISOString(),
        });
      }
      getCount += 1;
      return Promise.resolve(getCount === 1 ? batch : { ...batch, items: [] });
    });

    await render(profileId, request);
    const encodedProfile = encodeURIComponent(profileId);
    const encodedJob = encodeURIComponent(jobId);
    expect(request.mock.calls[0][0]).toBe(
      `/profiles/${encodedProfile}/daily-review-inbox?day=${localReviewDay()}&timezone=${encodeURIComponent(localReviewTimezone())}&limit=25`,
    );

    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    await act(async () => { await flushPromises(); });
    const writes = request.mock.calls.filter(([, init]) => init?.method === 'PUT');
    expect(writes).toHaveLength(1);
    expect(writes[0][0]).toBe(
      `/profiles/${encodedProfile}/daily-review-inbox/${encodedJob}/decision`,
    );
    const reads = request.mock.calls.filter(([, init]) => !init?.method);
    expect(reads).toHaveLength(2);
    expect(String(reads[1][0]).split('?')[0]).toBe(`/profiles/${encodedProfile}/daily-review-inbox`);
    expect(getByText(inbox(), 'No new matched jobs or review items in this daily window.')).toBeTruthy();
  });

  it('rejects dot-segment job ids before a decision route write can normalize elsewhere', async () => {
    for (const jobId of ['.', '..']) {
      const request = vi.fn(async (_path: string, _init?: RequestInit): Promise<unknown> => makeBatch({
        items: [makeItem({ job_id: jobId })],
      }));
      await render('profile-a', request);
      const region = inbox();
      expect(getByRole(region, 'alert').textContent, jobId).toContain(
        'Daily matched jobs could not be loaded. Retry the request.',
      );
      expect(queryByText(region, 'Synthetic Mounted Engineer'), jobId).toBeNull();
      expect(request.mock.calls.filter(([, init]) => init?.method === 'PUT'), jobId).toHaveLength(0);
      await render('', request);
    }
  });

  it('reads back explicit cutoff and source evidence and fails closed on malformed cutoff or blank source labels', async () => {
    const batch = makeBatch({
      cutoff_start: '2026-12-27T00:00:00Z',
      cutoff_end: '2026-12-27T23:59:59+00:00',
      items: [makeItem({
        match_rationale: ['Mounted rationale'],
        unknowns: ['Mounted unknown'],
        source_evidence: [
          {
            source: 'Mounted Safe Board',
            url: 'https://jobs.example.invalid/posted-1?source=board',
            posted_at: '2026-12-26',
          },
          { source: 'Unsafe board', url: 'javascript:alert(1)', posted_at: null },
        ],
      })],
    });
    const request = vi.fn(async (): Promise<unknown> => batch);
    await render('profile-a', request);
    const region = inbox();
    expect(getByText(region, 'Mounted rationale')).toBeTruthy();
    expect(getByText(region, 'Mounted unknown')).toBeTruthy();
    expect(getByText(region, 'Synthetic Mounted Engineer')).toBeTruthy();
    expect(region.textContent).toContain('2026-12-27T00:00:00Z');
    expect(region.textContent).toContain('2026-12-27T23:59:59+00:00');
    const timeValues = Array.from(region.querySelectorAll('time')).map(node => node.getAttribute('datetime'));
    expect(timeValues).toContain('2026-12-27T00:00:00Z');
    expect(timeValues).toContain('2026-12-27T23:59:59+00:00');
    const link = getByRole(region, 'link', { name: 'Mounted Safe Board' });
    expect(link.getAttribute('href')).toBe('https://jobs.example.invalid/posted-1?source=board');
    expect(link.getAttribute('rel')).toBe('noopener noreferrer');
    expect(link.getAttribute('target')).toBe('_blank');
    expect(region.textContent).toContain('posted 2026-12-26');
    expect(queryByRole(region, 'link', { name: 'Unsafe board' })).toBeNull();
    expect(getByText(region, 'Unsafe board').tagName).toBe('LI');
    await render('', request);

    const invalidBatches: Array<{ label: string; value: unknown }> = [
      { label: 'date-only cutoff', value: makeBatch({ cutoff_start: '2026-12-27' }) },
      { label: 'timezone-naive cutoff', value: makeBatch({ cutoff_end: '2026-12-27T23:59:59' }) },
      { label: 'loose cutoff', value: makeBatch({ cutoff_start: 'December 27, 2026 00:00 UTC' }) },
      {
        label: 'blank source label',
        value: makeBatch({
          items: [makeItem({ source_evidence: [{ source: '   ', url: null, posted_at: null }] })],
        }),
      },
    ];
    for (const testCase of invalidBatches) {
      const badRequest = vi.fn(async (): Promise<unknown> => testCase.value);
      await render('profile-a', badRequest);
      const badRegion = inbox();
      expect(getByText(badRegion, 'Daily inbox unavailable'), testCase.label).toBeTruthy();
      expect(getByRole(badRegion, 'alert').textContent, testCase.label).toContain(
        'Daily matched jobs could not be loaded. Retry the request.',
      );
      expect(queryByText(badRegion, 'Synthetic Mounted Engineer'), testCase.label).toBeNull();
      await render('', badRequest);
    }
  });
});
