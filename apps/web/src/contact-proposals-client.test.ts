import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const apiMock = vi.hoisted(() => vi.fn());
vi.mock('./api', () => ({api: apiMock}));

import { createContactProposalsClient } from './contact-proposals-client';

const scope = {
  company_id: 'cmp-1',
  company_purpose: 'Hiring team review',
  job_id: 'job-1',
  job_role: 'Staff Engineer',
};

describe('contact proposals API client', () => {
  beforeEach(() => {
    apiMock.mockReset();
    let counter = 0;
    vi.stubGlobal('crypto', {randomUUID: () => `request-${++counter}`});
  });
  afterEach(() => { vi.unstubAllGlobals(); });

  it('encodes profile and proposal paths for list, review, and dismissal', async () => {
    apiMock.mockResolvedValueOnce({profile_id: 'profile / A', proposals: []})
      .mockResolvedValueOnce({id: 'prop/1', profile_id: 'profile / A'})
      .mockResolvedValueOnce({id: 'prop/1', profile_id: 'profile / A', dismissed_at: '2026-12-19T19:00:00Z'});
    const client = createContactProposalsClient();
    await client.list('profile / A');
    expect(apiMock.mock.calls[0][0]).toBe('/profiles/profile%20%2F%20A/contact-proposals');
    expect(apiMock.mock.calls[0][1]).toBeUndefined();

    await client.review('profile / A', 'prop/1', '2026-12-19T19:05:00Z');
    expect(apiMock.mock.calls[1][0]).toBe('/profiles/profile%20%2F%20A/contact-proposals/prop%2F1/review');
    expect(apiMock.mock.calls[1][1].method).toBe('POST');
    const reviewBody = JSON.parse(apiMock.mock.calls[1][1].body);
    expect(reviewBody).toMatchObject({
      user_reviewed: true,
      reviewed_at: '2026-12-19T19:05:00Z',
      request_id: 'request-1',
    });

    await client.dismiss('profile / A', 'prop/1', '2026-12-19T19:00:00Z');
    expect(apiMock.mock.calls[2][0]).toBe('/profiles/profile%20%2F%20A/contact-proposals/prop%2F1/dismiss');
    expect(JSON.parse(apiMock.mock.calls[2][1].body)).toEqual({
      user_reviewed: true,
      dismissed_at: '2026-12-19T19:00:00Z',
    });
  });

  it('retains the same request ID for an unresolved evidence create and clears it after success', async () => {
    const proposal = {id: 'prop-1', profile_id: 'profile-1', request_id: 'request-1'};
    apiMock.mockRejectedValueOnce(new Error('response dropped'))
      .mockResolvedValueOnce({profile_id: 'profile-1', proposals: [proposal]})
      .mockResolvedValueOnce({profile_id: 'profile-1', proposals: [proposal]});
    const client = createContactProposalsClient();
    const evidence = [{
      source_reference: 'https://careers.example.test/team',
      observed_at: '2026-12-19T18:00:00Z',
      attributed_name: 'Riley Example',
      role_excerpt: 'Hiring manager',
    }];
    await expect(client.createEvidence('profile-1', scope, evidence)).rejects.toThrow('response dropped');
    const firstBody = JSON.parse(apiMock.mock.calls[0][1].body);
    expect(firstBody.request_id).toBe('request-1');
    expect(firstBody.evidence[0]).toMatchObject({
      profile_id: 'profile-1',
      ...scope,
      source_reference: 'https://careers.example.test/team',
      observed_at: '2026-12-19T18:00:00Z',
      attributed_name: 'Riley Example',
      role_excerpt: 'Hiring manager',
    });
    expect(firstBody).toMatchObject(scope);

    await client.createEvidence('profile-1', scope, evidence);
    const retryBody = JSON.parse(apiMock.mock.calls[1][1].body);
    expect(retryBody.request_id).toBe('request-1');
    expect(apiMock.mock.calls[1][0]).toBe('/profiles/profile-1/contact-proposals');

    await client.createEvidence('profile-1', scope, evidence);
    expect(JSON.parse(apiMock.mock.calls[2][1].body).request_id).toBe('request-2');
    expect(apiMock.mock.calls.filter(call => call[1]?.method === 'POST')).toHaveLength(3);
  });

  it('reuses the pending request ID for the same public-source payload and preserves enabled flags', async () => {
    const result = {
      profile_id: 'profile-1',
      request_id: 'request-1',
      sources: [],
      proposals: [],
      outbound_action: 'NONE',
    };
    apiMock.mockRejectedValueOnce(new Error('timeout'))
      .mockResolvedValueOnce(result);
    const client = createContactProposalsClient();
    const sources = [
      {source_id: 'team', source_type: 'EMPLOYER_TEAM_PAGE', url: 'https://careers.example.test/team', enabled: true},
      {source_id: 'people', source_type: 'EMPLOYER_PUBLIC_PAGE', url: 'https://careers.example.test/people', enabled: false},
    ];
    await expect(client.createPublicSources('profile-1', scope, sources)).rejects.toThrow('timeout');
    expect(apiMock.mock.calls[0][0]).toBe('/profiles/profile-1/contact-proposals/public-sources');
    const firstBody = JSON.parse(apiMock.mock.calls[0][1].body);
    expect(firstBody.sources).toEqual(sources);
    expect(firstBody.request_id).toBe('request-1');

    await client.createPublicSources('profile-1', scope, sources);
    expect(JSON.parse(apiMock.mock.calls[1][1].body).request_id).toBe('request-1');
    expect(apiMock.mock.calls.filter(call => call[1]?.method === 'POST')).toHaveLength(2);
  });

  it('keeps one review request ID across retries while using a fresh review ID per proposal', async () => {
    apiMock.mockRejectedValueOnce(new Error('timeout'))
      .mockResolvedValueOnce({id: 'prop-1', profile_id: 'profile-1'})
      .mockResolvedValueOnce({id: 'prop-2', profile_id: 'profile-1'});
    const client = createContactProposalsClient();
    await expect(client.review('profile-1', 'prop-1', '2026-12-19T19:05:00Z')).rejects.toThrow('timeout');
    expect(JSON.parse(apiMock.mock.calls[0][1].body).request_id).toBe('request-1');
    await client.review('profile-1', 'prop-1', '2026-12-19T19:06:00Z');
    expect(JSON.parse(apiMock.mock.calls[1][1].body).request_id).toBe('request-1');
    await client.review('profile-1', 'prop-2', '2026-12-19T19:07:00Z');
    expect(JSON.parse(apiMock.mock.calls[2][1].body).request_id).toBe('request-2');
  });

  it('rejects an empty profile or proposal ID before sending a request', async () => {
    const client = createContactProposalsClient();
    await expect(client.list('   ')).rejects.toThrow('Select a profile');
    await expect(client.review('profile-1', '  ', '2026-12-19T19:05:00Z')).rejects.toThrow('proposal ID');
    expect(apiMock).not.toHaveBeenCalled();
  });
});
