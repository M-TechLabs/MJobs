// @vitest-environment jsdom
import { act, type ReactElement, type ReactNode } from 'react';
import type { Root } from 'react-dom/client';
import { fireEvent, screen } from '@testing-library/dom';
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
  '/search-profiles': { search_profiles: [{
    id: 'saved', profile_id: profile.id, name: 'Saved roles', enabled: true, source_ids: [],
    criteria: { include_titles: [], exclude_titles: [], required_skills: [], optional_skills: [],
      remote: 'ANY', employment_types: [] },
  }] }, '/search-skills': { skills: [] },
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
const job = (id: string, title: string) => ({ id, title, company: 'Example', location: 'Remote',
  remote_type: 'REMOTE', provider: 'manual', match_score: 83, posting_count: 1, routes: [], attributes: {} });
const first = job('a', 'Analyst');
const next = job('b', 'Engineer');
const filtered = job('c', 'Designer');
const cursor = 'opaque+/=';
const queries: URLSearchParams[] = [];
let root: Root;
let container: HTMLDivElement;
let resolvePage: (response: Response) => void;
const matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
const fetchFixture: typeof fetch = async input => {
  const { pathname, searchParams } = new URL(String(input), 'http://localhost');
  if (pathname === '/jobs') {
    queries.push(searchParams);
    if (searchParams.has('cursor')) return new Promise<Response>(resolve => { resolvePage = resolve; });
    if (searchParams.get('q') === 'Designer') return page([first, next]);
    if (searchParams.get('search_profile_id') === 'saved')
      return Response.json({ jobs: [first, next], next_cursor: cursor, has_more: true });
    return Response.json({ jobs: [first], next_cursor: cursor, has_more: true });
  }
  if (pathname === '/jobs/a') return failure('Detail unavailable');
  return Object.hasOwn(bodies, pathname) ? Response.json(bodies[pathname])
    : Response.json({ detail: 'Optional fixture unavailable' }, { status: 404 });
};
const failure = (detail: string) => Response.json({ detail }, { status: 503 });
const page = (jobs: (typeof first)[]) => Response.json({ jobs, next_cursor: null, has_more: false });
const more = () => screen.getByRole('button', { name: 'Next jobs' });
const selection = () => screen.getByRole('checkbox', { name: /Select Example Analyst/ }) as HTMLInputElement;
const cards = () => screen.getAllByRole('button', { name: /^Example / });
const continuations = () => queries.filter(query => query.has('cursor')).map(query => query.get('cursor'));
const click = async (node: HTMLElement) => { await act(async () => node.click()); };
const settle = async (response: Response) => { await act(async () => resolvePage(response)); };
const debounce = async () => { await act(async () => { await vi.advanceTimersByTimeAsync(500); }); };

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
  queries.length = 0;
  localStorage.clear();
  localStorage.setItem('mjobs-profile', profile.id);
  container = document.createElement('div');
  document.body.append(container);
  const actual = await vi.importActual<typeof import('react-dom/client')>('react-dom/client');
  root = actual.createRoot(container);
  await act(async () => root.render(shell.app));
  await debounce();
  expect(continuations()).toEqual([]);
  expect(cards()).toHaveLength(1);
  await click(selection());
});
afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it('requests one continuation on demand and replaces the visible page', async () => {
  const button = more();
  await act(async () => { button.click(); button.click(); });
  expect(continuations()).toEqual([cursor]);
  expect((button as HTMLButtonElement).disabled).toBe(true);
  await settle(page([next]));
  expect(cards().map(card => card.dataset.jobId)).toEqual(['b']);
  expect(screen.queryByRole('button', { name: 'Next jobs' })).toBeNull();
  await click(screen.getByRole('button', { name: 'Previous jobs' }));
  expect(continuations()).toEqual([cursor]);
  expect(cards().map(card => card.dataset.jobId)).toEqual(['a']);
  expect(selection().checked).toBe(true);
});

it('retries the failed cursor, preserving selection and the separate detail error', async () => {
  await click(screen.getByRole('button', { name: 'Example Analyst' }));
  expect(document.body.textContent).toContain('Detail unavailable');
  await click(more());
  await settle(failure('Page unavailable'));
  expect(screen.getAllByRole('alert').some(alert => alert.textContent?.includes('Page unavailable'))).toBe(true);
  expect(selection().checked).toBe(true);
  expect(cards()).toHaveLength(1);
  await click(screen.getByRole('button', { name: 'Retry next jobs page' }));
  expect(continuations()).toEqual([cursor, cursor]);
  await settle(page([next]));
  expect(document.body.textContent).not.toContain('Page unavailable');
  expect(document.body.textContent).toContain('Detail unavailable');
  expect(cards().map(card => card.dataset.jobId)).toEqual(['b']);
  expect((screen.getByRole('checkbox', { name: /Select Example Engineer/ }) as HTMLInputElement).checked).toBe(false);
});

it('keeps the chosen comparison pair when a saved search gains another scored job', async () => {
  await act(async () => {
    fireEvent.change(screen.getByRole('combobox', { name: 'Saved search profile' }), { target: { value: 'saved' } });
  });
  await debounce();
  const choice = (title: string) => screen.getByRole('checkbox', { name: `Compare ${title} at Example` }) as HTMLInputElement;
  const compare = () => screen.getByRole('button', { name: 'Compare selected jobs' }) as HTMLButtonElement;
  await click(choice(first.title));
  await click(choice(next.title));
  expect(compare().disabled).toBe(false);
  expect(choice(first.title).checked).toBe(true);
  expect(choice(next.title).checked).toBe(true);
  await click(more());
  expect(queries.at(-1)?.get('search_profile_id')).toBe('saved');
  expect(continuations()).toEqual([cursor]);
  await settle(page([filtered]));
  expect(choice(filtered.title).checked).toBe(false);
  expect(choice(first.title).checked).toBe(true);
  expect(choice(next.title).checked).toBe(true);
  expect(compare().disabled).toBe(false);

  // A same-profile replacement keeps both IDs but changes the query scope.
  await act(async () => {
    fireEvent.change(screen.getByRole('searchbox', { name: 'Search jobs' }), { target: { value: 'Designer' } });
  });
  await debounce();
  expect(compare().disabled).toBe(true);
  expect(choice(first.title).checked).toBe(false);
});

it('discards a late page after the search changes, including its continuation', async () => {
  await click(more());
  expect(continuations()).toEqual([cursor]);
  await act(async () => {
    fireEvent.change(screen.getByRole('searchbox', { name: 'Search jobs' }), { target: { value: 'Designer' } });
  });
  await debounce();
  expect(queries.at(-1)?.get('q')).toBe('Designer');
  expect(queries.at(-1)?.has('cursor')).toBe(false);
  expect(cards().map(card => card.dataset.jobId)).toEqual(['a', 'b']);
  expect(selection().checked).toBe(false);
  await settle(Response.json({ jobs: [next], next_cursor: 'stale', has_more: true }));
  expect(cards().map(card => card.dataset.jobId)).toEqual(['a', 'b']);
  expect(screen.queryByRole('button', { name: 'Next jobs' })).toBeNull();
});
