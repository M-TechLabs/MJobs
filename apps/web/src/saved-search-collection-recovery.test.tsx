// @vitest-environment jsdom
import React, { act, type ReactElement, type ReactNode } from 'react';
import type { Root } from 'react-dom/client';
import { fireEvent, getByLabelText, getByRole, queryAllByRole, queryByRole } from '@testing-library/dom';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { collectionStorageKey, loadCollectionIntents, type CollectionIntent } from './saved-search-collection-intents';

const entrypoint = vi.hoisted(() => ({
  element: undefined as ReactElement<{ children: ReactNode }> | undefined,
}));
vi.mock('react-dom/client', async original => ({
  ...await original<typeof import('react-dom/client')>(),
  createRoot: () => ({
    render(element: ReactElement<{ children: ReactNode }>) { entrypoint.element = element; },
  }),
}));
const profile = { id: 'profile-a', name: 'Synthetic profile', email: 'review@example.invalid',
  version: 'a'.repeat(64), facts: [], answers: [], contact: {}, preferences: {} };
const savedSearch = { id: 'search-a', profile_id: profile.id, name: 'Synthetic search',
  enabled: true, source_ids: ['source-a'], created_at: '2026-12-01T00:00:00Z',
  updated_at: '2026-12-01T00:00:00Z',
  criteria: { include_titles: ['Engineer'], remote: 'ANY', employment_types: [],
    scheduler: { enabled: false, interval_seconds: 3600, window: null } } };
const source = { id: 'source-a', provider: 'remotive', tenant: 'default', name: 'Synthetic source',
  enabled: true, health_status: 'HEALTHY', jobs_seen: 0, last_error: null, last_success: null,
  backoff_until: null as string | null, poll_interval: 3600, concurrency: 1,
  request_timeout: 10, rate_limit: 60, jitter_seconds: 0, strategy: 'PUBLIC_JSON',
  capabilities: { capabilities: ['SEARCH'] } };
const otherProfile = { ...profile, id: 'profile-b', name: 'Second profile' };
const otherSearch = { ...savedSearch, id: 'search-b', profile_id: otherProfile.id,
  name: 'Second search', source_ids: ['source-b'] };
const otherSource = { ...source, id: 'source-b', name: 'Second source' };
type Posted = { profile_id: string; search_profile_id: string; request_id: string };
let posts: Posted[];
let seededOperationRequest: Posted | null;
let reads: string[];
let unexpectedWrites: string[];
let mode: 'success' | 'lost-response' | 'foreign-operation' | 'disabled-search' |
  'other-conflict' | 'invalid-receipt' | 'queued' | 'failed' | 'deferred';
