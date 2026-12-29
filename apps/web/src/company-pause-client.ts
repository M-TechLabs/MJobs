import { api } from './api';

export type CompanyPauseState = {
  profile_id: string;
  company_id: string;
  paused: boolean;
  revision: number;
  reason: string | null;
  updated_at: string | null;
};

/** Request seam shared by the connected component and its deterministic tests. */
export type CompanyPauseRequest = (path: string, init?: RequestInit) => Promise<unknown>;

export const defaultCompanyPauseRequest: CompanyPauseRequest =
  (path, init) => api<unknown>(path, init);

export const COMPANY_PAUSE_REVISION_CONFLICT = 'COMPANY_PAUSE_REVISION_CONFLICT';

function requireCompanyId(companyId: string): string {
  if (typeof companyId !== 'string' || !companyId || companyId !== companyId.trim() ||
      companyId.length > 128) {
    throw new Error('Company identifier is unavailable.');
  }
  return companyId;
}

function requireProfileId(profileId: string): string {
  if (typeof profileId !== 'string' || !profileId || profileId.length > 128) {
    throw new Error('Profile identifier is unavailable.');
  }
  return profileId;
}

export function companyPausePath(profileId: string, companyId: string): string {
  return `/profiles/${encodeURIComponent(requireProfileId(profileId))}/companies/${encodeURIComponent(requireCompanyId(companyId))}/pause`;
}

export function parseCompanyPauseState(
  value: unknown,
  profileId: string,
  companyId: string,
): CompanyPauseState {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error('Invalid company automation pause response.');
  }
  const row = value as Record<string, unknown>;
  if (row.profile_id !== profileId || row.company_id !== companyId ||
      typeof row.paused !== 'boolean' ||
      !Number.isSafeInteger(row.revision) || (row.revision as number) < 0 ||
      (row.reason !== null && typeof row.reason !== 'string') ||
      (row.updated_at !== null && typeof row.updated_at !== 'string')) {
    throw new Error('Company automation pause state did not match the selected profile and company.');
  }
  return {
    profile_id: profileId,
    company_id: companyId,
    paused: row.paused,
    revision: row.revision as number,
    reason: row.reason as string | null,
    updated_at: row.updated_at as string | null,
  };
}

export async function readCompanyPause(
  profileId: string,
  companyId: string,
  request: CompanyPauseRequest = defaultCompanyPauseRequest,
): Promise<CompanyPauseState> {
  const path = companyPausePath(profileId, companyId);
  const value = await request(path, { method: 'GET', cache: 'no-store' });
  return parseCompanyPauseState(value, profileId, companyId);
}

export async function writeCompanyPause(
  profileId: string,
  companyId: string,
  change: { paused: boolean; expectedRevision: number; reason?: string | null },
  request: CompanyPauseRequest = defaultCompanyPauseRequest,
): Promise<CompanyPauseState> {
  if (!change || typeof change.paused !== 'boolean') {
    throw new Error('Company automation pause value is invalid.');
  }
  if (!Number.isSafeInteger(change.expectedRevision) || change.expectedRevision < 0) {
    throw new Error('Company automation pause revision is invalid.');
  }
  const body: { paused: boolean; expected_revision: number; reason?: string | null } = {
    paused: change.paused,
    expected_revision: change.expectedRevision,
  };
  if (change.reason !== undefined) body.reason = change.reason;
  const value = await request(companyPausePath(profileId, companyId), {
    method: 'PUT',
    body: JSON.stringify(body),
  });
  const state = parseCompanyPauseState(value, profileId, companyId);
  if (state.paused !== change.paused || state.revision !== change.expectedRevision + 1) {
    throw new Error('Company automation pause change was not confirmed.');
  }
  return state;
}

export function companyPauseErrorInfo(error: unknown): { code: string | null; status: number | null } {
  if (!error || typeof error !== 'object') return { code: null, status: null };
  const record = error as { code?: unknown; status?: unknown };
  return {
    code: typeof record.code === 'string' ? record.code : null,
    status: typeof record.status === 'number' ? record.status : null,
  };
}
