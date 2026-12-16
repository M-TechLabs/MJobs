import {describe, expect, it} from 'vitest';
import {
  createPrivateAudioStore, MAX_PRIVATE_AUDIO_BYTES, MAX_PRIVATE_AUDIO_RECORDS, PrivateAudioUnavailableError,
  retentionExpiry, type PrivateAudioRecord,
} from './private-audio-store';

// Offline IndexedDB double: requests complete on a later task, and a transaction completes once its requests settle.
function fakeIndexedDb() {
  const stores = new Map<string, Map<string, Record<string, unknown>>>();
  const factory = {
    open() {
      const request: Record<string, unknown> = {};
      setTimeout(() => {
        if (!stores.has('clips')) stores.set('clips', new Map());
        const db = {
          objectStoreNames: {contains: (name: string) => stores.has(name)},
          close: () => undefined,
          transaction(name: string) {
            const data = stores.get(name)!;
            let pending = 0;
            const transaction: Record<string, unknown> = {error: null};
            const settle = (run: () => unknown) => {
              pending += 1;
              const req: Record<string, unknown> = {};
              const value = run();
              setTimeout(() => {
                req.result = value;
                (req.onsuccess as (() => void) | undefined)?.();
                pending -= 1;
                if (pending === 0) setTimeout(() => (transaction.oncomplete as (() => void) | undefined)?.());
              });
              return req;
            };
            transaction.objectStore = () => ({
              get: (key: string) => settle(() => data.get(key)),
              getAll: () => settle(() => [...data.values()]),
              count: () => settle(() => data.size),
              put: (row: Record<string, unknown>) => settle(() => { data.set(row.key as string, row); return row.key; }),
              delete: (key: string) => settle(() => { data.delete(key); return undefined; }),
            });
            transaction.abort = () => setTimeout(() => (transaction.onabort as (() => void) | undefined)?.());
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

function clip(overrides: Partial<PrivateAudioRecord> = {}): PrivateAudioRecord {
  const blob = new Blob(['synthetic-audio-only'], {type: 'audio/webm'});
  return {
    profileId: 'profile', jobId: 'job', sessionId: 'session-1', blob, mimeType: 'audio/webm', bytes: blob.size,
    savedAt: '2026-12-14T12:00:00.000Z', expiresAt: retentionExpiry('2026-12-14T12:00:00.000Z', 30), ...overrides,
  };
}

describe('private audio store', () => {
  it('round-trips a clip only under its exact profile, job and session identity', async () => {
    const {factory} = fakeIndexedDb();
    const store = createPrivateAudioStore(() => factory as unknown as IDBFactory);
    expect(store.available()).toBe(true);
    await store.put(clip());
    const back = await store.get({profileId: 'profile', jobId: 'job', sessionId: 'session-1'});
    expect(back?.bytes).toBe('synthetic-audio-only'.length);
    expect(await store.get({profileId: 'other', jobId: 'job', sessionId: 'session-1'})).toBeNull();
    expect(await store.get({profileId: 'profile', jobId: 'other', sessionId: 'session-1'})).toBeNull();
    expect(await store.get({profileId: 'profile', jobId: 'job', sessionId: 'session-2'})).toBeNull();
  });

  it('fails closed when IndexedDB is missing, without throwing synchronously', async () => {
    const store = createPrivateAudioStore(() => undefined);
    expect(store.available()).toBe(false);
    await expect(store.put(clip())).rejects.toBeInstanceOf(PrivateAudioUnavailableError);
    await expect(store.reconcile('profile', 'job', new Set(), Date.now())).rejects.toBeInstanceOf(PrivateAudioUnavailableError);
  });

  it('rejects inconsistent or oversized clips before touching storage', async () => {
    const {factory, stores} = fakeIndexedDb();
    const store = createPrivateAudioStore(() => factory as unknown as IDBFactory);
    await expect(store.put(clip({bytes: 3}))).rejects.toThrow('size is inconsistent');
    const oversized = new Blob(['x'], {type: 'audio/webm'});
    Object.defineProperty(oversized, 'size', {value: MAX_PRIVATE_AUDIO_BYTES + 1});
    const huge = clip({blob: oversized, bytes: MAX_PRIVATE_AUDIO_BYTES + 1});
    await expect(store.put(huge)).rejects.toThrow('exceeds the local storage limit');
    expect(stores.get('clips')?.size ?? 0).toBe(0);
  });

  it('caps the number of stored clips and allows replacing an existing one', async () => {
    const {factory, stores} = fakeIndexedDb();
    const store = createPrivateAudioStore(() => factory as unknown as IDBFactory);
    for (let index = 0; index < MAX_PRIVATE_AUDIO_RECORDS; index += 1) {
      await store.put(clip({sessionId: `s-${index}`}));
    }
    await expect(store.put(clip({sessionId: 'overflow'}))).rejects.toThrow('storage is full');
    await store.put(clip({sessionId: 's-0', bytes: clip().bytes}));
    expect(stores.get('clips')?.size).toBe(MAX_PRIVATE_AUDIO_RECORDS);
  });

  it('removes one session clip and leaves other sessions untouched', async () => {
    const {factory} = fakeIndexedDb();
    const store = createPrivateAudioStore(() => factory as unknown as IDBFactory);
    await store.put(clip({sessionId: 'keep'}));
    await store.put(clip({sessionId: 'drop'}));
    await store.remove({profileId: 'profile', jobId: 'job', sessionId: 'drop'});
    expect(await store.get({profileId: 'profile', jobId: 'job', sessionId: 'drop'})).toBeNull();
    expect(await store.get({profileId: 'profile', jobId: 'job', sessionId: 'keep'})).not.toBeNull();
  });

  it('reconciles on reopen: expires clips past retention and drops sessions no longer kept', async () => {
    const {factory} = fakeIndexedDb();
    const store = createPrivateAudioStore(() => factory as unknown as IDBFactory);
    const now = Date.parse('2027-02-01T00:00:00.000Z');
    await store.put(clip({sessionId: 'fresh', savedAt: '2027-01-31T00:00:00.000Z', expiresAt: '2027-03-02T00:00:00.000Z'}));
    await store.put(clip({sessionId: 'expired', savedAt: '2026-12-01T00:00:00.000Z', expiresAt: '2026-12-31T00:00:00.000Z'}));
    await store.put(clip({sessionId: 'orphan', savedAt: '2027-01-31T00:00:00.000Z', expiresAt: null}));
    await store.put(clip({profileId: 'other', sessionId: 'elsewhere', savedAt: '2026-12-01T00:00:00.000Z', expiresAt: '2026-12-31T00:00:00.000Z'}));
    const survivors = await store.reconcile('profile', 'job', new Set(['fresh', 'expired']), now);
    expect(survivors.map(row => row.sessionId)).toEqual(['fresh']);
    expect(await store.get({profileId: 'profile', jobId: 'job', sessionId: 'expired'})).toBeNull();
    expect(await store.get({profileId: 'profile', jobId: 'job', sessionId: 'orphan'})).toBeNull();
    // Another profile's clip is never touched by this reconciliation.
    expect(await store.get({profileId: 'other', jobId: 'job', sessionId: 'elsewhere'})).not.toBeNull();
  });
});
