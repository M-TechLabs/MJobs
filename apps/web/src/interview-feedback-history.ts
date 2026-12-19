import type {InterviewFeedbackObservation, InterviewFeedbackResult} from './interview-feedback';
import {sessionFeedbackVersion} from './interview-feedback-session';
import type {MockInterviewSession, SessionStorage} from './mock-interview-history';

export type InterviewFeedbackHistoryEntry = {
  profileId: string;
  jobId: string;
  sessionId: string;
  sessionVersion: string;
  rubricId: string;
  rubricVersion: string;
  sessionStartedAt: string;
  retentionDays: number | null;
  recordedAt: string;
  result: InterviewFeedbackResult;
};

const PREFIX = 'mjobs.mock-interview-feedback.v1';
const MAX_ENTRIES = 100;
const MAX_OBSERVATIONS = 500;
const MAX_COLLECTION_CHARS = 1_000_000;
const MAX_IDENTIFIER_LENGTH = 128;
const OBSERVATION_KINDS = new Set(['PACE', 'FILLER', 'RUBRIC_LEXICAL_EVIDENCE']);
const OBSERVATION_STATUSES = new Set(['AVAILABLE', 'UNAVAILABLE', 'OBSERVED']);
const OBSERVATION_UNITS = new Set(['WORDS_PER_MINUTE', 'COUNT']);

