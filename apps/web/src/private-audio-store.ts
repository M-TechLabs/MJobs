// Durable, browser-local storage for opt-in mock-interview audio. Nothing here uploads audio or touches the server.
// Clips are keyed by profile, job and session. Each session also has a consent generation in a boundaries store.
// Every clip put, restore and forget reads that generation in the same IndexedDB transaction as the clip change,
// so a deletion can never be undone by work that was authorized under an older generation.

export type PrivateAudioScope = {profileId: string; jobId: string; sessionId: string};
export type PrivateAudioMeta = PrivateAudioScope & {mimeType: string; bytes: number; savedAt: string; expiresAt: string | null; version: string};
export type PrivateAudioRecord = PrivateAudioMeta & {blob: Blob};
export type CompensationOutcome = 'restored' | 'removed' | 'skipped';
export type ForgetOutcome = {removed: boolean; generation: number};

export type PrivateAudioStore = {
  /** Synchronous capability check; false means no request may be started that depends on durable storage. */
  available(): boolean;
  /** Current consent generation for one session. Capture it when consent is given, before any write it authorizes. */
  generation(scope: PrivateAudioScope): Promise<number>;
  /** Writes only while the session generation still equals `generation`; otherwise rejects with PrivateAudioSuperseded. */
  put(record: PrivateAudioRecord, generation: number): Promise<void>;
  get(scope: PrivateAudioScope): Promise<PrivateAudioRecord | null>;
  /**
   * Deletion boundary. expectedVersion null deletes any clip. A non-null expectedVersion deletes only that clip; when a
   * different clip is stored, nothing changes and removed is false. Every forget bumps the generation atomically.
   */
  forget(scope: PrivateAudioScope, expectedVersion: string | null): Promise<ForgetOutcome>;
  /**
   * Conditional compensation for a write whose verification failed. It acts only while the stored version equals
   * expectedVersion. It restores `previous` only while the generation still equals `generation`; otherwise it removes
   * the expected version and never revives older bytes.
   */
  compensate(scope: PrivateAudioScope, expectedVersion: string, previous: PrivateAudioRecord | null, generation: number): Promise<CompensationOutcome>;
  /**
   * Deletes expired clips and clips whose session is no longer kept for this profile/job, bumps each deleted
   * session's consent generation in the same transaction, then returns surviving metadata.
   */
  reconcile(profileId: string, jobId: string, keptSessionIds: ReadonlySet<string>, now: number): Promise<PrivateAudioMeta[]>;
};

export type IndexedDbFactoryLike = Pick<IDBFactory, 'open'>;

export const PRIVATE_AUDIO_DB_NAME = 'mjobs.private-audio.v1';
export const PRIVATE_AUDIO_DB_VERSION = 2;
export const PRIVATE_AUDIO_STORE_NAME = 'clips';
export const PRIVATE_AUDIO_BOUNDARY_STORE_NAME = 'boundaries';
export const MAX_PRIVATE_AUDIO_BYTES = 25_000_000;
export const MAX_PRIVATE_AUDIO_RECORDS = 50;
/** Version given to rows written before clip versions existed; any other missing or malformed version is invalid. */
export const LEGACY_CLIP_VERSION = 'legacy';

export class PrivateAudioUnavailableError extends Error {
  constructor(message = 'Private audio storage is unavailable in this browser.') {
    super(message);
    this.name = 'PrivateAudioUnavailableError';
  }
}

/** The session's consent generation changed (deletion or opt-out) before this write could commit. Nothing was written. */
export class PrivateAudioSuperseded extends Error {
  constructor() {
    super('Private audio consent changed before this clip was saved; nothing was written.');
    this.name = 'PrivateAudioSuperseded';
  }
}

type StoredRow = PrivateAudioRecord & {key: string};

function rowKey(scope: PrivateAudioScope) {
  return JSON.stringify([scope.profileId, scope.jobId, scope.sessionId]);
}

function boundaryKey(scope: PrivateAudioScope) {
  return JSON.stringify(['boundary', scope.profileId, scope.jobId, scope.sessionId]);
}

function requestValue<T>(request: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error ?? new Error('Private audio request failed.'));
  });
}

function transactionDone(transaction: IDBTransaction): Promise<void> {
  return new Promise((resolve, reject) => {
    transaction.oncomplete = () => resolve();
    transaction.onerror = () => reject(transaction.error ?? new Error('Private audio transaction failed.'));
    transaction.onabort = () => reject(transaction.error ?? new PrivateAudioUnavailableError('Private audio transaction was aborted.'));
  });
}

