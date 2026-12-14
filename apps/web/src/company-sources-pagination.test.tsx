// @vitest-environment jsdom
import React, { act, type ReactElement, type ReactNode } from 'react';
import type { Root } from 'react-dom/client';
import { fireEvent, getByRole, queryByRole } from '@testing-library/dom';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { webcrypto } from 'node:crypto';
import { TextEncoder } from 'node:util';

const entrypoint = vi.hoisted(() => ({ element: undefined as ReactElement<{ children: ReactNode }> | undefined }));
vi.mock('react-dom/client', async original => ({
  ...await original<typeof import('react-dom/client')>(),
  createRoot: () => ({ render(element: ReactElement<{ children: ReactNode }>) { entrypoint.element = element; } }),
}));

const profileA = {
  id: 'profile-a', name: 'Profile A', email: 'a@example.invalid',
  version: 'a'.repeat(64), facts: [], answers: [], contact: {}, preferences: {},
};
const profileB = {
  id: 'profile-b', name: 'Profile B', email: 'b@example.invalid',
  version: 'b'.repeat(64), facts: [], answers: [], contact: {}, preferences: {},
};

function makeSource(id: string, companyName: string, profileId: string, pinned = false, monitoring: Record<string, unknown> | null = null) {
  return {
    id, company_id: `${id}-company`, profile_id: profileId, profile_company_associated: true,
    company_name: companyName, official_domain: null, career_url: `https://${id}.example/jobs`,
    provider: 'rss', tenant: id, collection_strategy: 'RSS', confidence: 0.9,
    priority: pinned ? 'USER_PINNED' : 'NORMAL', enabled: true, origin: 'USER_WATCHED',
    discovered_automatically: true, status: 'ENABLED', jobs_found: 2, relevant_jobs: 1,
    applications: 0, last_checked: null, next_check: null, monitoring,
    provenance: { events: [], tenant_evidence: [], source_linked_history_available: false },
  };
}

let container: HTMLDivElement;
let root: Root;
let originalScrollIntoView: typeof HTMLElement.prototype.scrollIntoView | undefined;
let activeFetch: typeof fetch = async () => { throw new Error('Test transport is not configured.'); };
const dispatchFetch: typeof fetch = (input, init) => activeFetch(input, init);

beforeAll(async () => {
  vi.stubGlobal('fetch', dispatchFetch);
  vi.stubGlobal('matchMedia', vi.fn(() => ({ matches: false, addEventListener() {}, removeEventListener() {} })));
  await import('./main');
}, 30_000);

