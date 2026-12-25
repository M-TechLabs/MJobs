import { api } from './api';

export type ContactProposalReviewReason =
  | 'FOREIGN_SCOPE'
  | 'MISSING_PROVENANCE'
  | 'MISSING_ATTRIBUTED_NAME'
  | 'MISSING_ROLE_EXCERPT'
  | 'CONFLICTING_IDENTITIES';

export type ContactProposalOrigin = {
  kind: string;
  source_id?: string;
  source_type?: string;
  requested_url?: string | null;
  source_url?: string | null;
};

export type ContactProposalUncertainty = {
  level: string;
  reasons: readonly string[];
};

export type ContactProposalCrmHandoff = {
  contract?: string;
  status?: string;
  candidate?: {
    profile_id?: string;
    company_id?: string;
    company_purpose?: string;
    job_id?: string;
    job_role?: string;
    name?: string | null;
    role_evidence?: string | null;
    source_reference?: string | null;
    observed_at?: string | null;
    user_reviewed?: boolean;
    reviewed_at?: string | null;
  };
  crm_contact_id?: string;
  crm_write_performed?: boolean;
  outbound_action?: string;
};

export type ContactProposalScope = {
  profile_id: string;
  company_id: string;
  company_purpose: string;
  job_id: string;
  job_role: string;
};

export type ContactProposal = {
  id: string;
  profile_id: string;
  request_id: string;
  expires_at: string;
  reviewed_at: string | null;
  dismissed_at?: string | null;
  crm_contact_id: string | null;
  disposition: string;
  review_reasons: readonly string[];
  attributed_name: string | null;
  role_excerpt: string | null;
  source_reference: string | null;
  observed_at: string | null;
  scope: ContactProposalScope;
  origin?: ContactProposalOrigin | null;
  uncertainty?: ContactProposalUncertainty | null;
  crm_handoff?: ContactProposalCrmHandoff | null;
};

export type ContactProposalList = {
  profile_id: string;
  proposals: readonly ContactProposal[];
};

export type ContactProposalScopeInput = {
  company_id: string;
  company_purpose: string;
  job_id: string;
  job_role: string;
};

export type ContactProposalEvidenceInput = {
  source_reference: string | null;
  observed_at: string | null;
  attributed_name: string | null;
  role_excerpt: string | null;
};

export type ContactProposalPublicSourceInput = {
  source_id: string;
  source_type: string;
  url: string;
  enabled: boolean;
};

export type ContactProposalPublicSourceResult = {
  source_id: string;
  source_type: string;
  url: string | null;
  status: string;
  reason: string | null;
  observations: number;
};

export type ContactProposalPublicSourcesResult = {
  profile_id: string;
  request_id: string;
  sources: readonly ContactProposalPublicSourceResult[];
  proposals: readonly ContactProposal[];
  outbound_action: string;
};

export type ContactProposalsClient = {
  list(profileId: string): Promise<ContactProposalList>;
  createEvidence(
    profileId: string,
    scope: ContactProposalScopeInput,
    evidence: readonly ContactProposalEvidenceInput[],
  ): Promise<ContactProposalList>;
  createPublicSources(
    profileId: string,
    scope: ContactProposalScopeInput,
    sources: readonly ContactProposalPublicSourceInput[],
  ): Promise<ContactProposalPublicSourcesResult>;
  review(profileId: string, proposalId: string, reviewedAt: string): Promise<ContactProposal>;
  dismiss(profileId: string, proposalId: string, dismissedAt: string): Promise<ContactProposal>;
};

function collection(profileId: string): string {
  if (!profileId.trim()) throw new Error('Select a profile before opening contact proposals.');
  return `/profiles/${encodeURIComponent(profileId)}/contact-proposals`;
}

function proposalPath(profileId: string, proposalId: string, action?: 'review' | 'dismiss'): string {
  if (!proposalId.trim()) throw new Error('A proposal ID is required.');
  const base = `${collection(profileId)}/${encodeURIComponent(proposalId)}`;
  return action ? `${base}/${action}` : base;
}

export function createContactProposalsClient(): ContactProposalsClient {
  // Retain one opaque request ID per unresolved write so a retry of the exact
  // same payload cannot create duplicate proposals or a duplicate review.
  const pendingIds = new Map<string, string>();

  async function write<T>(key: string, path: string, body: object): Promise<T> {
    const requestId = pendingIds.get(key) ?? crypto.randomUUID();
    pendingIds.set(key, requestId);
    const result = await api<T>(path, {
      method: 'POST',
      body: JSON.stringify({...body, request_id: requestId}),
    });
    pendingIds.delete(key);
    return result;
  }

  return {
    list: async profileId => api<ContactProposalList>(collection(profileId)),
    createEvidence: async (profileId, scope, evidence) => {
      const path = collection(profileId);
      const body = {
        company_id: scope.company_id,
        company_purpose: scope.company_purpose,
        job_id: scope.job_id,
        job_role: scope.job_role,
        evidence: evidence.map(item => ({profile_id: profileId, ...scope, ...item})),
      };
      const key = `evidence\u0000${profileId}\u0000${JSON.stringify(body)}`;
      return write<ContactProposalList>(key, path, body);
    },
    createPublicSources: async (profileId, scope, sources) => {
      const path = `${collection(profileId)}/public-sources`;
      const body = {
        company_id: scope.company_id,
        company_purpose: scope.company_purpose,
        job_id: scope.job_id,
        job_role: scope.job_role,
        sources: sources.map(source => ({...source})),
      };
      const key = `public\u0000${profileId}\u0000${JSON.stringify(body)}`;
      return write<ContactProposalPublicSourcesResult>(key, path, body);
    },
    review: async (profileId, proposalId, reviewedAt) => {
      const path = proposalPath(profileId, proposalId, 'review');
      const key = `review\u0000${profileId}\u0000${proposalId}`;
      return write<ContactProposal>(key, path, {user_reviewed: true, reviewed_at: reviewedAt});
    },
    dismiss: async (profileId, proposalId, dismissedAt) => api<ContactProposal>(
      proposalPath(profileId, proposalId, 'dismiss'),
      {method: 'POST', body: JSON.stringify({user_reviewed: true, dismissed_at: dismissedAt})},
    ),
  };
}
