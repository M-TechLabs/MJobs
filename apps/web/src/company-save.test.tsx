// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { CompanySave, createCompanySaveClient, type CompanySaveClient, type CompanySaveReadback } from './company-save';
import { createCompanyPreferenceClient } from './company-preferences-client';

const binding = { profileId: 'profile one', companyId: 'company one', jobId: 'job-1',
  postingId: 'posting-1', candidateId: 'candidate-1', profileVersion: 'a'.repeat(64), companyName: 'Example Co' };
const empty: CompanySaveReadback = { profile_id: binding.profileId, company_id: binding.companyId,
  saved: false, profile_version: null, job_id: null, posting_id: null, candidate_id: null,
  updated_at: null, discovery: { request_id: null, status: 'NOT_QUEUED', reason: null } };
const saved: CompanySaveReadback = { ...empty, saved: true, profile_version: binding.profileVersion,
  job_id: binding.jobId, posting_id: binding.postingId, candidate_id: binding.candidateId,
  updated_at: '2026-12-13T12:00:00Z' };
let root: Root | undefined;
let host: HTMLDivElement | undefined;
beforeEach(() => { vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); });
afterEach(async () => {
  if (root) await act(async () => root?.unmount());
  host?.remove(); root = undefined; host = undefined; vi.unstubAllGlobals();
});

async function mount(client: CompanySaveClient, props = binding) {
  host = document.createElement('div'); document.body.append(host); root = createRoot(host);
  await act(async () => root?.render(<CompanySave {...props} client={client} />));
  return host;
}
const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
};

