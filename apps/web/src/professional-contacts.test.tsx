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
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { ProfessionalContactOutcomeUncertainError } from './professional-contacts-client';
import { ContactProposals } from './contact-proposals';

const readCss = () => readFileSync(resolve(__dirname, 'professional-contacts.css'), 'utf8');

function openAddContact(ui: ReturnType<typeof within>) {
  act(() => { fireEvent.click(ui.getAllByRole('button', {name: 'Add contact'})[0]); });
}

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
    pendingNoteInteractionId: vi.fn(async () => 'interaction-1'),
    confirmCreateReadback: vi.fn(async () => undefined),
    confirmNoteReadback: vi.fn(async () => undefined),
    hasPendingCreateAction: vi.fn(() => false),
    hasPendingNoteAction: vi.fn(() => false),
    pendingAction: vi.fn(() => null),
    confirmNewCreateAction: vi.fn(),
    confirmNewNoteAction: vi.fn(),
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

let container: HTMLDivElement | undefined;
let root: Root | undefined;
beforeAll(() => { (globalThis as typeof globalThis & {IS_REACT_ACT_ENVIRONMENT?: boolean}).IS_REACT_ACT_ENVIRONMENT = true; });
afterEach(async () => {
  if (root) await act(async () => root?.unmount());
  container?.remove();
  root = undefined;
  container = undefined;
  vi.restoreAllMocks();
});

async function mount(props: ProfessionalContactsProps) {
  if (root) {
    const previousRoot = root;
    await act(async () => previousRoot.unmount());
  }
  container?.remove();
  container = document.createElement('div');
  document.body.append(container);
  const nextRoot = createRoot(container);
  root = nextRoot;
  await act(async () => { nextRoot.render(<ProfessionalContacts {...props}/>); });
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
  return within(container);
}

async function flush() {
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
}

