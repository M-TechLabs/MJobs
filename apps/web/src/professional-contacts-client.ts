import { api } from './api';

export type ProfessionalContactLinkType = 'company' | 'job' | 'application';
export type ProfessionalContactSourceType = 'USER_ENTERED' | 'CITED_SOURCE';
export type ProfessionalContactFollowUpState = 'NONE' | 'PLANNED' | 'DONE';
export type ProfessionalContactInteractionKind = 'NOTE' | 'MEETING' | 'CALL' | 'EMAIL' | 'OTHER';

export type ProfessionalContactLink = {
  id: string;
  type: ProfessionalContactLinkType;
  entity_id: string;
  label: string;
};

export type ProfessionalContactInteraction = {
  id: string;
  kind: ProfessionalContactInteractionKind | 'DUPLICATE_REVIEW';
  occurred_at: string;
  text: string;
  related_contact_id?: string | null;
  duplicate_decision?: 'SAME_PERSON' | 'DISTINCT' | null;
};

export type ProfessionalContact = {
  id: string;
  profile_id: string;
  name: string;
  role: string;
  organization: string;
  email: string;
  source_type: ProfessionalContactSourceType;
  source_url: string;
  revision: number;
  duplicate_review: 'NONE' | 'POSSIBLE_DUPLICATE' | 'REVIEWED';
  duplicate_candidates: readonly {id: string; name: string}[];
  follow_up_at: string | null;
  follow_up_state: ProfessionalContactFollowUpState;
  links: readonly ProfessionalContactLink[];
  interactions: readonly ProfessionalContactInteraction[];
};

export type ProfessionalContactDraft = Pick<ProfessionalContact,
  'name' | 'role' | 'organization' | 'email' | 'source_type' | 'source_url' |
  'follow_up_at' | 'follow_up_state'>;

export type ProfessionalContactLinkDraft = {
  type: ProfessionalContactLinkType;
  entity_id: string;
  label: string;
};

export type ProfessionalContactInteractionDraft = {
  kind: ProfessionalContactInteractionKind;
  occurred_at: string;
  text: string;
};

export type ProfessionalContactExport = {
  version: 1;
  profile_id: string;
  exported_at: string;
  contacts: readonly ProfessionalContact[];
};

export type ProfessionalContactsClient = {
  list(profileId: string): Promise<{profile_id: string; contacts: readonly ProfessionalContact[]}>;
  create(profileId: string, draft: ProfessionalContactDraft): Promise<ProfessionalContact>;
  update(profileId: string, contactId: string, expectedRevision: number,
    draft: ProfessionalContactDraft): Promise<ProfessionalContact>;
  remove(profileId: string, contactId: string): Promise<void>;
  addLink(profileId: string, contactId: string, draft: ProfessionalContactLinkDraft): Promise<ProfessionalContact>;
  removeLink(profileId: string, contactId: string, linkId: string): Promise<void>;
  addInteraction(profileId: string, contactId: string,
    draft: ProfessionalContactInteractionDraft): Promise<ProfessionalContact>;
  pendingNoteInteractionId(profileId: string, contactId: string): Promise<string>;
  confirmCreateReadback(profileId: string, contactId: string): Promise<void>;
  confirmNoteReadback(profileId: string, contactId: string, interactionId: string): Promise<void>;
  hasPendingCreateAction(profileId: string): boolean;
  hasPendingNoteAction(profileId: string, contactId: string): boolean;
  pendingAction(profileId: string): {operation: 'create' | 'note'; scope_id: string} | null;
  confirmNewCreateAction(profileId: string): void;
  confirmNewNoteAction(profileId: string, contactId: string): void;
  reviewDuplicate(profileId: string, contactId: string, duplicateId: string,
    decision: 'SAME_PERSON' | 'DISTINCT'): Promise<ProfessionalContact>;
  export(profileId: string): Promise<ProfessionalContactExport>;
};