describe('CompanySave', () => {
  it('mounts and reloads through GET only, and enables an action only after exact scoped readback', async () => {
    const client: CompanySaveClient = { get: vi.fn(async () => empty), set: vi.fn() };
    const node = await mount(client);
    expect(client.get).toHaveBeenCalledExactlyOnceWith(binding.profileId, binding.companyId);
    expect(client.set).not.toHaveBeenCalled();
    expect(node.querySelector('button')?.disabled).toBe(false);
    await act(async () => root?.unmount());
    root = createRoot(node);
    await act(async () => root?.render(<CompanySave {...binding} client={client} />));
    expect(client.get).toHaveBeenCalledTimes(2);
    expect(client.set).not.toHaveBeenCalled();
  });

  it('sends the exact encoded scoped request and body on explicit click', async () => {
    let idCalls = 0;
    let calls = 0;
    const fetchMock = vi.fn(async (_path: RequestInfo | URL, _init?: RequestInit) => {
      calls += 1;
      const body = calls === 1 ? empty : calls === 2 ? { ...saved, replayed: false } : saved;
      return new Response(JSON.stringify(body), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock); vi.stubGlobal('crypto', { randomUUID: () => `request-${++idCalls}` });
    const client = createCompanySaveClient();
    const node = await mount(client);
    await act(async () => { node.querySelector('button')?.click(); });
    expect(fetchMock).toHaveBeenCalledTimes(3); // initial GET, explicit PUT, authoritative GET
    expect(fetchMock.mock.calls[1][0]).toBe('/profiles/profile%20one/companies/company%20one/saved');
    expect(JSON.parse((fetchMock.mock.calls[1][1] as RequestInit).body as string)).toEqual({
      profile_version: binding.profileVersion, job_id: binding.jobId, posting_id: binding.postingId,
      candidate_id: binding.candidateId, request_id: 'request-1', saved: true,
    });
  });

  it('preserves leading and trailing spaces in profile and company route identifiers', async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({
      ...empty, profile_id: ' fixture ', company_id: ' company ',
    }), { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);
    await createCompanySaveClient().get(' fixture ', ' company ');
    expect(fetchMock).toHaveBeenCalledExactlyOnceWith(
      '/profiles/%20fixture%20/companies/%20company%20/saved',
      expect.objectContaining({ headers: expect.objectContaining({ 'Content-Type': 'application/json' }) }),
    );
  });

  it('disables a submission for identities that cannot round-trip as path segments', async () => {
    const client: CompanySaveClient = { get: vi.fn(), set: vi.fn() };
    const node = await mount(client, { ...binding, profileId: 'profile/one' });
    expect(node.querySelector('button')?.disabled).toBe(true);
    expect(client.get).not.toHaveBeenCalled();
    expect(client.set).not.toHaveBeenCalled();
  });

  it('does not offer an action for stale or foreign read envelopes', async () => {
    const foreign = { ...empty, company_id: 'other-company' };
    const client: CompanySaveClient = { get: vi.fn(async () => foreign), set: vi.fn() };
    const node = await mount(client);
    expect(node.querySelector('button')?.disabled).toBe(true);
    expect(client.set).not.toHaveBeenCalled();
  });

  it('keeps the action disabled until every current profile and source binding is available', async () => {
    const client: CompanySaveClient = { get: vi.fn(async () => empty), set: vi.fn() };
    const node = await mount(client, { ...binding, postingId: '', candidateId: '' });
    expect(client.get).not.toHaveBeenCalled();
    expect(node.querySelector('button')?.disabled).toBe(true);
    expect(node.textContent).toContain('current profile version and selected source are required');
  });

  it('allows a new explicit transition using the current job binding when saved GET provenance is historical', async () => {
    const current = { ...binding, jobId: 'job-current', postingId: 'posting-current', candidateId: 'candidate-current' };
    const historical = { ...saved, profile_version: 'b'.repeat(64), job_id: 'job-previous',
      posting_id: 'posting-previous', candidate_id: 'candidate-previous' };
    const writeReadback: CompanySaveReadback = { ...empty, saved: false,
      profile_version: current.profileVersion, job_id: current.jobId, posting_id: current.postingId,
      candidate_id: current.candidateId, updated_at: '2026-12-14T12:00:00Z' };
    const client: CompanySaveClient = {
      get: vi.fn().mockResolvedValueOnce(historical).mockResolvedValueOnce(writeReadback),
      set: vi.fn().mockResolvedValue({ ...writeReadback, replayed: false }),
    };
    const node = await mount(client, current);
    expect(node.textContent).toContain('Company is saved for this profile');
    const button = node.querySelector('button')!;
    expect(button.textContent).toBe('Unsave company');
    expect(button.disabled).toBe(false);
    await act(async () => button.click());
    expect(client.set).toHaveBeenCalledExactlyOnceWith(current.profileId, current.companyId, {
      profile_version: current.profileVersion, job_id: current.jobId, posting_id: current.postingId,
      candidate_id: current.candidateId, request_id: expect.any(String), saved: false,
    });
    expect(node.textContent).toContain('Company is not saved for this profile');
    expect(node.querySelector('[role="alert"]')).toBeNull();
  });

  it('allows a new explicit transition at the current profile revision when saved GET has an older revision', async () => {
    const current = { ...binding, profileVersion: 'c'.repeat(64) };
    const historical = { ...saved, profile_version: binding.profileVersion };
    const writeReadback: CompanySaveReadback = { ...empty, saved: false,
      profile_version: current.profileVersion, job_id: current.jobId, posting_id: current.postingId,
      candidate_id: current.candidateId, updated_at: '2026-12-14T12:01:00Z' };
    const client: CompanySaveClient = {
      get: vi.fn().mockResolvedValueOnce(historical).mockResolvedValueOnce(writeReadback),
      set: vi.fn().mockResolvedValue({ ...writeReadback, replayed: false }),
    };
    const node = await mount(client, current);
    expect(node.querySelector('button')?.disabled).toBe(false);
    await act(async () => { node.querySelector('button')?.click(); });
    expect((client.set as ReturnType<typeof vi.fn>).mock.calls[0][2]).toMatchObject({
      profile_version: current.profileVersion, job_id: current.jobId,
      posting_id: current.postingId, candidate_id: current.candidateId, saved: false,
    });
    expect(node.textContent).toContain('Company is not saved for this profile');
  });

  it('does not accept a write receipt whose transition context differs from the current request', async () => {
    const historical = { ...saved, job_id: 'job-previous', posting_id: 'posting-previous',
      candidate_id: 'candidate-previous' };
    const mismatchedReceipt = { ...saved, saved: false, job_id: 'job-other', replayed: false };
    const client: CompanySaveClient = {
      get: vi.fn(async () => historical), set: vi.fn(async () => mismatchedReceipt),
    };
    const node = await mount(client);
    await act(async () => { node.querySelector('button')?.click(); });
    expect(client.set).toHaveBeenCalledExactlyOnceWith(binding.profileId, binding.companyId,
      expect.objectContaining({ job_id: binding.jobId, posting_id: binding.postingId,
        candidate_id: binding.candidateId, profile_version: binding.profileVersion, saved: false }));
    expect(client.get).toHaveBeenCalledExactlyOnceWith(binding.profileId, binding.companyId);
    expect(node.textContent).toContain('Company is saved for this profile');
    expect(node.textContent).toContain('last confirmed state remains shown');
    expect(node.querySelector('[role="alert"]')?.textContent).toBe(
      'Company save could not be confirmed. The last confirmed state remains shown.',
    );
  });

  it('continues to reject GET envelopes for a foreign profile or company', async () => {
    for (const foreign of [
      { ...empty, profile_id: 'profile-other' },
      { ...empty, company_id: 'company-other' },
    ]) {
      const client: CompanySaveClient = { get: vi.fn(async () => foreign), set: vi.fn() };
      const node = await mount(client);
      expect(node.querySelector('button')?.disabled).toBe(true);
      expect(client.set).not.toHaveBeenCalled();
      await act(async () => root?.unmount());
      root = undefined; host?.remove(); host = undefined;
    }
  });

  it('keeps the action disabled for an unknown or internally inconsistent discovery envelope', async () => {
    for (const invalid of [
      { ...empty, discovery: { request_id: null, status: 'UNKNOWN', reason: null } },
      { ...empty, discovery: { request_id: 'request-1', status: 'NOT_QUEUED', reason: null } },
      { ...empty, discovery: { request_id: 'request-1', status: 'NEEDS_ORIGIN_REVIEW', reason: null } },
    ]) {
      const client: CompanySaveClient = { get: vi.fn(async () => invalid), set: vi.fn() };
      const node = await mount(client);
      expect(node.querySelector('button')?.disabled).toBe(true);
      expect(client.set).not.toHaveBeenCalled();
      await act(async () => root?.unmount());
      root = undefined; host?.remove(); host = undefined;
    }
  });

  it('discards a late read when profile, company, job, or source binding changes', async () => {
    const first = deferred<CompanySaveReadback>();
    const nextBinding = { ...binding, companyId: 'company-2', jobId: 'job-2', postingId: 'posting-2', candidateId: 'candidate-2' };
    const client: CompanySaveClient = { get: vi.fn((_profile, company) => company === binding.companyId ? first.promise : Promise.resolve({ ...empty,
      company_id: nextBinding.companyId })), set: vi.fn() };
    const node = await mount(client);
    await act(async () => root?.render(<CompanySave {...nextBinding} client={client} />));
    await act(async () => first.resolve(saved));
    expect(node.textContent).toContain('not saved');
    expect(node.querySelector('button')?.disabled).toBe(false);
  });

  it('keeps distinct exact owner tuples separate when an identifier contains a delimiter', async () => {
    const firstBinding = { ...binding, profileId: 'a\u0000b', companyId: 'c' };
    const nextBinding = { ...binding, profileId: 'a', companyId: 'b\u0000c' };
    const first = deferred<CompanySaveReadback>();
    const client: CompanySaveClient = {
      get: vi.fn((profileId, companyId) => profileId === firstBinding.profileId ? first.promise :
        Promise.resolve({ ...empty, profile_id: profileId, company_id: companyId })),
      set: vi.fn(),
    };
    const node = await mount(client, firstBinding);

    await act(async () => root?.render(<CompanySave {...nextBinding} client={client} />));
    await act(async () => first.resolve({ ...saved, profile_id: firstBinding.profileId, company_id: firstBinding.companyId }));

    expect(client.get).toHaveBeenLastCalledWith(nextBinding.profileId, nextBinding.companyId);
    expect(node.textContent).toContain('Company is not saved for this profile.');
  });

  it('does not carry an uncertain write identity to a different exact owner tuple', async () => {
    const fetchMock = vi.fn(async (_path: RequestInfo | URL, _init?: RequestInit) =>
      new Response(JSON.stringify({ detail: 'unavailable' }), { status: 503 }));
    vi.stubGlobal('fetch', fetchMock);
    const client = createCompanySaveClient();
    const request = { profile_version: binding.profileVersion, job_id: binding.jobId, posting_id: binding.postingId,
      candidate_id: binding.candidateId, request_id: 'request-1', saved: true };

    await expect(client.set('a\u0000b', 'c', request)).rejects.toThrow();
    await expect(client.set('a', 'b\u0000c', { ...request, request_id: 'request-2' })).rejects.toThrow();

    expect(fetchMock.mock.calls.map(([, init]) => JSON.parse(init?.body as string).request_id))
      .toEqual(['request-1', 'request-2']);
  });

  it('preserves the last confirmed state on refusal and reuses the exact retry intent', async () => {
    const client: CompanySaveClient = { get: vi.fn().mockResolvedValue(empty), set: vi.fn().mockRejectedValue(new Error('private failure detail')) };
    const node = await mount(client);
    await act(async () => { node.querySelector('button')?.click(); });
    expect(node.textContent).toContain('Company is not saved');
    expect(node.textContent).toContain('last confirmed state remains shown');
    expect(node.querySelector('button')?.textContent).toContain('Retry save company');
    expect(client.set).toHaveBeenCalledTimes(1);
    const request = (client.set as ReturnType<typeof vi.fn>).mock.calls[0][2];
    await act(async () => { node.querySelector('button')?.click(); });
    expect((client.set as ReturnType<typeof vi.fn>).mock.calls[1][2]).toEqual(request);
    expect(node.textContent).not.toContain('private failure detail');
  });

  it('does not let a historical replay receipt replace current GET state', async () => {
    const client: CompanySaveClient = { get: vi.fn().mockResolvedValueOnce(empty).mockResolvedValueOnce(empty),
      set: vi.fn().mockResolvedValue({ ...saved, replayed: true }) };
    const node = await mount(client);
    await act(async () => { node.querySelector('button')?.click(); });
    expect(node.textContent).toContain('Company is not saved');
    expect(node.textContent).not.toContain('Company is saved for this profile');
  });

  it('keeps preference and company save endpoints independent', async () => {
    const calls: string[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input); calls.push(url);
      const body = url.includes('/company-preferences/')
        ? { profile_id: binding.profileId, company_id: binding.companyId, status: 'NEUTRAL', updated_at: null }
        : empty;
      return new Response(JSON.stringify(body), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);
    await createCompanyPreferenceClient().get(binding.profileId, binding.companyId);
    await createCompanySaveClient().get(binding.profileId, binding.companyId);
    expect(calls).toEqual([
      '/profiles/profile%20one/company-preferences/company%20one',
      '/profiles/profile%20one/companies/company%20one/saved',
    ]);
  });
});
