// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getByRole, getByText, queryByText } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  DailyReviewInboxConnected,
  localReviewDay,
  localReviewTimezone,
  nextLocalMidnight,
} from './daily-review-inbox-connected';

const VERSION = 'a'.repeat(64);
const PROFILE = 'profile-digest';

type StoredItem = {
  job_id: string;
  kind: 'NEW_MATCH' | 'MATERIAL_CHANGE' | 'ATTENTION';
  event_at: string;
  title: string;
  company: string;
  match_rationale: string[];
  source_evidence: { source: string; url?: string | null; posted_at?: string | null }[];
  unknowns: string[];
};

const ITEMS: StoredItem[] = [
  {
    job_id: 'digest-new-match',
    kind: 'NEW_MATCH',
    event_at: '2026-12-27T10:00:00+00:00',
    title: 'Synthetic New Match Engineer',
    company: 'Synthetic Digest Co',
    match_rationale: ['Python matches approved profile evidence'],
    source_evidence: [
      { source: 'Synthetic board', url: 'https://jobs.example.invalid/new-match', posted_at: '2026-12-27' },
    ],
    unknowns: ['Compensation band not provided'],
  },
  {
    job_id: 'digest-material-change',
    kind: 'MATERIAL_CHANGE',
    event_at: '2026-12-27T11:00:00+00:00',
    title: 'Synthetic Changed Engineer',
    company: 'Synthetic Digest Co',
    match_rationale: ['Distributed systems match approved profile evidence'],
    source_evidence: [
      { source: 'Synthetic careers', url: 'https://jobs.example.invalid/changed', posted_at: '2026-12-27' },
    ],
    unknowns: ['On-call cadence unverified'],
  },
  {
    job_id: 'digest-attention',
    kind: 'ATTENTION',
    event_at: '2026-12-27T12:00:00+00:00',
    title: 'Synthetic Attention Engineer',
    company: 'Synthetic Digest Co',
    match_rationale: ['API integration matches approved profile evidence'],
    source_evidence: [
      { source: 'Synthetic employer site', url: 'https://jobs.example.invalid/attention', posted_at: '2026-12-26' },
    ],
    unknowns: ['Manual verification required before applying'],
  },
];

let container: HTMLDivElement;
let root: Root | null;

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  let seq = 0;
  vi.stubGlobal('crypto', { randomUUID: () => `digest-request-${++seq}` });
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

async function mount(profileId: string, request: (path: string, init?: RequestInit) => Promise<unknown>) {
  await act(async () => {
    root!.render(<DailyReviewInboxConnected profileId={profileId} request={request} />);
  });
}

async function reload(profileId: string, request: (path: string, init?: RequestInit) => Promise<unknown>) {
  await act(async () => root!.unmount());
  root = createRoot(container);
  await mount(profileId, request);
}

async function click(element: HTMLElement) {
  await act(async () => {
    fireEvent.click(element);
  });
}

function inbox() {
  return getByRole(container, 'region', { name: 'Daily matched jobs inbox' });
}

function digestStore() {
  const decisions = new Map<string, { status: 'REVIEWED' | 'SNOOZED'; snooze_until: string | null }>();
  const requests: { path: string; method: string; body: unknown }[] = [];

  const request = vi.fn(async (path: string, init?: RequestInit): Promise<unknown> => {
    const method = init?.method ?? 'GET';
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : undefined;
    requests.push({ path, method, body });
    if (method === 'GET') {
      const url = new URL(path, 'http://127.0.0.1');
      const day = url.searchParams.get('day');
      const timezone = url.searchParams.get('timezone');
      const items = ITEMS.filter(item => {
        const decision = decisions.get(item.job_id);
        if (!decision) return true;
        if (decision.status === 'REVIEWED') return false;
        return decision.snooze_until !== null && Date.parse(decision.snooze_until) <= Date.now();
      });
      return {
        profile_version: VERSION,
        day,
        timezone,
        candidate_scan_truncated: true,
        cutoff_start: '2026-12-27T00:00:00+00:00',
        cutoff_end: '2026-12-27T23:59:59+00:00',
        has_more: false,
        items,
      };
    }
    if (method !== 'PUT' || !body || typeof body !== 'object') {
      throw new Error(`Unexpected synthetic request: ${method} ${path}`);
    }
    const jobId = decodeURIComponent(path.split('/').at(-2) ?? '');
    const saved = {
      status: body.status as 'REVIEWED' | 'SNOOZED',
      snooze_until: body.status === 'SNOOZED' ? String(body.snooze_until) : null,
    };
    decisions.set(jobId, saved);
    return { ...saved, timestamp: new Date().toISOString() };
  });

  return { request, decisions, requests };
}

