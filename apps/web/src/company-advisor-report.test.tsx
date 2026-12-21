// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import {fireEvent, getByRole} from '@testing-library/dom';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';

const apiMock = vi.hoisted(() => vi.fn());
vi.mock('./api', () => ({api: apiMock}));
import {CompanySources} from './company-sources';
import {CompanyAdvisorReport} from './company-advisor-report';

const manualCurrent = {
  id: 'manual-2', version: 2, content: 'Current manual context.',
  content_origin: 'USER_PROVIDED' as const, content_status: 'UNVERIFIED' as const,
  source_url: 'https://careers.example/about', identity_status: 'VERIFIED' as const,
  content_sha256: 'a'.repeat(64), user_reviewed: true, user_approved: true,
};
const manualEarlier = {
  ...manualCurrent, id: 'manual-1', version: 1,
  content: 'Earlier manual context.',
};
const sourceRow = {
  id: 'source-1', company_id: 'company-1', profile_id: 'profile-1',
  profile_company_associated: true, company_name: 'Synthetic Employer',
  official_domain: 'careers.example', career_url: 'https://careers.example/jobs',
  provider: 'rss', tenant: 'synthetic', collection_strategy: 'RSS',
  confidence: 1, priority: 'NORMAL', enabled: true, origin: 'USER_WATCHED',
  discovered_automatically: false, status: 'ENABLED', jobs_found: 0,
  relevant_jobs: 0, applications: 0, last_checked: null, next_check: null,
  provenance: {events: [], tenant_evidence: [], source_linked_history_available: false},
  company_contexts: [manualCurrent, manualEarlier],
};
const generatedRevision = {
  id: 'generated-1', company_id: 'company-1', company_source_id: 'source-1',
  profile_id: 'profile-1', profile_version: 'a'.repeat(64), revision: 1,
  request_id: 'generated-request',
  content: JSON.stringify({
    company_name: 'Synthetic Employer', industry: 'Infrastructure',
    summary: 'Generated company summary remains visible.',
    key_signals: ['Regional operations'],
  }),
  content_origin: 'GENERATED' as const, content_status: 'SOURCE_GROUNDED' as const,
  content_sha256: 'b'.repeat(64),
  source_url: 'https://careers.example/about', source_host: 'careers.example',
  verified_domain: 'careers.example',
  source_identity_method: 'VERIFIED_EXISTING_DOMAIN',
  identity_status: 'VERIFIED' as const,
  source_snapshot: {
    schema_version: 1, source_url: 'https://careers.example/about',
    final_url: 'https://careers.example/about', status_code: 200,
    content_type: 'text/html', response_sha256: 'c'.repeat(64),
    fetched_at: '2026-12-16T00:00:00Z', text_length: 20,
    text_excerpt: 'Synthetic snapshot.',
  },
  source_snapshot_sha256: 'd'.repeat(64),
  approved_fact_ids: ['python'], approved_facts_sha256: 'e'.repeat(64),
  review_state: 'APPROVED' as const, reviewed_at: '2026-12-16T01:00:00Z',
  created_at: '2026-12-16T00:00:00Z', profile_current: true,
};

function reportFor(
  start: string,
  end: string,
  companies: unknown[],
) {
  return {
    window: {start_date: start, end_date: end},
    evidence_basis: {
      applications_created: 'PERSISTED_APPLICATION_RECORDS',
      milestones: 'USER_REPORTED_APPLICATION_PIPELINE_STATUS',
    },
    companies,
  };
}

const phoneScreenCompany = {
  company_id: 'company-alpha', company: 'Alpha Synthetic',
  applications_created: 2, milestone_application_count: 1,
  milestones: {APPLIED: 1, INTERVIEW: 1},
};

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

function dateInput(label: string): HTMLInputElement {
  const input = container.querySelector(
    `input[aria-label="${label}"]`,
  ) as HTMLInputElement | null;
  if (!input) throw new Error(`Missing date input ${label}`);
  return input;
}