export class ProfessionalContactOutcomeUncertainError extends Error {
  constructor(readonly operation: 'create' | 'note', readonly scope_id: string, message: string) {
    super(message);
    this.name = 'ProfessionalContactOutcomeUncertainError';
  }
}

function collection(profileId: string): string {
  if (!profileId.trim()) throw new Error('Select a profile before opening professional contacts.');
  return `/profiles/${encodeURIComponent(profileId)}/professional-contacts`;
}

function item(profileId: string, contactId: string): string {
  if (!contactId.trim()) throw new Error('A contact ID is required.');
  return `${collection(profileId)}/${encodeURIComponent(contactId)}`;
}

export function createProfessionalContactsClient(): ProfessionalContactsClient {
  const pendingIds = new Map<string, string>();
  type PendingAction = {profile_id: string; operation: 'create' | 'note'; scope_id: string; request_id: string};
  function pendingKey(profileId: string, operation: 'create' | 'note', scopeId = ''): string {
    return `mjobs-professional-contact-action:${encodeURIComponent(profileId)}:${operation}:${encodeURIComponent(scopeId)}`;
  }
  function loadPending(profileId: string, operation: 'create' | 'note', scopeId = ''): PendingAction | undefined {
    const value = sessionStorage.getItem(pendingKey(profileId, operation, scopeId));
    if (!value) return undefined;
    const action = JSON.parse(value) as PendingAction;
    if (action.profile_id !== profileId || action.operation !== operation
        || action.scope_id !== scopeId || !action.request_id) {
      throw new Error('A pending contact action could not be safely read; export or resolve it before continuing.');
    }
    return action;
  }
  function savePending(profileId: string, operation: 'create' | 'note', scopeId = ''): PendingAction {
    const action = {profile_id: profileId, operation, scope_id: scopeId, request_id: crypto.randomUUID()};
    sessionStorage.setItem(pendingKey(profileId, operation, scopeId), JSON.stringify(action));
    return action;
  }
  function clearPending(profileId: string, operation: 'create' | 'note', scopeId = ''): void {
    sessionStorage.removeItem(pendingKey(profileId, operation, scopeId));
  }
  function hasPending(profileId: string, operation: 'create' | 'note', scopeId = ''): boolean {
    try { return Boolean(loadPending(profileId, operation, scopeId)); }
    catch { return true; }
  }
  function pendingAction(profileId: string): {operation: 'create' | 'note'; scope_id: string} | null {
    if (hasPending(profileId, 'create')) return {operation: 'create', scope_id: ''};
    const prefix = `mjobs-professional-contact-action:${encodeURIComponent(profileId)}:note:`;
    for (let index = 0; index < sessionStorage.length; index++) {
      const key = sessionStorage.key(index);
      if (!key?.startsWith(prefix)) continue;
      const value = sessionStorage.getItem(key);
      if (!value) continue;
      try {
        const action = JSON.parse(value) as PendingAction;
        if (action.profile_id === profileId && action.operation === 'note'
            && action.scope_id && action.request_id) {
          return {operation: 'note', scope_id: action.scope_id};
        }
      } catch { return {operation: 'note', scope_id: decodeURIComponent(key.slice(prefix.length))}; }
    }
    return null;
  }
  async function scopedNoteInteractionId(profileId: string, contactId: string,
    action: PendingAction): Promise<string> {
    try {
      const receipt = await api<{status: string; operation: string; profile_id: string;
        request_id: string; contact_id: string; interaction_id: string}>(
        `${item(profileId, contactId)}/requests/note/${encodeURIComponent(action.request_id)}`);
      if (receipt.status !== 'committed' || receipt.operation !== 'note'
          || receipt.profile_id !== profileId || receipt.request_id !== action.request_id
          || receipt.contact_id !== contactId || typeof receipt.interaction_id !== 'string'
          || !receipt.interaction_id) {
        throw new Error('The note receipt did not match the pending action.');
      }
      return receipt.interaction_id;
    } catch {
      throw new ProfessionalContactOutcomeUncertainError('note', contactId,
        'The note receipt is missing or mismatched; the same action ID is retained.');
    }
  }
  async function pendingNoteInteractionId(profileId: string, contactId: string): Promise<string> {
    const action = loadPending(profileId, 'note', contactId);
    if (!action) throw new ProfessionalContactOutcomeUncertainError(
      'note', contactId, 'The pending note action is unavailable; no action was cleared.');
    return scopedNoteInteractionId(profileId, contactId, action);
  }
  async function confirmReadback(profileId: string, operation: 'create' | 'note',
    scopeId: string, contactId: string, interactionId?: string): Promise<void> {
    const action = loadPending(profileId, operation, scopeId);
    if (!action) throw new ProfessionalContactOutcomeUncertainError(
      operation, scopeId, 'The pending contact action is unavailable; no action was cleared.');
    const path = operation === 'create'
      ? `${collection(profileId)}/requests/create/${encodeURIComponent(action.request_id)}`
      : `${item(profileId, scopeId)}/requests/note/${encodeURIComponent(action.request_id)}`;
    try {
      const receipt = await api<{status: string; operation: string; profile_id: string;
        request_id: string; contact_id: string; interaction_id?: string}>(path);
      if (receipt.status !== 'committed' || receipt.operation !== operation
          || receipt.profile_id !== profileId || receipt.request_id !== action.request_id
          || receipt.contact_id !== contactId || (operation === 'note'
            && (contactId !== scopeId || !interactionId || receipt.interaction_id !== interactionId))) {
        throw new Error('The receipt did not match the durable readback.');
      }
      clearPending(profileId, operation, scopeId);
    } catch {
      throw new ProfessionalContactOutcomeUncertainError(operation, scopeId,
        'The durable record is not yet confirmed by its scoped receipt; the same action ID is retained.');
    }
  }
  async function recover<T extends ProfessionalContact>(profileId: string, operation: 'create' | 'note',
    scopeId: string, receiptPath: string): Promise<T> {
    const action = loadPending(profileId, operation, scopeId);
    if (!action) throw new Error('There is no pending contact action to recover.');
    try {
      const receipt = await api<{status: string; operation: string; profile_id: string;
        request_id: string; contact_id: string; interaction_id?: string}>(receiptPath);
      if (receipt.status !== 'committed' || receipt.operation !== operation
          || receipt.profile_id !== profileId || receipt.request_id !== action.request_id
          || (operation === 'note' && receipt.contact_id !== scopeId)) {
        throw new Error('The contact receipt did not match this pending action.');
      }
      const contact = await api<T>(item(profileId, receipt.contact_id));
      if (contact.profile_id !== profileId || contact.id !== receipt.contact_id) {
        throw new Error('The recovered contact did not match the receipt scope.');
      }
      if (operation === 'note' && (!receipt.interaction_id
          || !contact.interactions.some(entry => entry.id === receipt.interaction_id && entry.kind === 'NOTE'))) {
        throw new Error('The recovered contact did not contain the scoped NOTE interaction.');
      }
      return contact;
    } catch {
      throw new ProfessionalContactOutcomeUncertainError(operation, scopeId,
        'The earlier contact action is still unconfirmed. No retry was sent; confirm a new action to proceed.');
    }
  }
  async function recoverableWrite(profileId: string, operation: 'create' | 'note', scopeId: string,
    path: string, body: object): Promise<ProfessionalContact> {
    const pending = loadPending(profileId, operation, scopeId);
    if (pending) return recover(profileId, operation, scopeId,
      operation === 'create'
        ? `${collection(profileId)}/requests/create/${encodeURIComponent(pending.request_id)}`
        : `${item(profileId, scopeId)}/requests/note/${encodeURIComponent(pending.request_id)}`);
    const action = savePending(profileId, operation, scopeId);
    try {
      const contact = await api<ProfessionalContact>(path, {
        method: 'POST', body: JSON.stringify({...body, request_id: action.request_id}),
      });
      if (contact.profile_id !== profileId || (operation === 'note' && contact.id !== scopeId)) {
        throw new Error('The saved contact did not match the requested profile and operation.');
      }
      return contact;
    } catch {
      throw new ProfessionalContactOutcomeUncertainError(operation, scopeId,
        'The write acknowledgement is unconfirmed; the same action ID is retained for reconciliation.');
    }
  }
  async function write<T>(key: string, path: string, body: object, method = 'POST'): Promise<T> {
    const requestId = pendingIds.get(key) || crypto.randomUUID();
    try {
      const result = await api<T>(path, {
        method, body: JSON.stringify({...body, request_id: requestId}),
      });
      pendingIds.delete(key);
      return result;
    } catch (error) {
      // Keep the same id after an ambiguous timeout so a retry cannot append a duplicate.
      pendingIds.set(key, requestId);
      throw error;
    }
  }
  return {
    list: profileId => api<{profile_id: string; contacts: readonly ProfessionalContact[]}>(collection(profileId)),
    create: (profileId, draft) => recoverableWrite(
      profileId, 'create', '', collection(profileId), draft),
    update: (profileId, contactId, expectedRevision, draft) => write<ProfessionalContact>(
      `update\u0000${profileId}\u0000${contactId}\u0000${expectedRevision}\u0000${JSON.stringify(draft)}`,
      item(profileId, contactId), {expected_revision: expectedRevision, ...draft}, 'PUT'),
    remove: async (profileId, contactId) => {
      await api(item(profileId, contactId), {method: 'DELETE'});
    },
    addLink: (profileId, contactId, draft) => write<ProfessionalContact>(
      `link\u0000${profileId}\u0000${contactId}\u0000${JSON.stringify(draft)}`,
      `${item(profileId, contactId)}/links`, draft),
    removeLink: async (profileId, contactId, linkId) => {
      await api(`${item(profileId, contactId)}/links/${encodeURIComponent(linkId)}`, {method: 'DELETE'});
    },
    addInteraction: (profileId, contactId, draft) => draft.kind === 'NOTE'
      ? recoverableWrite(profileId, 'note', contactId, `${item(profileId, contactId)}/interactions`, draft)
      : write<ProfessionalContact>(
        `interaction\u0000${profileId}\u0000${contactId}\u0000${JSON.stringify(draft)}`,
        `${item(profileId, contactId)}/interactions`, draft),
    pendingNoteInteractionId,
    confirmCreateReadback: (profileId, contactId) =>
      confirmReadback(profileId, 'create', '', contactId),
    confirmNoteReadback: (profileId, contactId, interactionId) =>
      confirmReadback(profileId, 'note', contactId, contactId, interactionId),
    hasPendingCreateAction: profileId => hasPending(profileId, 'create'),
    hasPendingNoteAction: (profileId, contactId) => hasPending(profileId, 'note', contactId),
    pendingAction,
    confirmNewCreateAction: profileId => clearPending(profileId, 'create'),
    confirmNewNoteAction: (profileId, contactId) => clearPending(profileId, 'note', contactId),
    reviewDuplicate: async (profileId, contactId, duplicateId, decision) => {
      const key = `duplicate\u0000${profileId}\u0000${contactId}\u0000${duplicateId}\u0000${decision}`;
      const path = `${item(profileId, contactId)}/duplicates/${encodeURIComponent(duplicateId)}`;
      const requestId = pendingIds.get(key) || crypto.randomUUID();
      try {
        const result = await api<ProfessionalContact>(path, {
          method: 'PUT', body: JSON.stringify({decision, request_id: requestId}),
        });
        pendingIds.delete(key);
        return result;
      } catch (error) {
        pendingIds.set(key, requestId);
        throw error;
      }
    },
    export: profileId => api<ProfessionalContactExport>(`${collection(profileId)}/export`),
  };
}
