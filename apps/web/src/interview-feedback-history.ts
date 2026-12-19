import type {InterviewFeedbackObservation, InterviewFeedbackResult} from './interview-feedback';
import {sessionFeedbackVersion} from './interview-feedback-session';
import {validRetentionDays, type MockInterviewSession, type SessionStorage} from './mock-interview-history';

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

export type InterviewFeedbackHistoryLoad = {
  entries: InterviewFeedbackHistoryEntry[];
  /** Non-null when unusable stored feedback was cleared and the user should evaluate again. */
  error: string | null;
};

const PREFIX = 'mjobs.mock-interview-feedback.v1';
const MAX_ENTRIES = 100;
const MAX_OBSERVATIONS = 500;
const MAX_OBSERVATION_SEGMENTS = 2_000;
const MAX_COLLECTION_CHARS = 1_000_000;
const MAX_IDENTIFIER_LENGTH = 128;
const OBSERVATION_KINDS = new Set(['PACE', 'FILLER', 'RUBRIC_LEXICAL_EVIDENCE']);

function key(profileId: string, jobId: string) {
  return `${PREFIX}:${encodeURIComponent(profileId)}:${encodeURIComponent(jobId)}`;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function validIdentifier(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0 && value.length <= MAX_IDENTIFIER_LENGTH;
}

function validTimings(value: unknown, segmentIds: readonly string[]): boolean {
  if (!Array.isArray(value) || value.length !== segmentIds.length) return false;
  const allowed = new Set(segmentIds);
  const seen = new Set<string>();
  let previousEnd = 0;
  for (const timing of value) {
    if (!isRecord(timing) || typeof timing.segmentId !== 'string'
        || !allowed.has(timing.segmentId) || seen.has(timing.segmentId)) return false;
    seen.add(timing.segmentId);
    const {startMs, endMs} = timing;
    if (typeof startMs !== 'number' || !Number.isFinite(startMs)
        || typeof endMs !== 'number' || !Number.isFinite(endMs)
        || startMs < 0 || endMs <= startMs || startMs < previousEnd) return false;
    previousEnd = endMs;
  }
  return seen.size === segmentIds.length;
}

function validObservation(value: unknown, sessionId: string, sessionVersion: string): value is InterviewFeedbackObservation {
  if (!isRecord(value)) return false;
  if (!OBSERVATION_KINDS.has(value.kind as string)) return false;
  if (value.sessionId !== sessionId || value.sessionVersion !== sessionVersion) return false;
  if (!Array.isArray(value.segmentIds) || value.segmentIds.length > MAX_OBSERVATION_SEGMENTS
      || !value.segmentIds.every(validIdentifier)) return false;
  const segmentIds = value.segmentIds as string[];
  if (new Set(segmentIds).size !== segmentIds.length) return false;
  if (value.kind === 'RUBRIC_LEXICAL_EVIDENCE') {
    if (value.status !== 'OBSERVED') return false;
    if (!validIdentifier(value.rubricId) || !validIdentifier(value.rubricVersion) || !validIdentifier(value.criterionId)) return false;
    if (value.value !== undefined || value.unit !== undefined || value.uncertainty !== undefined) return false;
    if (!segmentIds.length) return false;
    return value.timings === undefined || validTimings(value.timings, segmentIds);
  }
  if (value.rubricId !== undefined || value.rubricVersion !== undefined || value.criterionId !== undefined) return false;
  if (value.status === 'UNAVAILABLE') {
    return value.value === undefined && value.unit === undefined && value.timings === undefined
      && segmentIds.length === 0 && typeof value.uncertainty === 'string' && value.uncertainty.trim().length > 0;
  }
  if (value.status !== 'AVAILABLE' || value.uncertainty !== undefined) return false;
  if (value.kind === 'PACE' ? value.unit !== 'WORDS_PER_MINUTE' : value.unit !== 'COUNT') return false;
  if (typeof value.value !== 'number' || !Number.isSafeInteger(value.value) || value.value < 0) return false;
  if (value.timings === undefined || !validTimings(value.timings, segmentIds)) return false;
  if (value.kind === 'PACE') return segmentIds.length > 0;
  return segmentIds.length === 0 ? value.value === 0 : value.value >= segmentIds.length;
}

function validEntry(value: unknown, profileId: string, jobId: string): value is InterviewFeedbackHistoryEntry {
  if (!isRecord(value)) return false;
  if (value.profileId !== profileId || value.jobId !== jobId) return false;
  if (!validIdentifier(value.sessionId) || !validIdentifier(value.sessionVersion)) return false;
  if (!validIdentifier(value.rubricId) || !validIdentifier(value.rubricVersion)) return false;
  if (typeof value.sessionStartedAt !== 'string' || !Number.isFinite(Date.parse(value.sessionStartedAt))) return false;
  if (!validRetentionDays(value.retentionDays)) return false;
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
    throw new Error('Private interview feedback history reached its local storage limit; delete local feedback or sessions to free space.');
  }
  storage.setItem(key(profileId, jobId), serialized);
}

