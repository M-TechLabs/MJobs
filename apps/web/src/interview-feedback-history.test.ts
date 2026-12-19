import {describe, expect, it} from 'vitest';
import {evaluateInterviewFeedback, type InterviewFeedbackResult} from './interview-feedback';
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
    expect(loadInterviewFeedbackHistory('profile', 'job', storage)).toEqual({entries: [entry], error: null});
    expect(loadInterviewFeedbackHistory('other-profile', 'job', storage)).toEqual({entries: [], error: null});
    expect(loadInterviewFeedbackHistory('profile', 'other-job', storage)).toEqual({entries: [], error: null});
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
    expect(loadInterviewFeedbackHistory('profile', 'job', storage).entries.find(row => row.sessionId === 'session-1')).toEqual(updated);
  });

  it('clears corrupt, mismatched, duplicated, oversized, or malformed stored feedback once and reports a clearable error', () => {
    const storage = new MemoryStorage();
    const entry = entryFor(session());
    const cases: Array<{raw: string; error: RegExp}> = [
      {raw: '{', error: /could not be read/},
      {raw: JSON.stringify([{...entry, profileId: 'other'}]), error: /invalid or mismatched/},
      {raw: JSON.stringify([entry, entry]), error: /duplicate session IDs/},
      {raw: JSON.stringify([{...entry, retentionDays: 60}]), error: /invalid or mismatched/},
      {raw: JSON.stringify([{...entry, result: {sessionId: entry.sessionId, sessionVersion: entry.sessionVersion, observations: [{kind: 'PACE', status: 'AVAILABLE', sessionId: entry.sessionId, sessionVersion: entry.sessionVersion, segmentIds: [], value: Number.NaN}]}}]), error: /invalid or mismatched/},
      {raw: 'x'.repeat(1_000_001), error: /exceeds the local storage limit/},
    ];
    for (const testCase of cases) {
      storage.setItem(feedbackKey, testCase.raw);
      const loaded = loadInterviewFeedbackHistory('profile', 'job', storage);
      expect(loaded.entries).toEqual([]);
      expect(loaded.error).toMatch(testCase.error);
      expect(loaded.error).toMatch(/local entry was cleared/);
      expect(storage.getItem(feedbackKey)).toBeNull();
      // The corrupt entry is gone, so later loads are clean rather than throwing indefinitely.
      expect(loadInterviewFeedbackHistory('profile', 'job', storage)).toEqual({entries: [], error: null});
    }
  });

  it('rejects stored observations with incoherent status, unit, timing, or rubric shapes', () => {
    const storage = new MemoryStorage();
    const entry = entryFor(session());
    const identity = {sessionId: entry.sessionId, sessionVersion: entry.sessionVersion};
    const observations: unknown[] = [
      {kind: 'PACE', status: 'AVAILABLE', ...identity, segmentIds: ['s']},
      {kind: 'PACE', status: 'AVAILABLE', ...identity, value: 120, unit: 'COUNT', segmentIds: ['s'], timings: [{segmentId: 's', startMs: 0, endMs: 5_000}]},
      {kind: 'PACE', status: 'AVAILABLE', ...identity, value: 120, unit: 'WORDS_PER_MINUTE', segmentIds: ['s']},
      {kind: 'PACE', status: 'UNAVAILABLE', ...identity, value: 120, unit: 'WORDS_PER_MINUTE', segmentIds: [], uncertainty: 'No timing.'},
      {kind: 'PACE', status: 'OBSERVED', ...identity, segmentIds: []},
      {kind: 'FILLER', status: 'AVAILABLE', ...identity, value: 1, unit: 'COUNT', segmentIds: ['a', 'b'], timings: [{segmentId: 'a', startMs: 0, endMs: 5_000}, {segmentId: 'b', startMs: 5_000, endMs: 10_000}]},
      {kind: 'FILLER', status: 'AVAILABLE', ...identity, value: 1, unit: 'COUNT', segmentIds: ['a'], uncertainty: 'extra'},
      {kind: 'RUBRIC_LEXICAL_EVIDENCE', status: 'OBSERVED', ...identity, rubricId: 'r', rubricVersion: '1', segmentIds: ['s']},
      {kind: 'RUBRIC_LEXICAL_EVIDENCE', status: 'AVAILABLE', ...identity, rubricId: 'r', rubricVersion: '1', criterionId: 'c', segmentIds: ['s']},
      {kind: 'PACE', status: 'AVAILABLE', ...identity, value: 120, unit: 'WORDS_PER_MINUTE', segmentIds: ['a', 'b'], timings: [{segmentId: 'b', startMs: 5_000, endMs: 10_000}, {segmentId: 'a', startMs: 0, endMs: 5_000}]},
      {kind: 'PACE', status: 'AVAILABLE', ...identity, value: 120, unit: 'WORDS_PER_MINUTE', segmentIds: ['a'], timings: [{segmentId: 'b', startMs: 0, endMs: 5_000}]},
      {kind: 'PACE', status: 'AVAILABLE', ...identity, value: 120, unit: 'WORDS_PER_MINUTE', segmentIds: ['a', 'a'], timings: [{segmentId: 'a', startMs: 0, endMs: 5_000}, {segmentId: 'a', startMs: 5_000, endMs: 10_000}]},
    ];
    for (const observation of observations) {
      const malformed: InterviewFeedbackResult = {
        ...entry.result, observations: [observation as InterviewFeedbackResult['observations'][number]],
      };
      storage.setItem(feedbackKey, JSON.stringify([{...entry, result: malformed}]));
      const loaded = loadInterviewFeedbackHistory('profile', 'job', storage);
      expect(loaded.entries).toEqual([]);
      expect(loaded.error).toMatch(/invalid or mismatched/);
      expect(storage.getItem(feedbackKey)).toBeNull();
    }
  });

  it('expires feedback with its session retention and persists the prune', () => {
    const storage = new MemoryStorage();
    const source = session({retentionDays: 30});
    saveInterviewFeedbackEntry(entryFor(source), storage);
    const later = Date.parse(source.startedAt) + 31 * 86400000;
    expect(loadInterviewFeedbackHistory('profile', 'job', storage, later)).toEqual({entries: [], error: null});
    expect(storage.getItem(feedbackKey)).toBeNull();
  });

  it('accepts coherent AVAILABLE and OBSERVED observations with ordered timings', () => {
    const storage = new MemoryStorage();
    const entry = entryFor(session());
    const result = evaluateInterviewFeedback({
      sessionId: entry.sessionId,
      sessionVersion: entry.sessionVersion,
      transcriptQuality: 'HIGH',
      segments: [
        {id: 's1', text: 'Um, I led the fix.', startMs: 0, endMs: 10_000},
        {id: 's2', text: 'I delivered results.', startMs: 10_000, endMs: 20_000},
      ],
      rubric: {
        id: 'r', version: '1', sessionId: entry.sessionId, sessionVersion: entry.sessionVersion,
        signals: [{criterionId: 'c', kind: 'STRUCTURE', evidenceTerms: ['led', 'results'], evidenceSegmentIds: ['s2', 's1']}],
      },
    });
    const timed = {...entry, result};
    expect(saveInterviewFeedbackEntry(timed, storage)).toEqual([timed]);
    expect(loadInterviewFeedbackHistory('profile', 'job', storage)).toEqual({entries: [timed], error: null});
  });

  it('deletes feedback by session and removes an empty collection', () => {
    const storage = new MemoryStorage();
    saveInterviewFeedbackEntry(entryFor(session()), storage);
    expect(deleteInterviewFeedbackEntry('profile', 'job', 'session-1', storage)).toEqual([]);
    expect(loadInterviewFeedbackHistory('profile', 'job', storage)).toEqual({entries: [], error: null});
    expect(storage.getItem(feedbackKey)).toBeNull();
  });

  it('removes corrupt feedback during delete and reconciliation cleanup without throwing', () => {
    const storage = new MemoryStorage();
    storage.setItem(feedbackKey, '{');
    expect(deleteInterviewFeedbackEntry('profile', 'job', 'session-1', storage)).toEqual([]);
    expect(storage.getItem(feedbackKey)).toBeNull();
    storage.setItem(feedbackKey, JSON.stringify([{...entryFor(session()), profileId: 'other'}]));
    const reconciled = reconcileInterviewFeedbackHistory('profile', 'job', [], storage);
    expect(reconciled.entries).toEqual([]);
    expect(reconciled.error).toMatch(/invalid or mismatched/);
    expect(reconciled.error).toMatch(/local entry was cleared/);
    expect(storage.getItem(feedbackKey)).toBeNull();
  });

  it('recovers from corrupt feedback when evaluating and saving a new entry', () => {
    const storage = new MemoryStorage();
    const entry = entryFor(session());
    storage.setItem(feedbackKey, '{');
    expect(saveInterviewFeedbackEntry(entry, storage)).toEqual([entry]);
    expect(storage.getItem(feedbackKey)).not.toBeNull();
    expect(loadInterviewFeedbackHistory('profile', 'job', storage)).toEqual({entries: [entry], error: null});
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
    expect(reconciled.error).toBeNull();
    expect(reconciled.entries.map(row => row.sessionId)).toEqual(['session-1']);
    expect(loadInterviewFeedbackHistory('profile', 'job', storage).entries.map(row => row.sessionId)).toEqual(['session-1']);
  });
});
