export type InterviewResponse = { questionId: string; text: string; updatedAt: string };
export type MockInterviewSession = {
  id: string;
  profileId: string;
  jobId: string;
  packId: string;
  packVersion: number;
  startedAt: string;
  stoppedAt: string | null;
  retentionDays: number | null;
  /** Absent or 'volatile' means audio stays in memory only; 'local' is an explicit per-session opt-in for durable private audio. */
  audioPersistence?: 'volatile' | 'local';
  questions: Array<{id: string; prompt: string}>;
  responses: InterviewResponse[];
};

export type SessionStorage = Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>;
const PREFIX = 'mjobs.mock-interview.v1';
const MAX_SESSIONS = 100;
const MAX_COLLECTION_CHARS = 1_000_000;
const MAX_RESPONSE_CHARS = 20_000;
export const INTERVIEW_RETENTION_DAY_OPTIONS = [30, 90, 365] as const;

export function validRetentionDays(value: unknown): value is number | null {
  return value === null || (typeof value === 'number'
    && (INTERVIEW_RETENTION_DAY_OPTIONS as readonly number[]).includes(value));
}

function key(profileId: string, jobId: string) {
  return `${PREFIX}:${encodeURIComponent(profileId)}:${encodeURIComponent(jobId)}`;
}

/** The exact browser localStorage key holding one profile/job session collection. */
export function mockInterviewStorageKey(profileId: string, jobId: string) {
  return key(profileId, jobId);
}

function validSession(value: unknown, profileId: string, jobId: string): value is MockInterviewSession {
  if (!value || typeof value !== 'object') return false;
  const row = value as MockInterviewSession;
  const startedAt = typeof row.startedAt === 'string' ? Date.parse(row.startedAt) : Number.NaN;
  const stoppedAt = row.stoppedAt === null ? null
    : typeof row.stoppedAt === 'string' ? Date.parse(row.stoppedAt) : Number.NaN;
  if (!Array.isArray(row.questions) || row.questions.length < 1 || row.questions.length > 50
      || !row.questions.every(q => q && typeof q.id === 'string' && q.id.length > 0 && typeof q.prompt === 'string')
      || !Array.isArray(row.responses)
      || !row.responses.every(r => r && typeof r.questionId === 'string' && typeof r.text === 'string'
        && r.text.length > 0 && r.text.length <= MAX_RESPONSE_CHARS
        && typeof r.updatedAt === 'string' && Number.isFinite(Date.parse(r.updatedAt))
        && Date.parse(r.updatedAt) >= startedAt
        && (stoppedAt === null || Date.parse(r.updatedAt) <= stoppedAt))) return false;
  return row.profileId === profileId && row.jobId === jobId
    && typeof row.id === 'string' && typeof row.packId === 'string'
    && Number.isSafeInteger(row.packVersion) && row.packVersion > 0
    && Number.isFinite(startedAt)
    && (stoppedAt === null || (Number.isFinite(stoppedAt) && stoppedAt >= startedAt))
    && validRetentionDays(row.retentionDays)
    && (row.audioPersistence === undefined || row.audioPersistence === 'volatile' || row.audioPersistence === 'local')
    && new Set(row.questions.map(q => q.id)).size === row.questions.length
    && new Set(row.responses.map(r => r.questionId)).size === row.responses.length
    && row.responses.every(r => row.questions.some(q => q.id === r.questionId));
}

/**
 * Earlier builds could save a response or stop timestamp outside the session window when the device clock
 * stepped, or when a stopped record was edited. The text is still valuable and private, so clamp those
 * timestamps into [startedAt, stoppedAt] on read instead of discarding the whole collection. Any other
 * invalid field still rejects the record below.
 */
function repairSessionChronology(value: unknown, profileId: string, jobId: string): {session: MockInterviewSession; repaired: boolean} | null {
  if (!value || typeof value !== 'object') return null;
  const row = value as MockInterviewSession;
  const startedMs = typeof row.startedAt === 'string' ? Date.parse(row.startedAt) : Number.NaN;
  if (!Number.isFinite(startedMs)) return null;
  const stoppedMs = row.stoppedAt === null ? null
    : typeof row.stoppedAt === 'string' ? Date.parse(row.stoppedAt) : Number.NaN;
  if (stoppedMs !== null && !Number.isFinite(stoppedMs)) return null;
  let repaired = false;
  let stoppedAt = row.stoppedAt;
  const floor = startedMs;
  let ceiling = stoppedMs;
  if (ceiling !== null && ceiling < floor) {
    ceiling = floor;
    stoppedAt = row.startedAt;
    repaired = true;
  }
  if (!Array.isArray(row.responses)) return null;
  const responses = row.responses.map(response => {
    if (!response || typeof response !== 'object') return response;
    const updatedMs = typeof response.updatedAt === 'string' ? Date.parse(response.updatedAt) : Number.NaN;
    if (!Number.isFinite(updatedMs)) return response;
    let updatedAt = response.updatedAt;
    if (updatedMs < floor) { updatedAt = row.startedAt; repaired = true; }
    else if (ceiling !== null && updatedMs > ceiling) { updatedAt = stoppedAt as string; repaired = true; }
    return updatedAt === response.updatedAt ? response : {...response, updatedAt};
  });
  const session: MockInterviewSession = {...row, stoppedAt, responses};
  return validSession(session, profileId, jobId) ? {session, repaired} : null;
}