let listed: 'empty' | 'original' | 'duplicate' | 'foreign' | 'buried' | 'invalid-body';
let readbackOverride: Record<string, unknown> | null;
let resolvePost: ((response: Response) => void) | undefined;
let collectionSignal: AbortSignal | null | undefined;
let cancelRequests: string[];
let pendingWasDurableAtPost: boolean;
let container: HTMLDivElement;
let root: Root;
let activeFetch: typeof fetch = async () => { throw new Error('Fixture transport not configured'); };
const dispatchFetch: typeof fetch = (input, init) => activeFetch(input, init);
function fixtureResponse(input: RequestInfo | URL): Response {
  const url = new URL(String(input), 'http://localhost');
  const bodies: Record<string, unknown> = {
    '/profiles': { profiles: [profile, otherProfile] }, '/applications': { applications: [], pending_count: 0 },
    '/sources': { sources: [source, otherSource] }, '/operations': { operations: [] },
    '/company-sources/view': { company_sources: [] }, '/company-discovery/requests': { requests: [] },
    '/search-skills': { skills: [] },
    '/settings': { operation_mode: 'PERSONAL', external_submission_enabled: false,
      submission_limits: { hourly: 0, daily: 0, company: 0 } },
    '/jobs': { jobs: [] }, '/search-profiles': { search_profiles: url.searchParams.get('profile_id') === otherProfile.id ? [otherSearch] : [savedSearch] },
    '/source-candidates': { candidates: [] }, '/readiness': { status: 'ready', checks: { api: true } },
    '/profiles/profile-b': otherProfile, '/profiles/profile-b/resumes': { resumes: [] },
    ['/profiles/' + encodeURIComponent(profile.id)]: profile,
    ['/profiles/' + encodeURIComponent(profile.id) + '/resumes']: { resumes: [] },
    ['/profiles/' + encodeURIComponent(profile.id) + '/ai-task-settings']: { tasks: {}, fallback_capabilities: {} },
    ['/profiles/' + encodeURIComponent(profile.id) + '/ai-cost-plan/evaluations']: { runs: [] },
  };
  return Object.hasOwn(bodies, url.pathname) ? Response.json(bodies[url.pathname])
    : Response.json({ detail: 'Synthetic optional data unavailable.' }, { status: 404 });
}
function operation() {
  const posted = posts.at(-1) ?? seededOperationRequest;
  if (!posted) throw new Error('Synthetic operation has no original request');
  return { id: 'operation-a', kind: 'DISCOVER',
    entity_id: mode === 'foreign-operation' ? 'profile-b' : posted.profile_id,
    state: mode === 'queued' ? 'QUEUED' : mode === 'failed' ? 'FAILED' : 'COMPLETED', error: null, updated_at: '2026-12-08T21:00:00Z',
    attempt_count: 1, current_step: null, next_attempt_at: null,
    params: { source_id: source.id, search_profile_id: posted.search_profile_id,
      request_id: posted.request_id } };
}
beforeAll(async () => {
  vi.stubGlobal('fetch', dispatchFetch);
  vi.stubGlobal('matchMedia', vi.fn(() => ({ matches: false, addEventListener() {}, removeEventListener() {} })));
  await import('./main');
}, 30_000);
beforeEach(async () => {
  vi.useFakeTimers();
  // jsdom has no layout scrolling; collection guards and real application state remain active.
  Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', { configurable: true, value: vi.fn() });
  profile.id = 'profile-a'; savedSearch.id = 'search-a'; savedSearch.profile_id = profile.id;
  posts = []; seededOperationRequest = null; reads = []; unexpectedWrites = [];
  mode = 'success'; listed = 'empty'; readbackOverride = null; resolvePost = undefined;
  collectionSignal = undefined; cancelRequests = []; pendingWasDurableAtPost = false;
  source.backoff_until = null; savedSearch.enabled = true;
  activeFetch = vi.fn<typeof fetch>(async (input, init) => {
    const url = new URL(String(input), 'http://localhost');
    const method = init?.method || 'GET';
    if (method === 'POST' && url.pathname === '/sources/source-a/collect') {
      posts.push(JSON.parse(String(init?.body)) as Posted);
      const posted = posts.at(-1)!;
      pendingWasDurableAtPost = loadCollectionIntents(localStorage).some(intent =>
        intent.request_id === posted.request_id && intent.profile_id === posted.profile_id
        && intent.search_profile_id === posted.search_profile_id && intent.source_id === source.id);
      collectionSignal = init?.signal;
      if (mode === 'disabled-search') return Response.json({ detail: 'Saved search is disabled' }, { status: 409 });
      if (mode === 'other-conflict') return Response.json({ detail: 'Saved search belongs to another profile' }, { status: 409 });
      if (mode === 'invalid-receipt') return Response.json({ operation_id: '' });
      if (mode === 'deferred') return new Promise<Response>(resolve => { resolvePost = resolve; });
      if (mode === 'lost-response' && posts.length === 1)
        throw new Error('Synthetic response lost after collection admission');
      return Response.json({ operation_id: 'operation-a' });
    }
    if (method === 'POST' && url.pathname === '/operations/operation-a/cancel') {
      cancelRequests.push(url.pathname); mode = 'failed';
      return Response.json({ cancel_requested: true });
    }
    if (method !== 'GET') {
      unexpectedWrites.push(method + ' ' + url.pathname);
      throw new Error('Unexpected synthetic write: ' + method + ' ' + url.pathname);
    }
    reads.push(url.pathname + url.search);
    if (url.pathname === '/operations/operation-a') return Response.json({ ...operation(), ...readbackOverride });
    if (url.pathname === '/operations' && listed !== 'empty' && (posts.length || seededOperationRequest)) {
      const original = operation();
      if (listed === 'invalid-body') return Response.json({ operations: null });
      if (listed === 'buried' && url.searchParams.get('request_id') !== original.params.request_id) {
        return Response.json({ operations: Array.from({ length: 100 }, (_, index) => ({
          ...original, id: 'newer-operation-' + index,
          params: { ...original.params, request_id: 'newer-request-' + index },
        })) });
      }
      return Response.json({ operations: listed === 'duplicate'
        ? [original, { ...original, id: 'operation-duplicate' }]
        : [{ ...original, ...(listed === 'foreign' ? { entity_id: 'profile-b' } : {}) }] });
    }
    return fixtureResponse(input);
  });
  vi.stubGlobal('fetch', dispatchFetch);
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('matchMedia', vi.fn(() => ({ matches: false, addEventListener() {}, removeEventListener() {} })));
  localStorage.clear();
  localStorage.setItem('mjobs-profile', profile.id);
  container = document.createElement('div');
  document.body.append(container);
  const actual = await vi.importActual<typeof import('react-dom/client')>('react-dom/client');
  root = actual.createRoot(container);
});
afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.clearAllTimers(); vi.useRealTimers();
  vi.unstubAllGlobals(); vi.restoreAllMocks();
});
async function click(element: HTMLElement) { await act(async () => { fireEvent.click(element); }); }
function collectionButton(): HTMLButtonElement {
  return (queryAllByRole(container, 'button', { name: 'Collect Synthetic source for Synthetic search' })[0]
    || getByRole(container, 'button', { name: 'Collect Synthetic search from Synthetic source' })) as HTMLButtonElement;
}
async function openCollection() {
  await act(async () => root.render(entrypoint.element!.props.children));
  const navigation = getByRole(container, 'navigation', { name: 'Main navigation' });
  await click(getByRole(navigation, 'button', { name: /^Jobs(?:\s|$)/ }));
  await act(async () => {
    fireEvent.change(getByLabelText(container, 'Saved search profile'), { target: { value: savedSearch.id } });
  });
  if (!queryAllByRole(container, 'button', { name: 'Collect Synthetic source for Synthetic search' })[0]) {
    await click(getByRole(navigation, 'button', { name: /^Sources(?:\s|$)/ }));
  }

  expect(collectionButton()).toBeTruthy();
}
async function reloadWithoutChangingStorage() {
  await act(async () => root.unmount());
  const actual = await vi.importActual<typeof import('react-dom/client')>('react-dom/client');
  root = actual.createRoot(container);
  await openCollection();
}
describe('saved-search collection recovery', () => {
  it('positive control submits one exact saved-search request and reads its successful operation', async () => {
    await openCollection();
    await click(collectionButton());
    expect(posts).toHaveLength(1);
    expect(pendingWasDurableAtPost).toBe(true);
    expect(loadCollectionIntents(localStorage)).toEqual([]);
    expect(posts[0]).toMatchObject({ profile_id: profile.id, search_profile_id: savedSearch.id });
    expect(posts[0].request_id).toMatch(/^[0-9a-f-]{36}$/);
    expect(reads).toContain('/operations/operation-a');
    expect(container.textContent).toMatch(/Collection completed successfully|Completed\. Your workspace has been updated/);
    expect(unexpectedWrites).toEqual([]);
  });
  it('retains an ambiguous admitted request over reload and blocks a second POST', async () => {
    mode = 'lost-response';
    await openCollection();
    await click(collectionButton());
    const firstRequestId = posts[0]?.request_id;
    expect(posts).toHaveLength(1);
    await reloadWithoutChangingStorage();
    const next = collectionButton();
    if (!next.disabled) await click(next);
    expect(posts).toHaveLength(1);
    expect(Array.from({ length: localStorage.length }, (_, index) =>
      localStorage.getItem(localStorage.key(index)!)).some(value => value?.includes(firstRequestId))).toBe(true);
    expect(unexpectedWrites).toEqual([]);
  }, 30_000);
  it('does not report completion from an operation owned by another profile', async () => {
    mode = 'foreign-operation';
    await openCollection();
    await click(collectionButton());
    expect(posts).toHaveLength(1);
    expect(container.textContent).not.toMatch(/Collection completed successfully|Completed\. Your workspace has been updated/);
    expect(container.textContent).toMatch(/match|original collection|another profile/i);
    expect(unexpectedWrites).toEqual([]);
  });
  it('withholds a new request while the selected source reports active backoff', async () => {
    source.backoff_until = '2035-01-01T00:00:00Z';
    await openCollection();
    const button = collectionButton();
    if (!button.disabled) await click(button);
    expect(posts).toHaveLength(0);
    expect(unexpectedWrites).toEqual([]);
  });
});