describe('isolated daily review inbox and digest acceptance (#461)', () => {
  it('renders the ordinary synthetic digest bounds and evidence without submission controls', async () => {
    const { request, requests } = digestStore();
    await mount(PROFILE, request);
    const region = inbox();

    expect(requests).toHaveLength(1);
    expect(requests[0].path).toBe(
      `/profiles/${PROFILE}/daily-review-inbox?day=${localReviewDay()}&timezone=${encodeURIComponent(localReviewTimezone())}&limit=25`,
    );
    expect(region.textContent).toContain(`${localReviewDay()} · ${localReviewTimezone()}`);
    expect(region.textContent).toContain('2026-12-27T00:00:00+00:00');
    expect(region.textContent).toContain('2026-12-27T23:59:59+00:00');
    expect(region.textContent).toContain('1 new match, 1 material change, 1 needs attention');
    expect(region.textContent).toContain('3 items');
    expect(region.textContent).toContain('This inbox checked the first 500 scored jobs.');
    expect(region.textContent).toContain('Reviewing this inbox never submits an application.');
    for (const label of ['New match', 'Material change', 'Needs attention']) {
      expect(getByText(region, label)).toBeTruthy();
    }
    for (const item of ITEMS) {
      expect(getByText(region, item.title)).toBeTruthy();
      expect(getByText(region, item.match_rationale[0])).toBeTruthy();
      expect(getByText(region, item.source_evidence[0].source)).toBeTruthy();
      expect(getByText(region, item.unknowns[0])).toBeTruthy();
    }
    expect(region.textContent).toContain('posted 2026-12-27');
    expect(region.textContent).toContain('posted 2026-12-26');

    const buttons = Array.from(region.querySelectorAll('button')).map(button => button.textContent?.trim());
    expect(new Set(buttons)).toEqual(new Set(['Mark reviewed', 'Snooze', 'Refresh daily inbox']));
    expect(buttons.some(label => /\b(submit|apply|send)\b/i.test(label ?? ''))).toBe(false);
    expect(requests.every(entry => entry.path.startsWith(`/profiles/${PROFILE}/daily-review-inbox`))).toBe(true);
  });

  it('persists review and snooze decisions through module reload into deterministic no-new-items', async () => {
    const { request, decisions, requests } = digestStore();
    await mount(PROFILE, request);
    const region = inbox();
    expect(region.querySelectorAll('article')).toHaveLength(3);

    const newMatch = getByRole(region, 'article', { name: 'Synthetic New Match Engineer at Synthetic Digest Co' });
    await click(getByRole(newMatch, 'button', { name: 'Mark reviewed' }));
    const changed = getByRole(region, 'article', { name: 'Synthetic Changed Engineer at Synthetic Digest Co' });
    await click(getByRole(changed, 'button', { name: 'Snooze' }));
    expect(getByRole(region, 'article', { name: 'Synthetic Attention Engineer at Synthetic Digest Co' })).toBeTruthy();

    const writes = requests.filter(entry => entry.method === 'PUT');
    expect(writes.map(entry => entry.path)).toEqual([
      `/profiles/${PROFILE}/daily-review-inbox/digest-new-match/decision`,
      `/profiles/${PROFILE}/daily-review-inbox/digest-material-change/decision`,
    ]);
    expect(writes[0].body).toMatchObject({
      status: 'REVIEWED',
      expected_profile_version: VERSION,
      day: localReviewDay(),
      timezone: localReviewTimezone(),
    });
    expect(writes[1].body).toMatchObject({
      status: 'SNOOZED',
      expected_profile_version: VERSION,
      day: localReviewDay(),
      timezone: localReviewTimezone(),
      snooze_until: nextLocalMidnight(),
    });
    expect(new Set(writes.map(entry => (entry.body as { request_id: string }).request_id)).size).toBe(2);
    expect(decisions.get('digest-new-match')?.status).toBe('REVIEWED');
    expect(decisions.get('digest-material-change')?.status).toBe('SNOOZED');

    await reload(PROFILE, request);
    const reloaded = inbox();
    expect(getByRole(reloaded, 'article', { name: 'Synthetic Attention Engineer at Synthetic Digest Co' })).toBeTruthy();
    expect(queryByText(reloaded, 'Synthetic New Match Engineer')).toBeNull();
    expect(queryByText(reloaded, 'Synthetic Changed Engineer')).toBeNull();
    await click(getByRole(reloaded, 'button', { name: 'Mark reviewed' }));
    expect(getByText(inbox(), 'No new matched jobs or review items in this daily window.')).toBeTruthy();
    expect(inbox().textContent).toContain('0 items');

    await reload(PROFILE, request);
    const empty = inbox();
    expect(getByText(empty, 'No new matched jobs or review items in this daily window.')).toBeTruthy();
    expect(empty.textContent).toContain('0 items');
    expect(queryByText(empty, 'More items are available beyond this bounded batch.')).toBeNull();
    expect(empty.querySelectorAll('article')).toHaveLength(0);

    expect(requests.every(entry => entry.path.startsWith(`/profiles/${PROFILE}/daily-review-inbox`))).toBe(true);
    expect(requests.filter(entry => entry.method !== 'GET' && entry.method !== 'PUT')).toEqual([]);
    expect(requests.some(entry => /applications?|submit|notifications?/i.test(entry.path))).toBe(false);
    expect(decisions.get('digest-attention')?.status).toBe('REVIEWED');
  });
});
