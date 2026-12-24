// @vitest-environment jsdom
// MJ-REQ-112: the mounted jobs list and job detail present one saved score consistently.
import { act, type ReactElement, type ReactNode } from 'react';
import type { Root } from 'react-dom/client';
import { screen, within } from '@testing-library/dom';
import { afterEach, beforeAll, beforeEach, expect, it, vi } from 'vitest';

// Capture the shell just inside StrictMode so each test can mount and dispose it.
const shell = vi.hoisted(() => ({ app: undefined as ReactNode }));
vi.mock('react-dom/client', async original => ({
  ...await original<typeof import('react-dom/client')>(),
  createRoot: () => ({ render(node: ReactElement<{ children: ReactNode }>) { shell.app = node.props.children; } }),
}));

const profile = { id: 'fixture', name: 'Synthetic Profile', email: 'fixture@example.test',
  version: 'v1', facts: [], answers: [], contact: {}, preferences: {} };
const bodies: Record<string, unknown> = {
  '/profiles': { profiles: [profile] }, '/profiles/fixture': profile,
  '/applications': { applications: [], pending_count: 0 }, '/operations': { operations: [] },
  '/sources': { sources: [] }, '/source-candidates': { candidates: [] },
  '/company-sources/view': { company_sources: [] }, '/company-discovery/requests': { requests: [] },
  '/search-profiles': { search_profiles: [] }, '/search-skills': { skills: [] },
  '/settings': { operation_mode: 'FIXTURE', external_submission_enabled: false },
  '/readiness': { status: 'ready', checks: { api: true } },
  '/profiles/fixture/resumes': { resumes: [] },
};
const job = (id: string, title: string, score: number | null) => ({ id, title, company: 'Example',
  location: 'Remote', remote_type: 'REMOTE', provider: 'manual', description: 'Synthetic role',
  skills: [], application_url: '', match_score: score, posting_count: 1, routes: [], attributes: {} });
const jobs = [job('a', 'Analyst', 84.62), job('b', 'Builder', 94.96),
  job('c', 'Courier', null), job('d', 'Drafter', null)];
const match = (score: number | null) => ({ score, missing: [], components: {} });
// Job d has no stored match at all; job c has a stored match without a score.
const matches: Record<string, ReturnType<typeof match> | null> =
  { a: match(84.62), b: match(94.96), c: match(null), d: null };
const fetchFixture: typeof fetch = async input => {
  const { pathname } = new URL(String(input), 'http://localhost');
  if (pathname === '/jobs') return Response.json({ jobs, next_cursor: null, has_more: false });
  const found = jobs.find(item => pathname === `/jobs/${item.id}`);
  if (found) return Response.json({ ...found, match: matches[found.id] });
  return Object.hasOwn(bodies, pathname) ? Response.json(bodies[pathname])
    : Response.json({ detail: 'Optional fixture unavailable' }, { status: 404 });
};
const matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
let root: Root;
let container: HTMLDivElement;

beforeAll(async () => {
  vi.stubGlobal('fetch', fetchFixture);
  vi.stubGlobal('matchMedia', matchMedia);
  await import('./main');
}, 30_000);
beforeEach(async () => {
  vi.useFakeTimers();
  vi.stubGlobal('fetch', fetchFixture);
  vi.stubGlobal('matchMedia', matchMedia);
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  localStorage.clear();
  localStorage.setItem('mjobs-profile', profile.id);
  container = document.createElement('div');
  document.body.append(container);
  const actual = await vi.importActual<typeof import('react-dom/client')>('react-dom/client');
  root = actual.createRoot(container);
  await act(async () => root.render(shell.app));
  await act(async () => { await vi.advanceTimersByTimeAsync(500); });
});
afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

// MJ-REQ-112: card, detail chip and explanation print the same required form.
it.each([
  ['Analyst', '84.6/100 — Strong Match', '84.6/100 — Strong Match'],
  ['Builder', '94.9/100 — Excellent Match', '94.9/100 — Excellent Match'],
  ['Courier', 'Unscored', 'Unscored'],
  ['Drafter', 'Unscored', null],
] as const)('keeps the list and detail score consistent for %s', async (title, shown, chip) => {
  const row = screen.getByRole('button', { name: `Example ${title}` });
  expect(row.querySelector('.score')?.textContent).toBe(shown);

  await act(async () => row.click());

  const why = screen.getByRole('region', { name: 'Match explanation' });
  expect(within(why).getByText(chip === null
    ? 'Unscored — select a profile and refresh matches to calculate a score.' : shown)).toBeTruthy();
  const chips = why.closest('section')!.parentElement!.querySelector('.job-detail-chips')!;
  expect(chips.textContent).toBe(chip ?? '');
  if (shown === 'Unscored') expect(why.textContent).not.toMatch(/\d(%|\/100)/);
});