function discardUnusable(
  profileId: string, jobId: string, storage: SessionStorage, reason: string,
): InterviewFeedbackHistoryLoad {
  try {
    storage.removeItem(key(profileId, jobId));
  } catch {
    return {entries: [], error: `${reason} The local entry could not be cleared; reload and try again.`};
  }
  return {entries: [], error: `${reason} The local entry was cleared; evaluate a session again to rebuild it.`};
}

export function loadInterviewFeedbackHistory(
  profileId: string, jobId: string, storage: SessionStorage = window.localStorage, now = Date.now(),
): InterviewFeedbackHistoryLoad {
  const raw = storage.getItem(key(profileId, jobId));
  if (raw === null) return {entries: [], error: null};
  if (raw.length > MAX_COLLECTION_CHARS) {
    return discardUnusable(profileId, jobId, storage, 'Saved interview feedback exceeds the local storage limit.');
  }
  let parsed: unknown;
  try { parsed = JSON.parse(raw); } catch {
    return discardUnusable(profileId, jobId, storage, 'Saved interview feedback could not be read.');
  }
  if (!Array.isArray(parsed) || parsed.length > MAX_ENTRIES
      || !parsed.every(entry => validEntry(entry, profileId, jobId))) {
    return discardUnusable(profileId, jobId, storage, 'Saved interview feedback has invalid or mismatched data.');
  }
  const entries = parsed as InterviewFeedbackHistoryEntry[];
  if (new Set(entries.map(entry => entry.sessionId)).size !== entries.length) {
    return discardUnusable(profileId, jobId, storage, 'Saved interview feedback contains duplicate session IDs.');
  }
  const retained = entries.filter(entry => !expired(entry, now));
  if (retained.length !== entries.length) persist(profileId, jobId, retained, storage);
  return {entries: retained, error: null};
}

export function saveInterviewFeedbackEntry(
  entry: InterviewFeedbackHistoryEntry, storage: SessionStorage = window.localStorage,
): InterviewFeedbackHistoryEntry[] {
  if (!isRecord(entry) || typeof entry.profileId !== 'string' || typeof entry.jobId !== 'string'
      || !validEntry(entry, entry.profileId, entry.jobId)) {
    throw new Error('Interview feedback entry is invalid.');
  }
  const entries = loadInterviewFeedbackHistory(entry.profileId, entry.jobId, storage).entries
    .filter(row => row.sessionId !== entry.sessionId);
  entries.unshift(entry);
  if (entries.length > MAX_ENTRIES) entries.length = MAX_ENTRIES;
  persist(entry.profileId, entry.jobId, entries, storage);
  return entries;
}

export function deleteInterviewFeedbackEntry(
  profileId: string, jobId: string, sessionId: string, storage: SessionStorage = window.localStorage,
): InterviewFeedbackHistoryEntry[] {
  const entries = loadInterviewFeedbackHistory(profileId, jobId, storage).entries
    .filter(entry => entry.sessionId !== sessionId);
  persist(profileId, jobId, entries, storage);
  return entries;
}

export function reconcileInterviewFeedbackHistory(
  profileId: string, jobId: string, sessions: readonly MockInterviewSession[],
  storage: SessionStorage = window.localStorage, now = Date.now(),
): InterviewFeedbackHistoryLoad {
  const loaded = loadInterviewFeedbackHistory(profileId, jobId, storage, now);
  if (loaded.error) return loaded;
  const entries = loaded.entries;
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
  return {entries: live, error: null};
}