beforeEach(async () => {
  vi.useFakeTimers();
  vi.stubGlobal('fetch', dispatchFetch);
  vi.stubGlobal('crypto', webcrypto);
  vi.stubGlobal('TextEncoder', TextEncoder);
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('matchMedia', vi.fn(() => ({ matches: false, addEventListener() {}, removeEventListener() {} })));
  originalScrollIntoView = HTMLElement.prototype.scrollIntoView;
  Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', { configurable: true, writable: true, value: vi.fn() });
  localStorage.clear();
  container = document.createElement('div');
  document.body.append(container);
  const actual = await vi.importActual<typeof import('react-dom/client')>('react-dom/client');
  root = actual.createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  if (originalScrollIntoView === undefined) {
    delete (HTMLElement.prototype as { scrollIntoView?: unknown }).scrollIntoView;
  } else {
    Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', {
      configurable: true, writable: true, value: originalScrollIntoView,
    });
  }
  vi.clearAllTimers();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function deferredResponse() {
  let resolve!: (response: Response) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<Response>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

function baseBodies(profile: typeof profileA) {
  return {
    '/profiles': { profiles: [profileA, profileB] },
    '/applications': { applications: [], pending_count: 0 },
    '/sources': { sources: [] },
    '/operations': { operations: [] },
    '/search-profiles': { search_profiles: [] },
    '/company-discovery/requests': { requests: [] },
    '/source-candidates': { candidates: [] },
    '/settings': { external_submission_enabled: false, submission_limits: { hourly: 5, daily: 20, company: 2 } },
    '/readiness': { status: 'ready', checks: { api: true } },
    [`/profiles/${profile.id}`]: profile,
    [`/profiles/${profile.id}/resumes`]: { resumes: [] },
    [`/profiles/${profile.id}/ai-task-settings`]: { tasks: {}, fallback_capabilities: {} },
  } as Record<string, unknown>;
}

describe('mounted company sources pagination', () => {
  it('navigates Next/Previous with replacement, retries failed page, and preserves active-page actions', async () => {
    const page1 = [makeSource('src-1', 'Acme', profileA.id), makeSource('src-2', 'Beta', profileA.id)];
    const page2 = [makeSource('src-3', 'Gamma', profileA.id, false)];
    const page2Pinned = [makeSource('src-3', 'Gamma', profileA.id, true)];
    let failPage2Once = true;
    let pinnedPage2 = false;
    const requests: string[] = [];

    activeFetch = vi.fn<typeof fetch>(async (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), 'http://localhost');
      requests.push(`${init?.method || 'GET'} ${url.pathname}${url.search}`);
      if (url.pathname === '/company-sources/src-3/pin' && init?.method === 'PUT') {
        pinnedPage2 = true;
        return Response.json({ id: 'src-3', priority: 'USER_PINNED' });
      }
      if (url.pathname === '/company-sources/view') {
        expect(url.searchParams.get('limit')).toBe('40');
        const cursor = url.searchParams.get('cursor');
        if (!cursor) {
          return Response.json({
            company_sources: page1, total_count: 3, limit: 40, next_cursor: 'cursor-page-2', has_more: true,
          });
        }
        if (cursor === 'cursor-page-2') {
          if (failPage2Once) {
            failPage2Once = false;
            return Response.json({ detail: 'Transient page error' }, { status: 500 });
          }
          return Response.json({
            company_sources: pinnedPage2 ? page2Pinned : page2,
            total_count: 3, limit: 40, next_cursor: null, has_more: false,
          });
        }
      }
      const bodies = baseBodies(profileA);
      return Object.hasOwn(bodies, url.pathname)
        ? Response.json(bodies[url.pathname])
        : Response.json({ detail: 'Not found' }, { status: 404 });
    });

    localStorage.setItem('mjobs-profile', profileA.id);
    await act(async () => root.render(entrypoint.element!.props.children));
    await act(async () => fireEvent.click(getByRole(getByRole(container, 'navigation', { name: 'Main navigation' }), 'button', { name: /^Sources/ })));

    const region = getByRole(container, 'region', { name: 'Companies / Sources' });
    expect(region.textContent).toContain('3 enrolled');
    expect(region.textContent).toContain('Page 1 · showing 2 of 3 sources');
    expect(region.textContent).toContain('Acme');
    expect(region.textContent).not.toContain('Gamma');

    // Failed page 2 keeps page 1 rows and offers retry.
    await act(async () => fireEvent.click(getByRole(region, 'button', { name: 'Next' })));
    expect(region.textContent).toContain('Could not load company sources page');
    expect(region.textContent).toContain('Acme');
    expect(region.textContent).not.toContain('Gamma');

    await act(async () => fireEvent.click(getByRole(region, 'button', { name: 'Retry next page' })));
    expect(region.textContent).toContain('Page 2 · showing 1 of 3 sources');
    expect(region.textContent).toContain('Gamma');
    expect(region.textContent).not.toContain('Acme');

    // Active-page row action on page 2 refreshes page 2 with its cursor.
    await act(async () => fireEvent.click(getByRole(region, 'button', { name: 'Pin Gamma source' })));
    expect(region.textContent).toContain('Unpin');
    expect(region.textContent).toContain('Page 2 · showing 1 of 3 sources');

    await act(async () => fireEvent.click(getByRole(region, 'button', { name: 'Previous' })));
    expect(region.textContent).toContain('Page 1 · showing 2 of 3 sources');
    expect(region.textContent).toContain('Acme');
    expect(region.textContent).not.toContain('Gamma');
    expect(queryByRole(region, 'button', { name: 'Previous' })).toBeNull();
  });

  it('disables row toggles while loading and drops stale page responses after profile switch', async () => {
    const page1A = [makeSource('src-a1', 'Acme A', profileA.id)];
    const page1B = [makeSource('src-b1', 'Beta B', profileB.id)];
    const pendingPage2 = deferredResponse();
    let currentProfile = profileA;

    activeFetch = vi.fn<typeof fetch>(async input => {
      const url = new URL(input instanceof Request ? input.url : String(input), 'http://localhost');
      if (url.pathname === '/company-sources/view') {
        const pid = url.searchParams.get('profile_id');
        const cursor = url.searchParams.get('cursor');
        if (pid === profileA.id && cursor === 'cursor-a-2') {
          return pendingPage2.promise;
        }
        if (pid === profileA.id) {
          return Response.json({
            company_sources: page1A, total_count: 2, limit: 40, next_cursor: 'cursor-a-2', has_more: true,
          });
        }
        return Response.json({
          company_sources: page1B, total_count: 1, limit: 40, next_cursor: null, has_more: false,
        });
      }
      const bodies = baseBodies(currentProfile);
      return Object.hasOwn(bodies, url.pathname)
        ? Response.json(bodies[url.pathname])
        : Response.json({ detail: 'Not found' }, { status: 404 });
    });

    localStorage.setItem('mjobs-profile', profileA.id);
    await act(async () => root.render(entrypoint.element!.props.children));
    await act(async () => fireEvent.click(getByRole(getByRole(container, 'navigation', { name: 'Main navigation' }), 'button', { name: /^Sources/ })));

    const region = getByRole(container, 'region', { name: 'Companies / Sources' });
    await act(async () => { fireEvent.click(getByRole(region, 'button', { name: 'Next' })); });
    expect((getByRole(region, 'button', { name: 'Pin Acme A source' }) as HTMLButtonElement).disabled).toBe(true);

    // Switch profile while page 2 for profile A is still pending.
    currentProfile = profileB;
    const select = getByRole(container, 'combobox', { name: 'Active profile', exact: true });
    await act(async () => { fireEvent.change(select, { target: { value: profileB.id } }); });
    expect(region.textContent).toContain('Beta B');

    // Resolve stale page 2 for profile A; must not overwrite profile B.
    await act(async () => {
      pendingPage2.resolve(Response.json({
        company_sources: [makeSource('src-a2', 'Stale Acme A2', profileA.id)],
        total_count: 2, limit: 40, next_cursor: null, has_more: false,
      }));
    });
    expect(region.textContent).toContain('Beta B');
    expect(region.textContent).not.toContain('Stale Acme A2');
  });

  it('releases a superseded page load when a mounted Automation refresh completes', async () => {
    const monitoring = {
      enabled: true, revision: 1, poll_interval: 900, status: 'HEALTHY', next_due: null,
      failure_count: 0, last_attempt: null,
    };
    const page1 = [makeSource('src-1', 'Acme', profileA.id, false, monitoring)];
    const refreshedPage1 = [makeSource('src-1', 'Refreshed Acme', profileA.id, false, monitoring)];
    const page2 = deferredResponse();
    let refreshReadback = false;

    activeFetch = vi.fn<typeof fetch>(async input => {
      const url = new URL(input instanceof Request ? input.url : String(input), 'http://localhost');
      if (url.pathname === '/company-sources/view') {
        if (url.searchParams.get('cursor') === 'cursor-page-2') return page2.promise;
        return Response.json({
          company_sources: refreshReadback ? refreshedPage1 : page1,
          total_count: 2, limit: 40, next_cursor: 'cursor-page-2', has_more: true,
        });
      }
      const bodies = baseBodies(profileA);
      return Object.hasOwn(bodies, url.pathname)
        ? Response.json(bodies[url.pathname])
        : Response.json({ detail: 'Not found' }, { status: 404 });
    });

    localStorage.setItem('mjobs-profile', profileA.id);
    await act(async () => root.render(entrypoint.element!.props.children));
    const nav = getByRole(container, 'navigation', { name: 'Main navigation' });
    await act(async () => fireEvent.click(getByRole(nav, 'button', { name: /^Automation/ })));

    const schedule = getByRole(container, 'region', { name: 'Company discovery schedule' });
    const pagination = getByRole(schedule, 'region', { name: 'Company schedule pagination' });
    await act(async () => fireEvent.click(getByRole(pagination, 'button', { name: 'Next' })));
    expect((getByRole(pagination, 'button', { name: 'Loading…' }) as HTMLButtonElement).disabled).toBe(true);

    // A fresh mounted read supersedes the held page request. Its response must
    // become visible and release the page-navigation lock immediately.
    refreshReadback = true;
    await act(async () => fireEvent.click(getByRole(container, 'button', { name: 'Refresh automation status' })));
    expect(schedule.textContent).toContain('Refreshed Acme');
    expect((getByRole(pagination, 'button', { name: 'Next' }) as HTMLButtonElement).disabled).toBe(false);

    // The older page response must remain stale even after its finally block.
    await act(async () => {
      page2.resolve(Response.json({
        company_sources: [makeSource('src-2', 'Stale Gamma', profileA.id, false, monitoring)],
        total_count: 2, limit: 40, next_cursor: null, has_more: false,
      }));
    });
    expect(schedule.textContent).toContain('Refreshed Acme');
    expect(schedule.textContent).not.toContain('Stale Gamma');
    expect((getByRole(pagination, 'button', { name: 'Next' }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('scopes SourceHealthDashboard and Automation company schedules to the active page and shares page navigation', async () => {
    const page1 = [makeSource('src-1', 'Acme', profileA.id), makeSource('src-2', 'Beta', profileA.id)];
    const page2 = [makeSource('src-3', 'Gamma', profileA.id, false, {
      enabled: true, revision: 1, poll_interval: 900, status: 'HEALTHY', next_due: null,
      failure_count: 0, last_attempt: null,
    })];
    const sourceViewRequests: string[] = [];

    activeFetch = vi.fn<typeof fetch>(async input => {
      const url = new URL(input instanceof Request ? input.url : String(input), 'http://localhost');
      if (url.pathname === '/company-sources/view') {
        sourceViewRequests.push(url.search);
        const cursor = url.searchParams.get('cursor');
        if (!cursor) {
          return Response.json({
            company_sources: page1, total_count: 3, limit: 40, next_cursor: 'cursor-page-2', has_more: true,
          });
        }
        return Response.json({
          company_sources: page2, total_count: 3, limit: 40, next_cursor: null, has_more: false,
        });
      }
      const bodies = baseBodies(profileA);
      return Object.hasOwn(bodies, url.pathname)
        ? Response.json(bodies[url.pathname])
        : Response.json({ detail: 'Not found' }, { status: 404 });
    });

    localStorage.setItem('mjobs-profile', profileA.id);
    await act(async () => root.render(entrypoint.element!.props.children));

    const nav = getByRole(container, 'navigation', { name: 'Main navigation' });
    await act(async () => fireEvent.click(getByRole(nav, 'button', { name: /^Sources/ })));

    const dashboard = getByRole(container, 'region', { name: 'Source health dashboard' });
    expect(dashboard.textContent).toContain('Company source tables show Page 1 (2 of 3 total enrolled).');
    const dashboardPagination = getByRole(dashboard, 'region', { name: 'Source health company pagination' });
    expect(dashboardPagination.textContent).toContain('Page 1 · showing 2 of 3 sources');

    // Navigating via SourceHealthDashboard advances both the dashboard and CompanySources using the same page state.
    await act(async () => fireEvent.click(getByRole(dashboardPagination, 'button', { name: 'Next' })));
    expect(dashboard.textContent).toContain('Company source tables show Page 2 (1 of 3 total enrolled).');
    expect(dashboard.textContent).toContain('Gamma');
    expect(getByRole(container, 'region', { name: 'Companies / Sources' }).textContent).toContain('Gamma');
    expect(sourceViewRequests).toHaveLength(2);

    // Return to Page 1, then switch to Automation and verify Company discovery schedule scope & pagination.
    await act(async () => fireEvent.click(getByRole(dashboardPagination, 'button', { name: 'Previous' })));
    await act(async () => fireEvent.click(getByRole(nav, 'button', { name: /^Automation/ })));

    const scheduleSection = getByRole(container, 'region', { name: 'Company discovery schedule' });
    expect(scheduleSection.textContent).toContain('Showing schedules from Page 1 (2 of 3 total enrolled company sources).');
    expect(scheduleSection.textContent).toContain('No company discovery schedules are configured on this page (3 total enrolled company sources).');
    const schedulePagination = getByRole(scheduleSection, 'region', { name: 'Company schedule pagination' });
    await act(async () => fireEvent.click(getByRole(schedulePagination, 'button', { name: 'Next' })));
    expect(scheduleSection.textContent).toContain('Showing schedules from Page 2 (1 of 3 total enrolled company sources).');
    expect(scheduleSection.textContent).toContain('Gamma');
    expect(scheduleSection.textContent).toContain('Every 15 minutes');
  });
});
