// @vitest-environment jsdom
import React, { act, type ReactElement, type ReactNode } from 'react';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import type { Root } from 'react-dom/client';
import { fireEvent, screen, within } from '@testing-library/dom';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';

// Capture the shell just inside StrictMode so each test can mount and dispose it.
const shell = vi.hoisted(() => ({ app: undefined as ReactNode }));
vi.mock('react-dom/client', async original => ({
  ...await original<typeof import('react-dom/client')>(),
  createRoot: () => ({ render(node: ReactElement<{ children: ReactNode }>) { shell.app = node.props.children; } }),
}));

const profile = { id: 'fixture', name: 'Synthetic Profile', email: 'fixture@example.test',
  version: 'v1', facts: [], answers: [], contact: {}, preferences: {} };
const job = (id: string, title: string, extra: Record<string, unknown> = {}) => ({
  id, company_id: 'company', title, company: 'Example Company', location: 'Remote',
  remote_type: 'REMOTE', provider: 'greenhouse', match_score: 83, posting_count: 1,
  posting_sources: ['Greenhouse'], routes: [], attributes: {}, ...extra,
});
const first = job('a', 'Senior Product Designer');
const second = job('b', 'Staff UX Designer');
const detail = {
  ...first,
  description: 'Synthetic detail description.',
  skills: [],
  application_url: '',
  match_score: null,
  match: null,
  postings: [],
  routes: [],
  tracking: { status: 'ACTIVE', attribution: null, notes: [], history: [] },
  attributes: {},
};
const queries: URLSearchParams[] = [];
const writes: string[] = [];
let mobile = false;

const bodies: Record<string, unknown> = {
  '/profiles': { profiles: [profile] }, '/profiles/fixture': profile,
  '/applications': { applications: [], pending_count: 0 }, '/operations': { operations: [] },
  '/sources': { sources: [] }, '/source-candidates': { candidates: [] },
  '/company-sources/view': { company_sources: [] }, '/company-discovery/requests': { requests: [] },
  '/search-profiles': { search_profiles: [] }, '/search-skills': { skills: [] },
  '/settings': { operation_mode: 'FIXTURE', external_submission_enabled: false },
  '/readiness': { status: 'ready', checks: { api: true } },
  '/profiles/fixture/resumes': { resumes: [] },
  '/profiles/fixture/ai-task-settings': { tasks: {}, fallback_capabilities: {} },
  '/profiles/fixture/ai-cost-plan/evaluations': { runs: [] },
  '/profiles/fixture/search-history': { profile_id: profile.id, items: [], next_cursor: null },
  '/profiles/fixture/application-answer-confidence-thresholds': {
    policy: { minimum_saved_answer_confidence: 80, minimum_question_match_confidence: 0.75 },
  },
};

const fetchFixture: typeof fetch = async (input, init) => {
  const { pathname, searchParams } = new URL(String(input), 'http://localhost');
  if (pathname === '/jobs') {
    queries.push(searchParams);
    return Response.json({ jobs: [first, second], next_cursor: null, has_more: false });
  }
  if (pathname === '/jobs/a') return Response.json(detail);
  if (pathname === '/jobs/a/routes') return Response.json({ distinct_count: 0, all_options: [] });
  if (init?.method && !['GET', 'HEAD'].includes(init.method)) {
    writes.push(`${init.method} ${pathname}`);
    if (pathname.endsWith('/recently-viewed')) return Response.json({ recorded: true });
  }
  return Object.hasOwn(bodies, pathname) ? Response.json(bodies[pathname])
    : Response.json({ detail: 'Optional fixture unavailable' }, { status: 404 });
};

const debounce = async () => { await act(async () => { await vi.advanceTimersByTimeAsync(500); }); };
const cards = () => screen.getAllByRole('button', { name: /^Example Company / });
const lastQuery = () => queries.at(-1)!;

let root: Root;
let container: HTMLDivElement;

beforeAll(async () => {
  vi.stubGlobal('fetch', fetchFixture);
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches: query.includes('max-width: 780px') ? mobile : false,
    media: query, addEventListener: () => undefined, removeEventListener: () => undefined,
  }));
  await import('./main');
}, 30_000);

