// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActivityLedger, type ActivityLedgerProps } from './activity-ledger';
import { createSearchHistoryClient } from './search-history-client';

const baseProps: ActivityLedgerProps = {
  profileId: 'profile-1',
  profileLabel: 'Morgan Example',
  ready: { checks: { configuration: true, database: true } },
  busy: false,
  terminalStates: new Set(['COMPLETED', 'FAILED', 'CANCELLED', 'DEAD_LETTERED', 'DISCARDED']),
  ops: [],
  deadLetters: [],
  deadLetterCount: 0,
  auditEvents: [],
  auditHistoryLoading: false,
  companyDiscoveryActivity: [],
  companyDiscoveryActivityLoading: false,
  companyDiscoveryActivityError: false,
  companyDiscoveryQueueItems: [],
  companyDiscoveryQueueCounts: { total: 0, queued: 0, running: 0, succeeded: 0, needs_review: 0, cancelled: 0, unknown: 0 },
  companyDiscoveryQueueLoading: false,
  companyDiscoveryQueueError: false,
  searchHistoryLoad: vi.fn(),
  searchProfiles: [],
  onReviewSavedSearchJobs: vi.fn(),
  onRefreshAll: vi.fn(),
  onRetryCompanyDiscoveryActivity: vi.fn(),
  onRefreshCompanyDiscoveryQueue: vi.fn(),
  onRetryDeadLetter: vi.fn(),
  onDiscardDeadLetter: vi.fn(),
  onCancelOperation: vi.fn(),
  formatStamp: value => value ?? '—',
  operationProgressSlot: <section aria-label="Saved operation progress"><h2>Background operations</h2></section>,
  workerHealthSlot: <section aria-label="Worker health"><h2>Worker health</h2></section>,
  retentionSlot: <section aria-label="Retention"><h2>Transient data retention</h2></section>,
};

const foreignApiRecord = {
  id: 'foreign-run',
  profile_id: 'profile-2',
  source: 'Foreign Board',
  query: 'Foreign Profile Secret Query',
  filters: { private: true },
  started_at: '2026-10-08T15:00:00Z',
  finished_at: '2026-10-08T15:00:04Z',
  results: 9,
  new_jobs: 4,
  duplicates: 5,
  errors: [] as string[],
  status: 'COMPLETED',
};

const currentProfileTwoRecord = {
  ...foreignApiRecord,
  id: 'current-run',
  source: 'Current Board',
  query: 'Current Profile Two Run',
};

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

function observeRenderedText(element: HTMLElement) {
  const snapshots: string[] = [];
  const record = () => snapshots.push(element.textContent ?? '');
  const observer = new MutationObserver(record);
  observer.observe(element, { childList: true, subtree: true, characterData: true });
  return {
    snapshot() {
      record();
      observer.disconnect();
      return snapshots;
    },
  };
}

async function flushAsyncUi() {
  await act(async () => {
    await new Promise(resolve => setTimeout(resolve, 0));
  });
}

let container: HTMLDivElement;
let root: Root | null;

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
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

describe('ActivityLedger search history caller isolation', () => {
  it.each([
    [
      'foreign-profile envelope',
      {
        profile_id: 'profile-2',
        items: [foreignApiRecord],
        next_cursor: null,
      },
      'Foreign Profile Secret Query',
    ],
    [
      'foreign-profile row in a matching profile envelope',
      {
        profile_id: 'profile-1',
        items: [{ ...foreignApiRecord, id: 'foreign-row-run', query: 'Foreign Row Secret Query' }],
        next_cursor: null,
      },
      'Foreign Row Secret Query',
    ],
  ] as const)(
    'never renders a wrong-profile API response (%s) through the normal ActivityLedger wiring',
    async (_case, body, secretQuery) => {
      const fetchImpl = vi.fn<typeof fetch>().mockResolvedValue(jsonResponse(body));
      const client = createSearchHistoryClient({ fetchImpl });
      const rendered = observeRenderedText(container);

      await act(async () => {
        root!.render(
          <ActivityLedger
            {...baseProps}
            profileId="profile-1"
            searchHistoryLoad={client.loadHistory}
          />,
        );
      });
      await flushAsyncUi();
      const snapshots = rendered.snapshot();

      expect(fetchImpl).toHaveBeenCalledTimes(1);
      expect(fetchImpl.mock.calls[0][0]).toBe('/profiles/profile-1/search-history?limit=50');
      expect(fetchImpl.mock.calls[0][1]).toMatchObject({ method: 'GET' });
      expect(snapshots.join('\n')).not.toContain(secretQuery);
      expect(snapshots.join('\n')).not.toContain('Foreign Board');
      expect(container.textContent).not.toContain(secretQuery);
      expect(container.textContent).not.toContain('Foreign Board');
      expect(container.querySelector('table')).toBeNull();
      expect(container.querySelector('tbody tr')).toBeNull();
      expect(container.querySelector('[role="alert"]')?.textContent).toContain('Search history unavailable');
      expect(container.innerHTML).toContain('Profile: <code>profile-1</code>');
    },
  );

  it('ignores a late failed response so it cannot overwrite the current profile state', async () => {
    const profileOneFetch = deferred<Response>();
    const profileTwoFetch = deferred<Response>();
    const fetchImpl = vi.fn<typeof fetch>((input) => {
      const url = String(input);
      if (url.startsWith('/profiles/profile-1/search-history?')) return profileOneFetch.promise;
      if (url.startsWith('/profiles/profile-2/search-history?')) return profileTwoFetch.promise;
      return Promise.reject(new Error(`Unexpected request: ${url}`));
    });
    const client = createSearchHistoryClient({ fetchImpl });

    await act(async () => {
      root!.render(
        <ActivityLedger
          {...baseProps}
          profileId="profile-1"
          searchHistoryLoad={client.loadHistory}
        />,
      );
    });
    expect(fetchImpl).toHaveBeenCalledTimes(1);
    expect(fetchImpl.mock.calls[0][0]).toBe('/profiles/profile-1/search-history?limit=50');
    expect(container.textContent).toContain('Loading search history');

    await act(async () => {
      root!.render(
        <ActivityLedger
          {...baseProps}
          profileId="profile-2"
          searchHistoryLoad={client.loadHistory}
        />,
      );
    });
    expect(fetchImpl).toHaveBeenCalledTimes(2);
    expect(fetchImpl.mock.calls[1][0]).toBe('/profiles/profile-2/search-history?limit=50');
    expect(container.textContent).toContain('Profile: profile-2');
    expect(container.textContent).toContain('Loading search history');

    await act(async () => {
      profileTwoFetch.resolve(jsonResponse({
        profile_id: 'profile-2',
        items: [currentProfileTwoRecord],
        next_cursor: null,
      }));
    });
    await flushAsyncUi();
    expect(container.textContent).toContain('Current Profile Two Run');
    expect(container.querySelectorAll('tbody tr')).toHaveLength(1);
    expect(container.querySelector('[role="alert"]')).toBeNull();

    await act(async () => {
      profileOneFetch.reject(new Error('late network failure for profile-1'));
    });
    await flushAsyncUi();

    expect(container.textContent).toContain('Current Profile Two Run');
    expect(container.textContent).not.toContain('Search history unavailable');
    expect(container.querySelector('[role="alert"]')).toBeNull();
    expect(container.querySelectorAll('tbody tr')).toHaveLength(1);
    expect(container.innerHTML).toContain('Profile: <code>profile-2</code>');
  });
});