export function loadMockInterviewSessions(
  profileId: string, jobId: string, storage: SessionStorage = window.localStorage, now = Date.now(),
): MockInterviewSession[] {
  const raw = storage.getItem(key(profileId, jobId));
  if (raw === null) return [];
  if (raw.length > MAX_COLLECTION_CHARS) throw new Error('Private interview history exceeds the local storage limit; export or delete sessions.');
  let parsed: unknown;
  try { parsed = JSON.parse(raw); } catch { throw new Error('Saved interview sessions could not be read.'); }
  if (!Array.isArray(parsed) || parsed.length > MAX_SESSIONS) {
    throw new Error('Saved interview sessions have invalid or mismatched data.');
  }
  const repairedRows = parsed.map(row => repairSessionChronology(row, profileId, jobId));
  if (repairedRows.some(row => row === null)) {
    throw new Error('Saved interview sessions have invalid or mismatched data.');
  }
  const rows = repairedRows as Array<{session: MockInterviewSession; repaired: boolean}>;
  const sessions = rows.map(row => row.session);
  if (new Set(sessions.map(session => session.id)).size !== sessions.length) {
    throw new Error('Saved interview sessions contain duplicate IDs.');
  }
  const retained = sessions.filter(session => session.retentionDays === null
    || now - Date.parse(session.startedAt) < session.retentionDays * 86400000);
  if (retained.length !== sessions.length || rows.some(row => row.repaired)) {
    storage.setItem(key(profileId, jobId), JSON.stringify(retained));
  }
  return retained;
}

export function saveMockInterviewSession(
  session: MockInterviewSession, storage: SessionStorage = window.localStorage,
): MockInterviewSession[] {
  if (session.responses.some(response => response.text.length > MAX_RESPONSE_CHARS)) {
    throw new Error('An interview response exceeds the 20,000 character local limit.');
  }
  if (!validSession(session, session.profileId, session.jobId)) throw new Error('Interview session is invalid.');
  const sessions = loadMockInterviewSessions(session.profileId, session.jobId, storage)
    .filter(row => row.id !== session.id);
  sessions.unshift(session);
  if (sessions.length > MAX_SESSIONS) sessions.length = MAX_SESSIONS;
  const serialized = JSON.stringify(sessions);
  if (serialized.length > MAX_COLLECTION_CHARS) throw new Error('Private interview history reached its local storage limit; export or delete sessions.');
  storage.setItem(key(session.profileId, session.jobId), serialized);
  return sessions;
}

/** The stored record is gone (deleted or expired) or already stopped, so a caller's copy of it is out of date. */
export class MockInterviewSessionClosed extends Error {
  constructor(readonly reason: 'missing' | 'stopped') {
    super(reason === 'missing' ? 'Interview session is no longer stored.' : 'Interview session is already stopped.');
    this.name = 'MockInterviewSessionClosed';
  }
}

export function findMockInterviewSession(
  profileId: string, jobId: string, sessionId: string, storage: SessionStorage = window.localStorage,
): MockInterviewSession | null {
  return loadMockInterviewSessions(profileId, jobId, storage).find(row => row.id === sessionId) ?? null;
}

// ISO timestamps are clamped forward so a device clock stepping backwards cannot make typed text unsaveable.
function notBefore(value: string, floor: string) {
  return Date.parse(value) < Date.parse(floor) ? floor : value;
}

/** Replaces only the changed questions' answers; an empty text removes that answer. */
export function withResponseChanges(session: MockInterviewSession, changes: readonly InterviewResponse[]): MockInterviewSession {
  const responses = changes.reduce((rows, change) => [
    ...rows.filter(row => row.questionId !== change.questionId),
    ...(change.text.length ? [{...change, updatedAt: notBefore(change.updatedAt, session.startedAt)}] : []),
  ], session.responses);
  return {...session, responses};
}

/**
 * Applies this caller's own changes to the current stored record rather than overwriting it with a snapshot, so
 * an older tab cannot restore a deleted or expired session, reopen a stopped one, or drop another tab's answers.
 */
export function updateMockInterviewSession(
  profileId: string, jobId: string, sessionId: string, changes: readonly InterviewResponse[], stopAt: string | null,
  storage: SessionStorage = window.localStorage,
): MockInterviewSession[] {
  const current = findMockInterviewSession(profileId, jobId, sessionId, storage);
  if (!current) throw new MockInterviewSessionClosed('missing');
  if (current.stoppedAt !== null) throw new MockInterviewSessionClosed('stopped');
  const updated = withResponseChanges(current, changes);
  const stoppedAt = stopAt === null ? null
    : updated.responses.reduce((latest, row) => notBefore(latest, row.updatedAt), notBefore(stopAt, updated.startedAt));
  return saveMockInterviewSession({...updated, stoppedAt}, storage);
}

export function deleteMockInterviewSession(
  profileId: string, jobId: string, sessionId: string, storage: SessionStorage = window.localStorage,
): MockInterviewSession[] {
  const sessions = loadMockInterviewSessions(profileId, jobId, storage).filter(row => row.id !== sessionId);
  if (sessions.length) storage.setItem(key(profileId, jobId), JSON.stringify(sessions));
  else storage.removeItem(key(profileId, jobId));
  return sessions;
}

export function mockInterviewExportFilename(session: MockInterviewSession) {
  return `mock-interview-${session.startedAt.slice(0, 10)}.json`;
}
