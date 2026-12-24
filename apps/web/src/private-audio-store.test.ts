import {describe, expect, it} from 'vitest';
import {
  createPrivateAudioStore, MAX_PRIVATE_AUDIO_BYTES, MAX_PRIVATE_AUDIO_RECORDS, PrivateAudioSuperseded,
  PrivateAudioUnavailableError, retentionExpiry, type PrivateAudioRecord, type PrivateAudioScope, type PrivateAudioStore,
} from './private-audio-store';

// Offline IndexedDB double: requests settle on a later task, writes roll back on abort, and faults are injectable.
type FakeFaults = {mutatePut?: (row: Record<string, unknown>) => Record<string, unknown>; failGet?: boolean};
function fakeIndexedDb(faults: FakeFaults = {}) {
  const stores = new Map<string, Map<string, Record<string, unknown>>>();
  const factory = {
    open() {
      const request: Record<string, unknown> = {};
      setTimeout(() => {
        for (const name of ['clips', 'boundaries']) if (!stores.has(name)) stores.set(name, new Map());
        const db = {
          objectStoreNames: {contains: (name: string) => stores.has(name)},
          close: () => undefined,
          transaction(names: string | string[]) {
            const scope = Array.isArray(names) ? names : [names];
            const journal: Array<() => void> = [];
            let pending = 0;
            let finished = false;
            const transaction: Record<string, unknown> = {error: null};
            // Completion fires only when no request is pending and the caller has attached its handler, like IndexedDB auto-commit.
            const complete = () => {
              if (finished || pending > 0) return;
              if (!transaction.oncomplete) { setTimeout(complete); return; }
              finished = true;
              (transaction.oncomplete as () => void)();
            };
            const settle = (run: () => unknown, fail = false) => {
              pending += 1;
              const req: Record<string, unknown> = {};
              const value = run();
              setTimeout(() => {
                if (fail) (req.onerror as (() => void) | undefined)?.();
                else { req.result = value; (req.onsuccess as (() => void) | undefined)?.(); }
                pending -= 1;
                if (pending === 0) setTimeout(complete);
              });
              return req;
            };
            const storeFor = (name: string) => {
              const data = stores.get(name)!;
              const remember = (key: string) => {
                const had = data.has(key); const previous = data.get(key);
                journal.push(() => { if (had) data.set(key, previous!); else data.delete(key); });
              };
              return {
                get: (key: string) => settle(() => data.get(key), Boolean(faults.failGet) && name === 'clips'),
                getAll: () => settle(() => [...data.values()]),
                count: () => settle(() => data.size),
                put: (row: Record<string, unknown>) => settle(() => {
                  const key = row.key as string;
                  remember(key);
                  data.set(key, name === 'clips' && faults.mutatePut ? faults.mutatePut({...row}) : row);
                  return key;
                }),
                delete: (key: string) => settle(() => { remember(key); data.delete(key); return undefined; }),
              };
            };
            transaction.objectStore = (name: string) => {
              if (!scope.includes(name)) throw new Error(`store ${name} is not part of this transaction`);
              return storeFor(name);
            };
            transaction.abort = () => {
              // Rollback is synchronous, matching IndexedDB: an aborted transaction leaves no partial writes.
              while (journal.length) journal.pop()!();
              finished = true;
              setTimeout(() => (transaction.onabort as (() => void) | undefined)?.());
            };
            return transaction;
          },
        };
        request.result = db;
        (request.onupgradeneeded as (() => void) | undefined)?.();
        (request.onsuccess as (() => void) | undefined)?.();
      });
      return request;
    },
  };
  return {factory, stores};
}

// Helpers that read the current session generation first, as the app does when consent is given.
async function putAt(store: PrivateAudioStore, record: PrivateAudioRecord) {
  return store.put(record, await store.generation(record));
}
async function compensateNow(store: PrivateAudioStore, scope: PrivateAudioScope, version: string, previous: PrivateAudioRecord | null) {
  return store.compensate(scope, version, previous, await store.generation(scope));
}

