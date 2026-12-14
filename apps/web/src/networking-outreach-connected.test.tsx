// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot} from 'react-dom/client';
import {fireEvent, getByLabelText, getByRole, getByText, queryByRole, queryByText, waitFor} from '@testing-library/dom';
import {describe, expect, it} from 'vitest';
import {NetworkingOutreachConnected, eligibleFacts} from './networking-outreach-connected';
import {networkingDraftPath, type NetworkingOutreachDraft} from './networking-outreach';

const draft: NetworkingOutreachDraft = {
  schema_version: 1, draft_id: 'draft-1', draft_version: 1, profile_id: 'profile-a',
  profile_version: 'profile-v1', job_id: 'job-a', job_fingerprint: 'a'.repeat(64),
  created_at: '2026-12-14T12:00:00Z', selected_fact_ids: ['fact-1'],
  source_refs: ['canonical_job:job-a:' + 'a'.repeat(64), 'career_fact:fact-1'],
  contact_role_suggestions: ['Recruiter', 'Talent acquisition partner', 'Hiring manager'],
  subject: 'Interest in Engineer at Example Co', body: 'Grounded message', draft_only: true, sent: false,
};

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return {promise, resolve, reject};
}

function scopedResponse(url: string) {
  const profile = url.match(/^\/profiles\/([^/]+)\/networking-outreach-facts$/)?.[1];
  const history = url.match(/^\/profiles\/([^/]+)\/jobs\/([^/]+)\/networking-outreach-drafts$/);
  if (profile) return new Response(JSON.stringify({profile_id: profile, profile_version: 'profile-v1', facts: [
    {fact_id: `fact-${profile}`, text: `Verified fact ${profile}`, source: 'reviewed resume'},
  ]}), {status: 200});
  if (history) {
    const [_, profileId, jobId] = history;
    const rows = profileId === 'profile-a' && jobId === 'job-a' ? [draft] : [];
    return new Response(JSON.stringify({schema_version: 1, profile_id: profileId, job_id: jobId,
      profile_version: 'profile-v1', job_fingerprint: 'a'.repeat(64), drafts: rows}), {status: 200});
  }
  return new Response('{}', {status: 404});
}

async function renderScoped(host: HTMLElement, root: ReturnType<typeof createRoot>, profileId: string, jobId: string, fetcher: typeof fetch) {
  await act(async () => { root.render(<NetworkingOutreachConnected profileId={profileId} jobId={jobId}
    jobTitle="Engineer" companyName="Example Co" fetcher={fetcher}/>); });
  await waitFor(() => expect(getByText(host, `Verified fact ${profileId}`)).toBeTruthy());
}

