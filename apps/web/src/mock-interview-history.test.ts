import {describe, expect, it} from 'vitest';
import {
  deleteMockInterviewSession, loadMockInterviewSessions, mockInterviewExportFilename,
  saveMockInterviewSession, type MockInterviewSession, type SessionStorage,
} from './mock-interview-history';

class MemoryStorage implements SessionStorage {
  private values = new Map<string, string>();
  getItem(key: string) { return this.values.get(key) ?? null; }
  setItem(key: string, value: string) { this.values.set(key, value); }
  removeItem(key: string) { this.values.delete(key); }
}

const session: MockInterviewSession = {
  id: 'session-1', profileId: 'profile/a', jobId: 'job b', packId: 'pack-1', packVersion: 2,
  startedAt: '2026-12-14T12:00:00.000Z', stoppedAt: null, retentionDays: 30,
  questions: [{id: 'q1', prompt: 'Tell me about a project.'}],
  responses: [{questionId: 'q1', text: 'A private answer.', updatedAt: '2026-12-14T12:01:00.000Z'}],
};

describe('private mock interview history', () => {
  it('persists profile/job-scoped response chronology and reloads it', () => {
    const storage = new MemoryStorage();
    saveMockInterviewSession(session, storage);
    expect(loadMockInterviewSessions(session.profileId, session.jobId, storage)).toEqual([session]);
    expect(loadMockInterviewSessions('another-profile', session.jobId, storage)).toEqual([]);
    expect(loadMockInterviewSessions(session.profileId, 'another-job', storage)).toEqual([]);
  });

  it('rejects corrupt JSON and mismatched identities without silently dropping data', () => {
    const storage = new MemoryStorage();
    saveMockInterviewSession(session, storage);
    storage.setItem('mjobs.mock-interview.v1:profile%2Fa:job%20b', '{');
    expect(() => loadMockInterviewSessions(session.profileId, session.jobId, storage)).toThrow(/could not be read/);
    storage.setItem('mjobs.mock-interview.v1:profile%2Fa:job%20b', JSON.stringify([{...session, jobId: 'other'}]));
    expect(() => loadMockInterviewSessions(session.profileId, session.jobId, storage)).toThrow(/invalid or mismatched/);
    storage.setItem('mjobs.mock-interview.v1:profile%2Fa:job%20b', JSON.stringify([{...session, questions: [null]}]));
    expect(() => loadMockInterviewSessions(session.profileId, session.jobId, storage)).toThrow(/invalid or mismatched/);
  });

  it('rejects timestamps that contradict the saved session chronology', () => {
    const storage = new MemoryStorage();
    const key = 'mjobs.mock-interview.v1:profile%2Fa:job%20b';
    storage.setItem(key, JSON.stringify([{...session, stoppedAt: '2026-12-14T11:59:59.000Z'}]));
    expect(() => loadMockInterviewSessions(session.profileId, session.jobId, storage)).toThrow(/invalid or mismatched/);
    storage.setItem(key, JSON.stringify([{...session, responses: [{...session.responses[0],
      updatedAt: '2026-12-14T11:59:59.000Z',
    }]}]));
    expect(() => loadMockInterviewSessions(session.profileId, session.jobId, storage)).toThrow(/invalid or mismatched/);
    storage.setItem(key, JSON.stringify([{...session, stoppedAt: '2026-12-14T12:00:30.000Z'}]));
    expect(() => loadMockInterviewSessions(session.profileId, session.jobId, storage)).toThrow(/invalid or mismatched/);
  });

  it('expires sessions according to their selected retention and persists the prune', () => {
    const storage = new MemoryStorage();
    saveMockInterviewSession(session, storage);
    saveMockInterviewSession({...session, id: 'forever', retentionDays: null}, storage);
    expect(loadMockInterviewSessions(session.profileId, session.jobId, storage, Date.parse(session.startedAt) + 31 * 86400000)
      .map(item => item.id)).toEqual(['forever']);
  });

  it('deletes the selected record and removes an empty private collection', () => {
    const storage = new MemoryStorage();
    saveMockInterviewSession(session, storage);
    expect(deleteMockInterviewSession(session.profileId, session.jobId, session.id, storage)).toEqual([]);
    expect(loadMockInterviewSessions(session.profileId, session.jobId, storage)).toEqual([]);
  });

  it('produces a stable date-based export filename', () => {
    expect(mockInterviewExportFilename(session)).toBe('mock-interview-2026-12-14.json');
  });

  it('rejects oversized local response text before consuming browser storage', () => {
    const storage = new MemoryStorage();
    expect(() => saveMockInterviewSession({...session, responses: [{...session.responses[0], text: 'x'.repeat(20001)}]}, storage))
      .toThrow(/20,000 character local limit/);
    expect(loadMockInterviewSessions(session.profileId, session.jobId, storage)).toEqual([]);
  });
});

describe('mock interview audio persistence field', () => {
  it('loads legacy sessions without the field as volatile and accepts explicit local opt-in', () => {
    const storage = new MemoryStorage();
    saveMockInterviewSession(session, storage);
    expect(loadMockInterviewSessions(session.profileId, session.jobId, storage)[0].audioPersistence).toBeUndefined();
    const optedIn = {...session, id: 'session-2', audioPersistence: 'local' as const};
    saveMockInterviewSession(optedIn, storage);
    expect(loadMockInterviewSessions(session.profileId, session.jobId, storage).find(row => row.id === 'session-2')?.audioPersistence).toBe('local');
  });

  it('rejects an unknown audio persistence value instead of silently treating it as durable', () => {
    const storage = new MemoryStorage();
    const stored = [{...session, audioPersistence: 'cloud'}];
    storage.setItem(`mjobs.mock-interview.v1:${encodeURIComponent(session.profileId)}:${encodeURIComponent(session.jobId)}`, JSON.stringify(stored));
    expect(() => loadMockInterviewSessions(session.profileId, session.jobId, storage)).toThrow('invalid or mismatched data');
  });
});
