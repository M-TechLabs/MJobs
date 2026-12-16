import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const apiMock = vi.hoisted(() => vi.fn());
vi.mock('./api', () => ({api: apiMock}));

import { createProfessionalContactsClient } from './professional-contacts-client';

describe('professional contacts API client', () => {
  let sessionValues: Map<string, string>;
  beforeEach(() => {
    apiMock.mockReset();
    sessionValues = new Map();
    vi.stubGlobal('sessionStorage', {
      get length() { return sessionValues.size; },
      key: (index: number) => [...sessionValues.keys()][index] ?? null,
      getItem: (key: string) => sessionValues.get(key) ?? null,
      setItem: (key: string, value: string) => { sessionValues.set(key, value); },
      removeItem: (key: string) => { sessionValues.delete(key); },
    });
  });
  afterEach(() => { vi.unstubAllGlobals(); });

  it('encodes profile and contact path segments and preserves the update contract', async () => {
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

  it('recovers a committed create after a dropped POST acknowledgement with the same opaque ID', async () => {
    let counter = 0;
    vi.stubGlobal('crypto', {randomUUID: () => 'request-' + (++counter)});
    const reply = {id: 'contact-1', profile_id: 'profile-1', name: 'Synthetic Private Name', revision: 1};
    const committed = new Map<string, typeof reply>();
    apiMock.mockImplementationOnce((_path: string, options: {method?: string; body?: string}) => {
      const requestId = JSON.parse(options.body || '{}').request_id as string;
      committed.set(requestId, reply);
      return Promise.reject(new Error('committed response dropped'));
    }).mockImplementationOnce((path: string) => {
      const parts = path.split('/');
      const requestId = parts[parts.length - 1] || '';
      const record = committed.get(requestId);
      return Promise.resolve(record ? {status: 'committed', operation: 'create', profile_id: 'profile-1',
        request_id: requestId, contact_id: record.id} : null);
    }).mockImplementationOnce(() => Promise.resolve(reply))
      .mockResolvedValueOnce({status: 'committed', operation: 'create', profile_id: 'profile-1',
        request_id: 'request-1', contact_id: 'contact-1'});
    const draft = {name: 'Synthetic', role: '', organization: '', email: '', source_type: 'USER_ENTERED' as const,
      source_url: '', follow_up_at: null, follow_up_state: 'NONE' as const};
    await expect(createProfessionalContactsClient().create('profile-1', draft)).rejects.toThrow('unconfirmed');
    const persistedBrowserState = [...sessionValues.entries()].join(' ');
    expect(persistedBrowserState).toContain('profile-1');
    expect(persistedBrowserState).toContain('request-1');
    expect(persistedBrowserState).not.toContain('Synthetic');
    const recovered = await createProfessionalContactsClient().create('profile-1', draft);
    expect(recovered).toEqual(reply);
    expect(committed.size).toBe(1);
    expect(apiMock.mock.calls[1][0]).toBe('/profiles/profile-1/professional-contacts/requests/create/request-1');
    expect(apiMock.mock.calls[2][0]).toBe('/profiles/profile-1/professional-contacts/contact-1');
    expect(sessionValues.size).toBe(1);
    expect(createProfessionalContactsClient().pendingAction('profile-1')).toEqual({operation: 'create', scope_id: ''});
    expect(createProfessionalContactsClient().pendingAction('other-profile')).toBeNull();
    await createProfessionalContactsClient().confirmCreateReadback('profile-1', 'contact-1');
    expect(apiMock.mock.calls[3][0]).toBe('/profiles/profile-1/professional-contacts/requests/create/request-1');
    expect(sessionValues.size).toBe(0);
    expect(apiMock.mock.calls.filter(call => call[1]?.method === 'POST')).toHaveLength(1);
  });

  it('retains an acknowledged create through failed list readback and reconciles after client recreation', async () => {
    let counter = 0;
    vi.stubGlobal('crypto', {randomUUID: () => 'request-' + (++counter)});
    const contact = {id: 'contact-1', profile_id: 'profile-1', name: 'Synthetic Person', revision: 1};
    const durable = new Map<string, typeof contact>();
    apiMock.mockImplementationOnce((_path: string, options: {method?: string; body?: string}) => {
      const requestId = JSON.parse(options.body || '{}').request_id as string;
      durable.set(requestId, contact);
      return Promise.resolve(contact);
    }).mockRejectedValueOnce(new Error('list readback failed'))
      .mockResolvedValueOnce({status: 'committed', operation: 'create', profile_id: 'profile-1',
        request_id: 'request-1', contact_id: 'contact-1'})
      .mockResolvedValueOnce(contact)
      .mockResolvedValueOnce({profile_id: 'profile-1', contacts: [contact]})
      .mockResolvedValueOnce({status: 'committed', operation: 'create', profile_id: 'profile-1',
        request_id: 'request-1', contact_id: 'contact-1'});
    const draft = {name: 'Synthetic Person', role: '', organization: '', email: '', source_type: 'USER_ENTERED' as const,
      source_url: '', follow_up_at: null, follow_up_state: 'NONE' as const};
    const firstClient = createProfessionalContactsClient();
    await firstClient.create('profile-1', draft);
    expect([...sessionValues.values()].join(' ')).not.toContain('Synthetic Person');
    await expect(firstClient.list('profile-1')).rejects.toThrow('list readback failed');
    expect(sessionValues.size).toBe(1);
    expect(firstClient.hasPendingCreateAction('profile-1')).toBe(true);
    const recreatedClient = createProfessionalContactsClient();
    expect(await recreatedClient.create('profile-1', draft)).toEqual(contact);
    const list = await recreatedClient.list('profile-1');
    expect(list.contacts).toEqual([contact]);
    await recreatedClient.confirmCreateReadback('profile-1', 'contact-1');
    expect(durable.size).toBe(1);
    expect(sessionValues.size).toBe(0);
    expect(apiMock.mock.calls.filter(call => call[1]?.method === 'POST')).toHaveLength(1);
    expect(apiMock.mock.calls[2][0]).toBe('/profiles/profile-1/professional-contacts/requests/create/request-1');
  });

  it('retains an acknowledged NOTE through failed readback and reconciles the same profile/contact action', async () => {
    let counter = 0;
    vi.stubGlobal('crypto', {randomUUID: () => 'note-' + (++counter)});
    const contact = {id: 'contact-1', profile_id: 'profile-1', interactions: [{
      id: 'interaction-1', kind: 'NOTE', occurred_at: '2026-12-14T12:00:00Z', text: 'Synthetic note',
    }]};
    const durable = new Map<string, typeof contact>();
    apiMock.mockImplementationOnce((_path: string, options: {method?: string; body?: string}) => {
      const requestId = JSON.parse(options.body || '{}').request_id as string;
      durable.set(requestId, contact);
      return Promise.resolve(contact);
    }).mockRejectedValueOnce(new Error('list readback failed'))
      .mockResolvedValueOnce({status: 'committed', operation: 'note', profile_id: 'profile-1',
        request_id: 'note-1', contact_id: 'contact-1', interaction_id: 'interaction-1'})
      .mockResolvedValueOnce(contact)
      .mockResolvedValueOnce({profile_id: 'profile-1', contacts: [contact]})
      .mockResolvedValueOnce({status: 'committed', operation: 'note', profile_id: 'profile-1',
        request_id: 'note-1', contact_id: 'contact-1', interaction_id: 'interaction-1'})
      .mockResolvedValueOnce({status: 'committed', operation: 'note', profile_id: 'profile-1',
        request_id: 'note-1', contact_id: 'contact-1', interaction_id: 'interaction-1'});
    const note = {kind: 'NOTE' as const, occurred_at: '2026-12-14T12:00:00Z', text: 'Synthetic note'};
    const firstClient = createProfessionalContactsClient();
    await firstClient.addInteraction('profile-1', 'contact-1', note);
    expect([...sessionValues.values()].join(' ')).not.toContain('Synthetic note');
    expect([...sessionValues.values()].join(' ')).not.toContain(note.occurred_at);
    await expect(firstClient.list('profile-1')).rejects.toThrow('list readback failed');
    expect(firstClient.hasPendingNoteAction('profile-1', 'contact-1')).toBe(true);
    expect(createProfessionalContactsClient().pendingAction('profile-1')).toEqual({operation: 'note', scope_id: 'contact-1'});
    const recreatedClient = createProfessionalContactsClient();
    const recovered = await recreatedClient.addInteraction('profile-1', 'contact-1', note);
    expect(recovered.interactions).toHaveLength(1);
    expect(apiMock.mock.calls[2][0]).toBe('/profiles/profile-1/professional-contacts/contact-1/requests/note/note-1');
    const list = await recreatedClient.list('profile-1');
    expect(list.contacts[0]?.interactions).toHaveLength(1);
    const interactionId = await recreatedClient.pendingNoteInteractionId('profile-1', 'contact-1');
    expect(interactionId).toBe('interaction-1');
    await recreatedClient.confirmNoteReadback('profile-1', 'contact-1', interactionId);
    expect(durable.size).toBe(1);
    expect(sessionValues.size).toBe(0);
    expect(apiMock.mock.calls.filter(call => call[1]?.method === 'POST')).toHaveLength(1);
  });

  it('recovers a NOTE after its committed POST acknowledgement is dropped without replaying it', async () => {
    let counter = 0;
    vi.stubGlobal('crypto', {randomUUID: () => 'note-' + (++counter)});
    const contact = {id: 'contact-1', profile_id: 'profile-1', interactions: [{
      id: 'interaction-1', kind: 'NOTE', occurred_at: '2026-12-14T12:00:00+00:00', text: 'Synthetic note',
    }]};
    const durable = new Map<string, typeof contact>();
    apiMock.mockImplementationOnce((_path: string, options: {method?: string; body?: string}) => {
      const requestId = JSON.parse(options.body || '{}').request_id as string;
      durable.set(requestId, contact);
      return Promise.reject(new Error('committed note response dropped'));
    }).mockImplementationOnce((path: string) => {
      const parts = path.split('/');
      const requestId = parts[parts.length - 1] || '';
      return Promise.resolve(durable.has(requestId) ? {status: 'committed', operation: 'note',
        profile_id: 'profile-1', request_id: requestId, contact_id: 'contact-1', interaction_id: 'interaction-1'} : null);
    }).mockResolvedValueOnce(contact)
      .mockResolvedValueOnce({status: 'committed', operation: 'note', profile_id: 'profile-1',
        request_id: 'note-1', contact_id: 'contact-1', interaction_id: 'interaction-1'})
      .mockResolvedValueOnce({status: 'committed', operation: 'note', profile_id: 'profile-1',
        request_id: 'note-1', contact_id: 'contact-1', interaction_id: 'interaction-1'});
    const note = {kind: 'NOTE' as const, occurred_at: '2026-12-14T12:00:00Z', text: 'Synthetic note'};
    await expect(createProfessionalContactsClient().addInteraction('profile-1', 'contact-1', note))
      .rejects.toThrow('unconfirmed');
    const recovered = await createProfessionalContactsClient().addInteraction('profile-1', 'contact-1', note);
    expect(recovered.interactions).toHaveLength(1);
    const client = createProfessionalContactsClient();
    const interactionId = await client.pendingNoteInteractionId('profile-1', 'contact-1');
    await client.confirmNoteReadback('profile-1', 'contact-1', interactionId);
    expect(durable.size).toBe(1);
    expect(apiMock.mock.calls.filter(call => call[1]?.method === 'POST')).toHaveLength(1);
    expect(sessionValues.size).toBe(0);
  });

  it('retains the NOTE action after foreign and mismatched interaction receipt readbacks', async () => {
    let counter = 0;
    vi.stubGlobal('crypto', {randomUUID: () => 'note-' + (++counter)});
    const contact = {id: 'contact-1', profile_id: 'profile-1', interactions: [{
      id: 'opaque-actual', kind: 'NOTE', occurred_at: '2026-12-14T12:00:00Z', text: 'Synthetic note',
    }]};
    apiMock.mockResolvedValueOnce(contact)
      .mockRejectedValueOnce(new Error('receipt unavailable'))
      .mockResolvedValueOnce({status: 'committed', operation: 'note', profile_id: 'foreign-profile',
        request_id: 'note-1', contact_id: 'contact-1', interaction_id: 'opaque-actual'})
      .mockResolvedValueOnce({status: 'committed', operation: 'note', profile_id: 'profile-1',
        request_id: 'note-1', contact_id: 'contact-1', interaction_id: 'opaque-actual'})
      .mockResolvedValueOnce({status: 'committed', operation: 'note', profile_id: 'profile-1',
        request_id: 'note-1', contact_id: 'contact-1', interaction_id: 'opaque-actual'});
    const client = createProfessionalContactsClient();
    const note = {kind: 'NOTE' as const, occurred_at: '2026-12-14T12:00:00Z', text: 'Synthetic note'};
    await client.addInteraction('profile-1', 'contact-1', note);
    await expect(client.pendingNoteInteractionId('profile-1', 'contact-1')).rejects.toThrow('same action ID is retained');
    expect(client.hasPendingNoteAction('profile-1', 'contact-1')).toBe(true);
    await expect(client.pendingNoteInteractionId('profile-1', 'contact-1')).rejects.toThrow('same action ID is retained');
    expect(client.hasPendingNoteAction('profile-1', 'contact-1')).toBe(true);
    const receiptId = await client.pendingNoteInteractionId('profile-1', 'contact-1');
    expect(receiptId).toBe('opaque-actual');
    await expect(client.confirmNoteReadback('profile-1', 'contact-1', 'opaque-different'))
      .rejects.toThrow('same action ID is retained');
    expect(client.hasPendingNoteAction('profile-1', 'contact-1')).toBe(true);
    expect(apiMock.mock.calls.filter(call => call[1]?.method === 'POST')).toHaveLength(1);
  });

  it('keeps the pending create after a contradictory receipt and gives confirmed distinct actions fresh IDs', async () => {
    let counter = 0;
    vi.stubGlobal('crypto', {randomUUID: () => 'request-' + (++counter)});
    const contact = {id: 'contact-1', profile_id: 'profile-1', revision: 1};
    apiMock.mockResolvedValueOnce(contact)
      .mockResolvedValueOnce({status: 'committed', operation: 'create', profile_id: 'profile-1',
        request_id: 'request-1', contact_id: 'contact-1'})
      .mockRejectedValueOnce(new Error('second write acknowledgement dropped'))
      .mockResolvedValueOnce({status: 'committed', operation: 'create', profile_id: 'foreign-profile',
        request_id: 'request-2', contact_id: 'contact-2'})
      .mockResolvedValueOnce({...contact, id: 'contact-3'});
    const draft = {name: 'Synthetic', role: '', organization: '', email: '', source_type: 'USER_ENTERED' as const,
      source_url: '', follow_up_at: null, follow_up_state: 'NONE' as const};
    const client = createProfessionalContactsClient();
    await client.create('profile-1', draft);
    await client.confirmCreateReadback('profile-1', 'contact-1');
    await expect(createProfessionalContactsClient().create('profile-1', draft)).rejects.toThrow('unconfirmed');
    await expect(createProfessionalContactsClient().create('profile-1', draft)).rejects.toThrow('No retry was sent');
    expect(apiMock.mock.calls.filter(call => call[1]?.method === 'POST')).toHaveLength(2);
    const firstId = JSON.parse(apiMock.mock.calls[0][1].body).request_id;
    const secondId = JSON.parse(apiMock.mock.calls[2][1].body).request_id;
    expect(firstId).toBe('request-1');
    expect(secondId).toBe('request-2');
    createProfessionalContactsClient().confirmNewCreateAction('profile-1');
    await createProfessionalContactsClient().create('profile-1', draft);
    const thirdId = JSON.parse(apiMock.mock.calls[4][1].body).request_id;
    expect(thirdId).toBe('request-3');
    expect(thirdId).not.toBe(firstId);
    expect(thirdId).not.toBe(secondId);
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
