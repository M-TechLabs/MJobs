// @vitest-environment jsdom
import React, { act, type ReactElement, type ReactNode } from 'react';
import type { Root } from 'react-dom/client';
import { fireEvent, getAllByRole, getByRole, queryByRole, within } from '@testing-library/dom';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { loadJobsCollectionIntents } from './jobs-manual-collection';

const entrypoint = vi.hoisted(() => ({ element: undefined as ReactElement<{ children: ReactNode }> | undefined }));
vi.mock('react-dom/client', async original => ({
  ...await original<typeof import('react-dom/client')>(),
  createRoot: () => ({ render(element: ReactElement<{ children: ReactNode }>) { entrypoint.element = element; } }),
}));

const profile = { id: 'profile-a', name: 'Synthetic Profile', email: 'profile@example.invalid',
  version: 'v1', facts: [], answers: [], contact: {}, preferences: {} };
const search = { id: 'search-a', profile_id: profile.id, name: 'Manual search', enabled: true,
  source_ids: ['source-a'], updated_at: '2026-12-08T00:00:00Z',
  criteria: { include_titles: ['Synthetic role'], exclude_titles: [], required_skills: [],
    optional_skills: [], remote: 'ANY', employment_types: [] } };
const source = { id: 'source-a', name: 'Synthetic board', provider: 'greenhouse',
  enabled: true, backoff_until: null };

let container: HTMLDivElement;
let root: Root;
let activeFetch: typeof fetch;
const dispatchFetch: typeof fetch = (input, init) => activeFetch(input, init);
beforeAll(async () => {
  vi.stubGlobal('fetch', dispatchFetch);
  vi.stubGlobal('matchMedia', vi.fn(() => ({ matches: false, addEventListener() {}, removeEventListener() {} })));
  await import('./main');
}, 30_000);
beforeEach(async () => {
  vi.useFakeTimers();
  vi.stubGlobal('fetch', dispatchFetch);
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('matchMedia', vi.fn(() => ({ matches: false, addEventListener() {}, removeEventListener() {} })));
  localStorage.clear();
  localStorage.setItem('mjobs-profile', profile.id);
  localStorage.setItem('mjobs-search-profile:' + profile.id, search.id);
  container = document.createElement('div');
  document.body.append(container);
  const actual = await vi.importActual<typeof import('react-dom/client')>('react-dom/client');
  root = actual.createRoot(container);
});
afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.clearAllTimers();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});
async function render(node: ReactNode) { await act(async () => root.render(node)); }
async function click(node: HTMLElement) { await act(async () => fireEvent.click(node)); }
const panel = () => getByRole(container, 'region', { name: 'Collect jobs for saved search' });
const collectButton = () => getByRole(panel(), 'button', { name: 'Collect Synthetic board for Manual search' }) as HTMLButtonElement;
async function mountWorkspace() {
  await render(entrypoint.element!.props.children);
  await click(getByRole(getByRole(container, 'navigation', { name: 'Main navigation' }), 'button', { name: /^Jobs/ }));
}
function fixtureResponse(input: RequestInfo | URL): Response {
  const url = new URL(String(input), 'http://localhost');
  const bodies: Record<string, unknown> = {
    '/profiles': { profiles: [profile] }, '/applications': { applications: [] },
    '/sources': { sources: [source] }, '/operations': { operations: [] },
    '/company-sources/view': { company_sources: [] }, '/company-discovery/requests': { requests: [] },
    '/search-skills': { skills: [] }, '/settings': { operation_mode: 'PERSONAL' },
    '/jobs': { jobs: [] }, '/search-profiles': { search_profiles: [search] },
    '/source-candidates': { candidates: [] }, '/readiness': { status: 'ready', checks: { api: true } },
    ['/profiles/' + profile.id]: profile,
    ['/profiles/' + profile.id + '/resumes']: { resumes: [] },
    ['/profiles/' + profile.id + '/ai-task-settings']: { tasks: {}, fallback_capabilities: {} },
    ['/profiles/' + profile.id + '/ai-cost-plan/evaluations']: { runs: [] },
    ['/profiles/' + profile.id + '/search-history']: { profile_id: profile.id, items: [], next_cursor: null },
  };
  return Object.hasOwn(bodies, url.pathname) ? Response.json(bodies[url.pathname])
    : Response.json({ detail: 'Synthetic optional data unavailable.' }, { status: 404 });
}
function operation(request: Record<string, unknown>) {
  return { id: 'operation-a', kind: 'DISCOVER', entity_id: profile.id, state: 'COMPLETED',
    error: null, attempt_count: 1, updated_at: '2026-12-08T00:00:00Z',
    current_step: null, next_attempt_at: null,
    params: { ...request, source_id: source.id } };
}