describe('networking outreach client', () => {
  it('encodes selected profile/job paths and filters facts to verified approved sources', () => {
    expect(networkingDraftPath('profile / 1', 'job?2')).toBe('/profiles/profile%20%2F%201/jobs/job%3F2/networking-outreach-drafts');
    expect(eligibleFacts({profile_id: 'p', facts: [
      {fact_id: 'ok', text: 'Verified', source: 'resume'},
      {fact_id: 'duplicate', text: 'Duplicate ID', source: 'resume'},
      {fact_id: 'duplicate', text: 'Duplicate ID again', source: 'resume'},
      {fact_id: '', text: 'Invalid', source: 'resume'},
    ]}, 'p')).toEqual([{fact_id: 'ok', text: 'Verified', source: 'resume'}]);
  });

  it('creates and verifies exact persisted readback without any send action', async () => {
    const calls: Array<{url: string; init?: RequestInit}> = [];
    const fetcher = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input); calls.push({url, init});
      if (url === '/profiles/profile-a/networking-outreach-facts') return new Response(JSON.stringify({profile_id: 'profile-a', profile_version: 'profile-v1', facts: [
        {fact_id: 'fact-1', text: 'Improved uptime', source: 'reviewed resume'},
      ]}), {status: 200});
      if (url === networkingDraftPath('profile-a', 'job-a') && init?.method === 'POST') return new Response(JSON.stringify(draft), {status: 201});
      if (url.endsWith('/draft-1')) return new Response(JSON.stringify(draft), {status: 200});
      return new Response(JSON.stringify({schema_version: 1, profile_id: 'profile-a', job_id: 'job-a',
        profile_version: 'profile-v1', job_fingerprint: 'a'.repeat(64), drafts: [draft]}), {status: 200});
    };
    const host = document.createElement('div'); document.body.append(host);
    const root = createRoot(host);
    await act(async () => { root.render(<NetworkingOutreachConnected profileId="profile-a" jobId="job-a"
      jobTitle="Engineer" companyName="Example Co" fetcher={fetcher}/>); });
    await waitFor(() => expect(getByLabelText(host, 'Networking outreach drafts')).toBeTruthy());
    const checkbox = getByRole(host, 'checkbox');
    await act(async () => { fireEvent.click(checkbox); });
    await act(async () => { fireEvent.click(getByRole(host, 'button', {name: 'Create networking draft'})); });
    await waitFor(() => expect(getByRole(host, 'heading', {name: 'Draft only · Version 1'})).toBeTruthy());
    const post = calls.find(call => call.init?.method === 'POST')!;
    const payload = JSON.parse(String(post.init?.body));
    expect(payload).toMatchObject({selected_fact_ids: ['fact-1'], expected_profile_version: 'profile-v1',
      expected_job_fingerprint: 'a'.repeat(64)});
    expect(payload.request_id).toMatch(/^[0-9a-f-]{36}$/i);
    expect(calls.map(call => call.url)).toContain('/profiles/profile-a/jobs/job-a/networking-outreach-drafts/draft-1');
    expect(calls.some(call => call.init?.method === 'POST' && /send|email/i.test(call.url))).toBe(false);
    expect(queryByRole(host, 'button', {name: /send|email/i})).toBeNull();
    expect(host.textContent).toContain('No message was sent.');
    await act(async () => root.unmount()); host.remove();
  });

  it('ignores a delayed create success after profile scope changes', async () => {
    const pending = deferred<Response>();
    let started!: () => void;
    const postStarted = new Promise<void>(resolve => { started = resolve; });
    const fetcher = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (init?.method === 'POST') { started(); return pending.promise; }
      return scopedResponse(url);
    };
    const host = document.createElement('div'); document.body.append(host);
    const root = createRoot(host);
    await renderScoped(host, root, 'profile-a', 'job-a', fetcher);
    await act(async () => { fireEvent.click(getByRole(host, 'checkbox')); });
    await act(async () => { fireEvent.click(getByRole(host, 'button', {name: 'Create networking draft'})); });
    await postStarted;
    await renderScoped(host, root, 'profile-b', 'job-a', fetcher);
    expect(host.textContent).toContain('Verified fact profile-b');
    await act(async () => {
      pending.resolve(new Response(JSON.stringify(draft), {status: 201}));
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    expect(queryByText(host, draft.subject)).toBeNull();
    expect(queryByRole(host, 'alert')).toBeNull();
    await act(async () => root.unmount()); host.remove();
  });

  it('ignores a delayed create failure after job scope changes', async () => {
    const pending = deferred<Response>();
    let started!: () => void;
    const postStarted = new Promise<void>(resolve => { started = resolve; });
    const fetcher = async (input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === 'POST') { started(); return pending.promise; }
      return scopedResponse(String(input));
    };
    const host = document.createElement('div'); document.body.append(host);
    const root = createRoot(host);
    await renderScoped(host, root, 'profile-a', 'job-a', fetcher);
    await act(async () => { fireEvent.click(getByRole(host, 'checkbox')); });
    await act(async () => { fireEvent.click(getByRole(host, 'button', {name: 'Create networking draft'})); });
    await postStarted;
    await renderScoped(host, root, 'profile-a', 'job-b', fetcher);
    await act(async () => {
      pending.reject(new Error('old job create failed'));
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    await waitFor(() => expect(queryByRole(host, 'alert')).toBeNull());
    expect(queryByText(host, draft.subject)).toBeNull();
    await act(async () => root.unmount()); host.remove();
  });

  it('ignores a delayed open success after profile scope changes', async () => {
    const pending = deferred<Response>();
    const fetcher = async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/draft-1')) return pending.promise;
      return scopedResponse(url);
    };
    const host = document.createElement('div'); document.body.append(host);
    const root = createRoot(host);
    await renderScoped(host, root, 'profile-a', 'job-a', fetcher);
    await act(async () => { fireEvent.click(getByRole(host, 'button', {name: 'Version 1'})); });
    await renderScoped(host, root, 'profile-b', 'job-a', fetcher);
    await act(async () => {
      pending.resolve(new Response(JSON.stringify(draft), {status: 200}));
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    await waitFor(() => expect(host.textContent).toContain('Verified fact profile-b'));
    expect(queryByText(host, draft.subject)).toBeNull();
    expect(queryByRole(host, 'alert')).toBeNull();
    await act(async () => root.unmount()); host.remove();
  });

  it('ignores a delayed open failure after job scope changes', async () => {
    const pending = deferred<Response>();
    const fetcher = async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/draft-1')) return pending.promise;
      return scopedResponse(url);
    };
    const host = document.createElement('div'); document.body.append(host);
    const root = createRoot(host);
    await renderScoped(host, root, 'profile-a', 'job-a', fetcher);
    await act(async () => { fireEvent.click(getByRole(host, 'button', {name: 'Version 1'})); });
    await renderScoped(host, root, 'profile-a', 'job-b', fetcher);
    await act(async () => {
      pending.reject(new Error('old job read failed'));
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    await waitFor(() => expect(queryByRole(host, 'alert')).toBeNull());
    expect(queryByText(host, draft.subject)).toBeNull();
    await act(async () => root.unmount()); host.remove();
  });

  it('rejects an old successful create after A-B-A and gives the new scope a new request identity', async () => {
    const pending = deferred<Response>();
    let started!: () => void;
    const postStarted = new Promise<void>(resolve => { started = resolve; });
    const staleDraft = {...draft, draft_id: 'stale-a-draft', subject: 'Stale A-B-A response'};
    const currentDraft = {...draft, draft_id: 'current-a-draft', draft_version: 2};
    const posts: Array<{body: Record<string, unknown>; signal?: AbortSignal}> = [];
    const fetcher = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (init?.method === 'POST') {
        posts.push({body: JSON.parse(String(init.body)), signal: init.signal as AbortSignal | undefined});
        if (posts.length === 1) { started(); return pending.promise; }
        return new Response(JSON.stringify(currentDraft), {status: 201});
      }
      if (url.endsWith('/current-a-draft')) return new Response(JSON.stringify(currentDraft), {status: 200});
      const scoped = scopedResponse(url);
      if (url === networkingDraftPath('profile-a', 'job-a') && posts.length > 1) {
        return new Response(JSON.stringify({schema_version: 1, profile_id: 'profile-a', job_id: 'job-a',
          profile_version: 'profile-v1', job_fingerprint: 'a'.repeat(64), drafts: [draft, currentDraft]}), {status: 200});
      }
      return scoped;
    };
    const host = document.createElement('div'); document.body.append(host);
    const root = createRoot(host);
    await renderScoped(host, root, 'profile-a', 'job-a', fetcher);
    await act(async () => { fireEvent.click(getByRole(host, 'checkbox')); });
    await act(async () => { fireEvent.click(getByRole(host, 'button', {name: 'Create networking draft'})); });
    await postStarted;
    const firstRequestId = posts[0].body.request_id;

    await renderScoped(host, root, 'profile-b', 'job-a', fetcher);
    expect(queryByText(host, draft.subject)).toBeNull();
    expect(queryByRole(host, 'alert')).toBeNull();
    await renderScoped(host, root, 'profile-a', 'job-a', fetcher);
    await act(async () => { fireEvent.click(getByRole(host, 'checkbox')); });
    await act(async () => { fireEvent.click(getByRole(host, 'button', {name: 'Create networking draft'})); });
    await waitFor(() => expect(getByRole(host, 'heading', {name: 'Draft only · Version 2'})).toBeTruthy());
    expect(posts).toHaveLength(2);
    expect(posts[1].body.request_id).not.toBe(firstRequestId);
    expect(posts[0].signal?.aborted).toBe(true);

    await act(async () => {
      pending.resolve(new Response(JSON.stringify(staleDraft), {status: 201}));
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    expect(queryByText(host, staleDraft.subject)).toBeNull();
    expect(queryByRole(host, 'alert')).toBeNull();
    expect(getByRole(host, 'heading', {name: 'Draft only · Version 2'})).toBeTruthy();
    await act(async () => root.unmount()); host.remove();
  });

  it('aborts owned application readback when the connected view unmounts', async () => {
    const pending = deferred<Response>();
    let started!: () => void;
    const readbackStarted = new Promise<void>(resolve => { started = resolve; });
    let readbackSignal: AbortSignal | undefined;
    const fetcher = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith('/draft-1')) {
        readbackSignal = init?.signal as AbortSignal | undefined;
        started();
        return pending.promise;
      }
      return scopedResponse(String(input));
    };
    const host = document.createElement('div'); document.body.append(host);
    const root = createRoot(host);
    await renderScoped(host, root, 'profile-a', 'job-a', fetcher);
    await act(async () => { fireEvent.click(getByRole(host, 'button', {name: 'Version 1'})); });
    await readbackStarted;
    await act(async () => root.unmount());
    expect(readbackSignal?.aborted).toBe(true);
    await act(async () => {
      pending.resolve(new Response(JSON.stringify({...draft, subject: 'Late unmounted response'}), {status: 201}));
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    expect(host.textContent).toBe('');
    host.remove();
  });

  it('reuses the request identity after an uncertain failure and creates a fresh identity for a new action', async () => {
    const calls: Array<{url: string; init?: RequestInit}> = [];
    let posts = 0;
    const fetcher = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input); calls.push({url, init});
      if (url === '/profiles/profile-a/networking-outreach-facts') return new Response(JSON.stringify({
        profile_id: 'profile-a', profile_version: 'profile-v1', facts: [{fact_id: 'fact-1', text: 'Verified', source: 'resume'}],
      }), {status: 200});
      if (url === networkingDraftPath('profile-a', 'job-a') && init?.method === 'POST') {
        posts += 1;
        if (posts === 1) throw new Error('synthetic lost response');
        return new Response(JSON.stringify({...draft, draft_id: `draft-${posts}`, draft_version: posts}), {status: 201});
      }
      if (url.endsWith('/draft-2')) return new Response(JSON.stringify({...draft, draft_id: 'draft-2', draft_version: 2}), {status: 200});
      if (url.endsWith('/draft-3')) return new Response(JSON.stringify({...draft, draft_id: 'draft-3', draft_version: 3}), {status: 200});
      const rows = posts >= 3 ? [draft, {...draft, draft_id: 'draft-2', draft_version: 2}, {...draft, draft_id: 'draft-3', draft_version: 3}]
        : posts >= 2 ? [draft, {...draft, draft_id: 'draft-2', draft_version: 2}] : [draft];
      return new Response(JSON.stringify({schema_version: 1, profile_id: 'profile-a', job_id: 'job-a',
        profile_version: 'profile-v1', job_fingerprint: 'a'.repeat(64), drafts: rows}), {status: 200});
    };
    const host = document.createElement('div'); document.body.append(host);
    const root = createRoot(host);
    await act(async () => { root.render(<NetworkingOutreachConnected profileId="profile-a" jobId="job-a"
      jobTitle="Engineer" companyName="Example Co" fetcher={fetcher}/>); });
    await waitFor(() => expect(getByRole(host, 'checkbox')).toBeTruthy());
    await act(async () => { fireEvent.click(getByRole(host, 'checkbox')); });
    const createButton = () => getByRole(host, 'button', {name: 'Create networking draft'});
    await act(async () => { fireEvent.click(createButton()); });
    await waitFor(() => expect(queryByRole(host, 'alert')).toBeTruthy());
    await act(async () => { fireEvent.click(createButton()); });
    await waitFor(() => expect(getByRole(host, 'heading', {name: 'Draft only · Version 2'})).toBeTruthy());
    await act(async () => { fireEvent.click(createButton()); });
    await waitFor(() => expect(getByRole(host, 'heading', {name: 'Draft only · Version 3'})).toBeTruthy());
    const posted = calls.filter(call => call.init?.method === 'POST').map(call => JSON.parse(String(call.init?.body)));
    expect(posted).toHaveLength(3);
    expect(posted[0].request_id).toBe(posted[1].request_id);
    expect(posted[2].request_id).not.toBe(posted[1].request_id);
    expect(posted.every(value => value.expected_profile_version === 'profile-v1'
      && value.expected_job_fingerprint === 'a'.repeat(64))).toBe(true);
    await act(async () => root.unmount()); host.remove();
  });
});
