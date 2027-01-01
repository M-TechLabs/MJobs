// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import {fireEvent, getByRole, queryByRole} from '@testing-library/dom';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';

const apiMock = vi.hoisted(() => vi.fn());
vi.mock('./api', () => ({api: apiMock}));
import {CompanySources} from './company-sources';
import {GeneratedCompanyContextPanel} from './company-generated-context';

const mountedVersion = 'a'.repeat(64);
const refreshedVersion = 'b'.repeat(64);
const sourceUrl = 'https://careers.example/jobs';
const snapshot = {
  schema_version: 1,
  source_url: 'https://careers.example/about',
  final_url: 'https://careers.example/about',
  status_code: 200,
  content_type: 'text/html; charset=utf-8',
  response_sha256: '1'.repeat(64),
  fetched_at: '2026-12-16T00:00:00Z',
  text_length: 37,
  text_excerpt: 'Synthetic first-party source evidence.',
};
const revisionOne = {
  id: 'generated-1', company_id: 'company-1', company_source_id: 'source-1',
  profile_id: 'profile-1', profile_version: mountedVersion, revision: 1,
  request_id: 'request-one',
  content: JSON.stringify({
    company_name: 'Synthetic Employer', industry: 'Infrastructure',
    summary: 'Earlier approved generated summary.',
    key_signals: ['Regional operations'],
  }),
  content_origin: 'GENERATED' as const, content_status: 'SOURCE_GROUNDED' as const,
  content_sha256: '2'.repeat(64),
  source_url: 'https://careers.example/about', source_host: 'careers.example',
  verified_domain: 'careers.example',
  source_identity_method: 'VERIFIED_EXISTING_DOMAIN',
  identity_status: 'VERIFIED' as const, source_snapshot: snapshot,
  source_snapshot_sha256: '3'.repeat(64),
  approved_fact_ids: ['python'], approved_facts_sha256: '4'.repeat(64),
  review_state: 'APPROVED' as const, reviewed_at: '2026-12-16T01:00:00Z',
  created_at: '2026-12-16T00:00:00Z', profile_current: true,
  content_integrity: 'VALID' as const, source_snapshot_integrity: 'VALID' as const,
  source_support: 'SUPPORTED' as const, company_name_bound: true,
  user_reviewed: true, user_approved: true,
};
const revisionTwoPending = {
  ...revisionOne, id: 'generated-2', revision: 2, request_id: 'request-two',
  profile_version: refreshedVersion,
  content: JSON.stringify({
    company_name: 'Synthetic Employer', industry: 'Infrastructure',
    summary: 'New pending generated summary.',
    key_signals: ['Regional expansion'],
  }),
  content_sha256: '5'.repeat(64), review_state: 'PENDING' as const,
  reviewed_at: null, user_reviewed: false, user_approved: false,
};
const revisionTwoApproved = {
  ...revisionTwoPending, review_state: 'APPROVED' as const,
  reviewed_at: '2026-12-16T02:00:00Z', user_reviewed: true, user_approved: true,
};
const currentManual = {
  id: 'manual-2', version: 2, content: 'Current manual company context.',
  content_origin: 'USER_PROVIDED' as const, content_status: 'UNVERIFIED' as const,
  source_url: 'https://careers.example/about', identity_status: 'VERIFIED' as const,
  content_sha256: '6'.repeat(64), user_reviewed: true, user_approved: true,
};
const earlierManual = {
  ...currentManual, id: 'manual-1', version: 1,
  content: 'Earlier manual company context.',
};
const source = {
  id: 'source-1', company_id: 'company-1', profile_id: 'profile-1',
  profile_company_associated: true, company_name: 'Synthetic Employer',
  official_domain: 'careers.example', career_url: sourceUrl,
  provider: 'rss', tenant: 'synthetic', collection_strategy: 'RSS',
  confidence: 1, priority: 'NORMAL', enabled: true, origin: 'USER_WATCHED',
  discovered_automatically: false, status: 'ENABLED', jobs_found: 0,
  relevant_jobs: 0, applications: 0, last_checked: null, next_check: null,
  provenance: {events: [], tenant_evidence: [], source_linked_history_available: false},
  company_contexts: [currentManual, earlierManual],
};

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('crypto', {randomUUID: vi.fn(() => 'refresh-request-1')});
  apiMock.mockReset();
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

async function flush() {
  await act(async () => {
    await new Promise(resolve => setTimeout(resolve, 0));
  });
}

function listResponse(profileId: string, sourceId: string, version: string, revisions: unknown[]) {
  return {
    profile_id: profileId, company_source_id: sourceId,
    profile_version: version, revisions,
  };
}