function otherIntent(overrides: Partial<CollectionIntent> = {}): CollectionIntent {
  return { profile_id: profile.id, search_profile_id: savedSearch.id, source_id: source.id,
    source_name: source.name, request_id: 'retained-other-request', operation_id: null,
    phase: 'UNCERTAIN', ...overrides };
}
describe('saved-search durable recovery boundaries in the real application', () => {
  it('reconciles a lost admitted response using only readback of the original request', async () => {
    mode = 'lost-response';
    await openCollection(); await click(collectionButton());
    const original = { ...posts[0] };
    await reloadWithoutChangingStorage();
    expect(posts).toHaveLength(1);
    listed = 'original'; mode = 'success';
    await click(getByRole(container, 'button', { name: 'Reconcile collection' }));
    expect(posts).toEqual([original]);
    expect(reads).toContain('/operations?profile_id=profile-a&request_id=' + encodeURIComponent(original.request_id));
    expect(reads).toContain('/operations/operation-a');
    expect(loadCollectionIntents(localStorage)).toEqual([]);
    expect(container.textContent).toContain('Collection completed successfully.');
    expect(unexpectedWrites).toEqual([]);
  }, 30_000);

  it('finds the original admission beyond the latest hundred rows by its exact request without resending', async () => {
    mode = 'lost-response';
    await openCollection(); await click(collectionButton());
    const original = { ...posts[0] };
    listed = 'buried'; mode = 'success'; reads = [];
    await click(getByRole(container, 'button', { name: 'Reconcile collection' }));
    const query = '/operations?profile_id=' + encodeURIComponent(original.profile_id)
      + '&request_id=' + encodeURIComponent(original.request_id);
    expect(reads.filter(path => path.startsWith('/operations?'))[0]).toBe(query);
    expect(reads).toContain('/operations/operation-a');
    expect(posts).toEqual([original]);
    expect(loadCollectionIntents(localStorage)).toEqual([]);
    expect(container.textContent).toContain('Collection completed successfully.');
    expect(unexpectedWrites).toEqual([]);
  });

  it('keeps unknown exact-lookup responses unresolved without another admission', async () => {
    mode = 'lost-response';
    await openCollection(); await click(collectionButton());
    const original = { ...posts[0] };
    const pending = loadCollectionIntents(localStorage);
    listed = 'invalid-body'; reads = [];
    await click(getByRole(container, 'button', { name: 'Reconcile collection' }));
    expect(reads).toContain('/operations?profile_id=profile-a&request_id=' + encodeURIComponent(original.request_id));
    expect(reads).not.toContain('/operations/operation-a');
    expect(posts).toEqual([original]);
    expect(loadCollectionIntents(localStorage)).toEqual(pending);
    expect(collectionButton().disabled).toBe(true);
    expect(container.textContent).not.toContain('Collection completed successfully.');
    expect(unexpectedWrites).toEqual([]);
  });

  it('leaves a missing uncertain request unresolved without a resend', async () => {
    mode = 'lost-response';
    await openCollection(); await click(collectionButton());
    const pending = loadCollectionIntents(localStorage);
    await click(getByRole(container, 'button', { name: 'Reconcile collection' }));
    expect(posts).toHaveLength(1);
    expect(loadCollectionIntents(localStorage)).toEqual(pending);
    expect(container.textContent).toContain('not yet visible');
    expect(collectionButton().disabled).toBe(true);
  });

  it.each(['duplicate', 'foreign'] as const)('rejects %s reconciliation receipts and keeps the intent', async value => {
    mode = 'lost-response';
    await openCollection(); await click(collectionButton());
    const pending = loadCollectionIntents(localStorage);
    listed = value; mode = 'success';
    await click(getByRole(container, 'button', { name: 'Reconcile collection' }));
    expect(posts).toHaveLength(1);
    expect(loadCollectionIntents(localStorage)).toEqual(pending);
    expect(container.textContent).not.toContain('Collection completed successfully.');
    expect(container.textContent).toContain('did not match the original collection');
  });

  it.each([
    { id: 'different-operation' }, { kind: 'PREPARE' },
    { params: { source_id: 'source-b', search_profile_id: savedSearch.id, request_id: 'wrong' } },
  ])('retains scope-mismatched operation readback %s', async override => {
    readbackOverride = override;
    await openCollection(); await click(collectionButton());
    expect(posts).toHaveLength(1);
    expect(loadCollectionIntents(localStorage)).toHaveLength(1);
    expect(container.textContent).toContain('did not match the original collection');
    expect(container.textContent).not.toContain('Collection completed successfully.');
  });

  it('releases the exact disabled-search pre-admission rejection and permits a deliberate later request', async () => {
    mode = 'disabled-search';
    await openCollection(); await click(collectionButton());
    expect(posts).toHaveLength(1);
    expect(loadCollectionIntents(localStorage)).toEqual([]);
    expect(container.textContent).toContain('Re-enable it before collecting jobs.');
    const first = posts[0].request_id;
    mode = 'success';
    await click(collectionButton());
    expect(posts).toHaveLength(2);
    expect(posts[1].request_id).not.toBe(first);
    expect(container.textContent).toContain('Collection completed successfully.');
  });

  it('retains other conflict responses as uncertain and never retries automatically', async () => {
    mode = 'other-conflict';
    await openCollection(); await click(collectionButton());
    expect(posts).toHaveLength(1);
    expect(loadCollectionIntents(localStorage)).toMatchObject([{ request_id: posts[0].request_id, phase: 'UNCERTAIN' }]);
    expect(collectionButton().disabled).toBe(true);
    expect(container.textContent).toContain('result is uncertain');
  });

  it('keeps a malformed admission receipt unresolved', async () => {
    mode = 'invalid-receipt';
    await openCollection(); await click(collectionButton());
    expect(posts).toHaveLength(1);
    expect(loadCollectionIntents(localStorage)).toMatchObject([{ request_id: posts[0].request_id, phase: 'UNCERTAIN' }]);
    expect(reads).not.toContain('/operations/');
    expect(collectionButton().disabled).toBe(true);
  });

  it('records a terminal failure without claiming success and releases only that request', async () => {
    mode = 'failed';
    await openCollection(); await click(collectionButton());
    expect(posts).toHaveLength(1);
    expect(loadCollectionIntents(localStorage)).toEqual([]);
    expect(container.textContent).toContain('Collection failed.');
    expect(container.textContent).not.toContain('Collection completed successfully.');
    expect(collectionButton().disabled).toBe(false);
  });

  it('bounds a hung admission and ignores its late receipt while keeping the original request', async () => {
    mode = 'deferred';
    await openCollection(); await click(collectionButton());
    expect(posts).toHaveLength(1);
    expect(pendingWasDurableAtPost).toBe(true);
    await act(async () => { await vi.advanceTimersByTimeAsync(30_001); });
    expect(collectionSignal?.aborted).toBe(true);
    const pending = loadCollectionIntents(localStorage);
    expect(pending).toMatchObject([{ request_id: posts[0].request_id, phase: 'UNCERTAIN', operation_id: null }]);
    await act(async () => { resolvePost!(Response.json({ operation_id: 'operation-a' })); });
    expect(loadCollectionIntents(localStorage)).toEqual(pending);
    expect(reads).not.toContain('/operations/operation-a');
    expect(posts).toHaveLength(1);
  });

  it('preserves a pending operation when the application unmounts and reconciles after reload', async () => {
    mode = 'queued';
    await openCollection(); await click(collectionButton());
    expect(loadCollectionIntents(localStorage)).toMatchObject([{ operation_id: 'operation-a', phase: 'TRACKING' }]);
    const first = { ...posts[0] };
    await act(async () => root.unmount());
    const oldPolls = reads.filter(path => path === '/operations/operation-a').length;
    await act(async () => { await vi.advanceTimersByTimeAsync(801); });
    expect(reads.filter(path => path === '/operations/operation-a')).toHaveLength(oldPolls);
    const actual = await vi.importActual<typeof import('react-dom/client')>('react-dom/client');
    root = actual.createRoot(container);
    await openCollection();
    expect(posts).toEqual([first]);
    mode = 'success';
    await click(getByRole(container, 'button', { name: 'Reconcile collection' }));
    expect(posts).toEqual([first]);
    expect(loadCollectionIntents(localStorage)).toEqual([]);
  }, 30_000);

  it('offers cancellation only after a scoped operation readback and keeps its receipt until terminal readback', async () => {
    mode = 'queued';
    await openCollection(); await click(collectionButton());
    expect(reads).toContain('/operations/operation-a');
    await click(getByRole(container, 'button', { name: 'Cancel operation' }));
    expect(cancelRequests).toEqual(['/operations/operation-a/cancel']);
    expect(loadCollectionIntents(localStorage)).toHaveLength(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(801); });
    expect(loadCollectionIntents(localStorage)).toEqual([]);
    expect(posts).toHaveLength(1);
    expect(unexpectedWrites).toEqual([]);
  });

  it('blocks admission when another tab writes an intent even before its storage event arrives', async () => {
    await openCollection();
    const pending = otherIntent();
    localStorage.setItem(collectionStorageKey(pending), JSON.stringify(pending));
    await click(collectionButton());
    expect(posts).toHaveLength(0);
    expect(loadCollectionIntents(localStorage)).toEqual([pending]);
    expect(container.textContent).toContain('Reconcile the original collection request');
  });

  it('reacts to collection storage events and does not expose another profile intent details', async () => {
    await openCollection();
    const pending = otherIntent({ profile_id: 'profile-b', search_profile_id: 'private-search', source_name: 'Private source name' });
    localStorage.setItem(collectionStorageKey(pending), JSON.stringify(pending));
    await act(async () => { window.dispatchEvent(new StorageEvent('storage', { key: collectionStorageKey(pending) })); });
    expect(collectionButton().disabled).toBe(true);
    expect(container.textContent).toContain('Another profile has an unresolved collection.');
    expect(container.textContent).not.toContain('Private source name');
    expect(container.textContent).not.toContain('private-search');
    expect(container.textContent).not.toContain(pending.request_id);
    expect(queryByRole(container, 'button', { name: 'Reconcile collection' })).toBeNull();
    expect(posts).toHaveLength(0);
  });

  it('does not admit a request while a pending storage record is malformed', async () => {
    localStorage.setItem('mjobs-jobs-collection-intent', '{corrupt');
    await openCollection();
    expect(collectionButton().disabled).toBe(true);
    expect(container.textContent).toContain('Saved collection status is unavailable.');
    expect(posts).toHaveLength(0);
    expect(localStorage.getItem('mjobs-jobs-collection-intent')).toBe('{corrupt');
  });

  it('does not send a request if durable storage rejects the pre-admission write', async () => {
    await openCollection();
    const original = Storage.prototype.setItem;
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(function(this: Storage, key, value) {
      if (key.startsWith('mjobs-jobs-collection-intent:')) throw new Error('Synthetic storage write refused');
      return original.call(this, key, value);
    });
    await click(collectionButton());
    expect(posts).toHaveLength(0);
    expect(container.textContent).toContain('Synthetic storage write refused');
    expect(loadCollectionIntents(localStorage)).toEqual([]);
  });
});