describe('Jobs workspace collection recovery', () => {
  it('submits selected scope and reads the matching durable operation before clearing the intent', async () => {
    let request: Record<string, unknown> = {};
    const fetcher = vi.fn<typeof fetch>(async (input, init) => {
      const url = new URL(String(input), 'http://localhost');
      if (url.pathname === '/sources/source-a/collect') {
        request = JSON.parse(String(init?.body));
        expect(loadJobsCollectionIntents(localStorage)).toEqual([
          expect.objectContaining({ profile_id: profile.id, search_profile_id: search.id,
            source_id: source.id, request_id: request.request_id, phase: 'SUBMITTING' }),
        ]);
        return Response.json({ operation_id: 'operation-a' }, { status: 202 });
      }
      if (url.pathname === '/operations/operation-a') return Response.json(operation(request));
      return fixtureResponse(input);
    });
    activeFetch = fetcher;
    await mountWorkspace();
    await click(collectButton());

    expect(request).toEqual({ profile_id: profile.id, search_profile_id: search.id,
      request_id: expect.any(String) });
    expect(getByRole(panel(), 'status', { name: 'Saved-search collection operation' }).textContent)
      .toContain('Collection completed successfully');
    expect(loadJobsCollectionIntents(localStorage)).toEqual([]);
    expect(collectButton().disabled).toBe(false);
    expect(fetcher.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1);
    expect(fetcher.mock.calls.some(([input]) => {
      const url = new URL(String(input), 'http://localhost');
      return url.pathname === '/jobs' && url.searchParams.get('search_profile_id') === search.id;
    })).toBe(true);
  });

  it('keeps a lost receipt blocked across remount and reconciles the original request without another POST', async () => {
    let request: Record<string, unknown> = {};
    let readbackAvailable = false;
    const fetcher = vi.fn<typeof fetch>(async (input, init) => {
      const url = new URL(String(input), 'http://localhost');
      if (url.pathname === '/sources/source-a/collect') {
        request = JSON.parse(String(init?.body));
        throw new Error('Synthetic lost queue response');
      }
      if (url.pathname === '/operations/operation-a' && readbackAvailable) return Response.json(operation(request));
      if (url.pathname === '/operations' && readbackAvailable) {
        expect(url.searchParams.get('profile_id')).toBe(profile.id);
        return Response.json({ operations: [operation(request)] });
      }
      return fixtureResponse(input);
    });
    activeFetch = fetcher;
    await mountWorkspace();
    await click(collectButton());
    const pending = loadJobsCollectionIntents(localStorage);
    expect(pending).toEqual([expect.objectContaining({ request_id: request.request_id,
      phase: 'UNCERTAIN', operation_id: null })]);
    expect(collectButton().disabled).toBe(true);

    await render(null);
    await mountWorkspace();
    expect(collectButton().disabled).toBe(true);
    expect(loadJobsCollectionIntents(localStorage)).toEqual(pending);
    readbackAvailable = true;
    await click(getByRole(panel(), 'button', { name: 'Reconcile collection' }));

    expect(loadJobsCollectionIntents(localStorage)).toEqual([]);
    expect(collectButton().disabled).toBe(false);
    expect(queryByRole(panel(), 'button', { name: 'Reconcile collection' })).toBeNull();
    expect(getByRole(panel(), 'status', { name: 'Saved-search collection operation' }).textContent)
      .toContain('operation-a');
    expect(fetcher.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1);
  });

  it('rejects a foreign request receipt while preserving the pending intent and duplicate guard', async () => {
    let request: Record<string, unknown> = {};
    const fetcher = vi.fn<typeof fetch>(async (input, init) => {
      const url = new URL(String(input), 'http://localhost');
      if (url.pathname === '/sources/source-a/collect') {
        request = JSON.parse(String(init?.body));
        return Response.json({ operation_id: 'operation-a' }, { status: 202 });
      }
      if (url.pathname === '/operations/operation-a') {
        return Response.json(operation({ ...request, request_id: 'foreign-request' }));
      }
      return fixtureResponse(input);
    });
    activeFetch = fetcher;
    await mountWorkspace();
    await click(collectButton());
    expect(loadJobsCollectionIntents(localStorage)).toEqual([
      expect.objectContaining({ request_id: request.request_id, operation_id: 'operation-a', phase: 'TRACKING' }),
    ]);
    expect(collectButton().disabled).toBe(true);
    expect(panel().textContent).not.toContain('Collection completed successfully');
    expect(getByRole(panel(), 'button', { name: 'Reconcile collection' })).toBeDefined();
    expect(fetcher.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1);
  });

  it('shows manual capture validation inside the form and clears it on Cancel without a global error', async () => {
    activeFetch = vi.fn<typeof fetch>(async input => fixtureResponse(input));
    await mountWorkspace();
    await click(getAllByRole(container, 'button', { name: 'Capture a job' })[0]);
    const form = getByRole(container, 'form', { name: 'Manual job capture' });
    fireEvent.change(within(form).getByLabelText('Job title'), { target: { value: 'Synthetic Role' } });
    fireEvent.change(within(form).getByLabelText('Company'), { target: { value: 'Synthetic Co' } });
    fireEvent.change(within(form).getByLabelText('Job description'), { target: { value: 'Synthetic description.' } });
    fireEvent.change(within(form).getByLabelText('Job reference URL'), { target: { value: 'https://jobs.example.invalid/role/error' } });
    fireEvent.change(within(form).getByLabelText('Other source fields (JSON)'), { target: { value: '{' } });
    await click(within(form).getByRole('button', { name: 'Save captured job' }));

    const validation = within(form).getByRole('alert');
    expect(validation.textContent).toContain('Other source fields must be valid JSON.');
    expect(container.querySelectorAll('.jobs-capture-error')).toHaveLength(1);
    expect(container.querySelector('main > .alert')).toBeNull();
    expect(getByRole(container, 'form', { name: 'Manual job capture' })).toBeTruthy();

    await click(within(form).getByRole('button', { name: 'Cancel' }));
    expect(queryByRole(container, 'form', { name: 'Manual job capture' })).toBeNull();
    expect(container.querySelectorAll('.jobs-capture-error')).toHaveLength(0);
    expect(container.querySelector('main > .alert')).toBeNull();
    expect(container.textContent).not.toContain('Other source fields must be valid JSON.');
  });

  it('keeps a rejected manual capture response inside the form and clears it on Cancel', async () => {
    activeFetch = vi.fn<typeof fetch>(async (input, init) => {
      const url = new URL(String(input), 'http://localhost');
      if (url.pathname === '/jobs/manual') {
        return Response.json({ detail: 'Enter a job reference URL or an application URL' }, { status: 422 });
      }
      return fixtureResponse(input);
    });
    await mountWorkspace();
    await click(getAllByRole(container, 'button', { name: 'Capture a job' })[0]);
    const form = getByRole(container, 'form', { name: 'Manual job capture' });
    fireEvent.change(within(form).getByLabelText('Job title'), { target: { value: 'Synthetic Role' } });
    fireEvent.change(within(form).getByLabelText('Company'), { target: { value: 'Synthetic Co' } });
    fireEvent.change(within(form).getByLabelText('Job description'), { target: { value: 'Synthetic description.' } });
    await click(within(form).getByRole('button', { name: 'Save captured job' }));
    await act(async () => { await Promise.resolve(); });

    const validation = within(form).getByRole('alert');
    expect(validation.textContent).toContain('Enter a job reference URL or an application URL');
    expect(container.querySelectorAll('.jobs-capture-error')).toHaveLength(1);
    expect(container.querySelector('main > .alert')).toBeNull();

    await click(within(form).getByRole('button', { name: 'Cancel' }));
    expect(queryByRole(container, 'form', { name: 'Manual job capture' })).toBeNull();
    expect(container.querySelectorAll('.jobs-capture-error')).toHaveLength(0);
    expect(container.querySelector('main > .alert')).toBeNull();
  });
});