beforeEach(async () => {
  vi.useFakeTimers();
  vi.stubGlobal('fetch', fetchFixture);
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches: query.includes('max-width: 780px') ? mobile : false,
    media: query, addEventListener: () => undefined, removeEventListener: () => undefined,
  }));
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => { callback(0); return 0; });
  vi.stubGlobal('cancelAnimationFrame', () => undefined);
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: mobile ? 390 : 1440 });
  queries.length = 0; writes.length = 0;
  localStorage.clear();
  localStorage.setItem('mjobs-profile', profile.id);
  container = document.createElement('div');
  document.body.append(container);
  const actual = await vi.importActual<typeof import('react-dom/client')>('react-dom/client');
  root = actual.createRoot(container);
  await act(async () => root.render(shell.app));
  await debounce();
  expect(cards()).toHaveLength(2);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe('Jobs list route at rest', () => {
  it('prioritizes roles and search, keeps setup and advanced filters collapsed, and exposes clear active-filter chips', async () => {
    // Compact setup keeps the Jobs list in the first viewport.
    expect(screen.getByRole('button', { name: 'Continue setup' })).toBeTruthy();
    expect(screen.queryByRole('list', { name: 'First-run steps' })).toBeNull();
    // Advanced filter panel is one labeled step away.
    const filtersButton = screen.getByRole('button', { name: 'Filters' });
    expect(filtersButton.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByLabelText('Minimum match score (%)')).toBeNull();
    expect(screen.getByLabelText('Search jobs')).toBeTruthy();

    await act(async () => {
      fireEvent.change(screen.getByRole('searchbox', { name: 'Search jobs' }), { target: { value: 'Designer' } });
    });
    await debounce();
    expect(lastQuery().get('q')).toBe('Designer');
    const activeGroup = screen.getByRole('group', { name: 'Active job filters' });
    const searchChip = within(activeGroup).getByRole('button', { name: 'Remove filter: Search: “Designer”' });
    expect(activeGroup.textContent).toContain('1 active filter');

    // Removing the chip clears only that filter and updates the live query.
    await act(async () => { fireEvent.click(searchChip); });
    await debounce();
    expect(lastQuery().get('q')).toBe('');
    expect(screen.queryByRole('group', { name: 'Active job filters' })).toBeNull();

    // Re-open filters, set an advanced filter, then clear everything from the bar.
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Filters' })); });
    expect(screen.getByRole('button', { name: 'Hide filters' }).getAttribute('aria-expanded')).toBe('true');
    const minScore = screen.getByLabelText('Minimum match score (%)');
    expect(minScore).toBeTruthy();
    await act(async () => {
      fireEvent.change(minScore, { target: { value: '70' } });
    });
    await debounce();
    expect(lastQuery().get('min_match_score')).toBe('70');
    expect(screen.getByRole('group', { name: 'Active job filters' }).textContent).toContain('Minimum match: 70%');
    expect(screen.getByRole('button', { name: 'Hide filters (1)' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Clear filters' })).toBeTruthy();

    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Clear filters' })); });
    await debounce();
    expect(lastQuery().has('min_match_score')).toBe(false);
    expect(screen.queryByRole('group', { name: 'Active job filters' })).toBeNull();
    expect((screen.getByLabelText('Minimum match score (%)') as HTMLInputElement).value).toBe('');
  });

  it('keeps secondary search tools on demand instead of occupying the route at rest', () => {
    const disclosure = screen.getByText('Search tools and history').closest('details');
    expect(disclosure).toBeTruthy();
    expect(disclosure?.hasAttribute('open')).toBe(false);
  });
});

describe('Jobs mobile detail drill-in', () => {
  it('opens detail as a separate mobile screen, focuses Back to jobs, and restores row focus', async () => {
    mobile = true;
    await act(async () => root.unmount());
    container.remove();
    container = document.createElement('div');
    document.body.append(container);
    Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: 390 });
    const actual = await vi.importActual<typeof import('react-dom/client')>('react-dom/client');
    root = actual.createRoot(container);
    await act(async () => root.render(shell.app));
    await debounce();
    expect(cards()).toHaveLength(2);

    const row = cards()[0];
    await act(async () => {
      fireEvent.click(row);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByRole('heading', { level: 2, name: 'Senior Product Designer' })).toBeTruthy();
    expect(document.querySelector('.jobs-workspace.is-mobile-detail')).toBeTruthy();
    const back = screen.getByRole('button', { name: 'Back to jobs' });
    expect(document.activeElement).toBe(back);

    await act(async () => { fireEvent.click(back); });
    expect(document.querySelector('.jobs-workspace.is-mobile-detail')).toBeNull();
    expect(document.activeElement).toBe(document.querySelector('button[data-job-id="a"]'));
  });
});

describe('Jobs screen motion and responsive contract', () => {
  it('limits reveal motion to no-preference and removes transitions under reduced motion', () => {
    const css = readFileSync(resolve(process.cwd(), 'src', 'jobs-screen.css'), 'utf8');
    expect(css).toContain('@media (prefers-reduced-motion: no-preference)');
    expect(css).toContain('@media (prefers-reduced-motion: reduce)');
    expect(css).toMatch(/prefers-reduced-motion: reduce\)\{[^}]*animation:none !important/s);
    expect(css).toContain('.jobs-workspace.is-mobile-detail .jobs-list-pane{display:none}');
    expect(css).toContain('.jobs-filter-sheet-summary:focus-visible');
    expect(css).toContain('.jobs-filter-sheet-chevron');
    expect(css).toContain('@media(max-width:780px)');
    expect(css).not.toMatch(/(?:^|[;{])\s*min-width\s*:\s*(?:[4-9]\d\d|\d{4,})px/);
  });
});
