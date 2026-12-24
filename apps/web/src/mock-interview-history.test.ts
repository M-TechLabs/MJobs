import {afterAll, beforeAll, describe, expect, it, vi} from 'vitest';
import {
  deleteMockInterviewSession, loadMockInterviewSessions, mockInterviewExportFilename,
  saveMockInterviewSession, updateMockInterviewSession, type MockInterviewSession, type SessionStorage,
} from './mock-interview-history';

// The fixtures carry fixed dates and finite retention, so the clock is pinned to keep them from expiring.
beforeAll(() => { vi.useFakeTimers({toFake: ['Date']}); vi.setSystemTime(new Date('2026-12-14T13:00:00.000Z')); });
afterAll(() => { vi.useRealTimers(); });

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

  it('repairs legacy timestamps outside the saved session chronology without discarding text', () => {
    const storage = new MemoryStorage();
    const key = 'mjobs.mock-interview.v1:profile%2Fa:job%20b';
    storage.setItem(key, JSON.stringify([{...session, stoppedAt: '2026-12-14T11:59:59.000Z'}]));
    let loaded = loadMockInterviewSessions(session.profileId, session.jobId, storage);
    expect(loaded[0].stoppedAt).toBe(session.startedAt);
    expect(loaded[0].responses[0].text).toBe('A private answer.');
    expect(JSON.parse(storage.getItem(key)!)[0].stoppedAt).toBe(session.startedAt);

    storage.setItem(key, JSON.stringify([{...session, responses: [{...session.responses[0],
      updatedAt: '2026-12-14T11:59:59.000Z',
    }]}]));
    loaded = loadMockInterviewSessions(session.profileId, session.jobId, storage);
    expect(loaded[0].responses[0].updatedAt).toBe(session.startedAt);
    expect(JSON.parse(storage.getItem(key)!)[0].responses[0].updatedAt).toBe(session.startedAt);

    storage.setItem(key, JSON.stringify([{...session, stoppedAt: '2026-12-14T12:00:30.000Z'}]));
    loaded = loadMockInterviewSessions(session.profileId, session.jobId, storage);
    expect(loaded[0].stoppedAt).toBe('2026-12-14T12:00:30.000Z');
    expect(loaded[0].responses[0].updatedAt).toBe('2026-12-14T12:00:30.000Z');
    expect(loaded[0].responses[0].text).toBe('A private answer.');
    expect(JSON.parse(storage.getItem(key)!)[0].responses[0].updatedAt).toBe('2026-12-14T12:00:30.000Z');
  });

  it('still rejects an unparseable timestamp instead of guessing a chronology', () => {
    const storage = new MemoryStorage();
    const key = 'mjobs.mock-interview.v1:profile%2Fa:job%20b';
    storage.setItem(key, JSON.stringify([{...session, responses: [{...session.responses[0],
      updatedAt: 'not-a-timestamp',
    }]}]));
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

describe('mock interview updates apply to the stored record', () => {
  const change = (questionId: string, value: string, updatedAt = '2026-12-14T12:05:00.000Z') =>
    ({questionId, text: value, updatedAt});
  const twoQuestions: MockInterviewSession = {...session,
    questions: [...session.questions, {id: 'q2', prompt: 'Describe a decision.'}]};
  const update = (storage: SessionStorage, changes: ReturnType<typeof change>[], stopAt: string | null = null) =>
    updateMockInterviewSession(session.profileId, session.jobId, session.id, changes, stopAt, storage);
  const load = (storage: SessionStorage) => loadMockInterviewSessions(session.profileId, session.jobId, storage);

  it('replaces or removes only the changed answers', () => {
    const storage = new MemoryStorage();
    saveMockInterviewSession(twoQuestions, storage);
    update(storage, [change('q2', 'Second answer.')]);
    expect(load(storage)[0].responses.map(row => row.text)).toEqual(['A private answer.', 'Second answer.']);
    update(storage, [change('q1', '')]);
    expect(load(storage)[0].responses.map(row => row.questionId)).toEqual(['q2']);
  });

  it('does not write a deleted session back', () => {
    const storage = new MemoryStorage();
    saveMockInterviewSession(session, storage);
    deleteMockInterviewSession(session.profileId, session.jobId, session.id, storage);
    expect(() => update(storage, [change('q1', 'Late.')])).toThrow(expect.objectContaining({reason: 'missing'}));
    expect(load(storage)).toEqual([]);
  });

  it('does not write an expired session back', () => {
    const storage = new MemoryStorage();
    saveMockInterviewSession({...session, startedAt: '2026-11-01T12:00:00.000Z', responses: [], retentionDays: null}, storage);
    const key = 'mjobs.mock-interview.v1:profile%2Fa:job%20b';
    storage.setItem(key, storage.getItem(key)!.replace('"retentionDays":null', '"retentionDays":30'));
    expect(() => update(storage, [change('q1', 'Late.')])).toThrow(expect.objectContaining({reason: 'missing'}));
    expect(storage.getItem(key)).toBe('[]');
  });

  it('does not change or reopen a stopped session', () => {
    const storage = new MemoryStorage();
    const stopped = {...session, stoppedAt: '2026-12-14T12:02:00.000Z'};
    saveMockInterviewSession(stopped, storage);
    for (const stopAt of [null, '2026-12-14T12:10:00.000Z']) {
      expect(() => update(storage, [change('q1', 'Late.')], stopAt)).toThrow(expect.objectContaining({reason: 'stopped'}));
    }
    expect(load(storage)).toEqual([stopped]);
  });

  it('keeps typed text and a stop saveable when the device clock steps backwards', () => {
    const storage = new MemoryStorage();
    saveMockInterviewSession(twoQuestions, storage);
    update(storage, [change('q2', 'Typed after a clock step.', '2026-12-14T11:59:00.000Z')]);
    expect(load(storage)[0].responses.find(row => row.questionId === 'q2')?.updatedAt).toBe(session.startedAt);
    update(storage, [], '2026-12-14T11:58:00.000Z');
    // The stop is moved forward to the latest saved answer, so the stored chronology stays valid.
    expect(load(storage)[0].stoppedAt).toBe('2026-12-14T12:01:00.000Z');
  });
});