describe('ProfessionalContacts', () => {
  it('surfaces a same-tab pending note when returning to its profile without replaying it', async () => {
    const client = memoryClient([contact('profile-A')]);
    vi.mocked(client.pendingAction).mockReturnValue({operation: 'note', scope_id: 'contact-1'});
    const ui = await mount({profileId: 'profile-A', client});
    expect(ui.getByRole('alert').textContent).toContain('retry will reconcile the same action ID');
    expect(client.addInteraction).not.toHaveBeenCalled();
    expect(ui.getByRole('button', {name: 'Confirm a separate new action'})).toBeTruthy();
  });

  it('keeps an acknowledged create uncertain when the durable profile readback fails', async () => {
    const client = memoryClient();
    vi.mocked(client.list).mockResolvedValueOnce({profile_id: 'profile-A', contacts: []})
      .mockRejectedValueOnce(new Error('durable list unavailable'));
    vi.mocked(client.hasPendingCreateAction).mockReturnValue(true);
    const ui = await mount({profileId: 'profile-A', client});
    openAddContact(ui);
    fireEvent.change(ui.getByLabelText('Name'), {target: {value: 'Taylor Sample'}});
    fireEvent.click(ui.getByRole('button', {name: 'Save contact'}));
    await flush();
    expect(client.create).toHaveBeenCalledOnce();
    expect(client.confirmCreateReadback).not.toHaveBeenCalled();
    expect(ui.getByRole('alert').textContent).toContain('durable list unavailable');
    expect(ui.getByRole('button', {name: 'Confirm a separate new action'})).toBeTruthy();
  });

  it('requires explicit confirmation before starting a fresh action after an uncertain receipt', async () => {
    const client = memoryClient();
    vi.mocked(client.create).mockRejectedValueOnce(new ProfessionalContactOutcomeUncertainError(
      'create', '', 'The earlier contact action is still unconfirmed.'));
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    const ui = await mount({profileId: 'profile-A', client});
    openAddContact(ui);
    fireEvent.change(ui.getByLabelText('Name'), {target: {value: 'Taylor Sample'}});
    fireEvent.click(ui.getByRole('button', {name: 'Save contact'}));
    await flush();
    fireEvent.click(ui.getByRole('button', {name: 'Confirm a separate new action'}));
    await flush();
    expect(confirm).toHaveBeenCalledOnce();
    expect(client.confirmNewCreateAction).not.toHaveBeenCalled();
    expect(ui.getByRole('status').textContent).toBe(
      'No additional save request was sent. The earlier action remains unconfirmed.');
    expect(client.create).toHaveBeenCalledTimes(1);

    confirm.mockReturnValue(true);
    fireEvent.click(ui.getByRole('button', {name: 'Confirm a separate new action'}));
    expect(client.confirmNewCreateAction).toHaveBeenCalledWith('profile-A');
    fireEvent.click(ui.getByRole('button', {name: 'Save contact'}));
    await flush();
    expect(client.create).toHaveBeenCalledTimes(2);
    expect(ui.getByRole('status').textContent).toContain('saved and read back');
  });

  it('does not confirm a NOTE receipt when exact submitted content is absent from durable readback', async () => {
    const initial = contact('profile-A');
    const client = memoryClient([initial]);
    vi.mocked(client.list).mockResolvedValue({profile_id: 'profile-A', contacts: [initial]});
    vi.mocked(client.hasPendingNoteAction).mockReturnValue(true);
    const ui = await mount({profileId: 'profile-A', client});
    fireEvent.change(ui.getByLabelText('Note or interaction summary'), {target: {value: 'Private fixture note'}});
    fireEvent.click(ui.getByRole('button', {name: 'Add to history'}));
    await flush();
    expect(client.addInteraction).toHaveBeenCalledOnce();
    expect(client.confirmNoteReadback).not.toHaveBeenCalled();
    expect(ui.getByRole('alert').textContent).toContain('exact interaction was not confirmed');
    expect(ui.getByRole('button', {name: 'Confirm a separate new action'})).toBeTruthy();
  });

  it('confirms duplicate identical notes only by the opaque interaction ID from the receipt', async () => {
    const initial = contact('profile-A');
    const occurredAt = new Date('2026-12-14T12:00').toISOString();
    const persisted = contact('profile-A', {interactions: [
      {id: 'older-identical-note', kind: 'NOTE', occurred_at: occurredAt, text: 'Repeated fixture note'},
      {id: 'receipt-bound-note', kind: 'NOTE', occurred_at: occurredAt, text: 'Repeated fixture note'},
    ]});
    const client = memoryClient([initial]);
    vi.mocked(client.list).mockResolvedValueOnce({profile_id: 'profile-A', contacts: [initial]})
      .mockResolvedValueOnce({profile_id: 'profile-A', contacts: [persisted]});
    vi.mocked(client.addInteraction).mockResolvedValue(persisted);
    vi.mocked(client.pendingNoteInteractionId).mockResolvedValue('receipt-bound-note');
    const ui = await mount({profileId: 'profile-A', client});
    fireEvent.change(ui.getByLabelText('Note or interaction summary'), {target: {value: 'Repeated fixture note'}});
    fireEvent.change(ui.getByLabelText('When'), {target: {value: '2026-12-14T12:00'}});
    fireEvent.click(ui.getByRole('button', {name: 'Add to history'}));
    await flush();
    expect(client.confirmNoteReadback).toHaveBeenCalledWith('profile-A', 'contact-1', 'receipt-bound-note');
    expect(ui.getByRole('status').textContent).toContain('Interaction saved and read back');
  });

  it('creates and edits user-entered contacts only after profile-scoped readback', async () => {
    const client = memoryClient();
    const ui = await mount({profileId: 'profile-A', client});
    expect(ui.getByRole('heading', {name: 'Professional contacts'})).toBeTruthy();
    openAddContact(ui);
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
    expect(container!.textContent).toContain('revision 2');
    expect(container!.textContent).toContain('does not draft or send outreach');
  });

  it('saves links, linked history, and explicit duplicate decisions without merging records', async () => {
    const initial = contact('profile-A', {duplicate_review: 'POSSIBLE_DUPLICATE',
      duplicate_candidates: [{id: 'contact-2', name: 'Morgan E.'}]});
    const client = memoryClient([initial]);
    const ui = await mount({profileId: 'profile-A', client});
    const linksDetails = container!.querySelector('details.contact-links-disclosure') as HTMLDetailsElement;
    expect(linksDetails.open).toBe(false);
    act(() => { fireEvent.click(linksDetails.querySelector('summary')!); });
    expect(linksDetails.open).toBe(true);
    // Enter a synthetic linked record ID without contacting a provider.
    fireEvent.change(ui.getByLabelText('Linked record ID'), {target: {value: 'company-A'}});
    fireEvent.change(ui.getByLabelText('Link label'), {target: {value: 'Employer'}});
    fireEvent.click(ui.getByRole('button', {name: 'Save link'}));
    await flush();
    expect(client.addLink).toHaveBeenCalledWith('profile-A', 'contact-1', {
      type: 'company', entity_id: 'company-A', label: 'Employer',
    });
    expect(container!.textContent).toContain('company: Employer');
    fireEvent.click(ui.getByRole('button', {name: 'Remove link'}));
    await flush();
    expect(client.removeLink).toHaveBeenCalledWith('profile-A', 'contact-1', 'link-1');
    expect(container!.textContent).not.toContain('company: Employer');

    const historyDetails = container!.querySelector('details.contact-history-disclosure') as HTMLDetailsElement;
    expect(historyDetails.open).toBe(false);
    act(() => { fireEvent.click(historyDetails.querySelector('summary')!); });
    expect(historyDetails.open).toBe(true);
    fireEvent.change(ui.getByLabelText('Note or interaction summary'), {target: {value: 'Met at a synthetic event.'}});
    fireEvent.click(ui.getByRole('button', {name: 'Add to history'}));
    await flush();
    expect(client.addInteraction).toHaveBeenCalledWith('profile-A', 'contact-1', expect.objectContaining({
      kind: 'NOTE', text: 'Met at a synthetic event.',
    }));
    expect(client.confirmNoteReadback).toHaveBeenCalledWith('profile-A', 'contact-1', 'interaction-1');
    expect(container!.textContent).toContain('Met at a synthetic event.');

    fireEvent.click(ui.getByRole('button', {name: 'Mark as same person'}));
    await flush();
    expect(client.reviewDuplicate).toHaveBeenCalledWith('profile-A', 'contact-1', 'contact-2', 'SAME_PERSON');
    expect(ui.getByRole('status').textContent).toContain('No records were merged automatically');
  });

  it('does not claim a save or deletion when durable readback contradicts the write', async () => {
    const client = memoryClient();
    vi.mocked(client.list).mockResolvedValue({profile_id: 'profile-A', contacts: []});
    const ui = await mount({profileId: 'profile-A', client});
    openAddContact(ui);
    fireEvent.change(ui.getByLabelText('Name'), {target: {value: 'Unconfirmed Person'}});
    fireEvent.click(ui.getByRole('button', {name: 'Save contact'}));
    await flush();
    expect(ui.getByRole('alert').textContent).toContain('not confirmed by the durable readback');
    expect(ui.queryByRole('status')).toBeNull();

    const row = contact('profile-A');
    const deletionClient = memoryClient([row]);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    vi.mocked(deletionClient.remove).mockRejectedValue(new Error('local write failed'));
    const deletionUi = await mount({profileId: 'profile-A', client: deletionClient});
    fireEvent.click(deletionUi.getByRole('button', {name: 'Delete contact and history'}));
    await flush();
    expect(deletionUi.getByRole('alert').textContent).toContain('local write failed');
    expect(deletionUi.getByRole('article', {name: 'Contact Morgan Example'})).toBeTruthy();

    const successfulDeletion = memoryClient([row]);
    const deleteUi = await mount({profileId: 'profile-A', client: successfulDeletion});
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
    const ui = await mount({profileId: 'profile-A', client, onExport});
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
    await act(async () => {
      root!.render(<ProfessionalContacts profileId="profile-B" client={client} onExport={onExport}/>);
    });
    await act(async () => {
      resolveExport({version: 1, profile_id: 'profile-A',
        exported_at: '2026-12-14T00:00:00Z', contacts: [contact('profile-A')]});
    });
    await flush();
    expect(onExport).toHaveBeenCalledTimes(1);
    expect(container!.textContent).not.toContain('Morgan Example');
    expect(client.list).toHaveBeenCalledWith('profile-B');
  });

  it('uses shared design tokens only in professional-contacts.css', () => {
    const css = readCss().replace(/\/\*[\s\S]*?\*\//g, '');
    expect(css).not.toMatch(/#[0-9A-Fa-f]{3,8}\b/);
    expect(css).not.toMatch(/rgba?\(/);
    expect(css).toContain('var(--color-border)');
    expect(css).toContain('var(--color-text)');
  });

  it('supports keyboard navigation across contact rows and renders loading/empty states cleanly', async () => {
    const first = contact('profile-A', {id: 'c-1', name: 'Riley Sample', role: 'Data team lead', organization: 'Northstar Metrics'});
    const second = contact('profile-A', {id: 'c-2', name: 'Casey Demo', role: 'Engineering peer', organization: 'Cedar Labs', follow_up_state: 'PLANNED', follow_up_at: '2026-12-22T15:00:00.000Z'});
    const client = memoryClient([first, second]);
    const ui = await mount({profileId: 'profile-A', client});

    const table = ui.getByRole('table', {name: 'Saved professional contacts'});
    expect(within(table).getAllByRole('columnheader').map(cell => cell.textContent)).toEqual(['Contact', 'Follow-up', 'Source']);
    expect(ui.getByRole('article', {name: 'Contact Riley Sample'})).toBeTruthy();

    const rileyRowBtn = ui.getByRole('button', {name: /Riley Sample/});
    const caseyRowBtn = ui.getByRole('button', {name: /Casey Demo/});
    rileyRowBtn.focus();
    act(() => { fireEvent.keyDown(rileyRowBtn, {key: 'ArrowDown'}); });
    expect(document.activeElement).toBe(caseyRowBtn);
    expect(ui.getByRole('article', {name: 'Contact Casey Demo'})).toBeTruthy();

    act(() => { fireEvent.keyDown(caseyRowBtn, {key: 'Home'}); });
    expect(document.activeElement).toBe(rileyRowBtn);
    expect(ui.getByRole('article', {name: 'Contact Riley Sample'})).toBeTruthy();

    act(() => { fireEvent.keyDown(rileyRowBtn, {key: 'End'}); });
    expect(document.activeElement).toBe(caseyRowBtn);
    expect(ui.getByRole('article', {name: 'Contact Casey Demo'})).toBeTruthy();

    let resolveList!: (value: {profile_id: string; contacts: readonly ProfessionalContact[]}) => void;
    const pendingClient = memoryClient();
    vi.mocked(pendingClient.list).mockReturnValueOnce(new Promise(resolve => { resolveList = resolve; }));
    const loadingContainer = document.createElement('div');
    document.body.append(loadingContainer);
    const loadingRoot = createRoot(loadingContainer);
    await act(async () => { loadingRoot.render(<ProfessionalContacts profileId="profile-L" client={pendingClient}/>); });
    expect(within(loadingContainer).getByRole('status', {name: 'Loading records'})).toBeTruthy();
    await act(async () => { resolveList({profile_id: 'profile-L', contacts: []}); });
    await flush();
    expect(within(loadingContainer).getByText('No professional contacts are saved for this profile.')).toBeTruthy();
    await act(async () => { loadingRoot.unmount(); });
    loadingContainer.remove();
  });

  it('closes the Add contact dialog on cancel and opens empty-state ContactProposals cleanly', async () => {
    const client = memoryClient();
    const ui = await mount({profileId: 'profile-A', client});
    openAddContact(ui);
    const dialog = container!.querySelector('dialog.ui-dialog') as HTMLDialogElement;
    expect(dialog.hasAttribute('open')).toBe(true);
    act(() => { fireEvent.click(within(dialog).getByRole('button', {name: 'Cancel'})); });
    expect(dialog.hasAttribute('open')).toBe(false);

    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({profile_id: 'profile-A', proposals: []}), {
      status: 200, headers: {'content-type': 'application/json'},
    })));
    const proposalHost = document.createElement('div');
    document.body.append(proposalHost);
    const proposalRoot = createRoot(proposalHost);
    await act(async () => { proposalRoot.render(<ContactProposals profileId="profile-A"/>); });
    await flush();
    const proposalUi = within(proposalHost);
    expect(proposalUi.getByRole('heading', {name: 'Evidence-bound contact proposals'})).toBeTruthy();
    expect(proposalUi.getByRole('heading', {name: 'No evidence proposals yet'})).toBeTruthy();
    act(() => { fireEvent.click(proposalUi.getAllByRole('button', {name: 'Add evidence proposal'})[0]); });
    expect((proposalHost.querySelector('dialog.ui-dialog') as HTMLDialogElement).hasAttribute('open')).toBe(true);
    await act(async () => { proposalRoot.unmount(); });
    proposalHost.remove();
    vi.unstubAllGlobals();
  });
});

