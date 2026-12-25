// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import {fireEvent, getByRole} from '@testing-library/dom';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';

const apiMock = vi.hoisted(() => vi.fn());
vi.mock('./api', () => ({api: apiMock}));
import {CompanyIntelligenceWorkspace} from './company-intelligence-workspace';
import {CompanySources} from './company-sources';

const versionOne = 'a'.repeat(64);
const versionOld = 'b'.repeat(64);
const snapshotSha = 'c'.repeat(64);
const pageSha = 'd'.repeat(64);

function makeWorkspace(overrides: Record<string, unknown> = {}) {
  return {
    profile_id: 'profile-1',
    profile_version: versionOne,
    company: {id: 'company-1', name: 'Northstar Systems'},
    domains: [
      {
        id: 'domain-1',
        domain: 'northstar.example',
        verification_method: 'VERIFIED_EXISTING_DOMAIN',
        confidence: 0.95,
        first_seen_at: '2026-12-01T00:00:00Z',
        last_verified_at: '2026-12-20T00:00:00Z',
      },
    ],
    candidate_domains: [
      {
        id: 'cand-1',
        domain: 'jobs-candidate.example',
        verification_method: 'DOMAIN_LINK_CANDIDATE',
        confidence: 0.4,
        first_seen_at: '2026-12-02T00:00:00Z',
        last_verified_at: null,
        verified: false,
        selected: true,
      },
    ],
    sources: [
      {
        id: 'source-1',
        provider: 'rss',
        tenant: 'northstar',
        career_url: 'https://northstar.example/careers',
        collection_strategy: 'RSS',
        priority: 'NORMAL',
        enabled: true,
        origin: 'USER_WATCHED',
        confidence: 0.9,
        status: 'ACTIVE',
        last_checked: '2026-12-20T12:00:00Z',
        last_success: '2026-12-19T12:00:00Z',
        next_check: '2026-12-21T12:00:00Z',
        monitoring_supported: true,
        monitoring: null,
        quality: {score: 0.88},
      },
    ],
    source_listing: {
      limit: 100,
      offset: 0,
      total_count: 1,
      has_more: false,
      next_cursor: null,
      truncated: false,
    },
    source_health: [
      {
        source_id: 'source-1',
        status: 'FAILED',
        last_success: '2026-12-19T12:00:00Z',
        last_checked: '2026-12-20T12:00:00Z',
        monitoring_status: 'FAILED',
        last_attempt: '2026-12-20T12:00:00Z',
        next_check: '2026-12-21T12:00:00Z',
        error_code: 'HTTP_STATUS_ERROR',
        quality: {score: 0.88},
      },
    ],
    jobs: [
      {
        id: 'job-1',
        title: 'Staff Platform Engineer',
        location: 'Remote',
        remote_type: 'REMOTE',
        profile_version: versionOne,
        match: {
          score: 84.5,
          missing: ['Kubernetes certification'],
          components: {skills: 42, location: 22.5, title: 20},
        },
        source_ids: ['source-1'],
      },
    ],
    applications: [
      {
        id: 'app-1',
        job_id: 'job-1',
        profile_version: versionOld,
        state: 'PREPARED',
        target: 'LOCAL',
        created_at: '2026-12-18T10:00:00Z',
        submitted_at: null,
        milestones: [
          {
            status: 'APPLIED',
            attribution: 'USER_REPORTED',
            timestamp: '2026-12-19T10:00:00Z',
            sequence: 1,
          },
          {
            status: 'INTERVIEW',
            attribution: 'USER_REPORTED',
            timestamp: '2026-12-20T10:00:00Z',
            sequence: 2,
          },
        ],
      },
    ],
    notes: [
      {
        id: 'note-1',
        text: 'Strong distributed systems team.',
        sequence: 1,
        timestamp: '2026-12-17T08:00:00Z',
      },
    ],
    discovery_evidence: [
      {
        id: 'ev-1',
        kind: 'COMPANY_STRUCTURED_JOB_OBSERVED',
        timestamp: '2026-12-20T11:00:00Z',
        source_id: 'source-1',
        state: 'OBSERVED',
        revision: 2,
        reason_codes: ['VERIFIED_ORIGIN'],
        error_code: null,
        operation_id: 'op-1',
        page_sha256: pageSha,
        origin: 'https://northstar.example',
        posting_id: 'post-42',
        hiring_organization_name: 'Northstar Systems',
        hiring_organization_url: 'javascript:alert(1)',
        date_posted: '2026-12-15',
      },
    ],
    source_snapshot: {
      sha256: snapshotSha,
      as_of: '2026-12-20T13:00:00Z',
      source_ids: ['source-1'],
      domain_ids: ['domain-1'],
      job_ids: ['job-1'],
      application_ids: ['app-1'],
    },
    ...overrides,
  };
}

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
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

