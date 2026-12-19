import {describe, expect, it} from 'vitest';
import type {InterviewFeedbackResult} from './interview-feedback';
import {
  deleteInterviewFeedbackEntry, loadInterviewFeedbackHistory, reconcileInterviewFeedbackHistory,
  saveInterviewFeedbackEntry, type InterviewFeedbackHistoryEntry,
} from './interview-feedback-history';
import {evaluateSessionInterviewFeedback, LOCAL_INTERVIEW_RUBRIC_ID, LOCAL_INTERVIEW_RUBRIC_VERSION} from './interview-feedback-session';
import type {MockInterviewSession, SessionStorage} from './mock-interview-history';

class MemoryStorage implements SessionStorage {
  values = new Map<string, string>();
  getItem(key: string) { return this.values.get(key) ?? null; }
  setItem(key: string, value: string) { this.values.set(key, value); }
  removeItem(key: string) { this.values.delete(key); }
}

const feedbackKey = 'mjobs.mock-interview-feedback.v1:profile:job';

function session(overrides: Partial<MockInterviewSession> = {}): MockInterviewSession {
  return {
    id: 'session-1', profileId: 'profile', jobId: 'job', packId: 'pack-1', packVersion: 1,
    startedAt: '2026-12-18T12:00:00.000Z', stoppedAt: '2026-12-18T12:05:00.000Z', retentionDays: 90,
    questions: [{id: 'q1', prompt: 'Describe a migration challenge.'}],
    responses: [{
      questionId: 'q1', text: 'I led the migration because outages mattered.',
      updatedAt: '2026-12-18T12:02:00.000Z',
    }],
    ...overrides,
  };
}

function entryFor(source: MockInterviewSession, overrides: Partial<InterviewFeedbackHistoryEntry> = {}): InterviewFeedbackHistoryEntry {
  const result = evaluateSessionInterviewFeedback(source);
  return {
    profileId: source.profileId, jobId: source.jobId, sessionId: source.id,
    sessionVersion: result.sessionVersion, rubricId: LOCAL_INTERVIEW_RUBRIC_ID,
    rubricVersion: LOCAL_INTERVIEW_RUBRIC_VERSION, sessionStartedAt: source.startedAt,
    retentionDays: source.retentionDays, recordedAt: '2026-12-18T12:06:00.000Z', result,
    ...overrides,
  };
}

describe('private interview feedback history', () => {
  it('persists bounded feedback observations per profile and job without storing response text', () => {
    const storage = new MemoryStorage();
    const source = session();
    const entry = entryFor(source);
    saveInterviewFeedbackEntry(entry, storage);
    expect(loadInterviewFeedbackHistory('profile', 'job', storage)).toEqual([entry]);
    expect(loadInterviewFeedbackHistory('other-profile', 'job', storage)).toEqual([]);
    expect(loadInterviewFeedbackHistory('profile', 'other-job', storage)).toEqual([]);
    const serialized = storage.getItem(feedbackKey) ?? '';
    expect(serialized).not.toContain('I led the migration');
    expect(serialized).toContain('structure:answer-1');
  });

  it('replaces prior feedback for the same session and keeps newer sessions first', () => {
    const storage = new MemoryStorage();
    const first = session();
    const second = session({id: 'session-2', startedAt: '2026-12-18T13:00:00.000Z'});
    saveInterviewFeedbackEntry(entryFor(first, {recordedAt: '2026-12-18T12:06:00.000Z'}), storage);
    saveInterviewFeedbackEntry(entryFor(second, {recordedAt: '2026-12-18T13:06:00.000Z'}), storage);
    const updated = entryFor(first, {recordedAt: '2026-12-18T12:10:00.000Z'});
    expect(saveInterviewFeedbackEntry(updated, storage).map(row => row.sessionId)).toEqual(['session-1', 'session-2']);
    expect(loadInterviewFeedbackHistory('profile', 'job', storage).find(row => row.sessionId === 'session-1')).toEqual(updated);
  });

  it('rejects corrupt, mismatched, duplicated, or malformed stored feedback', () => {
    const storage = new MemoryStorage();
    const entry = entryFor(session());
    storage.setItem(feedbackKey, '{');
    expect(() => loadInterviewFeedbackHistory('profile', 'job', storage)).toThrow(/could not be read/);
    storage.setItem(feedbackKey, JSON.stringify([{...entry, profileId: 'other'}]));
    expect(() => loadInterviewFeedbackHistory('profile', 'job', storage)).toThrow(/invalid or mismatched/);
    storage.setItem(feedbackKey, JSON.stringify([entry, entry]));
    expect(() => loadInterviewFeedbackHistory('profile', 'job', storage)).toThrow(/duplicate session IDs/);
    const malformed: InterviewFeedbackResult = {
      sessionId: entry.sessionId, sessionVersion: entry.sessionVersion,
      observations: [{kind: 'PACE', status: 'AVAILABLE', sessionId: entry.sessionId, sessionVersion: entry.sessionVersion, segmentIds: [], value: Number.NaN}],
    };
    storage.setItem(feedbackKey, JSON.stringify([{...entry, result: malformed}]));
    expect(() => loadInterviewFeedbackHistory('profile', 'job', storage)).toThrow(/invalid or mismatched/);
  });

  it('expires feedback with its session retention and persists the prune', () => {
    const storage = new MemoryStorage();
    const source = session({retentionDays: 30});
    saveInterviewFeedbackEntry(entryFor(source), storage);
    const later = Date.parse(source.startedAt) + 31 * 86400000;
    expect(loadInterviewFeedbackHistory('profile', 'job', storage, later)).toEqual([]);
    expect(storage.getItem(feedbackKey)).toBeNull();
  });

  it('deletes feedback by session and removes an empty collection', () => {
    const storage = new MemoryStorage();
    saveInterviewFeedbackEntry(entryFor(session()), storage);
    expect(deleteInterviewFeedbackEntry('profile', 'job', 'session-1', storage)).toEqual([]);
    expect(loadInterviewFeedbackHistory('profile', 'job', storage)).toEqual([]);
    expect(storage.getItem(feedbackKey)).toBeNull();
  });

  it('reconciles away feedback for deleted sessions and stale session versions', () => {
    const storage = new MemoryStorage();
    const current = session();
    const deleted = session({id: 'session-2'});
    const stale = session({id: 'session-3'});
    saveInterviewFeedbackEntry(entryFor(current), storage);
    saveInterviewFeedbackEntry(entryFor(deleted), storage);
    saveInterviewFeedbackEntry(entryFor(stale), storage);
    const edited = session({
      id: 'session-3',
      responses: [{...stale.responses[0], text: 'I built the migration after the change.'}],
    });
    const reconciled = reconcileInterviewFeedbackHistory('profile', 'job', [current, edited], storage);
    expect(reconciled.map(row => row.sessionId)).toEqual(['session-1']);
    expect(loadInterviewFeedbackHistory('profile', 'job', storage).map(row => row.sessionId)).toEqual(['session-1']);
  });
});
