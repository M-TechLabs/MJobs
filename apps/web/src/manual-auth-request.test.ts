import { describe, expect, it } from 'vitest';
import { api } from './api';
import {
  MANUAL_AUTH_STOPPED_ATTEMPT_MISSING,
  MANUAL_AUTH_WINDOW_CHANGED,
  manualAuthApplicationPath,
} from './manual-auth-request';

const OPEN_PATH = '/profiles/p%2F1/applications/a%2F2/manual-auth';
const APPLICATION_PATH = '/profiles/p%2F1/applications/a%2F2';

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

function captureFetch(handlers: ((url: string, init?: RequestInit) => Response)[]) {
  const original = globalThis.fetch;
  const calls: { url: string; init?: RequestInit }[] = [];
  globalThis.fetch = async (input, init) => {
    const url = String(input);
    calls.push({ url, init });
    const handler = handlers.shift();
    if (!handler) throw new Error(`Unexpected request: ${url}`);
    return handler(url, init);
  };
  return {
    calls,
    restore: () => { globalThis.fetch = original; },
  };
}

describe('manual authentication stopped-attempt binding', () => {
  it('binds a bodyless AUTH_REQUIRED open to the latest server attempt before posting', async () => {
    const fetch = captureFetch([
      () => jsonResponse({ attempts: [{ id: 'older-attempt' }, { id: 'latest-attempt' }] }),
      (url, init) => {
        expect(url).toBe(OPEN_PATH);
        expect(init?.method).toBe('POST');
        expect(JSON.parse(String(init?.body))).toEqual({ expected_attempt_id: 'latest-attempt' });
        return jsonResponse({
          status: 'MANUAL_AUTH_WINDOW_CLOSED',
          application_id: 'a/2',
          attempt_id: 'latest-attempt',
        });
      },
    ]);
    try {
      await expect(api(OPEN_PATH, { method: 'POST' })).resolves.toEqual({
        status: 'MANUAL_AUTH_WINDOW_CLOSED',
        application_id: 'a/2',
        attempt_id: 'latest-attempt',
      });
      expect(fetch.calls.map(call => call.url)).toEqual([APPLICATION_PATH, OPEN_PATH]);
    } finally { fetch.restore(); }
  });

  it('leaves an explicit stopped-attempt body untouched without an extra readback', async () => {
    const fetch = captureFetch([
      (url, init) => {
        expect(url).toBe(OPEN_PATH);
        expect(JSON.parse(String(init?.body))).toEqual({ expected_attempt_id: 'challenge-attempt' });
        return jsonResponse({
          status: 'MANUAL_INTERVENTION_WINDOW_CLOSED',
          application_id: 'a/2',
          attempt_id: 'challenge-attempt',
        });
      },
    ]);
    try {
      await api(OPEN_PATH, {
        method: 'POST',
        body: JSON.stringify({ expected_attempt_id: 'challenge-attempt' }),
      });
      expect(fetch.calls.map(call => call.url)).toEqual([OPEN_PATH]);
    } finally { fetch.restore(); }
  });

  it('fails closed before posting when the server readback has no stopped attempt', async () => {
    const fetch = captureFetch([
      () => jsonResponse({ attempts: [] }),
    ]);
    try {
      await expect(api(OPEN_PATH, { method: 'POST' })).rejects.toThrow(MANUAL_AUTH_STOPPED_ATTEMPT_MISSING);
      expect(fetch.calls.map(call => call.url)).toEqual([APPLICATION_PATH]);
    } finally { fetch.restore(); }
  });

  it('fails closed when the window response names a different stopped attempt', async () => {
    const fetch = captureFetch([
      () => jsonResponse({ attempts: [{ id: 'latest-attempt' }] }),
      () => jsonResponse({
        status: 'MANUAL_AUTH_WINDOW_CLOSED',
        application_id: 'a/2',
        attempt_id: 'different-attempt',
      }),
    ]);
    try {
      await expect(api(OPEN_PATH, { method: 'POST' })).rejects.toThrow(MANUAL_AUTH_WINDOW_CHANGED);
      expect(fetch.calls.map(call => call.url)).toEqual([APPLICATION_PATH, OPEN_PATH]);
    } finally { fetch.restore(); }
  });

  it('preserves the server refusal when the bound attempt changed before the post', async () => {
    const fetch = captureFetch([
      () => jsonResponse({ attempts: [{ id: 'latest-attempt' }] }),
      () => jsonResponse({ detail: 'The stopped attempt changed; reload before opening it' }, 409),
    ]);
    try {
      let failure: unknown;
      try {
        await api(OPEN_PATH, { method: 'POST' });
      } catch (error) {
        failure = error;
      }
      expect(failure).toMatchObject({
        status: 409,
        message: 'The stopped attempt changed; reload before opening it',
      });
      expect(fetch.calls.map(call => call.url)).toEqual([APPLICATION_PATH, OPEN_PATH]);
    } finally { fetch.restore(); }
  });

  it('recognizes only the exact manual-auth open path', () => {
    expect(manualAuthApplicationPath(OPEN_PATH)).toBe(APPLICATION_PATH);
    expect(manualAuthApplicationPath(`${OPEN_PATH}/operation/recover`)).toBeNull();
    expect(manualAuthApplicationPath(APPLICATION_PATH)).toBeNull();
  });
});