async function collectionSurface(tab: 'Jobs' | 'Sources') {
  const navigation = getByRole(container, 'navigation', { name: 'Main navigation' });
  await click(getByRole(navigation, 'button', { name: new RegExp('^' + tab + '(?:\\s|$)') }));
}
describe('shared collection controller across workspace surfaces', () => {
  it('accepts exact operation readback without optional progress presentation fields', async () => {
    readbackOverride = { current_step: undefined, next_attempt_at: undefined };
    await openCollection(); await click(collectionButton());
    expect(posts).toHaveLength(1);
    expect(loadCollectionIntents(localStorage)).toEqual([]);
    const receipt = getByRole(container, 'status', { name: 'Saved-search collection operation' });
    expect(receipt.textContent).toContain('Collection completed successfully.');
    expect(receipt.textContent).toContain('operation-a');
    expect(unexpectedWrites).toEqual([]);
  });

  it.each(['Jobs', 'Sources'] as const)('reconciles one uncertain %s request from the other surface without resending', async first => {
    mode = 'lost-response';
    await openCollection();
    await collectionSurface(first);
    await click(collectionButton());
    const original = { ...posts[0] };
    const pending = loadCollectionIntents(localStorage);
    expect(pending).toMatchObject([{ request_id: original.request_id, phase: 'UNCERTAIN' }]);
    await collectionSurface(first === 'Jobs' ? 'Sources' : 'Jobs');
    expect(collectionButton().disabled).toBe(true);
    expect(loadCollectionIntents(localStorage)).toEqual(pending);
    expect(posts).toEqual([original]);
    listed = 'original'; mode = 'success';
    await click(getByRole(container, 'button', { name: 'Reconcile collection' }));
    expect(posts).toEqual([original]);
    expect(reads).toContain('/operations?profile_id=profile-a&request_id=' + encodeURIComponent(original.request_id));
    expect(reads).toContain('/operations/operation-a');
    expect(loadCollectionIntents(localStorage)).toEqual([]);
    expect(getByRole(container, 'status', { name: 'Saved-search collection operation' }).textContent)
      .toContain('operation-a');
    expect(unexpectedWrites).toEqual([]);
  });

  it.each(['Jobs', 'Sources'] as const)('does not admit from %s when storage silently loses the initial write', async tab => {
    await openCollection(); await collectionSurface(tab);
    const original = Storage.prototype.setItem;
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(function(this: Storage, key, value) {
      if (key.startsWith('mjobs-jobs-collection-intent:')) return;
      return original.call(this, key, value);
    });
    await click(collectionButton());
    expect(posts).toEqual([]);
    expect(loadCollectionIntents(localStorage)).toEqual([]);
    expect(container.textContent).toContain('Reconcile the original collection request');
    expect(unexpectedWrites).toEqual([]);
  });

  it('keeps the exact known operation identity guard on the Sources surface', async () => {
    readbackOverride = { id: 'foreign-operation-id' };
    await openCollection(); await collectionSurface('Sources');
    await click(collectionButton());
    expect(loadCollectionIntents(localStorage)).toMatchObject([{
      operation_id: 'operation-a', request_id: posts[0].request_id, phase: 'TRACKING',
    }]);
    expect(queryByRole(container, 'button', { name: 'Cancel operation' })).toBeNull();
    expect(container.textContent).toContain('did not match the original collection');
    expect(container.textContent).not.toContain('Collection completed successfully.');
    await collectionSurface('Jobs');
    expect(collectionButton().disabled).toBe(true);
    expect(queryByRole(container, 'status', { name: 'Saved-search collection operation' })).toBeNull();
    expect(posts).toHaveLength(1);
  });

  it('shares an active verified operation and its cancellation across surfaces', async () => {
    mode = 'queued';
    await openCollection(); await collectionSurface('Sources');
    await click(collectionButton());
    expect(reads).toContain('/operations/operation-a');
    await collectionSurface('Jobs');
    expect(collectionButton().disabled).toBe(true);
    expect(getByRole(container, 'status', { name: 'Saved-search collection operation' }).textContent)
      .toContain('operation-a');
    await click(getByRole(container, 'button', { name: 'Cancel operation' }));
    expect(cancelRequests).toEqual(['/operations/operation-a/cancel']);
    expect(loadCollectionIntents(localStorage)).toHaveLength(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(801); });
    expect(loadCollectionIntents(localStorage)).toEqual([]);
    expect(container.textContent).not.toContain('Collection completed successfully.');
    expect(posts).toHaveLength(1);
  });

  it('preserves an uncertain request across profile switches and ignores its late admission receipt', async () => {
    mode = 'deferred';
    await openCollection(); await click(collectionButton());
    expect((getByRole(container, 'combobox', { name: 'Active profile' }) as HTMLSelectElement).disabled).toBe(true);
    await act(async () => { await vi.advanceTimersByTimeAsync(30_001); });
    expect(collectionSignal?.aborted).toBe(true);
    const pending = loadCollectionIntents(localStorage);
    const original = { ...posts[0] };
    expect(pending).toMatchObject([{ request_id: original.request_id, phase: 'UNCERTAIN', operation_id: null }]);
    expect((getByRole(container, 'combobox', { name: 'Active profile' }) as HTMLSelectElement).disabled).toBe(false);
    await act(async () => { fireEvent.change(getByRole(container, 'combobox', { name: 'Active profile' }), { target: { value: otherProfile.id } }); });
    await act(async () => { fireEvent.change(getByRole(container, 'combobox', { name: 'Saved search profile' }), { target: { value: otherSearch.id } }); });
    const panel = getByRole(container, 'region', { name: 'Collect jobs for saved search' });
    expect((getByRole(panel, 'button', { name: 'Collect Second source for Second search' }) as HTMLButtonElement).disabled).toBe(true);
    expect(panel.textContent).toContain('Another profile has an unresolved collection.');
    expect(panel.textContent).not.toContain(pending[0].source_name);
    expect(panel.textContent).not.toContain(pending[0].search_profile_id);
    expect(panel.textContent).not.toContain(pending[0].request_id);
    expect(queryByRole(panel, 'button', { name: 'Reconcile collection' })).toBeNull();
    await act(async () => { resolvePost!(Response.json({ operation_id: 'operation-a' })); });
    expect(loadCollectionIntents(localStorage)).toEqual(pending);
    expect(reads).not.toContain('/operations/operation-a');
    expect(queryByRole(container, 'button', { name: 'Cancel operation' })).toBeNull();
    expect(container.textContent).not.toContain('Collection completed successfully.');
    await act(async () => { fireEvent.change(getByRole(container, 'combobox', { name: 'Active profile' }), { target: { value: profile.id } }); });
    await act(async () => { fireEvent.change(getByRole(container, 'combobox', { name: 'Saved search profile' }), { target: { value: savedSearch.id } }); });
    expect(collectionButton().disabled).toBe(true);
    listed = 'original'; mode = 'success';
    await click(getByRole(container, 'button', { name: 'Reconcile collection' }));
    expect(posts).toEqual([original]);
    expect(loadCollectionIntents(localStorage)).toEqual([]);
    expect(getByRole(container, 'status', { name: 'Saved-search collection operation' }).textContent)
      .toContain('operation-a');
    expect(unexpectedWrites).toEqual([]);
  }, 30_000);
});