describe('CompanyIntelligenceWorkspace', () => {
  it('renders verified domains, unverified candidates, failed source health, fit provenance, milestones, evidence, and notes', async () => {
    apiMock.mockResolvedValueOnce(makeWorkspace());
    await act(async () => root.render(
      <CompanyIntelligenceWorkspace
        profileId="profile-1"
        companyId="company-1"
        companyName="Northstar Systems"
        active
      />,
    ));
    await flush();

    expect(apiMock).toHaveBeenCalledWith(
      '/profiles/profile-1/companies/company-1/workspace',
      expect.objectContaining({signal: expect.any(AbortSignal)}),
    );
    const text = container.textContent || '';
    expect(text).toContain('northstar.example');
    expect(text).toContain('Verified');
    expect(text).toContain('jobs-candidate.example');
    expect(text).toContain('Selected candidate (unverified)');
    expect(text).toContain('HTTP_STATUS_ERROR');
    expect(text).toContain('Failed');
    expect(text).toContain('Staff Platform Engineer');
    expect(text).toContain('Match score: 84.5/100 — Strong Match');
    expect(text).toContain('Skills');
    expect(text).toContain('42');
    expect(text).toContain('Kubernetes certification');
    expect(text).toContain('Earlier profile version');
    expect(text).toContain('APPLIED (USER_REPORTED)');
    expect(text).toContain('INTERVIEW (USER_REPORTED)');
    expect(text).toContain('Strong distributed systems team.');
    expect(text).toContain('Observed hiring organization: Northstar Systems');
    expect(text).toContain('Posting post-42');
    expect(container.querySelector('a[href^="javascript:"]')).toBeNull();
  });

  it('gives unscored company workspace chips the same honest reason as job cards', async () => {
    const workspace = makeWorkspace();
    const baseJob = workspace.jobs[0];
    apiMock.mockResolvedValueOnce(makeWorkspace({
      jobs: [
        {
          ...baseJob, id: 'job-no-skills', title: 'No Skills Role',
          match: {
            score: null,
            missing: [],
            components: {skill_evidence_coverage: {
              covered_weight: 0, possible_weight: 0, percentage: null,
            }},
          },
        },
        {
          ...baseJob, id: 'job-incomplete-match', title: 'Incomplete Match Role',
          match: {score: null, missing: [], components: {}},
        },
      ],
    }));
    await act(async () => root.render(
      <CompanyIntelligenceWorkspace
        profileId="profile-1"
        companyId="company-1"
        companyName="Northstar Systems"
        active
      />,
    ));
    await flush();

    const text = container.textContent || '';
    expect(text).toContain('Match score: Unscored (No detected skills)');
    expect(text).toContain('Match score: Unscored (Match data incomplete — Refresh matches)');
    expect(text).not.toMatch(/Match score: Unscored(?! \()/);
  });

  it('discloses a truncated source listing while preserving omitted-source job attribution', async () => {
    const base = makeWorkspace();
    const workspace = makeWorkspace({
      sources: [
        base.sources[0],
        {...base.sources[0], id: 'source-2', tenant: 'northstar-2'},
      ],
      source_listing: {
        limit: 2,
        offset: 0,
        total_count: 3,
        has_more: true,
        next_cursor: 'cursor-next',
        truncated: true,
      },
      source_health: [
        base.source_health[0],
        {...base.source_health[0], source_id: 'source-2'},
      ],
      jobs: [{
        ...base.jobs[0],
        source_ids: ['source-1', 'source-2', 'source-omitted'],
      }],
    });
    apiMock.mockResolvedValueOnce(workspace);
    await act(async () => root.render(
      <CompanyIntelligenceWorkspace
        profileId="profile-1"
        companyId="company-1"
        companyName="Northstar Systems"
        active
      />,
    ));
    await flush();

    const text = container.textContent || '';
    expect(text).toContain('Showing 1–2 of 3 sources');
    expect(text).toContain('Page 1 · showing sources 1–2 of 3');
    expect(text).toContain('Job and discovery-evidence attribution still includes all company sources.');
    expect(text).toContain('Sources: source-1, source-2, source-omitted');
  });

  it('rejects missing or inconsistent source listing metadata', async () => {
    apiMock.mockResolvedValueOnce(makeWorkspace({
      source_listing: {
        limit: 100,
        offset: 0,
        total_count: 2,
        has_more: false,
        next_cursor: null,
        truncated: false,
      },
    }));
    await act(async () => root.render(
      <CompanyIntelligenceWorkspace
        profileId="profile-1"
        companyId="company-1"
        companyName="Northstar Systems"
        active
      />,
    ));
    await flush();

    expect(getByRole(container, 'alert').textContent)
      .toContain('Company workspace source listing readback was invalid.');
    expect(container.textContent).not.toContain('Staff Platform Engineer');
  });

  it('pages the source listing with previous and next cursor requests', async () => {
    const base = makeWorkspace();
    const pageOne = makeWorkspace({
      sources: [
        base.sources[0],
        {...base.sources[0], id: 'source-2', tenant: 'northstar-2'},
      ],
      source_listing: {
        limit: 2,
        offset: 0,
        total_count: 4,
        has_more: true,
        next_cursor: 'cursor-page-2',
        truncated: true,
      },
      source_health: [
        base.source_health[0],
        {...base.source_health[0], source_id: 'source-2'},
      ],
    });
    const pageTwo = makeWorkspace({
      sources: [
        {...base.sources[0], id: 'source-3', tenant: 'northstar-3'},
        {...base.sources[0], id: 'source-4', tenant: 'northstar-4'},
      ],
      source_listing: {
        limit: 2,
        offset: 2,
        total_count: 4,
        has_more: false,
        next_cursor: null,
        truncated: true,
      },
      source_health: [
        {...base.source_health[0], source_id: 'source-3'},
        {...base.source_health[0], source_id: 'source-4'},
      ],
    });
    apiMock
      .mockResolvedValueOnce(pageOne)
      .mockResolvedValueOnce(pageTwo)
      .mockResolvedValueOnce(pageOne);
    await act(async () => root.render(
      <CompanyIntelligenceWorkspace
        profileId="profile-1"
        companyId="company-1"
        companyName="Northstar Systems"
        active
      />,
    ));
    await flush();

    const pagination = getByRole(
      container, 'region', {name: 'Source listing pagination for Northstar Systems'},
    );
    const previous = getByRole(pagination, 'button', {name: 'Previous sources'}) as HTMLButtonElement;
    const next = getByRole(pagination, 'button', {name: 'Next sources'}) as HTMLButtonElement;
    expect(previous.disabled).toBe(true);
    expect(next.disabled).toBe(false);
    expect(container.textContent).toContain('Page 1 · showing sources 1–2 of 4');

    await act(async () => fireEvent.click(next));
    await flush();
    expect(apiMock).toHaveBeenLastCalledWith(
      '/profiles/profile-1/companies/company-1/workspace?cursor=cursor-page-2',
      expect.objectContaining({signal: expect.any(AbortSignal)}),
    );
    expect(container.textContent).toContain('rss / northstar-3');
    expect(container.textContent).toContain('Page 2 · showing sources 3–4 of 4');
    expect(
      (getByRole(pagination, 'button', {name: 'Previous sources'}) as HTMLButtonElement).disabled,
    ).toBe(false);
    expect(
      (getByRole(pagination, 'button', {name: 'Next sources'}) as HTMLButtonElement).disabled,
    ).toBe(true);

    await act(async () => fireEvent.click(getByRole(pagination, 'button', {name: 'Previous sources'})));
    await flush();
    expect(apiMock).toHaveBeenLastCalledWith(
      '/profiles/profile-1/companies/company-1/workspace',
      expect.objectContaining({signal: expect.any(AbortSignal)}),
    );
    expect(container.textContent).toContain('rss / northstar-2');
    expect(container.textContent).not.toContain('rss / northstar-3');
    expect(container.textContent).toContain('Page 1 · showing sources 1–2 of 4');
  });

  it('reports invalid source cursor failures with recovery guidance', async () => {
    apiMock.mockRejectedValueOnce(Object.assign(
      new Error('Request rejected (422).'),
      {code: 'COMPANY_WORKSPACE_SOURCE_CURSOR_INVALID'},
    ));
    await act(async () => root.render(
      <CompanyIntelligenceWorkspace
        profileId="profile-1"
        companyId="company-1"
        companyName="Northstar Systems"
        active
      />,
    ));
    await flush();

    expect(getByRole(container, 'alert').textContent)
      .toContain('The requested source page cursor is invalid. Reload the workspace.');
  });

  it('resets source paging and retries from the first page after a stale cursor 409', async () => {
    const base = makeWorkspace();
    const pageOne = makeWorkspace({
      sources: [
        base.sources[0],
        {...base.sources[0], id: 'source-2', tenant: 'northstar-2'},
      ],
      source_listing: {
        limit: 2,
        offset: 0,
        total_count: 4,
        has_more: true,
        next_cursor: 'cursor-stale',
        truncated: true,
      },
      source_health: [
        base.source_health[0],
        {...base.source_health[0], source_id: 'source-2'},
      ],
    });
    apiMock
      .mockResolvedValueOnce(pageOne)
      .mockRejectedValueOnce(Object.assign(
        new Error('Request rejected (409).'),
        {code: 'COMPANY_WORKSPACE_SOURCE_CURSOR_OUT_OF_RANGE'},
      ))
      .mockResolvedValueOnce(pageOne);
    await act(async () => root.render(
      <CompanyIntelligenceWorkspace
        profileId="profile-1"
        companyId="company-1"
        companyName="Northstar Systems"
        active
      />,
    ));
    await flush();

    const pagination = getByRole(
      container, 'region', {name: 'Source listing pagination for Northstar Systems'},
    );
    await act(async () => fireEvent.click(
      getByRole(pagination, 'button', {name: 'Next sources'}),
    ));
    await flush();
    expect(apiMock).toHaveBeenLastCalledWith(
      '/profiles/profile-1/companies/company-1/workspace?cursor=cursor-stale',
      expect.objectContaining({signal: expect.any(AbortSignal)}),
    );
    expect(getByRole(container, 'alert').textContent)
      .toContain('The requested source page is no longer available. Reload the workspace.');

    await act(async () => fireEvent.click(
      getByRole(container, 'button', {name: 'Retry workspace'}),
    ));
    await flush();
    expect(apiMock).toHaveBeenLastCalledWith(
      '/profiles/profile-1/companies/company-1/workspace',
      expect.objectContaining({signal: expect.any(AbortSignal)}),
    );
    expect(container.textContent).toContain('Page 1 · showing sources 1–2 of 4');
    expect(container.textContent).toContain('rss / northstar-2');
  });

  it('does not fetch while inactive until expanded inside CompanySources', async () => {
    apiMock.mockImplementation(async (path: string) => {
      if (path.endsWith('/tracking')) return {notes: [], history: []};
      if (path.endsWith('/advisor/company-report')) {
        const url = new URL(path, 'http://localhost');
        return {
          window: {
            start_date: url.searchParams.get('start_date'),
            end_date: url.searchParams.get('end_date'),
          },
          evidence_basis: {
            applications_created: 'PERSISTED_APPLICATION_RECORDS',
            milestones: 'USER_REPORTED_APPLICATION_PIPELINE_STATUS',
          },
          companies: [],
        };
      }
      if (path === '/profiles/profile-1') return {id: 'profile-1', version: versionOne};
      if (path.includes('/generated-contexts')) {
        return {
          profile_id: 'profile-1',
          company_source_id: 'source-1',
          profile_version: versionOne,
          revisions: [],
        };
      }
      if (path === '/profiles/profile-1/companies/company-1/workspace') {
        return makeWorkspace();
      }
      throw new Error(`Unexpected request ${path}`);
    });

    const source = {
      id: 'source-1', company_id: 'company-1', profile_id: 'profile-1',
      profile_company_associated: true, company_name: 'Northstar Systems',
      official_domain: 'northstar.example', career_url: 'https://northstar.example/careers',
      provider: 'rss', tenant: 'northstar', collection_strategy: 'RSS',
      confidence: 0.9, priority: 'NORMAL', enabled: true, origin: 'USER_WATCHED',
      discovered_automatically: false, status: 'ACTIVE', jobs_found: 1,
      relevant_jobs: 1, applications: 1, last_checked: null, next_check: null,
      provenance: {events: [], tenant_evidence: [], source_linked_history_available: false},
    };
    await act(async () => root.render(
      <CompanySources
        rows={[source]}
        busy={false}
        profileSelected
        selectedProfileId="profile-1"
        onSet={async () => {}}
      />,
    ));
    await flush();

    expect(apiMock.mock.calls.some(([path]) => String(path).endsWith('/workspace'))).toBe(false);

    const summary = [...container.querySelectorAll('summary')]
      .find(el => el.textContent === 'Company intelligence workspace')!;
    const details = summary.parentElement as HTMLDetailsElement;
    await act(async () => {
      details.open = true;
      fireEvent(details, new Event('toggle'));
    });
    await flush();

    expect(apiMock.mock.calls.some(([path]) =>
      String(path) === '/profiles/profile-1/companies/company-1/workspace')).toBe(true);
    expect(container.textContent).toContain('Staff Platform Engineer');
  });

  it('rejects mismatched profile/company readbacks and supports error retry', async () => {
    apiMock.mockResolvedValueOnce(makeWorkspace({profile_id: 'other-profile'}));
    await act(async () => root.render(
      <CompanyIntelligenceWorkspace
        profileId="profile-1"
        companyId="company-1"
        companyName="Northstar Systems"
        active
      />,
    ));
    await flush();

    expect(getByRole(container, 'alert').textContent)
      .toContain('did not match the selected profile and company');
    expect(container.textContent).not.toContain('Staff Platform Engineer');

    apiMock.mockResolvedValueOnce(makeWorkspace());
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', {name: 'Retry workspace'}));
    });
    await flush();
    expect(container.textContent).toContain('Staff Platform Engineer');
  });

  it('discards stale responses when switching profiles', async () => {
    let resolveOld!: (value: unknown) => void;
    const oldPromise = new Promise(resolve => { resolveOld = resolve; });
    apiMock.mockImplementation(async (path: string) => {
      if (path === '/profiles/profile-1/companies/company-1/workspace') return oldPromise;
      return makeWorkspace({
        profile_id: 'profile-2',
        jobs: [{
          id: 'job-2', title: 'Profile Two Role', location: 'Remote',
          remote_type: 'REMOTE', profile_version: versionOne,
          match: {score: 91, missing: [], components: {skills: 91}},
          source_ids: ['source-1'],
        }],
      });
    });

    await act(async () => root.render(
      <CompanyIntelligenceWorkspace
        profileId="profile-1" companyId="company-1" companyName="Northstar Systems" active
      />,
    ));
    await act(async () => root.render(
      <CompanyIntelligenceWorkspace
        profileId="profile-2" companyId="company-1" companyName="Northstar Systems" active
      />,
    ));
    await flush();
    expect(container.textContent).toContain('Profile Two Role');

    await act(async () => {
      resolveOld(makeWorkspace({
        profile_id: 'profile-1',
        jobs: [{
          id: 'job-old', title: 'Stale Profile One Role', location: 'Remote',
          remote_type: 'REMOTE', profile_version: versionOne,
          match: {score: 50, missing: [], components: {skills: 50}},
          source_ids: ['source-1'],
        }],
      }));
    });
    await flush();
    expect(container.textContent).toContain('Profile Two Role');
    expect(container.textContent).not.toContain('Stale Profile One Role');
  });
});