function clip(overrides: Partial<PrivateAudioRecord> = {}): PrivateAudioRecord {
  const blob = new Blob(['synthetic-audio-only'], {type: 'audio/webm'});
  return {
    profileId: 'profile', jobId: 'job', sessionId: 'session-1', blob, mimeType: 'audio/webm', bytes: blob.size,
    savedAt: '2026-12-14T12:00:00.000Z', expiresAt: retentionExpiry('2026-12-14T12:00:00.000Z', 30),
    version: 'v-default', ...overrides,
  };
}

describe('private audio store', () => {
  it('round-trips a clip only under its exact profile, job and session identity', async () => {
    const {factory} = fakeIndexedDb();
    const store = createPrivateAudioStore(() => factory as unknown as IDBFactory);
    expect(store.available()).toBe(true);
    await putAt(store, clip());
    const back = await store.get({profileId: 'profile', jobId: 'job', sessionId: 'session-1'});
    expect(back?.bytes).toBe('synthetic-audio-only'.length);
    expect(await store.get({profileId: 'other', jobId: 'job', sessionId: 'session-1'})).toBeNull();
    expect(await store.get({profileId: 'profile', jobId: 'other', sessionId: 'session-1'})).toBeNull();
    expect(await store.get({profileId: 'profile', jobId: 'job', sessionId: 'session-2'})).toBeNull();
  });

  it('fails closed when IndexedDB is missing, without throwing synchronously', async () => {
    const store = createPrivateAudioStore(() => undefined);
    expect(store.available()).toBe(false);
    await expect(putAt(store, clip())).rejects.toBeInstanceOf(PrivateAudioUnavailableError);
    await expect(store.reconcile('profile', 'job', new Set(), Date.now())).rejects.toBeInstanceOf(PrivateAudioUnavailableError);
  });

  it('rejects inconsistent or oversized clips before touching storage', async () => {
    const {factory, stores} = fakeIndexedDb();
    const store = createPrivateAudioStore(() => factory as unknown as IDBFactory);
    await expect(putAt(store, clip({bytes: 3}))).rejects.toThrow('size is inconsistent');
    const oversized = new Blob(['x'], {type: 'audio/webm'});
    Object.defineProperty(oversized, 'size', {value: MAX_PRIVATE_AUDIO_BYTES + 1});
    const huge = clip({blob: oversized, bytes: MAX_PRIVATE_AUDIO_BYTES + 1});
    await expect(putAt(store, huge)).rejects.toThrow('exceeds the local storage limit');
    expect(stores.get('clips')?.size ?? 0).toBe(0);
  });

  it('caps the number of stored clips and allows replacing an existing one', async () => {
    const {factory, stores} = fakeIndexedDb();
    const store = createPrivateAudioStore(() => factory as unknown as IDBFactory);
    for (let index = 0; index < MAX_PRIVATE_AUDIO_RECORDS; index += 1) {
      await putAt(store, clip({sessionId: `s-${index}`}));
    }
    await expect(putAt(store, clip({sessionId: 'overflow'}))).rejects.toThrow('storage is full');
    await putAt(store, clip({sessionId: 's-0', bytes: clip().bytes}));
    expect(stores.get('clips')?.size).toBe(MAX_PRIVATE_AUDIO_RECORDS);
  }, 30_000);

  it('removes one session clip and leaves other sessions untouched', async () => {
    const {factory} = fakeIndexedDb();
    const store = createPrivateAudioStore(() => factory as unknown as IDBFactory);
    await putAt(store, clip({sessionId: 'keep'}));
    await putAt(store, clip({sessionId: 'drop'}));
    await store.forget({profileId: 'profile', jobId: 'job', sessionId: 'drop'}, null);
    expect(await store.get({profileId: 'profile', jobId: 'job', sessionId: 'drop'})).toBeNull();
    expect(await store.get({profileId: 'profile', jobId: 'job', sessionId: 'keep'})).not.toBeNull();
  });

  it('reconciles on reopen: expires clips past retention and drops sessions no longer kept', async () => {
    const {factory} = fakeIndexedDb();
    const store = createPrivateAudioStore(() => factory as unknown as IDBFactory);
    const now = Date.parse('2027-02-01T00:00:00.000Z');
    await putAt(store, clip({sessionId: 'fresh', savedAt: '2027-01-31T00:00:00.000Z', expiresAt: '2027-03-02T00:00:00.000Z'}));
    await putAt(store, clip({sessionId: 'expired', savedAt: '2026-12-01T00:00:00.000Z', expiresAt: '2026-12-31T00:00:00.000Z'}));
    await putAt(store, clip({sessionId: 'orphan', savedAt: '2027-01-31T00:00:00.000Z', expiresAt: null}));
    await putAt(store, clip({profileId: 'other', sessionId: 'elsewhere', savedAt: '2026-12-01T00:00:00.000Z', expiresAt: '2026-12-31T00:00:00.000Z'}));
    const survivors = await store.reconcile('profile', 'job', new Set(['fresh', 'expired']), now);
    expect(survivors.map(row => row.sessionId)).toEqual(['fresh']);
    expect(await store.get({profileId: 'profile', jobId: 'job', sessionId: 'expired'})).toBeNull();
    expect(await store.get({profileId: 'profile', jobId: 'job', sessionId: 'orphan'})).toBeNull();
    // Another profile's clip is never touched by this reconciliation.
    expect(await store.get({profileId: 'other', jobId: 'job', sessionId: 'elsewhere'})).not.toBeNull();
  });

  it('bumps the consent generation when reconcile deletes expired or orphaned clips', async () => {
    const {factory} = fakeIndexedDb();
    const store = createPrivateAudioStore(() => factory as unknown as IDBFactory);
    const now = Date.parse('2027-02-01T00:00:00.000Z');
    const expired = {profileId: 'profile', jobId: 'job', sessionId: 'expired'};
    const orphan = {profileId: 'profile', jobId: 'job', sessionId: 'orphan'};
    const fresh = {profileId: 'profile', jobId: 'job', sessionId: 'fresh'};
    const other = {profileId: 'other', jobId: 'job', sessionId: 'elsewhere'};
    await putAt(store, clip({...expired, savedAt: '2026-12-01T00:00:00.000Z', expiresAt: '2026-12-31T00:00:00.000Z'}));
    await putAt(store, clip({...orphan, savedAt: '2027-01-31T00:00:00.000Z', expiresAt: null}));
    await putAt(store, clip({...fresh, savedAt: '2027-01-31T00:00:00.000Z', expiresAt: '2027-03-02T00:00:00.000Z'}));
    await putAt(store, clip({...other, savedAt: '2026-12-01T00:00:00.000Z', expiresAt: '2026-12-31T00:00:00.000Z'}));
    const generations = await Promise.all([expired, orphan, fresh, other].map(scope => store.generation(scope)));
    const [expiredGeneration, orphanGeneration, freshGeneration, otherGeneration] = generations;
    const survivors = await store.reconcile('profile', 'job', new Set(['expired', 'fresh']), now);
    expect(survivors.map(row => row.sessionId)).toEqual(['fresh']);
    expect(await store.generation(expired)).toBe(expiredGeneration + 1);
    expect(await store.generation(orphan)).toBe(orphanGeneration + 1);
    expect(await store.generation(fresh)).toBe(freshGeneration);
    expect(await store.generation(other)).toBe(otherGeneration);
    // A clip write authorized before reconciliation must not resurrect deleted bytes.
    await expect(store.put(clip({...expired, version: 'late-1'}), expiredGeneration))
      .rejects.toBeInstanceOf(PrivateAudioSuperseded);
    await expect(store.put(clip({...orphan, version: 'late-2'}), orphanGeneration))
      .rejects.toBeInstanceOf(PrivateAudioSuperseded);
    expect(await store.get(expired)).toBeNull();
    expect(await store.get(orphan)).toBeNull();
  });

  it('aborts a write whose readback mismatches, leaving the prior clip intact and nothing new committed', async () => {
    let corrupt = false;
    const {factory, stores} = fakeIndexedDb({mutatePut: row => corrupt ? {...row, bytes: Number(row.bytes) + 1} : row});
    const store = createPrivateAudioStore(() => factory as unknown as IDBFactory);
    await putAt(store, clip({sessionId: 'same', savedAt: '2026-12-14T12:00:00.000Z'}));
    corrupt = true;
    await expect(putAt(store, clip({sessionId: 'same', savedAt: '2026-12-14T13:00:00.000Z'}))).rejects.toThrow('nothing was saved');
    const survivor = await store.get({profileId: 'profile', jobId: 'job', sessionId: 'same'});
    expect(survivor?.savedAt).toBe('2026-12-14T12:00:00.000Z');
    await expect(putAt(store, clip({sessionId: 'fresh'}))).rejects.toThrow('nothing was saved');
    expect(stores.get('clips')?.size).toBe(1);
  });

  it('aborts a write whose readback errors, so a failed save is absent after reopen', async () => {
    const {factory, stores} = fakeIndexedDb({failGet: true});
    const store = createPrivateAudioStore(() => factory as unknown as IDBFactory);
    await expect(putAt(store, clip({sessionId: 'unverified'}))).rejects.toBeTruthy();
    expect(stores.get('clips')?.size ?? 0).toBe(0);
    // A reopened store with working reads sees no clip for the failed session.
    const reopened = createPrivateAudioStore(() => fakeIndexedDb().factory as unknown as IDBFactory);
    expect(await reopened.get({profileId: 'profile', jobId: 'job', sessionId: 'unverified'})).toBeNull();
  });

  it('restores a prior clip only while the failed write is still the current version', async () => {
    const {factory} = fakeIndexedDb();
    const store = createPrivateAudioStore(() => factory as unknown as IDBFactory);
    const scope = {profileId: 'profile', jobId: 'job', sessionId: 'session-1'};
    const prior = clip({version: 'v1', savedAt: '2026-12-14T12:00:00.000Z'});
    await putAt(store, prior);
    await putAt(store, clip({version: 'v2', savedAt: '2026-12-14T13:00:00.000Z'}));
    expect(await compensateNow(store, scope, 'v2', {...prior, key: undefined} as unknown as PrivateAudioRecord)).toBe('restored');
    expect((await store.get(scope))?.version).toBe('v1');
  });

  it('never deletes or revives over a later write or a deletion', async () => {
    const {factory} = fakeIndexedDb();
    const store = createPrivateAudioStore(() => factory as unknown as IDBFactory);
    const scope = {profileId: 'profile', jobId: 'job', sessionId: 'session-1'};
    const prior = clip({version: 'v1'});
    await putAt(store, prior);
    await putAt(store, clip({version: 'v2'}));
    await putAt(store, clip({version: 'v3'}));
    expect(await compensateNow(store, scope, 'v2', prior)).toBe('skipped');
    expect((await store.get(scope))?.version).toBe('v3');
    await store.forget(scope, null);
    expect(await compensateNow(store, scope, 'v3', prior)).toBe('skipped');
    expect(await store.get(scope)).toBeNull();
  });

  it('removes the failed version when no prior clip existed', async () => {
    const {factory} = fakeIndexedDb();
    const store = createPrivateAudioStore(() => factory as unknown as IDBFactory);
    const scope = {profileId: 'profile', jobId: 'job', sessionId: 'session-1'};
    await putAt(store, clip({version: 'v2'}));
    expect(await compensateNow(store, scope, 'v2', null)).toBe('removed');
    expect(await store.get(scope)).toBeNull();
  });

  it('reads a legacy row that predates clip versions as a restorable prior clip', async () => {
    const {factory, stores} = fakeIndexedDb();
    const store = createPrivateAudioStore(() => factory as unknown as IDBFactory);
    const scope = {profileId: 'profile', jobId: 'job', sessionId: 'legacy-session'};
    await store.get(scope);
    const blob = new Blob(['legacy synthetic clip'], {type: 'audio/webm'});
    stores.get('clips')!.set(JSON.stringify(['profile', 'job', 'legacy-session']), {
      key: JSON.stringify(['profile', 'job', 'legacy-session']), profileId: 'profile', jobId: 'job',
      sessionId: 'legacy-session', blob, mimeType: 'audio/webm', bytes: blob.size,
      savedAt: '2026-12-14T12:00:00.000Z', expiresAt: null,
    });
    const legacy = await store.get(scope);
    expect(legacy?.bytes).toBe(blob.size);
    expect(legacy?.version).toBe('legacy');
    await putAt(store, clip({sessionId: 'legacy-session', version: 'v2', savedAt: '2026-12-14T13:00:00.000Z'}));
    expect(await compensateNow(store, scope, 'v2', legacy!)).toBe('restored');
    expect((await store.get(scope))?.version).toBe('legacy');
  });

  it('still rejects rows whose clip version is present but malformed', async () => {
    const {factory, stores} = fakeIndexedDb();
    const store = createPrivateAudioStore(() => factory as unknown as IDBFactory);
    const scope = {profileId: 'profile', jobId: 'job', sessionId: 'bad-version'};
    await store.get(scope);
    const blob = new Blob(['malformed synthetic clip'], {type: 'audio/webm'});
    stores.get('clips')!.set(JSON.stringify(['profile', 'job', 'bad-version']), {
      key: JSON.stringify(['profile', 'job', 'bad-version']), profileId: 'profile', jobId: 'job',
      sessionId: 'bad-version', blob, mimeType: 'audio/webm', bytes: blob.size,
      savedAt: '2026-12-14T12:00:00.000Z', expiresAt: null, version: 42,
    });
    expect(await store.get(scope)).toBeNull();
    expect(await store.reconcile('profile', 'job', new Set(['bad-version']), Date.now())).toEqual([]);
  });

  it('rejects a write authorized under a generation that a deletion has since superseded', async () => {
    const {factory} = fakeIndexedDb();
    const store = createPrivateAudioStore(() => factory as unknown as IDBFactory);
    const scope = {profileId: 'profile', jobId: 'job', sessionId: 'session-1'};
    const authorized = await store.generation(scope);
    await store.forget(scope, null);
    await expect(store.put(clip({version: 'late'}), authorized)).rejects.toBeInstanceOf(PrivateAudioSuperseded);
    expect(await store.get(scope)).toBeNull();
    expect(await store.generation(scope)).toBe(authorized + 1);
  });

  it('removes the failed bytes instead of restoring a prior clip authorized under an older generation', async () => {
    const {factory} = fakeIndexedDb();
    const store = createPrivateAudioStore(() => factory as unknown as IDBFactory);
    const scope = {profileId: 'profile', jobId: 'job', sessionId: 'session-1'};
    const prior = clip({version: 'v1'});
    await putAt(store, prior);
    const older = await store.generation(scope);
    await putAt(store, clip({version: 'v2'}));
    await store.forget(scope, 'v2');
    await putAt(store, clip({version: 'v2b'}));
    expect(await store.compensate(scope, 'v2b', prior, older)).toBe('removed');
    expect(await store.get(scope)).toBeNull();
  });

  it('forget with an expected version leaves a newer authorized clip and its generation untouched', async () => {
    const {factory} = fakeIndexedDb();
    const store = createPrivateAudioStore(() => factory as unknown as IDBFactory);
    const scope = {profileId: 'profile', jobId: 'job', sessionId: 'session-1'};
    await putAt(store, clip({version: 'newer'}));
    const before = await store.generation(scope);
    expect(await store.forget(scope, 'shown-but-replaced')).toEqual({removed: false, generation: before});
    expect((await store.get(scope))?.version).toBe('newer');
  });
});