function openDatabase(factory: IndexedDbFactoryLike | undefined): Promise<IDBDatabase> {
  if (!factory || typeof factory.open !== 'function') {
    return Promise.reject(new PrivateAudioUnavailableError());
  }
  return new Promise((resolve, reject) => {
    let request: IDBOpenDBRequest;
    try { request = factory.open(PRIVATE_AUDIO_DB_NAME, PRIVATE_AUDIO_DB_VERSION); }
    catch { reject(new PrivateAudioUnavailableError()); return; }
    request.onupgradeneeded = () => {
      const db = request.result;
      if (!db.objectStoreNames.contains(PRIVATE_AUDIO_STORE_NAME)) {
        db.createObjectStore(PRIVATE_AUDIO_STORE_NAME, {keyPath: 'key'});
      }
      if (!db.objectStoreNames.contains(PRIVATE_AUDIO_BOUNDARY_STORE_NAME)) {
        db.createObjectStore(PRIVATE_AUDIO_BOUNDARY_STORE_NAME, {keyPath: 'key'});
      }
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(new PrivateAudioUnavailableError('Private audio storage could not be opened.'));
    request.onblocked = () => reject(new PrivateAudioUnavailableError('Private audio storage is blocked by another open page.'));
  });
}

function isStoredRow(value: unknown): boolean {
  if (!value || typeof value !== 'object') return false;
  const row = value as Partial<StoredRow>;
  const versionOk = row.version === undefined || (typeof row.version === 'string' && row.version.length > 0);
  return versionOk && typeof row.key === 'string' && typeof row.profileId === 'string' && typeof row.jobId === 'string'
    && typeof row.sessionId === 'string' && row.blob instanceof Blob && typeof row.mimeType === 'string'
    && Number.isSafeInteger(row.bytes) && typeof row.savedAt === 'string'
    && (row.expiresAt === null || typeof row.expiresAt === 'string');
}

/** Returns the normalised row for a valid stored value, or null. Legacy rows gain the explicit legacy version. */
function rowOf(value: unknown): StoredRow | null {
  if (!isStoredRow(value)) return null;
  const row = value as StoredRow;
  return row.version === undefined ? {...row, version: LEGACY_CLIP_VERSION} : row;
}

function sameRecord(row: StoredRow, record: PrivateAudioRecord) {
  return row.profileId === record.profileId && row.jobId === record.jobId && row.sessionId === record.sessionId
    && row.version === record.version
    && row.mimeType === record.mimeType && row.bytes === record.bytes && row.savedAt === record.savedAt
    && row.expiresAt === record.expiresAt && row.blob.size === record.blob.size && row.blob.type === record.blob.type;
}

function metaOf(row: StoredRow): PrivateAudioMeta {
  return {
    profileId: row.profileId, jobId: row.jobId, sessionId: row.sessionId,
    mimeType: row.mimeType, bytes: row.bytes, savedAt: row.savedAt, expiresAt: row.expiresAt, version: row.version,
  };
}

async function withDatabase<T>(factory: IndexedDbFactoryLike | undefined, work: (db: IDBDatabase) => Promise<T>): Promise<T> {
  const db = await openDatabase(factory);
  try { return await work(db); }
  finally { db.close(); }
}

function openTransaction(db: IDBDatabase, mode: IDBTransactionMode) {
  // Clips and boundaries share one transaction, so the generation check and the clip change commit or abort together.
  const transaction = db.transaction([PRIVATE_AUDIO_STORE_NAME, PRIVATE_AUDIO_BOUNDARY_STORE_NAME], mode);
  return {
    transaction,
    clips: transaction.objectStore(PRIVATE_AUDIO_STORE_NAME),
    bounds: transaction.objectStore(PRIVATE_AUDIO_BOUNDARY_STORE_NAME),
  };
}

async function readGeneration(bounds: IDBObjectStore, scope: PrivateAudioScope): Promise<number> {
  const row = await requestValue(bounds.get(boundaryKey(scope)) as IDBRequest<{generation: number} | undefined>);
  return row?.generation ?? 0;
}

/** IndexedDB-backed store. Each operation uses its own connection and transaction, and every write is bounded. */
export function createPrivateAudioStore(
  factoryProvider: () => IndexedDbFactoryLike | undefined = () => globalThis.indexedDB,
): PrivateAudioStore {
  return {
    available() {
      const factory = factoryProvider();
      return Boolean(factory && typeof factory.open === 'function');
    },

    async generation(scope) {
      return withDatabase(factoryProvider(), async db => {
        const {transaction, bounds} = openTransaction(db, 'readonly');
        const generation = await readGeneration(bounds, scope);
        await transactionDone(transaction);
        return generation;
      });
    },

    async put(record, generation) {
      if (!(record.blob instanceof Blob) || record.blob.size !== record.bytes) {
        throw new Error('Private audio record size is inconsistent.');
      }
      if (record.bytes < 1 || record.bytes > MAX_PRIVATE_AUDIO_BYTES) {
        throw new Error('Audio exceeds the local storage limit; export it now instead.');
      }
      await withDatabase(factoryProvider(), async db => {
        const {transaction, clips, bounds} = openTransaction(db, 'readwrite');
        if (await readGeneration(bounds, record) !== generation) {
          transaction.abort();
          throw new PrivateAudioSuperseded();
        }
        const key = rowKey(record);
        const existing = await requestValue(clips.get(key));
        if (existing === undefined) {
          const count = await requestValue(clips.count());
          if (count >= MAX_PRIVATE_AUDIO_RECORDS) {
            transaction.abort();
            throw new Error('Private audio storage is full; delete saved audio to keep another clip.');
          }
        }
        clips.put({...record, key});
        // Verify the committed-to-be row inside the same transaction. A mismatch aborts, so the prior clip survives.
        const readback = rowOf(await requestValue(clips.get(key)));
        if (!readback || !sameRecord(readback, record)) {
          transaction.abort();
          throw new Error('Private audio readback did not match the written clip; nothing was saved.');
        }
        await transactionDone(transaction);
      });
    },

    async get(scope) {
      return withDatabase(factoryProvider(), async db => {
        const {transaction, clips} = openTransaction(db, 'readonly');
        const value = rowOf(await requestValue(clips.get(rowKey(scope))));
        await transactionDone(transaction);
        if (!value) return null;
        // A record is returned only when its stored identity exactly matches the requested scope.
        if (value.profileId !== scope.profileId || value.jobId !== scope.jobId || value.sessionId !== scope.sessionId) return null;
        const {key: _key, ...record} = value;
        return record;
      });
    },

    async forget(scope, expectedVersion) {
      return withDatabase(factoryProvider(), async db => {
        const {transaction, clips, bounds} = openTransaction(db, 'readwrite');
        const current = rowOf(await requestValue(clips.get(rowKey(scope))));
        const generation = await readGeneration(bounds, scope);
        if (expectedVersion !== null && current && current.version !== expectedVersion) {
          // A different (newer, still-authorized) clip is stored: leave it and its generation untouched.
          await transactionDone(transaction);
          return {removed: false, generation};
        }
        if (current) clips.delete(rowKey(scope));
        bounds.put({key: boundaryKey(scope), generation: generation + 1});
        await transactionDone(transaction);
        return {removed: current !== null, generation: generation + 1};
      });
    },

    async compensate(scope, expectedVersion, previous, generation) {
      if (previous && (previous.profileId !== scope.profileId || previous.jobId !== scope.jobId
          || previous.sessionId !== scope.sessionId || previous.version === expectedVersion)) {
        throw new Error('Compensation target does not match the failed write.');
      }
      return withDatabase(factoryProvider(), async db => {
        const {transaction, clips, bounds} = openTransaction(db, 'readwrite');
        const key = rowKey(scope);
        const current = rowOf(await requestValue(clips.get(key)));
        let outcome: CompensationOutcome = 'skipped';
        if (current && current.version === expectedVersion) {
          // Restore only under the generation that authorized the prior clip; otherwise remove our own failed bytes.
          if (previous && await readGeneration(bounds, scope) === generation) {
            clips.put({...previous, key});
            outcome = 'restored';
          } else {
            clips.delete(key);
            outcome = 'removed';
          }
        }
        await transactionDone(transaction);
        return outcome;
      });
    },

    async reconcile(profileId, jobId, keptSessionIds, now) {
      return withDatabase(factoryProvider(), async db => {
        const {transaction, clips, bounds} = openTransaction(db, 'readwrite');
        const rows = await requestValue(clips.getAll());
        const survivors: PrivateAudioMeta[] = [];
        for (const row of rows) {
          // Rows that are malformed or belong to another profile/job are left untouched.
          const stored = rowOf(row);
          if (!stored || stored.profileId !== profileId || stored.jobId !== jobId) continue;
          const expired = stored.expiresAt !== null && Date.parse(stored.expiresAt) <= now;
          if (expired || !keptSessionIds.has(stored.sessionId)) {
            clips.delete(stored.key);
            // Expiry or session removal is also a consent boundary: bump the generation atomically so a late
            // write authorized under the old generation cannot restore deleted bytes.
            const generation = await readGeneration(bounds, stored);
            bounds.put({key: boundaryKey(stored), generation: generation + 1});
          }
          else survivors.push(metaOf(stored));
        }
        await transactionDone(transaction);
        return survivors;
      });
    },
  };
}

export const privateAudioStore: PrivateAudioStore = createPrivateAudioStore();

export function retentionExpiry(savedAt: string, retentionDays: number | null): string | null {
  return retentionDays === null ? null : new Date(Date.parse(savedAt) + retentionDays * 86_400_000).toISOString();
}