describe('ContactProposals', () => {
  const sampleProposal = {
    id: 'prop-1',
    profile_id: 'profile-A',
    request_id: 'req-1',
    expires_at: '2026-12-30T00:00:00Z',
    reviewed_at: null,
    crm_contact_id: null,
    disposition: 'AWAITING_USER_REVIEW',
    review_reasons: ['Missing email'],
    attributed_name: 'Jordan Example',
    role_excerpt: 'Hiring manager on fictional posting.',
    source_reference: 'https://example.invalid/jobs/1',
    observed_at: '2026-12-19T18:00:00Z',
    scope: {
      profile_id: 'profile-A',
      company_id: 'cmp-1',
      company_purpose: 'Hiring team review',
      job_id: 'job-1',
      job_role: 'Staff Engineer',
    },
  };

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  async function mountProposals(profileId = 'profile-A') {
    if (root) {
      const previousRoot = root;
      await act(async () => previousRoot.unmount());
    }
    container?.remove();
    container = document.createElement('div');
    document.body.append(container);
    const nextRoot = createRoot(container);
    root = nextRoot;
    await act(async () => { nextRoot.render(<ContactProposals profileId={profileId}/>); });
    await flush();
    return within(container);
  }

  it('shows only the load error without EmptyState or an enabled Add CTA, and recovers on Retry', async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({detail: 'Proposal service offline'}), {
        status: 503, headers: {'content-type': 'application/json'},
      }))
      .mockResolvedValueOnce(new Response(JSON.stringify({profile_id: 'profile-A', proposals: []}), {
        status: 200, headers: {'content-type': 'application/json'},
      }));
    vi.stubGlobal('fetch', fetchMock);

    const ui = await mountProposals();
    const alert = ui.getByRole('alert');
    expect(within(alert).getByRole('heading', {name: 'Proposals could not be loaded'})).toBeTruthy();
    expect(ui.queryByRole('heading', {name: 'No evidence proposals yet'})).toBeNull();
    const headerAdd = ui.getByRole('button', {name: 'Add evidence proposal'}) as HTMLButtonElement;
    expect(headerAdd.disabled).toBe(true);

    await act(async () => {
      fireEvent.click(within(alert).getByRole('button', {name: 'Retry'}));
    });
    await flush();
    expect(ui.queryByRole('alert')).toBeNull();
    expect(ui.getByRole('heading', {name: 'No evidence proposals yet'})).toBeTruthy();
    expect((ui.getAllByRole('button', {name: 'Add evidence proposal'})[0] as HTMLButtonElement).disabled).toBe(false);
  });

  it('keeps save errors scoped to the dialog and clears them on Cancel without leaking a load error', async () => {
    const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        return new Response(JSON.stringify({detail: 'Invalid evidence scope'}), {
          status: 422, headers: {'content-type': 'application/json'},
        });
      }
      return new Response(JSON.stringify({profile_id: 'profile-A', proposals: []}), {
        status: 200, headers: {'content-type': 'application/json'},
      });
    });
    vi.stubGlobal('fetch', fetchMock);

    const ui = await mountProposals();
    act(() => { fireEvent.click(ui.getAllByRole('button', {name: 'Add evidence proposal'})[0]); });
    const dialog = container!.querySelector('dialog.ui-dialog') as HTMLDialogElement;
    const modal = within(dialog);
    fireEvent.change(modal.getByLabelText('Company ID'), {target: {value: 'cmp-1'}});
    fireEvent.change(modal.getByLabelText('Company purpose'), {target: {value: 'Hiring'}});
    fireEvent.change(modal.getByLabelText('Job ID'), {target: {value: 'job-1'}});
    fireEvent.change(modal.getByLabelText('Job role'), {target: {value: 'Engineer'}});
    await act(async () => {
      fireEvent.submit(dialog.querySelector('form')!);
    });
    await flush();

    expect(modal.getByRole('heading', {name: 'Proposal could not be saved'})).toBeTruthy();
    expect(modal.getByText(/Invalid evidence scope/)).toBeTruthy();

    act(() => { fireEvent.click(modal.getByRole('button', {name: 'Cancel'})); });
    expect(dialog.hasAttribute('open')).toBe(false);
    expect(ui.queryByRole('alert')).toBeNull();
    expect(ui.queryByRole('heading', {name: 'Proposals could not be loaded'})).toBeNull();
    expect(ui.queryByText(/Invalid evidence scope/)).toBeNull();
    expect(ui.getByRole('heading', {name: 'No evidence proposals yet'})).toBeTruthy();
  });

  it('labels review failures accurately, keeps proposals visible, and dismisses cleanly', async () => {
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST' && url.endsWith('/review')) {
        return new Response(JSON.stringify({detail: 'Review conflict detected'}), {
          status: 409, headers: {'content-type': 'application/json'},
        });
      }
      return new Response(JSON.stringify({profile_id: 'profile-A', proposals: [sampleProposal]}), {
        status: 200, headers: {'content-type': 'application/json'},
      });
    });
    vi.stubGlobal('fetch', fetchMock);

    const ui = await mountProposals();
    expect(ui.getByText('Jordan Example')).toBeTruthy();
    await act(async () => {
      fireEvent.click(ui.getByRole('button', {name: 'Review and save CRM candidate'}));
    });
    await flush();

    const alert = ui.getByRole('alert');
    expect(within(alert).getByRole('heading', {name: 'Proposal could not be updated'})).toBeTruthy();
    expect(within(alert).getByText(/Review conflict detected/)).toBeTruthy();
    expect(ui.queryByRole('heading', {name: 'Proposals could not be loaded'})).toBeNull();
    expect(ui.getByText('Jordan Example')).toBeTruthy();

    act(() => { fireEvent.click(within(alert).getByRole('button', {name: 'Dismiss'})); });
    expect(ui.queryByRole('alert')).toBeNull();
  });

  it('reports readback failure after a successful review as a load error instead of a review error', async () => {
    let getCount = 0;
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST' && url.endsWith('/review')) {
        return new Response(JSON.stringify({ok: true}), {
          status: 200, headers: {'content-type': 'application/json'},
        });
      }
      getCount += 1;
      if (getCount === 1) {
        return new Response(JSON.stringify({profile_id: 'profile-A', proposals: [sampleProposal]}), {
          status: 200, headers: {'content-type': 'application/json'},
        });
      }
      return new Response(JSON.stringify({detail: 'Readback failed'}), {
        status: 503, headers: {'content-type': 'application/json'},
      });
    });
    vi.stubGlobal('fetch', fetchMock);

    const ui = await mountProposals();
    await act(async () => {
      fireEvent.click(ui.getByRole('button', {name: 'Review and save CRM candidate'}));
    });
    await flush();

    const alert = ui.getByRole('alert');
    expect(within(alert).getByRole('heading', {name: 'Proposals could not be loaded'})).toBeTruthy();
    expect(ui.queryByRole('heading', {name: 'Proposal could not be updated'})).toBeNull();
    expect(ui.queryByRole('heading', {name: 'No evidence proposals yet'})).toBeNull();
    expect((ui.getByRole('button', {name: 'Add evidence proposal'}) as HTMLButtonElement).disabled).toBe(true);
  });

  it('does not label a blocked proposal as reviewed and lets the user dismiss it', async () => {
    let dismissedAt: string | null = null;
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST' && url.endsWith('/dismiss')) {
        dismissedAt = '2026-12-19T19:00:00Z';
        return new Response(JSON.stringify({ok: true}), {
          status: 200, headers: {'content-type': 'application/json'},
        });
      }
      return new Response(JSON.stringify({profile_id: 'profile-A', proposals: [{
        ...sampleProposal, disposition: 'REVIEW_REQUIRED',
        review_reasons: ['CONFLICTING_IDENTITIES'], dismissed_at: dismissedAt,
      }]}), {status: 200, headers: {'content-type': 'application/json'}});
    });
    vi.stubGlobal('fetch', fetchMock);

    const ui = await mountProposals();
    expect(ui.queryByText('Reviewed')).toBeNull();
    expect(ui.queryByRole('button', {name: 'Review and save CRM candidate'})).toBeNull();
    await act(async () => {
      fireEvent.click(ui.getByRole('button', {name: 'Dismiss proposal'}));
    });
    await flush();

    const post = fetchMock.mock.calls.find(([, init]) => init?.method === 'POST')!;
    expect(post[0]).toContain('/profiles/profile-A/contact-proposals/prop-1/dismiss');
    expect(JSON.parse(String(post[1]!.body)).user_reviewed).toBe(true);
    expect(ui.getAllByText('Dismissed').length).toBeGreaterThan(0);
    expect(ui.queryByRole('button', {name: 'Dismiss proposal'})).toBeNull();
  });

  const publicProposal = (requestId: string, overrides: Record<string, unknown> = {}) => ({
    id: 'prop-public-1',
    profile_id: 'profile-A',
    request_id: requestId,
    expires_at: '2026-12-30T00:00:00Z',
    reviewed_at: null,
    dismissed_at: null,
    crm_contact_id: null,
    disposition: 'AWAITING_USER_REVIEW',
    review_reasons: [],
    attributed_name: 'Riley Example',
    role_excerpt: 'Riley Example, hiring manager for the reliability team.',
    source_reference: 'https://careers.example.test/team',
    observed_at: '2026-12-19T18:00:00Z',
    scope: {
      profile_id: 'profile-A',
      company_id: 'cmp-1',
      company_purpose: 'Hiring team review',
      job_id: 'job-1',
      job_role: 'Staff Engineer',
    },
    origin: {
      kind: 'PUBLIC_SOURCE',
      source_id: 'careers-team',
      source_type: 'EMPLOYER_TEAM_PAGE',
      requested_url: 'https://careers.example.test/team',
      source_url: 'https://careers.example.test/team',
    },
    uncertainty: {level: 'MEDIUM', reasons: ['ROLE_EVIDENCE_INDIRECT']},
    crm_handoff: {status: 'NOT_REVIEWED'},
    ...overrides,
  });

  function publicDialogElement() {
    return document.querySelector('dialog[aria-label="Propose from public sources"]') as HTMLDialogElement;
  }

  async function fillPublicScope(modal: ReturnType<typeof within>) {
    fireEvent.change(modal.getByLabelText('Company ID'), {target: {value: ' cmp-1 '}});
    fireEvent.change(modal.getByLabelText('Company purpose'), {target: {value: 'Hiring team review'}});
    fireEvent.change(modal.getByLabelText('Job ID'), {target: {value: 'job-1'}});
    fireEvent.change(modal.getByLabelText('Job role'), {target: {value: 'Staff Engineer'}});
  }

  it('requires an explicitly enabled public source and shows source outcomes, provenance, and uncertainty', async () => {
    const postedBodies: Record<string, unknown>[] = [];
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        expect(url).toBe('/profiles/profile-A/contact-proposals/public-sources');
        const body = JSON.parse(String(init.body)) as Record<string, unknown>;
        postedBodies.push(body);
        return new Response(JSON.stringify({
          profile_id: 'profile-A',
          request_id: body.request_id,
          sources: [
            {source_id: 'careers-team', source_type: 'EMPLOYER_TEAM_PAGE',
              url: 'https://careers.example.test/team', status: 'FETCHED', reason: null, observations: 1},
            {source_id: 'social', source_type: 'EMPLOYER_PUBLIC_PAGE',
              url: 'https://www.linkedin.com/in/synthetic-person', status: 'BLOCKED',
              reason: 'SOURCE_HOST_BLOCKED', observations: 0},
            {source_id: 'careers-people', source_type: 'EMPLOYER_PUBLIC_PAGE',
              url: 'https://careers.example.test/people', status: 'DISABLED',
              reason: 'SOURCE_NOT_ENABLED', observations: 0},
          ],
          proposals: [publicProposal(String(body.request_id))],
          outbound_action: 'NONE',
        }), {status: 201, headers: {'content-type': 'application/json'}});
      }
      return new Response(JSON.stringify({
        profile_id: 'profile-A',
        proposals: postedBodies.length ? [publicProposal(String(postedBodies[0].request_id))] : [],
      }), {status: 200, headers: {'content-type': 'application/json'}});
    });
    vi.stubGlobal('fetch', fetchMock);

    const ui = await mountProposals();
    act(() => { fireEvent.click(ui.getByRole('button', {name: 'Propose from public sources'})); });
    const dialog = publicDialogElement();
    expect(dialog.hasAttribute('open')).toBe(true);
    const modal = within(dialog);
    await act(async () => { await fillPublicScope(modal); });

    const first = within(modal.getByRole('group', {name: 'Public source 1'}));
    fireEvent.change(first.getByLabelText('Source ID'), {target: {value: ' careers-team '}});
    fireEvent.change(first.getByLabelText('Source URL'), {target: {value: ' https://careers.example.test/team '}});
    const firstToggle = first.getByLabelText('Enable this source') as HTMLInputElement;
    expect(firstToggle.checked).toBe(false);
    expect((modal.getByRole('button', {name: 'Propose from enabled sources'}) as HTMLButtonElement).disabled).toBe(true);

    await act(async () => {
      fireEvent.submit(dialog.querySelector('form')!);
    });
    await flush();
    expect(within(dialog).getByRole('heading', {name: 'Public sources could not be proposed'})).toBeTruthy();
    expect(within(dialog).getByText(/Enable at least one public source before fetching/)).toBeTruthy();
    expect(postedBodies).toHaveLength(0);

    act(() => { fireEvent.click(firstToggle); });
    act(() => { fireEvent.click(modal.getByRole('button', {name: 'Add another source'})); });
    const second = within(modal.getByRole('group', {name: 'Public source 2'}));
    fireEvent.change(second.getByLabelText('Source ID'), {target: {value: 'social'}});
    fireEvent.change(second.getByLabelText('Source type'), {target: {value: 'EMPLOYER_PUBLIC_PAGE'}});
    fireEvent.change(second.getByLabelText('Source URL'), {target: {value: 'https://www.linkedin.com/in/synthetic-person'}});
    act(() => { fireEvent.click(second.getByLabelText('Enable this source')); });
    act(() => { fireEvent.click(modal.getByRole('button', {name: 'Add another source'})); });
    const third = within(modal.getByRole('group', {name: 'Public source 3'}));
    fireEvent.change(third.getByLabelText('Source ID'), {target: {value: 'careers-people'}});
    fireEvent.change(third.getByLabelText('Source URL'), {target: {value: 'https://careers.example.test/people'}});

    const submit = modal.getByRole('button', {name: 'Propose from enabled sources'}) as HTMLButtonElement;
    expect(submit.disabled).toBe(false);
    act(() => { fireEvent.click(submit); });
    await flush();

    expect(postedBodies).toHaveLength(1);
    const body = postedBodies[0];
    expect(body).toMatchObject({
      company_id: 'cmp-1',
      company_purpose: 'Hiring team review',
      job_id: 'job-1',
      job_role: 'Staff Engineer',
      sources: [
        {source_id: 'careers-team', source_type: 'EMPLOYER_TEAM_PAGE',
          url: 'https://careers.example.test/team', enabled: true},
        {source_id: 'social', source_type: 'EMPLOYER_PUBLIC_PAGE',
          url: 'https://www.linkedin.com/in/synthetic-person', enabled: true},
        {source_id: 'careers-people', source_type: 'EMPLOYER_TEAM_PAGE',
          url: 'https://careers.example.test/people', enabled: false},
      ],
    });
    expect(typeof body.request_id).toBe('string');
    expect(dialog.hasAttribute('open')).toBe(false);

    const status = ui.getByRole('status');
    expect(status.textContent).toContain('Public-source proposals saved for review: 1 proposal(s) from 1 fetched source(s); 2 source(s) were not fetched.');
    expect(status.textContent).toContain('No contact or outreach action was performed.');

    const resultsDetails = container!.querySelector('details.proposal-source-results-disclosure') as HTMLDetailsElement;
    expect(resultsDetails).toBeTruthy();
    expect(resultsDetails.open).toBe(false);
    expect(resultsDetails.querySelector('summary')?.textContent).toContain('Public source results');
    act(() => { fireEvent.click(resultsDetails.querySelector('summary')!); });
    expect(resultsDetails.open).toBe(true);
    const results = document.querySelector('section[aria-label="Public source results"]') as HTMLElement;
    expect(results).toBeTruthy();
    const resultsUi = within(results);
    expect(resultsUi.getByText('Fetched')).toBeTruthy();
    expect(resultsUi.getByText('Blocked')).toBeTruthy();
    expect(resultsUi.getByText('Disabled')).toBeTruthy();
    expect(resultsUi.getByText(/SOURCE_HOST_BLOCKED/)).toBeTruthy();
    expect(resultsUi.getByText(/SOURCE_NOT_ENABLED/)).toBeTruthy();
    expect(resultsUi.getByText('1 observation(s)')).toBeTruthy();

    expect(ui.getByText('Riley Example')).toBeTruthy();
    expect(ui.getByText(/Public source: careers-team/)).toBeTruthy();
    expect(ui.getByText('Uncertainty: MEDIUM')).toBeTruthy();
    expect(ui.getByText(/role evidence is indirect/)).toBeTruthy();
    expect(ui.getByRole('button', {name: 'Review and save CRM candidate'})).toBeTruthy();
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1);
  });

  it('saves a user evidence proposal with missing provenance as review-required and confirms readback', async () => {
    const postedBodies: Record<string, unknown>[] = [];
    const missingProvenance = {
      id: 'prop-missing',
      profile_id: 'profile-A',
      request_id: 'pending',
      expires_at: '2026-12-30T00:00:00Z',
      reviewed_at: null,
      dismissed_at: null,
      crm_contact_id: null,
      disposition: 'REVIEW_REQUIRED',
      review_reasons: ['MISSING_PROVENANCE'],
      attributed_name: 'Jordan Example',
      role_excerpt: 'Hiring manager',
      source_reference: null,
      observed_at: null,
      scope: {
        profile_id: 'profile-A',
        company_id: 'cmp-1',
        company_purpose: 'Hiring team review',
        job_id: 'job-1',
        job_role: 'Staff Engineer',
      },
      crm_handoff: null,
    };
    const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        const body = JSON.parse(String(init.body)) as Record<string, unknown>;
        postedBodies.push(body);
        return new Response(JSON.stringify({
          profile_id: 'profile-A',
          proposals: [{...missingProvenance, request_id: body.request_id}],
        }), {status: 200, headers: {'content-type': 'application/json'}});
      }
      return new Response(JSON.stringify({
        profile_id: 'profile-A',
        proposals: postedBodies.length
          ? [{...missingProvenance, request_id: postedBodies[0].request_id}]
          : [],
      }), {status: 200, headers: {'content-type': 'application/json'}});
    });
    vi.stubGlobal('fetch', fetchMock);

    const ui = await mountProposals();
    act(() => { fireEvent.click(ui.getAllByRole('button', {name: 'Add evidence proposal'})[0]); });
    const dialog = container!.querySelector('dialog[aria-label="Add evidence proposal"]') as HTMLDialogElement;
    const modal = within(dialog);
    fireEvent.change(modal.getByLabelText('Company ID'), {target: {value: 'cmp-1'}});
    fireEvent.change(modal.getByLabelText('Company purpose'), {target: {value: 'Hiring team review'}});
    fireEvent.change(modal.getByLabelText('Job ID'), {target: {value: 'job-1'}});
    fireEvent.change(modal.getByLabelText('Job role'), {target: {value: 'Staff Engineer'}});
    fireEvent.change(modal.getByLabelText('Attributed name'), {target: {value: 'Jordan Example'}});
    fireEvent.change(modal.getByLabelText('Role evidence'), {target: {value: 'Hiring manager'}});
    await act(async () => { fireEvent.submit(dialog.querySelector('form')!); });
    await flush();

    expect(postedBodies).toHaveLength(1);
    expect(postedBodies[0]).toMatchObject({
      company_id: 'cmp-1',
      company_purpose: 'Hiring team review',
      job_id: 'job-1',
      job_role: 'Staff Engineer',
      evidence: [{
        profile_id: 'profile-A',
        company_id: 'cmp-1',
        company_purpose: 'Hiring team review',
        job_id: 'job-1',
        job_role: 'Staff Engineer',
        source_reference: null,
        observed_at: null,
        attributed_name: 'Jordan Example',
        role_excerpt: 'Hiring manager',
      }],
    });
    expect(typeof postedBodies[0].request_id).toBe('string');
    expect(dialog.hasAttribute('open')).toBe(false);
    expect(ui.getByRole('status').textContent).toContain('Evidence proposals saved for review.');
    expect(ui.getByRole('status').textContent).toContain('No contact or outreach action was performed.');
    expect(ui.getByText('Jordan Example')).toBeTruthy();
    expect(ui.getByText('Missing source URL')).toBeTruthy();
    expect(ui.getByText('Missing observation time')).toBeTruthy();
    expect(ui.getByText(/Missing provenance: a source URL and observation time are required before CRM handoff/)).toBeTruthy();
    expect(ui.getByText('Review required')).toBeTruthy();
    expect(ui.queryByRole('button', {name: 'Review and save CRM candidate'})).toBeNull();
    expect(ui.getByRole('button', {name: 'Dismiss proposal'})).toBeTruthy();
  });

  it('guides conflict review refusal and releases a remaining proposal after dismissal', async () => {
    const firstProposal = {
      ...publicProposal('req-conflict'),
      id: 'prop-conflict-1',
      attributed_name: 'Riley Example',
      disposition: 'REVIEW_REQUIRED',
      review_reasons: ['CONFLICTING_IDENTITIES'],
      origin: null,
      uncertainty: null,
      crm_handoff: null,
    };
    const secondProposal = {
      ...firstProposal,
      id: 'prop-conflict-2',
      attributed_name: 'Casey Example',
    };
    let dismissed = false;
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST' && url.endsWith('/dismiss')) {
        expect(url).toBe('/profiles/profile-A/contact-proposals/prop-conflict-1/dismiss');
        expect(JSON.parse(String(init.body))).toMatchObject({user_reviewed: true});
        expect(Number.isNaN(new Date(JSON.parse(String(init.body)).dismissed_at).getTime())).toBe(false);
        dismissed = true;
        return new Response(JSON.stringify({ok: true}), {
          status: 200, headers: {'content-type': 'application/json'},
        });
      }
      return new Response(JSON.stringify({
        profile_id: 'profile-A',
        proposals: [
          {...firstProposal, dismissed_at: dismissed ? '2026-12-19T19:00:00Z' : null},
          dismissed
            ? {...secondProposal, disposition: 'AWAITING_USER_REVIEW', review_reasons: []}
            : secondProposal,
        ],
      }), {status: 200, headers: {'content-type': 'application/json'}});
    });
    vi.stubGlobal('fetch', fetchMock);

    const ui = await mountProposals();
    expect(ui.getAllByText(/Conflicting identities: dismiss the competing proposal for this job/)).toHaveLength(2);
    expect(ui.queryByRole('button', {name: 'Review and save CRM candidate'})).toBeNull();
    act(() => { fireEvent.click(ui.getAllByRole('button', {name: 'Dismiss proposal'})[0]); });
    await flush();

    expect(dismissed).toBe(true);
    expect(ui.getAllByText('Dismissed').length).toBeGreaterThan(0);
    expect(ui.getByText(/Evidence retained; no outreach was performed/)).toBeTruthy();
    expect(ui.getByText(/any remaining non-conflicting proposal for this job may now be reviewed/)).toBeTruthy();
    expect(ui.getByRole('button', {name: 'Review and save CRM candidate'})).toBeTruthy();
    expect(ui.queryAllByRole('button', {name: 'Dismiss proposal'})).toHaveLength(1);
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1);
  });

  it('surfaces a conflict-specific recovery when CRM review is refused', async () => {
    const conflictProposal = {
      ...sampleProposal,
      review_reasons: [],
    };
    const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method === 'POST' && _url.endsWith('/review')) {
        return new Response(JSON.stringify({detail: 'CONTACT_PROPOSAL_CONFLICTING_IDENTITIES'}), {
          status: 422, headers: {'content-type': 'application/json'},
        });
      }
      return new Response(JSON.stringify({profile_id: 'profile-A', proposals: [conflictProposal]}), {
        status: 200, headers: {'content-type': 'application/json'},
      });
    });
    vi.stubGlobal('fetch', fetchMock);

    const ui = await mountProposals();
    act(() => { fireEvent.click(ui.getByRole('button', {name: 'Review and save CRM candidate'})); });
    await flush();

    const alert = ui.getByRole('alert');
    expect(within(alert).getByRole('heading', {name: 'Identity conflict blocks CRM review'})).toBeTruthy();
    expect(within(alert).getByText(/Dismiss the competing proposal for this job/)).toBeTruthy();
    expect(ui.getByText('Jordan Example')).toBeTruthy();
    expect(ui.queryByRole('status')).toBeNull();
  });

  it('reviews an eligible proposal into the CRM and shows the confirmed handoff without outreach', async () => {
    const eligible = {...sampleProposal, review_reasons: []};
    const reviewed = {
      ...eligible,
      disposition: 'USER_REVIEWED',
      reviewed_at: '2026-12-19T19:05:00Z',
      crm_contact_id: 'contact-crm-1',
      crm_handoff: {
        status: 'USER_REVIEWED_CANDIDATE',
        crm_contact_id: 'contact-crm-1',
        crm_write_performed: true,
        outbound_action: 'NONE',
        candidate: {
          name: 'Jordan Example',
          role_evidence: 'Hiring manager on fictional posting.',
          source_reference: 'https://example.invalid/jobs/1',
          observed_at: '2026-12-19T18:00:00Z',
          user_reviewed: true,
          reviewed_at: '2026-12-19T19:05:00Z',
        },
      },
    };
    let isReviewed = false;
    const reviewBodies: Record<string, unknown>[] = [];
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST' && url.endsWith('/review')) {
        reviewBodies.push(JSON.parse(String(init.body)) as Record<string, unknown>);
        isReviewed = true;
        return new Response(JSON.stringify(reviewed), {
          status: 200, headers: {'content-type': 'application/json'},
        });
      }
      return new Response(JSON.stringify({
        profile_id: 'profile-A',
        proposals: [isReviewed ? reviewed : eligible],
      }), {status: 200, headers: {'content-type': 'application/json'}});
    });
    vi.stubGlobal('fetch', fetchMock);

    const ui = await mountProposals();
    act(() => { fireEvent.click(ui.getByRole('button', {name: 'Review and save CRM candidate'})); });
    await flush();

    expect(reviewBodies).toHaveLength(1);
    expect(reviewBodies[0]).toMatchObject({user_reviewed: true});
    expect(typeof reviewBodies[0].request_id).toBe('string');
    expect(Number.isNaN(new Date(String(reviewBodies[0].reviewed_at)).getTime())).toBe(false);
    expect(ui.getByRole('status').textContent).toContain('saved to CRM contact contact-crm-1');
    expect(ui.getByRole('status').textContent).toContain('No outreach was performed.');
    expect(ui.getByText('Reviewed')).toBeTruthy();
    expect(ui.getByText('contact-crm-1')).toBeTruthy();
    expect(ui.getAllByText(/No outreach was performed/).length).toBeGreaterThan(0);
    expect(ui.queryByRole('button', {name: 'Review and save CRM candidate'})).toBeNull();
    expect(ui.queryByRole('button', {name: 'Dismiss proposal'})).toBeNull();
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1);
  });

  it('does not claim a CRM handoff when the reviewed readback still awaits review', async () => {
    const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method === 'POST' && _url.endsWith('/review')) {
        return new Response(JSON.stringify({id: 'prop-1', profile_id: 'profile-A',
          disposition: 'USER_REVIEWED', crm_contact_id: 'contact-crm-1'}), {
          status: 200, headers: {'content-type': 'application/json'},
        });
      }
      return new Response(JSON.stringify({profile_id: 'profile-A', proposals: [sampleProposal]}), {
        status: 200, headers: {'content-type': 'application/json'},
      });
    });
    vi.stubGlobal('fetch', fetchMock);

    const ui = await mountProposals();
    act(() => { fireEvent.click(ui.getByRole('button', {name: 'Review and save CRM candidate'})); });
    await flush();

    const alert = ui.getByRole('alert');
    expect(within(alert).getByText(/not confirmed by the durable CRM readback/)).toBeTruthy();
    expect(ui.queryByRole('status')).toBeNull();
    expect(ui.getByRole('button', {name: 'Review and save CRM candidate'})).toBeTruthy();
  });
});
