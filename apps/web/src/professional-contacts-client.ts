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
  reviewDuplicate(profileId: string, contactId: string, duplicateId: string,
    decision: 'SAME_PERSON' | 'DISTINCT'): Promise<ProfessionalContact>;
  export(profileId: string): Promise<ProfessionalContactExport>;
};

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
    create: (profileId, draft) => write<ProfessionalContact>(
      `create\u0000${profileId}\u0000${JSON.stringify(draft)}`, collection(profileId), draft),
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
    addInteraction: (profileId, contactId, draft) => write<ProfessionalContact>(
      `interaction\u0000${profileId}\u0000${contactId}\u0000${JSON.stringify(draft)}`,
      `${item(profileId, contactId)}/interactions`, draft),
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
