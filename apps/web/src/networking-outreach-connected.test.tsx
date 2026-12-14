// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot} from 'react-dom/client';
import {fireEvent, getByLabelText, getByRole, queryByRole, waitFor} from '@testing-library/dom';
import {describe, expect, it} from 'vitest';
import {NetworkingOutreachConnected, eligibleFacts} from './networking-outreach-connected';
import {networkingDraftPath, type NetworkingOutreachDraft} from './networking-outreach';

const draft: NetworkingOutreachDraft = {
  schema_version: 1, draft_id: 'draft-1', draft_version: 1, profile_id: 'profile-a',
  profile_version: 'profile-v1', job_id: 'job-a', job_fingerprint: 'job-hash',
  created_at: '2026-12-14T12:00:00Z', selected_fact_ids: ['fact-1'],
  source_refs: ['career_fact:fact-1', 'canonical_job:job-a:job-hash'],
  contact_role_suggestions: ['Recruiter', 'Talent acquisition partner', 'Hiring manager'],
  subject: 'Interest in Engineer at Example Co', body: 'Grounded message', draft_only: true, sent: false,
};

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
      if (url === '/profiles/profile-a/networking-outreach-facts') return new Response(JSON.stringify({profile_id: 'profile-a', facts: [
        {fact_id: 'fact-1', text: 'Improved uptime', source: 'reviewed resume'},
      ]}), {status: 200});
      if (url === networkingDraftPath('profile-a', 'job-a') && init?.method === 'POST') return new Response(JSON.stringify(draft), {status: 201});
      if (url.endsWith('/draft-1')) return new Response(JSON.stringify(draft), {status: 200});
      return new Response(JSON.stringify({schema_version: 1, profile_id: 'profile-a', job_id: 'job-a', drafts: [draft]}), {status: 200});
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
    expect(calls.map(call => call.url)).toContain('/profiles/profile-a/jobs/job-a/networking-outreach-drafts/draft-1');
    expect(calls.some(call => call.init?.method === 'POST' && /send|email/i.test(call.url))).toBe(false);
    expect(queryByRole(host, 'button', {name: /send|email/i})).toBeNull();
    expect(host.textContent).toContain('No message was sent.');
    await act(async () => root.unmount()); host.remove();
  });
});