function apiPath(path: string) {
  return new URL(String(path), 'http://localhost');
}

describe('Company advisor report in Company Sources', () => {
  it('loads the active profile report read-only with explicit UTC controls, loading, empty and error states', async () => {
    let firstRequest!: {start: string; end: string};
    let resolveFirst!: (value: unknown) => void;
    const first = new Promise(resolve => { resolveFirst = resolve; });
    let emptyWindow = false;
    apiMock.mockImplementation(async (path: string) => {
      const url = apiPath(path);
      expect(url.pathname).toBe('/profiles/profile-1/advisor/company-report');
      const start = url.searchParams.get('start_date')!;
      const end = url.searchParams.get('end_date')!;
      if (!firstRequest) {
        firstRequest = {start, end};
        return first;
      }
      if (emptyWindow) return reportFor(start, end, []);
      return reportFor(start, end, [phoneScreenCompany]);
    });
    await act(async () => root.render(<CompanyAdvisorReport profileId="profile-1"/>));
    expect(getByRole(container, 'region', {name: 'Company advisor report'})).toBeTruthy();
    expect(getByRole(container, 'status').textContent).toContain('Loading company advisor report');
    expect(dateInput('Advisor report start date').value).toBe(firstRequest.start);
    expect(dateInput('Advisor report end date').value).toBe(firstRequest.end);
    const defaultStart = dateInput('Advisor report start date').value;
    const defaultEnd = dateInput('Advisor report end date').value;
    expect(defaultStart).toMatch(/^\d{4}-\d{2}-\d{2}$/);
    expect(defaultEnd).toMatch(/^\d{4}-\d{2}-\d{2}$/);
    expect(defaultStart <= defaultEnd).toBe(true);
    expect((getByRole(container, 'button', {name: 'Load advisor report'}) as HTMLButtonElement).disabled).toBe(true);

    await act(async () => { resolveFirst(reportFor(firstRequest.start, firstRequest.end, [phoneScreenCompany])); });
    await flush();
    expect(container.textContent).toContain('Alpha Synthetic');
    expect(container.textContent).toContain('Applications created: 2');
    expect(container.textContent).toContain('Applications with reported milestones: 1');
    expect(container.textContent).toContain('APPLIED: 1');
    expect(container.textContent).toContain('INTERVIEW: 1');
    expect(container.textContent).toContain('PERSISTED_APPLICATION_RECORDS');
    expect(container.textContent).toContain('USER_REPORTED_APPLICATION_PIPELINE_STATUS');
    expect(container.textContent).not.toContain('Loading company advisor report');
    expect(apiMock.mock.calls).toHaveLength(1);
    expect(apiMock.mock.calls[0][1]?.method).toBeUndefined();

    await act(async () => {
      fireEvent.change(dateInput('Advisor report start date'), {target: {value: '2026-02-01'}});
      fireEvent.change(dateInput('Advisor report end date'), {target: {value: '2026-02-28'}});
    });
    emptyWindow = true;
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', {name: 'Load advisor report'}));
    });
    await flush();
    const emptyUrl = apiPath(apiMock.mock.calls[1][0]);
    expect(emptyUrl.pathname).toBe('/profiles/profile-1/advisor/company-report');
    expect(emptyUrl.searchParams.get('start_date')).toBe('2026-02-01');
    expect(emptyUrl.searchParams.get('end_date')).toBe('2026-02-28');
    expect(container.textContent).toContain('No company applications or reported milestones in this UTC window.');
    expect(container.textContent).not.toContain('Alpha Synthetic');

    const callsBeforeInvalid = apiMock.mock.calls.length;
    await act(async () => {
      fireEvent.change(dateInput('Advisor report start date'), {target: {value: '2026-03-02'}});
      fireEvent.change(dateInput('Advisor report end date'), {target: {value: '2026-03-01'}});
      fireEvent.click(getByRole(container, 'button', {name: 'Load advisor report'}));
    });
    await flush();
    expect(getByRole(container, 'alert').textContent).toContain('Start date must be on or before end date.');
    expect(apiMock.mock.calls.length).toBe(callsBeforeInvalid);

    emptyWindow = false;
    apiMock.mockRejectedValueOnce(new Error('Request rejected (422).'));
    await act(async () => {
      fireEvent.change(dateInput('Advisor report start date'), {target: {value: '2026-03-01'}});
      fireEvent.change(dateInput('Advisor report end date'), {target: {value: '2026-03-31'}});
      fireEvent.click(getByRole(container, 'button', {name: 'Load advisor report'}));
    });
    await flush();
    expect(getByRole(container, 'alert').textContent).toContain('Request rejected (422).');
    expect(container.textContent).not.toContain('Alpha Synthetic');
  });

  it('discards stale profile and window responses and rejects malformed readbacks', async () => {
    let resolveOld!: (value: unknown) => void;
    let oldWindow = {start: '2026-01-01', end: '2026-01-31'};
    const old = new Promise(resolve => { resolveOld = resolve; });
    const calls: string[] = [];
    apiMock.mockImplementation(async (path: string) => {
      const url = apiPath(path);
      calls.push(url.pathname);
      if (url.pathname === '/profiles/profile-1/advisor/company-report') {
        oldWindow = {
          start: url.searchParams.get('start_date')!,
          end: url.searchParams.get('end_date')!,
        };
        return old;
      }
      return reportFor(
        url.searchParams.get('start_date')!,
        url.searchParams.get('end_date')!,
        [{
          company_id: 'company-two', company: 'Profile Two Company',
          applications_created: 1, milestone_application_count: 1,
          milestones: {OFFER: 1},
        }],
      );
    });
    await act(async () => root.render(<CompanyAdvisorReport profileId="profile-1"/>));
    await act(async () => root.render(<CompanyAdvisorReport profileId="profile-2"/>));
    await flush();
    expect(container.textContent).toContain('Profile Two Company');
    expect(container.textContent).toContain('OFFER: 1');
    expect(calls).toEqual([
      '/profiles/profile-1/advisor/company-report',
      '/profiles/profile-2/advisor/company-report',
    ]);
    await act(async () => {
      resolveOld(reportFor(
        oldWindow.start, oldWindow.end,
        [{
          company_id: 'stale', company: 'Stale Profile One Company',
          applications_created: 9, milestone_application_count: 0, milestones: {},
        }],
      ));
    });
    await flush();
    expect(container.textContent).toContain('Profile Two Company');
    expect(container.textContent).not.toContain('Stale Profile One Company');

    apiMock.mockReset();
    apiMock.mockImplementation(async (path: string) => {
      const url = apiPath(path);
      return reportFor(
        url.searchParams.get('start_date')!,
        url.searchParams.get('end_date')!,
        [phoneScreenCompany, phoneScreenCompany],
      );
    });
    await act(async () => root.render(<CompanyAdvisorReport profileId="profile-3"/>));
    await flush();
    expect(getByRole(container, 'alert').textContent).toContain('readback was invalid');
    expect(container.textContent).not.toContain('Alpha Synthetic');
  });

  it('rejects mismatched window and evidence-basis readbacks without displaying server data', async () => {
    apiMock.mockResolvedValueOnce(reportFor(
      '2026-04-01', '2026-04-30',
      [{
        company_id: 'company-server-counts', company: 'Server Counts Company',
        applications_created: 4, milestone_application_count: 2,
        milestones: {INTERVIEW: 1, OFFER: 1},
      }],
    ));
    await act(async () => root.render(<CompanyAdvisorReport profileId="profile-1"/>));
    await flush();
    expect(getByRole(container, 'alert').textContent)
      .toContain('did not match the requested profile and window');
    expect(container.textContent).not.toContain('Server Counts Company');
    apiMock.mockReset();
    apiMock.mockImplementation(async (path: string) => {
      const url = apiPath(path);
      const start = url.searchParams.get('start_date')!;
      const end = url.searchParams.get('end_date')!;
      return {
        ...reportFor(start, end, [{
          company_id: 'company-recomputed', company: 'Invalid Basis Company',
          applications_created: 1, milestone_application_count: 1,
          milestones: {APPLIED: 1},
        }]),
        evidence_basis: {
          applications_created: 'CLIENT_RECOMPUTED',
          milestones: 'USER_REPORTED_APPLICATION_PIPELINE_STATUS',
        },
      };
    });
    await act(async () => root.render(<CompanyAdvisorReport profileId="profile-2"/>));
    await flush();
    expect(getByRole(container, 'alert').textContent)
      .toContain('did not match the requested profile and window');
    expect(container.textContent).not.toContain('Invalid Basis Company');
  });

  it('keeps manual history, notes, and generated context in the normal Company Sources flow', async () => {
    apiMock.mockImplementation(async (path: string, init?: RequestInit) => {
      const url = apiPath(path);
      if (url.pathname === '/profiles/profile-1/advisor/company-report') {
        return reportFor(
          url.searchParams.get('start_date')!,
          url.searchParams.get('end_date')!,
          [phoneScreenCompany],
        );
      }
      if (url.pathname === '/profiles/profile-1') {
        return {id: 'profile-1', version: 'a'.repeat(64)};
      }
      if (url.pathname === '/profiles/profile-1/company-sources/source-1/generated-contexts') {
        return {
          profile_id: 'profile-1', company_source_id: 'source-1',
          profile_version: 'a'.repeat(64), revisions: [generatedRevision],
        };
      }
      if (url.pathname === '/profiles/profile-1/companies/company-1/tracking') {
        return {
          notes: [{id: 'note-1', text: 'Existing manual note.', sequence: 1, timestamp: '2026-12-16T00:00:00Z'}],
          history: [],
        };
      }
      throw new Error(`Unexpected request ${init?.method || 'GET'} ${path}`);
    });
    await act(async () => root.render(<CompanySources
      rows={[sourceRow]} busy={false} profileSelected
      selectedProfileId="profile-1" onSet={async () => {}}/>));
    await flush();
    expect(getByRole(container, 'region', {name: 'Company advisor report'}).textContent)
      .toContain('Alpha Synthetic');
    expect(container.textContent).toContain('Current manual context.');
    expect(getByRole(container, 'button', {name: 'Restore version 1 as new version'})).toBeTruthy();
    expect(getByRole(container, 'button', {name: 'Save user-provided context'})).toBeTruthy();
    expect(container.textContent).toContain('Existing manual note.');
    expect(container.textContent).toContain('Generated company summary remains visible.');
  });

  it('renders advisor rows inside a RecordTable and places raw evidence basis codes behind disclosure', async () => {
    apiMock.mockImplementation(async (path: string) => {
      const url = apiPath(path);
      return reportFor(
        url.searchParams.get('start_date')!,
        url.searchParams.get('end_date')!,
        [phoneScreenCompany],
      );
    });
    await act(async () => root.render(<CompanyAdvisorReport profileId="profile-1"/>));
    await flush();
    expect(getByRole(container, 'table', {name: 'Company advisor report summary'})).toBeTruthy();
    const details = container.querySelector('details.company-advisor-basis') as HTMLDetailsElement | null;
    expect(details).toBeTruthy();
    expect(details!.open).toBe(false);
    expect(details!.textContent).toContain('PERSISTED_APPLICATION_RECORDS');
    expect(details!.textContent).toContain('USER_REPORTED_APPLICATION_PIPELINE_STATUS');
    expect(container.querySelector('.company-advisor-window')?.textContent)
      .toContain('persisted application records');
  });
});
