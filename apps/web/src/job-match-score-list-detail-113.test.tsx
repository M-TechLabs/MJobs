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
const coverage = (possibleWeight: number, coveredWeight = 0, percentage: number | null = null) => ({
  skill_evidence_coverage: {
    covered_weight: coveredWeight,
    possible_weight: possibleWeight,
    percentage: percentage ?? (possibleWeight > 0 ? coveredWeight / possibleWeight * 100 : null),
  },
});
const job = (id: string, title: string, score: number | null,
  match_components: ReturnType<typeof coverage> | Record<string, never> | null) => ({
  id, title, company: 'Example', location: 'Remote', remote_type: 'REMOTE', provider: 'manual',
  description: 'Synthetic role', skills: [], application_url: '', match_score: score,
  match_components, posting_count: 1, routes: [], attributes: {},
});
const jobs = [
  job('a', 'Analyst', 84.62, coverage(100, 84.62, 84.62)),
  job('b', 'Builder', 94.96, coverage(100, 94.96, 94.96)),
  job('c', 'Courier', null, {}),
  job('d', 'Drafter', null, null),
  job('e', 'Electrician', null, coverage(0, 0, null)),
];
const match = (score: number | null, components: Record<string, unknown> = {}) => ({
  score, missing: [], components,
});
// Job c is a saved match without a score or coverage; job d has no stored match.
// Job e is a saved match with no detected skill weight.
const matches: Record<string, ReturnType<typeof match> | null> = {
  a: match(84.62, coverage(100, 84.62, 84.62)),
  b: match(94.96, coverage(100, 94.96, 94.96)),
  c: match(null, {}),
  d: null,
  e: match(null, coverage(0, 0, null)),
};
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
] as const)('keeps the list and detail score consistent for %s', async (title, shown, chip) => {
  const row = screen.getByRole('button', { name: `Example ${title}` });
  expect(row.querySelector('.score')?.textContent).toBe(shown);
  expect(row.querySelector('.job-ledger-score-reason')).toBeNull();

  await act(async () => row.click());

  const why = screen.getByRole('region', { name: 'Match explanation' });
  expect(within(why).getByText(shown)).toBeTruthy();
  const chips = why.closest('section')!.parentElement!.querySelector('.job-detail-chips')!;
  expect(chips.textContent).toBe(chip);
});

it.each([
  ['Courier', 'Match data incomplete — Refresh matches'],
  ['Drafter', 'Not matched yet — Refresh matches'],
  ['Electrician', 'No detected skills'],
] as const)('shows the unscored reason on the card for %s', (title, reason) => {
  const row = screen.getByRole('button', { name: `Example ${title}` });
  expect(row.querySelector('.score')?.textContent).toBe('Unscored');
  expect(row.querySelector('.job-ledger-score-reason')?.textContent).toBe(reason);
  expect(row.textContent).not.toMatch(/\d(%|\/100)/);
  const descriptionIds = row.getAttribute('aria-describedby')?.split(/\s+/) ?? [];
  expect(descriptionIds.filter(id => !document.getElementById(id))).toEqual([]);
  const description = descriptionIds.map(id => document.getElementById(id)?.textContent ?? '').join(' ');
  expect(description).toContain(reason);
});

it('tells a selected-profile user to refresh matches instead of selecting a profile', async () => {
  const row = screen.getByRole('button', { name: 'Example Drafter' });
  await act(async () => row.click());

  const why = screen.getByRole('region', { name: 'Match explanation' });
  expect(within(why).getByText('Unscored — refresh matches to calculate a score.')).toBeTruthy();
  expect(why.textContent).not.toContain('select a profile');
  expect(why.textContent).not.toMatch(/\d(%|\/100)/);
  const chips = why.closest('section')!.parentElement!.querySelector('.job-detail-chips')!;
  expect(chips.textContent).toBe('');
});

it('explains a saved match with a null score and no coverage component honestly', async () => {
  const row = screen.getByRole('button', { name: 'Example Courier' });
  await act(async () => row.click());

  const why = screen.getByRole('region', { name: 'Match explanation' });
  expect(why.querySelector('.big-score')?.textContent).toBe('Unscored');
  expect(within(why).getByText(
    'Unscored — this saved match has no score or skill coverage yet; refresh matches to recalculate.',
  )).toBeTruthy();
  expect(why.textContent).not.toContain('select a profile');
  expect(why.textContent).not.toContain('No detected skills');
  expect(why.textContent).not.toMatch(/\d(%|\/100)/);
  const chips = why.closest('section')!.parentElement!.querySelector('.job-detail-chips')!;
  expect(chips.textContent).toBe('Unscored');
});

it('keeps no detected skills distinct from a saved match with missing coverage', async () => {
  const row = screen.getByRole('button', { name: 'Example Electrician' });
  expect(row.querySelector('.job-ledger-score-reason')?.textContent).toBe('No detected skills');
  await act(async () => row.click());

  const why = screen.getByRole('region', { name: 'Match explanation' });
  expect(why.querySelector('.big-score')?.textContent).toBe('Unscored');
  expect(within(within(why).getByRole('group', { name: 'Base skill evidence coverage' }))
    .getByText('No detected skills are available to compare.')).toBeTruthy();
  expect(why.textContent).not.toContain('Match data incomplete');
  expect(why.textContent).not.toMatch(/\d(%|\/100)/);
  const chips = why.closest('section')!.parentElement!.querySelector('.job-detail-chips')!;
  expect(chips.textContent).toBe('Unscored');
});