function key(profileId: string, jobId: string) {
  return `${PREFIX}:${encodeURIComponent(profileId)}:${encodeURIComponent(jobId)}`;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function validIdentifier(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0 && value.length <= MAX_IDENTIFIER_LENGTH;
}

function validObservation(value: unknown, sessionId: string, sessionVersion: string): value is InterviewFeedbackObservation {
  if (!isRecord(value)) return false;
  if (!OBSERVATION_KINDS.has(value.kind as string) || !OBSERVATION_STATUSES.has(value.status as string)) return false;
  if (value.sessionId !== sessionId || value.sessionVersion !== sessionVersion) return false;
  if (!Array.isArray(value.segmentIds) || !value.segmentIds.every(id => typeof id === 'string' && id.length > 0)) return false;
  if (value.value !== undefined && (typeof value.value !== 'number' || !Number.isFinite(value.value))) return false;
  if (value.unit !== undefined && !OBSERVATION_UNITS.has(value.unit as string)) return false;
  if (value.uncertainty !== undefined && typeof value.uncertainty !== 'string') return false;
  if (value.rubricId !== undefined && !validIdentifier(value.rubricId)) return false;
  if (value.rubricVersion !== undefined && !validIdentifier(value.rubricVersion)) return false;
  if (value.criterionId !== undefined && !validIdentifier(value.criterionId)) return false;
  if (value.timings !== undefined) {
    if (!Array.isArray(value.timings)) return false;
    for (const timing of value.timings) {
      if (!isRecord(timing) || typeof timing.segmentId !== 'string' || !timing.segmentId.length
          || typeof timing.startMs !== 'number' || !Number.isFinite(timing.startMs)
          || typeof timing.endMs !== 'number' || !Number.isFinite(timing.endMs)) return false;
    }
  }
  return true;
}

function validEntry(value: unknown, profileId: string, jobId: string): value is InterviewFeedbackHistoryEntry {
  if (!isRecord(value)) return false;
  if (value.profileId !== profileId || value.jobId !== jobId) return false;
  if (!validIdentifier(value.sessionId) || !validIdentifier(value.sessionVersion)) return false;
  if (!validIdentifier(value.rubricId) || !validIdentifier(value.rubricVersion)) return false;
  if (typeof value.sessionStartedAt !== 'string' || !Number.isFinite(Date.parse(value.sessionStartedAt))) return false;
  if (!(value.retentionDays === null || [30, 90, 365].includes(value.retentionDays as number))) return false;
  if (typeof value.recordedAt !== 'string' || !Number.isFinite(Date.parse(value.recordedAt))) return false;
  if (!isRecord(value.result) || value.result.sessionId !== value.sessionId
      || value.result.sessionVersion !== value.sessionVersion || !Array.isArray(value.result.observations)
      || value.result.observations.length > MAX_OBSERVATIONS) return false;
  return value.result.observations.every(observation =>
    validObservation(observation, value.sessionId as string, value.sessionVersion as string));
}

function expired(entry: InterviewFeedbackHistoryEntry, now: number) {
  return entry.retentionDays !== null && now - Date.parse(entry.sessionStartedAt) >= entry.retentionDays * 86400000;
}

function persist(profileId: string, jobId: string, entries: InterviewFeedbackHistoryEntry[], storage: SessionStorage) {
  if (!entries.length) {
    storage.removeItem(key(profileId, jobId));
    return;
  }
  const serialized = JSON.stringify(entries);
  if (serialized.length > MAX_COLLECTION_CHARS) {
    throw new Error('Private interview feedback history reached its local storage limit; delete sessions or feedback.');
  }
  storage.setItem(key(profileId, jobId), serialized);
}

export function loadInterviewFeedbackHistory(
  profileId: string, jobId: string, storage: SessionStorage = window.localStorage, now = Date.now(),
): InterviewFeedbackHistoryEntry[] {
  const raw = storage.getItem(key(profileId, jobId));
  if (raw === null) return [];
  if (raw.length > MAX_COLLECTION_CHARS) {
    throw new Error('Private interview feedback history exceeds the local storage limit; delete sessions or feedback.');
  }
  let parsed: unknown;
  try { parsed = JSON.parse(raw); } catch { throw new Error('Saved interview feedback could not be read.'); }
  if (!Array.isArray(parsed) || parsed.length > MAX_ENTRIES
      || !parsed.every(entry => validEntry(entry, profileId, jobId))) {
    throw new Error('Saved interview feedback has invalid or mismatched data.');
  }
  const entries = parsed as InterviewFeedbackHistoryEntry[];
  if (new Set(entries.map(entry => entry.sessionId)).size !== entries.length) {
    throw new Error('Saved interview feedback contains duplicate session IDs.');
  }
  const retained = entries.filter(entry => !expired(entry, now));
  if (retained.length !== entries.length) persist(profileId, jobId, retained, storage);
  return retained;
}

export function saveInterviewFeedbackEntry(
  entry: InterviewFeedbackHistoryEntry, storage: SessionStorage = window.localStorage,
): InterviewFeedbackHistoryEntry[] {
  if (!isRecord(entry) || typeof entry.profileId !== 'string' || typeof entry.jobId !== 'string'
      || !validEntry(entry, entry.profileId, entry.jobId)) {
    throw new Error('Interview feedback entry is invalid.');
  }
  const entries = loadInterviewFeedbackHistory(entry.profileId, entry.jobId, storage)
    .filter(row => row.sessionId !== entry.sessionId);
  entries.unshift(entry);
  if (entries.length > MAX_ENTRIES) entries.length = MAX_ENTRIES;
  persist(entry.profileId, entry.jobId, entries, storage);
  return entries;
}

export function deleteInterviewFeedbackEntry(
  profileId: string, jobId: string, sessionId: string, storage: SessionStorage = window.localStorage,
): InterviewFeedbackHistoryEntry[] {
  const entries = loadInterviewFeedbackHistory(profileId, jobId, storage)
    .filter(entry => entry.sessionId !== sessionId);
  persist(profileId, jobId, entries, storage);
  return entries;
}

export function reconcileInterviewFeedbackHistory(
  profileId: string, jobId: string, sessions: readonly MockInterviewSession[],
  storage: SessionStorage = window.localStorage, now = Date.now(),
): InterviewFeedbackHistoryEntry[] {
  const entries = loadInterviewFeedbackHistory(profileId, jobId, storage, now);
  const sessionsById = new Map(sessions.map(session => [session.id, session]));
  const live = entries.filter(entry => {
    const session = sessionsById.get(entry.sessionId);
    return Boolean(session)
      && entry.sessionStartedAt === session!.startedAt
      && entry.retentionDays === session!.retentionDays
      && entry.sessionVersion === sessionFeedbackVersion(session!)
      && !expired(entry, now);
  });
  if (live.length !== entries.length) persist(profileId, jobId, live, storage);
  return live;
}
