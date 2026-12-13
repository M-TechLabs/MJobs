// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { CompanySave, createCompanySaveClient, type CompanySaveClient, type CompanySaveReadback } from './company-save';
import { createCompanyPreferenceClient } from './company-preferences-client';

const binding = { profileId: 'profile/one', companyId: 'company one', jobId: 'job-1',
  postingId: 'posting-1', candidateId: 'candidate-1', profileVersion: 'a'.repeat(64), companyName: 'Example Co' };
const empty: CompanySaveReadback = { profile_id: binding.profileId, company_id: binding.companyId,
  saved: false, profile_version: null, job_id: null, posting_id: null, candidate_id: null,
  updated_at: null, discovery: { request_id: null, status: 'NOT_QUEUED', reason: null } };
const saved: CompanySaveReadback = { ...empty, saved: true, profile_version: binding.profileVersion,
  job_id: binding.jobId, posting_id: binding.postingId, candidate_id: binding.candidateId,
  updated_at: '2026-12-13T12:00:00Z' };
let root: Root | undefined;
let host: HTMLDivElement | undefined;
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
    const fetchMock = vi.fn(async () => new Response(JSON.stringify(++calls === 2 ? { ...empty, replayed: false } : empty), { status: 200 }));
    vi.stubGlobal('fetch', fetchMock); vi.stubGlobal('crypto', { randomUUID: () => `request-${++idCalls}` });
    const client = createCompanySaveClient();
    const node = await mount(client);
    await act(async () => { node.querySelector('button')?.click(); });
    expect(fetchMock).toHaveBeenCalledTimes(3); // initial GET, explicit PUT, authoritative GET
    expect(fetchMock.mock.calls[1][0]).toBe('/profiles/profile%2Fone/companies/company%20one/saved');
    expect(JSON.parse((fetchMock.mock.calls[1][1] as RequestInit).body as string)).toEqual({
      profile_version: binding.profileVersion, job_id: binding.jobId, posting_id: binding.postingId,
      candidate_id: binding.candidateId, request_id: 'request-1', saved: true,
    });
  });

  it('does not offer an action for stale or foreign read envelopes', async () => {
    const foreign = { ...empty, company_id: 'other-company' };
    const client: CompanySaveClient = { get: vi.fn(async () => foreign), set: vi.fn() };
    const node = await mount(client);
    expect(node.querySelector('button')?.disabled).toBe(true);
    expect(client.set).not.toHaveBeenCalled();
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
      '/profiles/profile%2Fone/company-preferences/company%20one',
      '/profiles/profile%2Fone/companies/company%20one/saved',
    ]);
  });
});