function mountCompanySources(row = source, selectedProfileId = 'profile-1') {
  return act(async () => root.render(<CompanySources
    rows={[row]} busy={false} profileSelected
    selectedProfileId={selectedProfileId} onSet={async () => {}}/>));
}

function renderPanel(profileId = 'profile-1', row = source) {
  return act(async () => root.render(<GeneratedCompanyContextPanel
    profileId={profileId} source={{
      id: row.id, company_name: row.company_name,
      career_url: row.career_url, enabled: row.enabled,
    }}/>));
}

function button(label: string) {
  return getByRole(container, 'button', {name: label});
}

function apiError(code: string) {
  return Object.assign(new Error('Request rejected (409).'), {code, status: 409});
}

describe('generated company context Company Sources panel', () => {
  it.each([
    ['missing approval', {user_approved: undefined}],
    ['denied approval', {user_approved: false}],
    ['stale profile', {profile_current: false}],
    ['contradictory profile version', {profile_version: refreshedVersion}],
    ['content mismatch', {content_integrity: 'MISMATCH'}],
    ['snapshot mismatch', {source_snapshot_integrity: 'MISMATCH'}],
    ['unverified identity', {identity_status: 'UNVERIFIED'}],
    ['unsupported source', {source_support: 'UNSUPPORTED'}],
    ['unbound company', {company_name_bound: false}],
    ['missing integrity', {content_integrity: undefined}],
  ])('does not claim active approval on %s readback', async (_description, change) => {
    apiMock.mockImplementation(async (path: string) => {
      if (path === '/profiles/profile-1') return {id: 'profile-1', version: mountedVersion};
      if (path === `/profiles/profile-1/company-sources/source-1/generated-contexts?profile_version=${mountedVersion}`) {
        return listResponse('profile-1', 'source-1', mountedVersion, [{...revisionOne, ...change}]);
      }
      throw new Error(`Unexpected request ${path}`);
    });
    await renderPanel();
    await flush();
    const row = container.querySelector('[data-generated-revision="1"]')!;
    expect(row.querySelector('.status-chip-degraded')?.textContent).toBe('Prior approval inactive');
    expect(row.textContent).not.toContain('Reviewed and approved.');
    expect(apiMock.mock.calls.every(([, init]) => init?.method !== 'POST')).toBe(true);
  });

  it.each([
    ['missing content integrity', {content_integrity: undefined}],
    ['missing snapshot integrity', {source_snapshot_integrity: undefined}],
    ['missing source support', {source_support: undefined}],
    ['missing company binding', {company_name_bound: undefined}],
    ['missing profile currency', {profile_current: undefined}],
    ['contradictory profile version', {profile_version: refreshedVersion}],
  ])('disables approval for a pending revision with %s readback', async (_description, change) => {
    apiMock.mockImplementation(async (path: string) => {
      if (path === '/profiles/profile-1') return {id: 'profile-1', version: mountedVersion};
      if (path === `/profiles/profile-1/company-sources/source-1/generated-contexts?profile_version=${mountedVersion}`) {
        return listResponse('profile-1', 'source-1', mountedVersion, [
          {...revisionTwoPending, profile_version: mountedVersion, ...change},
        ]);
      }
      throw new Error(`Unexpected request ${path}`);
    });
    await renderPanel();
    await flush();
    const pendingRow = container.querySelector(
      '[data-generated-revision="2"]') as HTMLElement;
    const checkbox = getByRole(pendingRow, 'checkbox') as HTMLInputElement;
    if (!checkbox.disabled) {
      await act(async () => { fireEvent.click(checkbox); });
    }
    expect((getByRole(pendingRow, 'button', {
      name: 'Approve generated context',
    }) as HTMLButtonElement).disabled).toBe(true);
    expect(container.textContent).not.toContain('Reviewed and approved.');
    expect(apiMock.mock.calls.every(([, init]) => init?.method !== 'POST')).toBe(true);
  });

  it.each([
    ['missing content integrity', {content_integrity: undefined}],
    ['missing snapshot integrity', {source_snapshot_integrity: undefined}],
    ['missing source support', {source_support: undefined}],
    ['missing company binding', {company_name_bound: undefined}],
    ['missing profile currency', {profile_current: undefined}],
    ['contradictory profile version', {profile_version: refreshedVersion}],
  ])('disables restore for an older revision with %s readback', async (_description, change) => {
    apiMock.mockImplementation(async (path: string) => {
      if (path === '/profiles/profile-1') return {id: 'profile-1', version: mountedVersion};
      if (path === `/profiles/profile-1/company-sources/source-1/generated-contexts?profile_version=${mountedVersion}`) {
        return listResponse('profile-1', 'source-1', mountedVersion, [
          {...revisionTwoApproved, profile_version: mountedVersion},
          {...revisionOne, ...change},
        ]);
      }
      throw new Error(`Unexpected request ${path}`);
    });
    await renderPanel();
    await flush();
    const olderRow = container.querySelector(
      '[data-generated-revision="1"]') as HTMLElement;
    expect((getByRole(olderRow, 'button', {
      name: 'Restore revision 1 as new proposal',
    }) as HTMLButtonElement).disabled).toBe(true);
    expect(apiMock.mock.calls.every(([, init]) => init?.method !== 'POST')).toBe(true);
  });

  it('loads only scoped GET readback, shows evidence, and keeps manual history and notes', async () => {
    apiMock.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/profiles/profile-1/companies/company-1/tracking') {
        return {notes: [{id: 'note-1', text: 'Existing synthetic note.', sequence: 1, timestamp: '2026-12-16T00:00:00Z'}], history: []};
      }
      if (path === '/profiles/profile-1') return {id: 'profile-1', version: mountedVersion};
      if (path === `/profiles/profile-1/company-sources/source-1/generated-contexts?profile_version=${mountedVersion}`) {
        return listResponse('profile-1', 'source-1', mountedVersion, [revisionOne]);
      }
      throw new Error(`Unexpected request ${init?.method || 'GET'} ${path}`);
    });

    await mountCompanySources();
    await flush();

    expect(container.textContent).toContain('Generated company context');
    expect(container.textContent).toContain(`Active profile version: ${mountedVersion}`);
    expect(container.textContent).toContain('Generated revision 1');
    expect(container.querySelector('[data-generated-revision="1"] .status-chip-current')?.textContent)
      .toBe('APPROVED');
    expect(container.textContent).toContain('Earlier approved generated summary.');
    expect(container.textContent).toContain('Synthetic Employer');
    expect(container.textContent).toContain('Infrastructure');
    expect(container.textContent).toContain('Regional operations');
    expect(container.textContent).toContain('GENERATED');
    expect(container.textContent).toContain('CONTENT SOURCE_GROUNDED');
    expect(container.textContent).toContain('SOURCE IDENTITY VERIFIED');
    expect(container.textContent).toContain('https://careers.example/about');
    expect(container.textContent).toContain('Verified domain: careers.example');
    expect(container.textContent).toContain('Method: VERIFIED_EXISTING_DOMAIN');
    expect(container.textContent).toContain(`Source snapshot SHA256: ${revisionOne.source_snapshot_sha256}`);
    expect(container.textContent).toContain(`Response SHA256: ${snapshot.response_sha256}`);
    expect(container.textContent).toContain(`Content SHA256: ${revisionOne.content_sha256}`);
    expect(container.textContent).toContain('Approved profile facts: python');
    expect(container.textContent).toContain('Synthetic first-party source evidence.');
    expect(container.textContent).toContain('Current manual company context.');
    expect(container.textContent).toContain('Existing synthetic note.');
    expect(getByRole(container, 'button', {name: 'Restore version 1 as new version'})).toBeTruthy();
    expect(getByRole(container, 'button', {name: 'Save user-provided context'})).toBeTruthy();

    expect(apiMock.mock.calls.every(([, init]) => init?.method !== 'POST')).toBe(true);
    expect(apiMock).toHaveBeenCalledWith('/profiles/profile-1');
    expect(apiMock).toHaveBeenCalledWith(
      `/profiles/profile-1/company-sources/source-1/generated-contexts?profile_version=${mountedVersion}`,
    );
  });

  it('refreshes only explicitly with the current profile version and revision, preserves approved content on failure, and reviews explicitly', async () => {
    let currentVersion = mountedVersion;
    let revisions: unknown[] = [revisionOne];
    let refreshCalls = 0;
    const refreshBodies: Record<string, unknown>[] = [];
    const reviewBodies: Record<string, unknown>[] = [];
    apiMock.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/profiles/profile-1/companies/company-1/tracking') {
        return {notes: [], history: []};
      }
      if (path === '/profiles/profile-1') return {id: 'profile-1', version: currentVersion};
      if (path === `/profiles/profile-1/company-sources/source-1/generated-contexts?profile_version=${currentVersion}`) {
        return listResponse('profile-1', 'source-1', currentVersion, revisions);
      }
      if (path === '/profiles/profile-1/company-sources/source-1/generated-contexts/refresh'
          && init?.method === 'POST') {
        refreshCalls += 1;
        const body = JSON.parse(String(init.body)) as Record<string, unknown>;
        refreshBodies.push(body);
        expect(body.expected_profile_version).toBe(currentVersion);
        expect(body.expected_revision).toBe(1);
        expect(body.source_url).toBe(sourceUrl);
        if (refreshCalls === 1) throw apiError('AI_PROVIDER_DISABLED');
        revisions = [revisionTwoPending, revisionOne];
        return revisionTwoPending;
      }
      if (path === '/profiles/profile-1/company-sources/source-1/generated-contexts/generated-2/review'
          && init?.method === 'POST') {
        const body = JSON.parse(String(init.body)) as Record<string, unknown>;
        reviewBodies.push(body);
        revisions = [revisionTwoApproved, revisionOne];
        return revisionTwoApproved;
      }
      throw new Error(`Unexpected request ${init?.method || 'GET'} ${path}`);
    });

    await mountCompanySources();
    await flush();
    expect(container.textContent).toContain('Earlier approved generated summary.');
    currentVersion = refreshedVersion;

    await act(async () => { fireEvent.click(button('Refresh generated context')); });
    await flush();

    expect(container.textContent).toContain('Company summarization is disabled for this profile.');
    expect(container.textContent).toContain('No source fetch or generated revision was performed.');
    expect(container.textContent).toContain('Earlier approved generated summary.');
    expect(container.textContent).not.toContain('New pending generated summary.');
    expect(refreshBodies).toHaveLength(1);
    expect(refreshBodies[0]).toMatchObject({
      expected_profile_version: refreshedVersion,
      expected_revision: 1,
      request_id: 'refresh-request-1',
      source_url: sourceUrl,
    });

    await act(async () => { fireEvent.click(button('Refresh generated context')); });
    await flush();
    expect(refreshBodies).toHaveLength(2);
    expect(refreshBodies[1].request_id).toBe(refreshBodies[0].request_id);
    expect(container.textContent).toContain('Generated revision 2');
    expect(container.textContent).toContain('PENDING REVIEW');
    expect(container.textContent).toContain('New pending generated summary.');
    expect(container.textContent).toContain('Earlier approved generated summary.');
    expect((getByRole(container, 'button', {name: 'Approve generated context'}) as HTMLButtonElement).disabled).toBe(true);

    const pendingRow = [...container.querySelectorAll('li')]
      .find(item => item.textContent?.includes('Generated revision 2'))!;
    const checkbox = getByRole(pendingRow, 'checkbox');
    await act(async () => { fireEvent.click(checkbox); });
    await act(async () => { fireEvent.click(getByRole(pendingRow, 'button', {name: 'Approve generated context'})); });
    await flush();
    expect(reviewBodies).toEqual([{
      profile_version: refreshedVersion,
      approved: true,
      content_sha256: revisionTwoPending.content_sha256,
    }]);
    expect(container.textContent).toContain('Reviewed and approved.');
    expect(container.textContent).toContain('New pending generated summary.');
    expect(container.textContent).toContain('Earlier approved generated summary.');
    expect(container.textContent).toContain('does not change the cover-letter approval fence');
  });

  it('restores an older generated revision as a new pending proposal with retry identity', async () => {
    const restoredPending = {
      ...revisionOne,
      id: 'generated-3',
      revision: 3,
      request_id: 'restore-request-1',
      profile_version: mountedVersion,
      review_state: 'PENDING' as const,
      reviewed_at: null,
      user_reviewed: false,
      user_approved: false,
    };
    let revisions: unknown[] = [revisionTwoApproved, revisionOne];
    let restoreCalls = 0;
    const restoreBodies: Record<string, unknown>[] = [];
    const refreshPaths: string[] = [];
    apiMock.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/profiles/profile-1') return {id: 'profile-1', version: mountedVersion};
      if (path === `/profiles/profile-1/company-sources/source-1/generated-contexts?profile_version=${mountedVersion}`) {
        return listResponse('profile-1', 'source-1', mountedVersion, revisions);
      }
      if (path === '/profiles/profile-1/company-sources/source-1/generated-contexts/generated-1/restore'
          && init?.method === 'POST') {
        restoreCalls += 1;
        restoreBodies.push(JSON.parse(String(init.body)) as Record<string, unknown>);
        if (restoreCalls === 1) throw apiError('COMPANY_CONTEXT_PROFILE_STALE');
        revisions = [restoredPending, revisionTwoApproved, revisionOne];
        return restoredPending;
      }
      if (path.endsWith('/refresh')) refreshPaths.push(path);
      throw new Error(`Unexpected request ${init?.method || 'GET'} ${path}`);
    });
    await renderPanel();
    await flush();

    const restoreButton = button('Restore revision 1 as new proposal') as HTMLButtonElement;
    expect(restoreButton.disabled).toBe(false);
    expect(queryByRole(container, 'button', {name: 'Restore revision 2 as new proposal'})).toBeNull();

    await act(async () => { fireEvent.click(restoreButton); });
    await flush();
    expect(getByRole(container, 'alert').textContent).toContain('The profile changed.');
    expect(container.textContent).not.toContain('Generated revision 3');
    expect(restoreBodies).toEqual([{
      expected_profile_version: mountedVersion,
      request_id: 'refresh-request-1',
    }]);

    await act(async () => { fireEvent.click(button('Restore revision 1 as new proposal')); });
    await flush();
    expect(restoreBodies).toHaveLength(2);
    expect(restoreBodies[1].request_id).toBe(restoreBodies[0].request_id);
    expect(container.textContent).toContain('Generated revision 3');
    expect(container.textContent).toContain('PENDING REVIEW');
    expect(container.textContent).toContain('Earlier approved generated summary.');
    expect(queryByRole(container, 'button', {name: 'Restore revision 3 as new proposal'})).toBeNull();
    expect(button('Restore revision 1 as new proposal')).toBeTruthy();
    const restoredRow = [...container.querySelectorAll('li')]
      .find(item => item.textContent?.includes('Generated revision 3'))!;
    expect((getByRole(restoredRow, 'checkbox') as HTMLInputElement).checked).toBe(false);
    expect(getByRole(restoredRow, 'button', {name: 'Approve generated context'})).toBeTruthy();
    expect(refreshPaths).toEqual([]);
  });

  it('disables restore for stale-profile or integrity-mismatched older revisions', async () => {
    const staleOlder = {
      ...revisionOne,
      id: 'generated-stale',
      profile_current: false,
      user_approved: false,
    };
    apiMock.mockImplementation(async (path: string) => {
      if (path === '/profiles/profile-1') return {id: 'profile-1', version: mountedVersion};
      if (path === `/profiles/profile-1/company-sources/source-1/generated-contexts?profile_version=${mountedVersion}`) {
        return listResponse('profile-1', 'source-1', mountedVersion, [revisionTwoApproved, staleOlder]);
      }
      throw new Error(`Unexpected request ${path}`);
    });
    await renderPanel();
    await flush();
    expect((button('Restore revision 1 as new proposal') as HTMLButtonElement).disabled).toBe(true);
    expect(container.querySelector('[data-generated-revision="1"] .status-chip-degraded')?.textContent)
      .toBe('Prior approval inactive');

    const tamperedOlder = {
      ...revisionOne,
      id: 'generated-tampered',
      content_integrity: 'MISMATCH' as const,
    };
    apiMock.mockImplementation(async (path: string) => {
      if (path === '/profiles/profile-1') return {id: 'profile-1', version: mountedVersion};
      if (path === `/profiles/profile-1/company-sources/source-1/generated-contexts?profile_version=${mountedVersion}`) {
        return listResponse('profile-1', 'source-1', mountedVersion, [revisionTwoApproved, tamperedOlder]);
      }
      throw new Error(`Unexpected request ${path}`);
    });
    await act(async () => { fireEvent.click(button('Reload generated context')); });
    await flush();
    expect((button('Restore revision 1 as new proposal') as HTMLButtonElement).disabled).toBe(true);
    expect(container.textContent).toContain('Integrity mismatch');
  });

  it('explains a restore refusal when the verified company name changes after readback', async () => {
    const basePath = '/profiles/profile-1/company-sources/source-1/generated-contexts';
    let revisions = [revisionTwoApproved, {...revisionOne, company_name_bound: true}];
    apiMock.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/profiles/profile-1') return {id: 'profile-1', version: mountedVersion};
      if (path === `${basePath}?profile_version=${mountedVersion}`) {
        return listResponse('profile-1', 'source-1', mountedVersion, revisions);
      }
      if (path === `${basePath}/generated-1/restore` && init?.method === 'POST') {
        revisions = [revisionTwoApproved, {...revisionOne, company_name_bound: false, user_approved: false}];
        throw apiError('COMPANY_CONTEXT_SUMMARY_INVALID');
      }
      throw new Error(`Unexpected request ${path}`);
    });
    await renderPanel();
    await flush();

    const restoreButton = button('Restore revision 1 as new proposal') as HTMLButtonElement;
    expect(restoreButton.disabled).toBe(false);
    await act(async () => { fireEvent.click(restoreButton); });
    await flush();
    expect(getByRole(container, 'alert').textContent)
      .toContain('The saved summary no longer matches the verified company name or a verified alias.');
    expect(container.textContent).toContain('Earlier approved generated summary.');
    expect(container.textContent).not.toContain('Generated revision 3');
    expect(apiMock.mock.calls.filter(([, init]) => init?.method === 'POST').map(([path]) => path))
      .toEqual([`${basePath}/generated-1/restore`]);

    await act(async () => { fireEvent.click(button('Reload generated context')); });
    await flush();
    expect((button('Restore revision 1 as new proposal') as HTMLButtonElement).disabled).toBe(true);
  });

  it('explains an approval refusal when the verified company name changes after readback', async () => {
    const basePath = '/profiles/profile-1/company-sources/source-1/generated-contexts';
    const pending = {...revisionTwoPending, profile_version: mountedVersion};
    let revisions = [pending, revisionOne];
    apiMock.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/profiles/profile-1') return {id: 'profile-1', version: mountedVersion};
      if (path === `${basePath}?profile_version=${mountedVersion}`) {
        return listResponse('profile-1', 'source-1', mountedVersion, revisions);
      }
      if (path === `${basePath}/generated-2/review` && init?.method === 'POST') {
        revisions = [{...pending, company_name_bound: false, user_approved: false}, revisionOne];
        throw apiError('COMPANY_CONTEXT_SUMMARY_INVALID');
      }
      throw new Error(`Unexpected request ${path}`);
    });
    await renderPanel();
    await flush();

    const pendingRow = container.querySelector('[data-generated-revision="2"]') as HTMLElement;
    const checkbox = getByRole(pendingRow, 'checkbox') as HTMLInputElement;
    expect(checkbox.disabled).toBe(false);
    await act(async () => { fireEvent.click(checkbox); });
    const approve = getByRole(pendingRow, 'button', {
      name: 'Approve generated context',
    }) as HTMLButtonElement;
    expect(approve.disabled).toBe(false);
    await act(async () => { fireEvent.click(approve); });
    await flush();
    expect(getByRole(container, 'alert').textContent)
      .toContain('The saved summary no longer matches the verified company name or a verified alias.');
    expect(pendingRow.textContent).not.toContain('Reviewed and approved.');
    expect(pendingRow.textContent).toContain('PENDING REVIEW');
    expect(apiMock.mock.calls.filter(([, init]) => init?.method === 'POST').map(([path]) => path))
      .toEqual([`${basePath}/generated-2/review`]);

    await act(async () => { fireEvent.click(button('Reload generated context')); });
    await flush();
    expect(container.textContent).toContain('Company name not current');
    expect((getByRole(container, 'button', {
      name: 'Approve generated context',
    }) as HTMLButtonElement).disabled).toBe(true);
  });

  it.each([
    ['AI_PROVIDER_DISABLED', 'Company summarization is disabled for this profile.'],
    ['AI_STRUCTURED_OUTPUT_UNSUPPORTED', 'does not support structured company summaries'],
    ['COMPANY_CONTEXT_SOURCE_CAPABILITY_DISABLED', 'capability-disabled for first-party context refresh'],
    ['COMPANY_CONTEXT_SOURCE_ORIGIN_NOT_FIRST_PARTY', 'shared ATS or aggregator origin'],
    ['COMPANY_CONTEXT_SOURCE_DISABLED', 'This source is disabled.'],
    ['COMPANY_CONTEXT_FETCH_FAILED', 'first-party source fetch failed'],
    ['COMPANY_CONTEXT_STATEMENT_INVALID', 'structured employer statement in the source response was invalid'],
    ['COMPANY_CONTEXT_SUMMARY_INVALID', 'invalid typed company summary'],
    ['COMPANY_CONTEXT_SUMMARY_UNSUPPORTED', 'wording that is not in the source page'],
  ])('shows truthful %s refusal and keeps old approved context visible', async (code, expected) => {
    apiMock.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/profiles/profile-1') return {id: 'profile-1', version: mountedVersion};
      if (path === `/profiles/profile-1/company-sources/source-1/generated-contexts?profile_version=${mountedVersion}`) {
        return listResponse('profile-1', 'source-1', mountedVersion, [revisionOne]);
      }
      if (path.endsWith('/generated-contexts/refresh') && init?.method === 'POST') {
        throw apiError(code);
      }
      throw new Error(`Unexpected request ${init?.method || 'GET'} ${path}`);
    });
    await renderPanel();
    await flush();
    expect(container.textContent).toContain('Earlier approved generated summary.');
    await act(async () => { fireEvent.click(button('Refresh generated context')); });
    await flush();
    expect(getByRole(container, 'alert').textContent).toContain(expected);
    expect(container.textContent).toContain('Earlier approved generated summary.');
    expect(container.textContent).toContain('Generated revision 1');
  });

  it('blocks approval and inclusion claims for revisions that fail the source check', async () => {
    apiMock.mockImplementation(async (path: string) => {
      if (path === '/profiles/profile-1') return {id: 'profile-1', version: mountedVersion};
      if (path === `/profiles/profile-1/company-sources/source-1/generated-contexts?profile_version=${mountedVersion}`) {
        return listResponse('profile-1', 'source-1', mountedVersion, [
          {...revisionOne, source_support: 'UNSUPPORTED'},
          {...revisionTwoPending, profile_version: mountedVersion, source_support: 'UNSUPPORTED'},
        ]);
      }
      throw new Error(`Unexpected request ${path}`);
    });
    await renderPanel();
    await flush();
    expect(container.textContent).toContain('did not pass the source check');
    expect(container.textContent).not.toContain('Reviewed and approved.');
    await act(async () => {
      fireEvent.click(getByRole(container, 'checkbox', {
        name: 'I reviewed this GENERATED context and its source evidence.',
      }));
    });
    expect((button('Approve generated context') as HTMLButtonElement).disabled).toBe(true);
    expect((button('Reject proposal') as HTMLButtonElement).disabled).toBe(false);
  });

  it('blocks approval and restore claims when the company name is no longer bound', async () => {
    apiMock.mockImplementation(async (path: string) => {
      if (path === '/profiles/profile-1') return {id: 'profile-1', version: mountedVersion};
      if (path === `/profiles/profile-1/company-sources/source-1/generated-contexts?profile_version=${mountedVersion}`) {
        return listResponse('profile-1', 'source-1', mountedVersion, [
          {...revisionOne, company_name_bound: false, user_approved: false},
          {...revisionTwoPending, profile_version: mountedVersion,
            company_name_bound: false, user_approved: false},
        ]);
      }
      throw new Error(`Unexpected request ${path}`);
    });
    await renderPanel();
    await flush();
    expect(container.textContent).toContain('Company name not current');
    expect(container.textContent).toContain('not the current verified company name or a verified alias');
    const historicalRow = container.querySelector('[data-generated-revision="1"]')!;
    expect(historicalRow.querySelector('.status-chip-degraded')?.textContent).toBe('Prior approval inactive');
    expect(historicalRow.querySelector('.status-chip-current')).toBeNull();
    expect(container.textContent).not.toContain('Reviewed and approved.');
    expect((button('Restore revision 1 as new proposal') as HTMLButtonElement).disabled).toBe(true);
    await act(async () => {
      fireEvent.click(getByRole(container, 'checkbox', {
        name: 'I reviewed this GENERATED context and its source evidence.',
      }));
    });
    expect((button('Approve generated context') as HTMLButtonElement).disabled).toBe(true);
    expect((button('Reject proposal') as HTMLButtonElement).disabled).toBe(false);
  });

  it('displays attributed employer_statement provenance clearly without treating it as verified', async () => {
    const withStatement = {
      ...revisionTwoPending,
      profile_version: mountedVersion,
      profile_current: false,
      source_snapshot: {
        ...snapshot,
        employer_statement: {
          statement_kind: 'ORGANIZATION_DESCRIPTION' as const,
          statement: 'We operate regional cloud infrastructure in North America.',
          organization_name: 'Synthetic Employer',
          attribution: 'EMPLOYER_STRUCTURED_PAGE_STATEMENT' as const,
          canonical_url: 'https://careers.example/about',
          response_sha256: snapshot.response_sha256,
          statement_sha256: '7'.repeat(64),
        },
      },
    };
    apiMock.mockImplementation(async (path: string) => {
      if (path === '/profiles/profile-1') return {id: 'profile-1', version: mountedVersion};
      if (path === `/profiles/profile-1/company-sources/source-1/generated-contexts?profile_version=${mountedVersion}`) {
        return listResponse('profile-1', 'source-1', mountedVersion, [withStatement]);
      }
      throw new Error(`Unexpected request ${path}`);
    });
    await renderPanel();
    await flush();
    expect(container.textContent).toContain('Employer-attributed statement');
    expect(container.textContent).toContain('not independently verified');
    expect(container.textContent).toContain('We operate regional cloud infrastructure in North America.');
    expect(container.textContent).toContain('EMPLOYER_STRUCTURED_PAGE_STATEMENT');
    expect(container.textContent).toContain('Profile version not current');
  });

  it('fails closed on invalid employer_statement provenance and disables approval on integrity mismatch', async () => {
    const badStatement = {
      ...revisionTwoPending,
      profile_version: mountedVersion,
      source_snapshot: {
        ...snapshot,
        employer_statement: {
          statement_kind: 'ORGANIZATION_DESCRIPTION',
          statement: 'Forged employer claim.',
          organization_name: 'Synthetic Employer',
          attribution: 'EMPLOYER_STRUCTURED_PAGE_STATEMENT',
          canonical_url: 'https://careers.example/about',
          response_sha256: 'f'.repeat(64),
          statement_sha256: '7'.repeat(64),
        },
      },
    };
    apiMock.mockImplementation(async (path: string) => {
      if (path === '/profiles/profile-1') return {id: 'profile-1', version: mountedVersion};
      if (path === `/profiles/profile-1/company-sources/source-1/generated-contexts?profile_version=${mountedVersion}`) {
        return listResponse('profile-1', 'source-1', mountedVersion, [badStatement]);
      }
      throw new Error(`Unexpected request ${path}`);
    });
    await renderPanel();
    await flush();
    expect(getByRole(container, 'alert').textContent).toContain('source evidence was invalid');
    expect(container.textContent).not.toContain('Forged employer claim.');

    const tamperedIntegrity = {
      ...revisionTwoPending,
      profile_version: mountedVersion,
      content_integrity: 'MISMATCH' as const,
      source_snapshot_integrity: 'VALID' as const,
    };
    apiMock.mockImplementation(async (path: string) => {
      if (path === '/profiles/profile-1') return {id: 'profile-1', version: mountedVersion};
      if (path === `/profiles/profile-1/company-sources/source-1/generated-contexts?profile_version=${mountedVersion}`) {
        return listResponse('profile-1', 'source-1', mountedVersion, [tamperedIntegrity]);
      }
      throw new Error(`Unexpected request ${path}`);
    });
    await act(async () => { fireEvent.click(button('Reload generated context')); });
    await flush();
    expect(container.textContent).toContain('Integrity mismatch');
    expect(container.textContent).toContain('this revision cannot be approved');
    expect((getByRole(container, 'checkbox') as HTMLInputElement).disabled).toBe(true);
    expect((getByRole(container, 'button', {name: 'Approve generated context'}) as HTMLButtonElement).disabled).toBe(true);
  });

  it('does not render or request generated context for a mismatched active profile', async () => {
    apiMock.mockImplementation(async (path: string) => {
      if (path.endsWith('/tracking')) return {notes: [], history: []};
      throw new Error(`Unexpected request ${path}`);
    });
    await mountCompanySources(source, 'profile-2');
    await flush();
    expect(container.textContent).not.toContain('Generated company context');
    expect(apiMock.mock.calls.every(([path]) => !String(path).includes('generated-contexts'))).toBe(true);
  });

  it('discards a stale previous-profile response and keeps profile-scoped state', async () => {
    let resolveStale!: (value: unknown) => void;
    const stale = new Promise(resolve => { resolveStale = resolve; });
    apiMock.mockImplementation(async (path: string) => {
      if (path.endsWith('/tracking')) return {notes: [], history: []};
      if (path === '/profiles/profile-1') return {id: 'profile-1', version: mountedVersion};
      if (path === `/profiles/profile-1/company-sources/source-1/generated-contexts?profile_version=${mountedVersion}`) {
        return stale;
      }
      if (path === '/profiles/profile-2') return {id: 'profile-2', version: refreshedVersion};
      if (path === `/profiles/profile-2/company-sources/source-1/generated-contexts?profile_version=${refreshedVersion}`) {
        return listResponse('profile-2', 'source-1', refreshedVersion, [{
          ...revisionTwoPending, id: 'profile-2-generated', profile_id: 'profile-2',
          profile_version: refreshedVersion,
          content: JSON.stringify({
            company_name: 'Profile Two Employer', industry: 'Services',
            summary: 'Profile two generated summary.', key_signals: ['Profile two signal'],
          }),
        }]);
      }
      throw new Error(`Unexpected request ${path}`);
    });
    const profileOneSource = {...source, profile_id: 'profile-1'};
    await mountCompanySources(profileOneSource, 'profile-1');
    const profileTwoSource = {...source, profile_id: 'profile-2'};
    await mountCompanySources(profileTwoSource, 'profile-2');
    await flush();
    expect(container.textContent).toContain('Profile two generated summary.');
    await act(async () => {
      resolveStale(listResponse('profile-1', 'source-1', mountedVersion, [{
        ...revisionOne,
        content: JSON.stringify({
          company_name: 'Stale Profile Employer', industry: 'Old',
          summary: 'Stale profile one summary.', key_signals: ['Stale signal'],
        }),
      }]));
    });
    await flush();
    expect(container.textContent).toContain('Profile two generated summary.');
    expect(container.textContent).not.toContain('Stale profile one summary.');
  });

  it('rejects a mismatched list readback instead of mixing profile scope', async () => {
    apiMock.mockImplementation(async (path: string) => {
      if (path === '/profiles/profile-1') return {id: 'profile-1', version: mountedVersion};
      if (path === `/profiles/profile-1/company-sources/source-1/generated-contexts?profile_version=${mountedVersion}`) {
        return listResponse('profile-2', 'source-1', mountedVersion, [revisionOne]);
      }
      throw new Error(`Unexpected request ${path}`);
    });
    await renderPanel();
    await flush();
    expect(getByRole(container, 'alert').textContent)
      .toContain('did not match the selected profile and source');
    expect(container.textContent).not.toContain('Earlier approved generated summary.');
  });
});
