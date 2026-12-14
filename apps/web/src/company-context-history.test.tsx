// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import {fireEvent, getByRole, queryByRole} from '@testing-library/dom';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';

const apiMock = vi.hoisted(() => vi.fn());
vi.mock('./api', () => ({api: apiMock}));
import {CompanySources} from './company-sources';

const original = {
  id: 'context-v1', version: 1, content: 'Earlier synthetic company snapshot.',
  content_origin: 'USER_PROVIDED' as const, content_status: 'UNVERIFIED' as const,
  source_url: 'https://careers.example/about', identity_status: 'VERIFIED' as const,
  content_sha256: 'a'.repeat(64), user_reviewed: true, user_approved: true,
};
const current = {...original, id: 'context-v2', version: 2, content: 'Current synthetic snapshot.'};
const source = {
  id: 'source-1', company_id: 'company-1', profile_id: 'profile-1', profile_company_associated: true,
  company_name: 'Synthetic Employer', official_domain: 'careers.example', career_url: 'https://careers.example/jobs',
  provider: 'fixture', tenant: 'synthetic', collection_strategy: 'FIXTURE', confidence: 1,
  priority: 'NORMAL', enabled: true, origin: 'USER_WATCHED', discovered_automatically: false,
  status: 'ENABLED', jobs_found: 0, relevant_jobs: 0, applications: 0, last_checked: null, next_check: null,
  provenance: {events: [], tenant_evidence: [], source_linked_history_available: false},
  company_contexts: [current, original],
};

let container: HTMLDivElement;
let root: Root;

beforeEach(async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('crypto', {randomUUID: vi.fn(() => 'restore-request-1')});
  apiMock.mockReset();
  apiMock.mockResolvedValue({notes: [], history: []});
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
  await act(async () => root.render(<CompanySources rows={[source]} busy={false} profileSelected onSet={async () => {}}/>));
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
});

describe('company context revision history', () => {
  it('restores an older snapshot as a new version and leaves it unapproved', async () => {
    const saved = {...original, id: 'context-v3', version: 3, user_reviewed: false, user_approved: false};
    apiMock.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path.endsWith('/tracking')) return {notes: [], history: []};
      expect(path).toBe('/company-sources/source-1/contexts');
      expect(init?.method).toBe('POST');
      return saved;
    });

    const button = getByRole(container, 'button', {name: 'Restore version 1 as new version'});
    await act(async () => { fireEvent.click(button); });

    const request = apiMock.mock.calls.find(([path]) => path === '/company-sources/source-1/contexts');
    expect(JSON.parse(request![1].body as string)).toEqual({
      text: original.content, source_url: original.source_url, request_id: 'restore-request-1',
    });
    expect(container.textContent).toContain('Version 3');
    expect(container.textContent).toContain('Earlier synthetic company snapshot.');
    expect(container.textContent).toContain('Restore version 2 as new version');
    const restoredRows = [...container.querySelectorAll('li')]
      .filter(item => item.textContent?.includes('Version 3'));
    expect(restoredRows).toHaveLength(1);
    const restoredItem = restoredRows[0];
    expect(restoredItem.textContent).toContain('Version 3');
    expect(restoredItem.textContent).not.toContain('Reviewed and approved for job-specific letters.');
    expect((getByRole(restoredItem, 'checkbox') as HTMLInputElement).checked).toBe(false);
    expect(getByRole(restoredItem, 'button', {name: 'Approve context'})).toBeTruthy();
    const earlierRows = [...container.querySelectorAll('li')]
      .filter(item => item.textContent?.includes('Version 1'));
    expect(earlierRows).toHaveLength(1);
    expect(earlierRows[0].textContent).toContain('Reviewed and approved for job-specific letters.');
    expect(queryByRole(container, 'button', {name: 'Restore version 3 as new version'})).toBeNull();
  });

  it('keeps a failed restore retryable with the same request ID and reports the failure', async () => {
    let fail = true;
    apiMock.mockImplementation(async (path: string) => {
      if (path.endsWith('/tracking')) return {notes: [], history: []};
      if (fail) { fail = false; throw new Error('Context save unavailable'); }
      return {...original, id: 'context-v3', version: 3, user_reviewed: false, user_approved: false};
    });
    const button = getByRole(container, 'button', {name: 'Restore version 1 as new version'});

    await act(async () => { fireEvent.click(button); });
    expect(getByRole(container, 'alert').textContent).toBe('Context save unavailable');
    expect(container.textContent).not.toContain('Version 3');
    await act(async () => { fireEvent.click(button); });

    const requests = apiMock.mock.calls.filter(([path]) => path === '/company-sources/source-1/contexts');
    expect(requests).toHaveLength(2);
    expect(JSON.parse(requests[0][1].body as string).request_id)
      .toBe(JSON.parse(requests[1][1].body as string).request_id);
    expect(container.textContent).toContain('Version 3');
  });
});
