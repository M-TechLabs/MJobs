// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, within } from '@testing-library/dom';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import {
  ProfessionalContacts,
  type ProfessionalContactsProps,
} from './professional-contacts';
import type {
  ProfessionalContact,
  ProfessionalContactsClient,
} from './professional-contacts-client';

const contact = (profileId: string, overrides: Partial<ProfessionalContact> = {}): ProfessionalContact => ({
  id: 'contact-1', profile_id: profileId, name: 'Morgan Example', role: 'Recruiter',
  organization: 'Example Works', email: 'morgan@example.test', source_type: 'USER_ENTERED',
  source_url: '', revision: 1, duplicate_review: 'NONE', duplicate_candidates: [],
  follow_up_at: null, follow_up_state: 'NONE', links: [], interactions: [], ...overrides,
});

function memoryClient(initial: ProfessionalContact[] = []): ProfessionalContactsClient {
  let rows = initial;
  return {
    list: vi.fn(async requestedProfile => ({
      profile_id: requestedProfile,
      contacts: rows.filter(row => row.profile_id === requestedProfile),
    })),
    create: vi.fn(async (requestedProfile, draft) => {
      const saved = contact(requestedProfile, {...draft, id: `created-${rows.length + 1}`});
      rows = [...rows, saved];
      return saved;
    }),
    update: vi.fn(async (requestedProfile, contactId, revision, draft) => {
      const current = rows.find(row => row.id === contactId && row.profile_id === requestedProfile);
      if (!current || current.revision !== revision) throw new Error('stale revision');
      const saved = contact(requestedProfile, {...current, ...draft, revision: revision + 1});
      rows = rows.map(row => row.id === contactId ? saved : row);
      return saved;
    }),
    remove: vi.fn(async (requestedProfile, contactId) => {
      rows = rows.filter(row => row.id !== contactId || row.profile_id !== requestedProfile);
    }),
    removeLink: vi.fn(async (requestedProfile, contactId, linkId) => {
      rows = rows.map(row => row.id === contactId && row.profile_id === requestedProfile
        ? contact(requestedProfile, {...row, links: row.links.filter(link => link.id !== linkId)}) : row);
    }),
    addLink: vi.fn(async (requestedProfile, contactId, draft) => {
      const current = rows.find(row => row.id === contactId && row.profile_id === requestedProfile)!;
      const saved = contact(requestedProfile, {...current, links: [...current.links, {
        id: 'link-1', ...draft,
      }]});
      rows = rows.map(row => row.id === contactId ? saved : row);
      return saved;
    }),
    addInteraction: vi.fn(async (requestedProfile, contactId, draft) => {
      const current = rows.find(row => row.id === contactId && row.profile_id === requestedProfile)!;
      const saved = contact(requestedProfile, {...current, interactions: [...current.interactions, {
        id: 'interaction-1', ...draft,
      }]});
      rows = rows.map(row => row.id === contactId ? saved : row);
      return saved;
    }),
    reviewDuplicate: vi.fn(async (requestedProfile, contactId, duplicateId, decision) => {
      const current = rows.find(row => row.id === contactId && row.profile_id === requestedProfile)!;
      const candidates = current.duplicate_candidates.filter(row => row.id !== duplicateId);
      const saved = contact(requestedProfile, {...current, duplicate_candidates: candidates,
        duplicate_review: candidates.length ? 'POSSIBLE_DUPLICATE' : 'REVIEWED',
        interactions: [...current.interactions, {
          id: 'review-1', kind: 'DUPLICATE_REVIEW', occurred_at: new Date().toISOString(),
          text: `Reviewed possible duplicate as ${decision}`,
        }]});
      rows = rows.map(row => row.id === contactId ? saved : row);
      return saved;
    }),
    export: vi.fn(async requestedProfile => ({version: 1 as const, profile_id: requestedProfile,
      exported_at: '2026-12-14T00:00:00Z', contacts: rows.filter(row => row.profile_id === requestedProfile)})),
  };
}

let mounted: {container: HTMLDivElement; root: Root} | undefined;
beforeAll(() => { (globalThis as typeof globalThis & {IS_REACT_ACT_ENVIRONMENT?: boolean}).IS_REACT_ACT_ENVIRONMENT = true; });