describe('accepted collection scope identifiers in the real application', () => {
  const variants = [
    { name: '65 supplementary search characters', owner: 'profile-a', search: '\u{1f680}'.repeat(65) },
    { name: '128 supplementary search characters', owner: 'profile-a', search: '\u{1f680}'.repeat(128) },
    { name: '65 supplementary owner characters', owner: '\u{1f680}'.repeat(65), search: 'search-a' },
    { name: 'legacy owner DEL', owner: 'profile-\u007f-owner', search: 'search-a' },
  ];
  for (const surface of ['Jobs', 'Sources'] as const) {
    it.each(variants)('admits exact $name from ' + surface, async variant => {
      profile.id = variant.owner; savedSearch.profile_id = variant.owner; savedSearch.id = variant.search;
      localStorage.setItem('mjobs-profile', profile.id);
      await openCollection(); await collectionSurface(surface);
      await click(collectionButton());
      expect(posts).toHaveLength(1);
      expect(pendingWasDurableAtPost).toBe(true);
      expect(posts[0]).toMatchObject({ profile_id: variant.owner, search_profile_id: variant.search });
      expect(reads).toContain('/operations/operation-a');
      expect(loadCollectionIntents(localStorage)).toEqual([]);
      expect(container.textContent).toContain('Collection completed successfully.');
      expect(unexpectedWrites).toEqual([]);
    });

    it.each(variants)('recovers seeded $name from ' + surface + ' without a POST', async variant => {
      profile.id = variant.owner; savedSearch.profile_id = variant.owner; savedSearch.id = variant.search;
      localStorage.setItem('mjobs-profile', profile.id);
      const pending = otherIntent({ request_id: 'seeded-scope-request' });
      const original = JSON.stringify(pending);
      localStorage.setItem(collectionStorageKey(pending), original);
      seededOperationRequest = { profile_id: variant.owner, search_profile_id: variant.search,
        request_id: pending.request_id };
      listed = 'original';
      await openCollection(); await collectionSurface(surface);
      expect(container.textContent).not.toContain('Saved collection status is unavailable.');
      expect(collectionButton().disabled).toBe(true);
      expect(localStorage.getItem(collectionStorageKey(pending))).toBe(original);
      expect(posts).toEqual([]);
      await click(getByRole(container, 'button', { name: 'Reconcile collection' }));
      expect(posts).toEqual([]);
      expect(reads.some(path => {
        const url = new URL(path, 'http://localhost');
        return url.pathname === '/operations' && url.searchParams.get('profile_id') === variant.owner;
      })).toBe(true);
      expect(reads).toContain('/operations/operation-a');
      expect(loadCollectionIntents(localStorage)).toEqual([]);
      expect(container.textContent).toContain('Collection completed successfully.');
      expect(unexpectedWrites).toEqual([]);
    });
  }
});
