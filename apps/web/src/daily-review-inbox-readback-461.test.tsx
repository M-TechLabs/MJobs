// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getByRole, getByText, queryByRole, queryByText } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  DailyReviewInboxConnected,
  localReviewDay,
  localReviewTimezone,
  nextLocalMidnight,
} from './daily-review-inbox-connected';

const VERSION_A = 'a'.repeat(64);
const VERSION_B = 'b'.repeat(64);

function makeItem(overrides: Record<string, unknown> = {}) {
  return {
    job_id: 'job-readback-1',
    kind: 'NEW_MATCH',
    event_at: '2026-12-27T10:00:00+00:00',
    title: 'Synthetic Readback Engineer',
    company: 'Synthetic Readback Co',
    match_rationale: ['Python matches approved evidence'],
    source_evidence: [
      { source: 'Synthetic board', url: 'https://jobs.example.invalid/readback-1', posted_at: '2026-12-27' },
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

function toExplicitUtcOffset(iso: string): string {
  return iso.replace(/Z$/, '+00:00');
}

let container: HTMLDivElement;
let root: Root | null;

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  let seq = 0;
  vi.stubGlobal('crypto', { randomUUID: () => `readback-req-${++seq}` });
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

describe('daily review inbox ordinary Web readback contracts (#461)', () => {
  it('fails closed when the initial GET returns a different day or timezone than requested', async () => {
    const cases = [
      { label: 'day mismatch', override: { day: '2026-01-01' } },
      { label: 'timezone mismatch', override: { timezone: 'Pacific/Kiritimati' } },
    ];
    for (const testCase of cases) {
      const request = vi.fn(async (): Promise<unknown> => makeBatch(testCase.override));
      await render('profile-scope', request);
      const region = inbox();
      expect(getByText(region, 'Daily inbox unavailable'), testCase.label).toBeTruthy();
      expect(getByRole(region, 'alert').textContent, testCase.label).toContain(
        'Daily matched jobs could not be loaded. Retry the request.',
      );
      expect(queryByText(region, 'Synthetic Readback Engineer'), testCase.label).toBeNull();
      await render('', request);
    }
  });

  it('fails closed on PUT receipt status mismatch without issuing a followup GET and keeps request_id', async () => {
    const batch = makeBatch();
    const request = vi.fn(async (_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        return {
          status: 'SNOOZED',
          snooze_until: nextLocalMidnight(),
          timestamp: new Date().toISOString(),
        };
      }
      return batch;
    });

    await render('profile-a', request);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));

    expect(getByRole(inbox(), 'alert')).toBeTruthy();
    expect(getByText(inbox(), 'Synthetic Readback Engineer')).toBeTruthy();
    expect(queryByRole(inbox(), 'status')).toBeNull();
    expect(request.mock.calls.filter(([, init]) => !init?.method)).toHaveLength(1);

    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    const writes = request.mock.calls.filter(([, init]) => init?.method === 'PUT');
    expect(writes).toHaveLength(2);
    expect(JSON.parse(String(writes[0][1]?.body)).request_id).toBe('readback-req-1');
    expect(JSON.parse(String(writes[1][1]?.body)).request_id).toBe('readback-req-1');
  });

  it('fails closed when PUT receipt snooze_until does not match REVIEWED or SNOOZED request', async () => {
    const batch = makeBatch();
    const reviewedWithSnooze = vi.fn(async (_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        return {
          status: 'REVIEWED',
          snooze_until: nextLocalMidnight(),
          timestamp: new Date().toISOString(),
        };
      }
      return batch;
    });
    await render('profile-a', reviewedWithSnooze);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    expect(getByRole(inbox(), 'alert')).toBeTruthy();
    expect(getByText(inbox(), 'Synthetic Readback Engineer')).toBeTruthy();
    expect(reviewedWithSnooze.mock.calls.filter(([, init]) => !init?.method)).toHaveLength(1);

    const shiftedInstant = new Date(Date.parse(nextLocalMidnight()) + 60_000).toISOString();
    const snoozeWithWrongInstant = vi.fn(async (_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        return {
          status: 'SNOOZED',
          snooze_until: shiftedInstant,
          timestamp: new Date().toISOString(),
        };
      }
      return batch;
    });
    await render('profile-b', snoozeWithWrongInstant);
    await click(getByRole(inbox(), 'button', { name: 'Snooze' }));
    expect(getByRole(inbox(), 'alert')).toBeTruthy();
    expect(getByText(inbox(), 'Synthetic Readback Engineer')).toBeTruthy();
    expect(snoozeWithWrongInstant.mock.calls.filter(([, init]) => !init?.method)).toHaveLength(1);
  });

  it('fails closed when PUT receipt has an invalid timestamp', async () => {
    const batch = makeBatch();
    const request = vi.fn(async (_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        return {
          status: 'REVIEWED',
          snooze_until: null,
          timestamp: 'not-a-timestamp',
        };
      }
      return batch;
    });

    await render('profile-a', request);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));

    expect(getByRole(inbox(), 'alert')).toBeTruthy();
    expect(getByText(inbox(), 'Synthetic Readback Engineer')).toBeTruthy();
    expect(request.mock.calls.filter(([, init]) => !init?.method)).toHaveLength(1);
  });

  it('accepts an equivalent UTC offset format on SNOOZED receipt readback and confirms removal', async () => {
    const batch = makeBatch();
    let getCount = 0;
    const request = vi.fn(async (_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        return {
          status: 'SNOOZED',
          snooze_until: toExplicitUtcOffset(nextLocalMidnight()),
          timestamp: new Date().toISOString(),
        };
      }
      getCount += 1;
      return getCount === 1 ? batch : { ...batch, items: [] };
    });

    await render('profile-a', request);
    await click(getByRole(inbox(), 'button', { name: 'Snooze' }));

    expect(getCount).toBe(2);
    expect(queryByRole(inbox(), 'alert')).toBeNull();
    expect(queryByText(inbox(), 'Synthetic Readback Engineer')).toBeNull();
    expect(getByText(inbox(), 'No new matched jobs or review items in this daily window.')).toBeTruthy();
    expect(getByRole(inbox(), 'status').textContent).toBe(
      'Snoozed Synthetic Readback Engineer until the next local review day.',
    );
  });

  it('fails closed when followup GET still contains the acted job after a matching PUT receipt', async () => {
    const batch = makeBatch();
    let getCount = 0;
    const request = vi.fn(async (_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        return {
          status: 'REVIEWED',
          snooze_until: null,
          timestamp: new Date().toISOString(),
        };
      }
      getCount += 1;
      return batch;
    });

    await render('profile-a', request);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));

    expect(getCount).toBe(2);
    expect(getByRole(inbox(), 'alert')).toBeTruthy();
    expect(queryByRole(inbox(), 'status')).toBeNull();
    expect(getByText(inbox(), 'Synthetic Readback Engineer')).toBeTruthy();

    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));
    const writes = request.mock.calls.filter(([, init]) => init?.method === 'PUT');
    expect(writes).toHaveLength(2);
    expect(JSON.parse(String(writes[0][1]?.body)).request_id).toBe('readback-req-1');
    expect(JSON.parse(String(writes[1][1]?.body)).request_id).toBe('readback-req-1');
  });

  it('fails closed when followup GET returns a drifted profile_version even with the item removed', async () => {
    const initial = makeBatch({ profile_version: VERSION_A });
    const drifted = makeBatch({ profile_version: VERSION_B, items: [] });
    let getCount = 0;
    const request = vi.fn(async (_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        return {
          status: 'REVIEWED',
          snooze_until: null,
          timestamp: new Date().toISOString(),
        };
      }
      getCount += 1;
      return getCount === 1 ? initial : drifted;
    });

    await render('profile-a', request);
    await click(getByRole(inbox(), 'button', { name: 'Mark reviewed' }));

    expect(getCount).toBe(2);
    expect(getByRole(inbox(), 'alert')).toBeTruthy();
    expect(queryByRole(inbox(), 'status')).toBeNull();
    expect(inbox().textContent).toContain(`Batch version ${VERSION_A}`);
    expect(inbox().textContent).not.toContain(`Batch version ${VERSION_B}`);
    expect(getByText(inbox(), 'Synthetic Readback Engineer')).toBeTruthy();
  });

  it('rejects malformed, duplicate, and unsafe batch payloads instead of rendering partial items', async () => {
    const invalidBatches: Array<{ label: string; value: unknown }> = [
      { label: 'duplicate job_id', value: makeBatch({ items: [makeItem(), makeItem()] }) },
      { label: 'unknown kind', value: makeBatch({ items: [makeItem({ kind: 'UNKNOWN' })] }) },
      { label: 'non-boolean scan flag', value: makeBatch({ candidate_scan_truncated: 'yes' }) },
      { label: 'bad profile_version', value: makeBatch({ profile_version: 'not-hex' }) },
      {
        label: 'invalid source evidence entry',
        value: makeBatch({ items: [makeItem({ source_evidence: [{ source: 123, url: null }] })] }),
      },
    ];
    for (const testCase of invalidBatches) {
      const request = vi.fn(async (): Promise<unknown> => testCase.value);
      await render('profile-invalid', request);
      const region = inbox();
      expect(getByText(region, 'Daily inbox unavailable'), testCase.label).toBeTruthy();
      expect(queryByText(region, 'Synthetic Readback Engineer'), testCase.label).toBeNull();
      await render('', request);
    }
  });

  it('makes no requests for empty profile selection and reloads updated batch on Refresh', async () => {
    const emptyRequest = vi.fn(async (): Promise<unknown> => makeBatch());
    await render('', emptyRequest);
    expect(getByText(inbox(), 'No profile selected')).toBeTruthy();
    expect(emptyRequest).not.toHaveBeenCalled();

    let getCount = 0;
    const refreshRequest = vi.fn(async (): Promise<unknown> => {
      getCount += 1;
      return getCount === 1
        ? makeBatch({ profile_version: VERSION_A, items: [] })
        : makeBatch({ profile_version: VERSION_B, items: [makeItem({ title: 'Refreshed Readback Role' })] });
    });
    await render('profile-a', refreshRequest);
    expect(getByText(inbox(), 'No new matched jobs or review items in this daily window.')).toBeTruthy();
    await click(getByRole(inbox(), 'button', { name: 'Refresh daily inbox' }));
    expect(getCount).toBe(2);
    expect(getByText(inbox(), 'Refreshed Readback Role')).toBeTruthy();
    expect(inbox().textContent).toContain(`Batch version ${VERSION_B}`);
  });
});