async function unmount() {
  if (!mounted) return;
  const {root, container} = mounted;
  await act(async () => root.unmount());
  container.remove();
  mounted = undefined;
}

afterEach(async () => {
  await unmount();
  vi.restoreAllMocks();
});

async function mount(props: ProfessionalContactsProps) {
  await unmount();
  const container = document.createElement('div');
  document.body.append(container);
  const root = createRoot(container);
  mounted = {container, root};
  const render = (next: ProfessionalContactsProps) => act(async () => {
    root.render(<ProfessionalContacts {...next}/>);
  });
  await render(props);
  await flush();
  return {ui: within(container), container, render};
}

async function flush() {
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
}

describe('ProfessionalContacts', () => {
  it('creates and edits user-entered contacts only after profile-scoped readback', async () => {
    const client = memoryClient();
    const {ui, container} = await mount({profileId: 'profile-A', client});
    expect(ui.getByRole('heading', {name: 'Professional contacts'})).toBeTruthy();
    fireEvent.change(ui.getByLabelText('Name'), {target: {value: 'Taylor Sample'}});
    fireEvent.change(ui.getByLabelText('Identity source'), {target: {value: 'CITED_SOURCE'}});
    fireEvent.change(ui.getByLabelText('Source URL'), {target: {value: 'https://example.test/team'}});
    fireEvent.click(ui.getByRole('button', {name: 'Save contact'}));
    await flush();
    expect(client.create).toHaveBeenCalledOnce();
    expect(ui.getByRole('status').textContent).toContain('saved and read back at revision 1');
    expect(ui.getByRole('article', {name: 'Contact Taylor Sample'})).toBeTruthy();

    fireEvent.click(ui.getByRole('button', {name: 'Edit contact'}));
    fireEvent.change(ui.getByLabelText('Name'), {target: {value: 'Taylor Updated'}});
    fireEvent.click(ui.getByRole('button', {name: 'Save contact changes'}));
    await flush();
    expect(client.update).toHaveBeenCalledWith('profile-A', 'created-1', 1, expect.objectContaining({name: 'Taylor Updated'}));
    expect(ui.getByRole('article', {name: 'Contact Taylor Updated'})).toBeTruthy();
    expect(container.textContent).toContain('revision 2');
    expect(container.textContent).toContain('does not draft or send outreach');
  });

  it('saves links, linked history, and explicit duplicate decisions without merging records', async () => {
    const initial = contact('profile-A', {duplicate_review: 'POSSIBLE_DUPLICATE',
      duplicate_candidates: [{id: 'contact-2', name: 'Morgan E.'}]});
    const client = memoryClient([initial]);
    const {ui, container} = await mount({profileId: 'profile-A', client});
    // Enter a synthetic linked record ID without contacting a provider.
    fireEvent.change(ui.getByLabelText('Linked record ID'), {target: {value: 'company-A'}});
    fireEvent.change(ui.getByLabelText('Link label'), {target: {value: 'Employer'}});
    fireEvent.click(ui.getByRole('button', {name: 'Save link'}));
    await flush();
    expect(client.addLink).toHaveBeenCalledWith('profile-A', 'contact-1', {
      type: 'company', entity_id: 'company-A', label: 'Employer',
    });
    expect(container.textContent).toContain('company: Employer');
    fireEvent.click(ui.getByRole('button', {name: 'Remove link'}));
    await flush();
    expect(client.removeLink).toHaveBeenCalledWith('profile-A', 'contact-1', 'link-1');
    expect(container.textContent).not.toContain('company: Employer');

    fireEvent.change(ui.getByLabelText('Note or interaction summary'), {target: {value: 'Met at a synthetic event.'}});
    fireEvent.click(ui.getByRole('button', {name: 'Add to history'}));
    await flush();
    expect(client.addInteraction).toHaveBeenCalledWith('profile-A', 'contact-1', expect.objectContaining({
      kind: 'NOTE', text: 'Met at a synthetic event.',
    }));
    expect(container.textContent).toContain('Met at a synthetic event.');

    fireEvent.click(ui.getByRole('button', {name: 'Mark as same person'}));
    await flush();
    expect(client.reviewDuplicate).toHaveBeenCalledWith('profile-A', 'contact-1', 'contact-2', 'SAME_PERSON');
    expect(ui.getByRole('status').textContent).toContain('No records were merged automatically');
  });

  it('does not claim a save or deletion when durable readback contradicts the write', async () => {
    const client = memoryClient();
    vi.mocked(client.list).mockResolvedValue({profile_id: 'profile-A', contacts: []});
    const {ui} = await mount({profileId: 'profile-A', client});
    fireEvent.change(ui.getByLabelText('Name'), {target: {value: 'Unconfirmed Person'}});
    fireEvent.click(ui.getByRole('button', {name: 'Save contact'}));
    await flush();
    expect(ui.getByRole('alert').textContent).toContain('not confirmed by the durable readback');
    expect(ui.queryByRole('status')).toBeNull();

    const row = contact('profile-A');
    const deletionClient = memoryClient([row]);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    vi.mocked(deletionClient.remove).mockRejectedValue(new Error('local write failed'));
    const {ui: deletionUi} = await mount({profileId: 'profile-A', client: deletionClient});
    fireEvent.click(deletionUi.getByRole('button', {name: 'Delete contact and history'}));
    await flush();
    expect(deletionUi.getByRole('alert').textContent).toContain('local write failed');
    expect(deletionUi.getByRole('article', {name: 'Contact Morgan Example'})).toBeTruthy();

    const successfulDeletion = memoryClient([row]);
    const {ui: deleteUi} = await mount({profileId: 'profile-A', client: successfulDeletion});
    fireEvent.click(deleteUi.getByRole('button', {name: 'Delete contact and history'}));
    await flush();
    expect(successfulDeletion.remove).toHaveBeenCalledWith('profile-A', 'contact-1');
    expect(deleteUi.getByRole('status').textContent).toContain('deleted and confirmed');
    expect(deleteUi.queryByRole('article', {name: 'Contact Morgan Example'})).toBeNull();
  });

  it('rejects a mismatched profile export and removes private UI state on profile switch', async () => {
    const client = memoryClient([contact('profile-A')]);
    vi.mocked(client.export).mockResolvedValue({version: 1, profile_id: 'profile-B',
      exported_at: '2026-12-14T00:00:00Z', contacts: [contact('profile-B')]});
    const onExport = vi.fn();
    const {ui, container, render} = await mount({profileId: 'profile-A', client, onExport});
    expect(ui.getByRole('article', {name: 'Contact Morgan Example'})).toBeTruthy();
    fireEvent.click(ui.getByRole('button', {name: 'Export contacts and history'}));
    await flush();
    expect(ui.getByRole('alert').textContent).toContain('export did not match the selected profile');
    expect(onExport).not.toHaveBeenCalled();

    vi.mocked(client.export).mockResolvedValue({version: 1, profile_id: 'profile-A',
      exported_at: '2026-12-14T00:00:00Z', contacts: [contact('profile-A')]});
    fireEvent.click(ui.getByRole('button', {name: 'Export contacts and history'}));
    await flush();
    expect(onExport).toHaveBeenCalledWith(expect.objectContaining({profile_id: 'profile-A'}), 'profile-A');

    let resolveExport!: (value: Awaited<ReturnType<ProfessionalContactsClient['export']>>) => void;
    vi.mocked(client.export).mockReturnValueOnce(new Promise(resolve => { resolveExport = resolve; }));
    await act(async () => {
      fireEvent.click(ui.getByRole('button', {name: 'Export contacts and history'}));
    });
    expect(client.export).toHaveBeenCalledTimes(3);
    await render({profileId: 'profile-B', client, onExport});
    await act(async () => {
      resolveExport({version: 1, profile_id: 'profile-A',
        exported_at: '2026-12-14T00:00:00Z', contacts: [contact('profile-A')]});
    });
    await flush();
    expect(onExport).toHaveBeenCalledTimes(1);
    expect(container.textContent).not.toContain('Morgan Example');
    expect(client.list).toHaveBeenCalledWith('profile-B');
  });
});
