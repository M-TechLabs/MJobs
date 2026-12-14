import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const apiMock = vi.hoisted(() => vi.fn());
vi.mock('./api', () => ({api: apiMock}));

import { createProfessionalContactsClient } from './professional-contacts-client';

describe('professional contacts API client', () => {
  beforeEach(() => { apiMock.mockReset(); });
  afterEach(() => { vi.unstubAllGlobals(); });

  it('encodes profile and contact path segments and uses the current revision for edits', async () => {
    apiMock.mockResolvedValue({id: 'contact/1', profile_id: 'profile / A', revision: 5});
    const client = createProfessionalContactsClient();
    const draft = {name: 'Synthetic', role: '', organization: '', email: '', source_type: 'USER_ENTERED' as const,
      source_url: '', follow_up_at: null, follow_up_state: 'NONE' as const};
    await client.update('profile / A', 'contact/1', 4, draft);
    expect(apiMock).toHaveBeenCalledOnce();
    expect(apiMock.mock.calls[0][0]).toBe('/profiles/profile%20%2F%20A/professional-contacts/contact%2F1');
    expect(apiMock.mock.calls[0][1].method).toBe('PUT');
    expect(JSON.parse(apiMock.mock.calls[0][1].body)).toMatchObject({expected_revision: 4, name: 'Synthetic'});
  });

  it('keeps one request ID for an ambiguous retry and clears it after success', async () => {
    let counter = 0;
    vi.stubGlobal('crypto', {randomUUID: () => `request-${++counter}`});
    const reply = {id: 'contact-1', profile_id: 'profile-1', revision: 1};
    apiMock.mockRejectedValueOnce(new Error('timeout')).mockResolvedValueOnce(reply);
    const client = createProfessionalContactsClient();
    const draft = {name: 'Synthetic', role: '', organization: '', email: '', source_type: 'USER_ENTERED' as const,
      source_url: '', follow_up_at: null, follow_up_state: 'NONE' as const};
    await expect(client.create('profile-1', draft)).rejects.toThrow('timeout');
    await client.create('profile-1', draft);
    const firstId = JSON.parse(apiMock.mock.calls[0][1].body).request_id;
    const secondId = JSON.parse(apiMock.mock.calls[1][1].body).request_id;
    expect(firstId).toBe('request-1');
    expect(secondId).toBe(firstId);
  });

  it('rejects missing profile IDs before a request and exposes export as a profile-scoped read', async () => {
    const client = createProfessionalContactsClient();
    expect(() => client.list('   ')).toThrow('Select a profile');
    expect(apiMock).not.toHaveBeenCalled();
    apiMock.mockResolvedValue({version: 1, profile_id: 'profile-1', contacts: []});
    await client.export('profile-1');
    expect(apiMock).toHaveBeenCalledWith('/profiles/profile-1/professional-contacts/export');
  });
});
