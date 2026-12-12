import { describe, expect, it, vi } from 'vitest';
import {
  createSearchHistoryClient,
  SearchHistoryClientError,
} from './search-history-client';

const record = {
  id: 'run-1',
  profile_id: 'profile-1',
  source: 'Greenhouse',
  query: 'Infrastructure Support Engineer',
  filters: { remote: true },
  started_at: '2026-10-08T15:00:00Z',
  finished_at: '2026-10-08T15:00:04Z',
  results: 12,
  new_jobs: 3,
  duplicates: 8,
  errors: ['A source timed out.'],
  status: 'FAILED',
};

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

describe('search history API client', () => {

  it('preserves a legacy DEL profile in its encoded request and exact response scope', async () => {
    const profileId = 'legacy\u007fowner';
    const fetchImpl = vi.fn()
      .mockResolvedValueOnce(jsonResponse({
        profile_id: profileId, items: [{ ...record, profile_id: profileId }], next_cursor: null,
      }))
      .mockResolvedValueOnce(jsonResponse({
        profile_id: 'legacyowner', items: [], next_cursor: null,
      }));
    const client = createSearchHistoryClient({ fetchImpl });

    await expect(client.loadHistory(profileId)).resolves.toMatchObject({
      profile_id: profileId, items: [{ profile_id: profileId }],
    });
    expect(fetchImpl.mock.calls[0][0]).toBe('/profiles/legacy%7Fowner/search-history?limit=50');
    await expect(client.loadHistory(profileId))
      .rejects.toMatchObject({ kind: 'SCOPE_MISMATCH', retryable: false });
  });

  it.each(['', ' ', '.', '..', 'owner/path', 'owner\\path', 'owner\u0000id',
    'owner\ud800id', 'x'.repeat(129), '\u{1f680}'.repeat(129)])(
    'rejects invalid owner profile identities before requesting history: %s', async profileId => {
      const fetchImpl = vi.fn();
      const client = createSearchHistoryClient({ fetchImpl });
      await expect(client.loadHistory(profileId))
        .rejects.toMatchObject({ kind: 'INVALID_REQUEST', retryable: false });
      expect(fetchImpl).not.toHaveBeenCalled();
    },
  );

  it('loads durable history with an encoded profile and maps API error strings to the panel shape', async () => {
    const fetchImpl = vi.fn().mockResolvedValue(jsonResponse({
      profile_id: 'profile 7', items: [{ ...record, profile_id: 'profile 7' }], next_cursor: 'older page',
    }));
    const client = createSearchHistoryClient({ baseUrl: 'http://127.0.0.1:8000/', fetchImpl });

    const result = await client.loadHistory('profile 7');

    const [url, init] = fetchImpl.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('http://127.0.0.1:8000/profiles/profile%207/search-history?limit=50');
    expect(init.method).toBe('GET');
    expect(init.body).toBeUndefined();
    expect(result.profile_id).toBe('profile 7');
    expect(result.items[0]).toMatchObject({
      id: 'run-1', source: 'Greenhouse', query: 'Infrastructure Support Engineer',
      results: 12, new_jobs: 3, duplicates: 8, errors: 1, status: 'FAILED',
      error_detail: '1 recorded error.',
    });
    expect(result.next_cursor).toBe('older page');
  });

  it('encodes cursor pagination and accepts the documented limit range', async () => {
    const fetchImpl = vi.fn().mockResolvedValue(jsonResponse({
      profile_id: 'profile-1', items: [], next_cursor: null,
    }));
    const client = createSearchHistoryClient({ fetchImpl });

    await client.loadHistory('profile-1', { limit: 25, cursor: 'cursor +/=' });

    const [url] = fetchImpl.mock.calls[0] as [string, RequestInit];
    const parsed = new URL(url, 'http://local.test');
    expect(parsed.pathname).toBe('/profiles/profile-1/search-history');
    expect(parsed.searchParams.get('limit')).toBe('25');
    expect(parsed.searchParams.get('cursor')).toBe('cursor +/=');
  });

  it('requests the latest receipt for an exact saved search without changing generic history URLs', async () => {
    const fetchImpl = vi.fn().mockResolvedValue(jsonResponse({
      profile_id: 'profile-1', items: [], next_cursor: null,
    }));
    const client = createSearchHistoryClient({ fetchImpl });

    await client.loadHistory('profile-1', { limit: 1, search_profile_id: 'search 7' });

    const [url] = fetchImpl.mock.calls[0] as [string, RequestInit];
    const parsed = new URL(url, 'http://local.test');
    expect(parsed.searchParams.get('limit')).toBe('1');
    expect(parsed.searchParams.get('search_profile_id')).toBe('search 7');
  });

  it.each([65, 128])('requests scoped history for a saved-search ID with %i supplementary code points', async length => {
    const search_profile_id = '\u{1f680}'.repeat(length);
    const fetchImpl = vi.fn().mockResolvedValue(jsonResponse({
      profile_id: 'profile-1', items: [], next_cursor: null,
    }));
    const client = createSearchHistoryClient({ fetchImpl });

    await client.loadHistory('profile-1', { limit: 1, search_profile_id });

    const [url] = fetchImpl.mock.calls[0] as [string, RequestInit];
    expect(new URL(url, 'http://local.test').searchParams.get('search_profile_id')).toBe(search_profile_id);
  });

  it('preserves null metrics rather than coercing unmeasured results to zero', async () => {
    const fetchImpl = vi.fn().mockResolvedValue(jsonResponse({
      profile_id: 'profile-1',
      items: [{ ...record, results: null, new_jobs: null, duplicates: null }],
      next_cursor: null,
    }));
    const client = createSearchHistoryClient({ fetchImpl });

    const result = await client.loadHistory('profile-1');

    expect(result.items[0].results).toBeNull();
    expect(result.items[0].new_jobs).toBeNull();
    expect(result.items[0].duplicates).toBeNull();
  });

  it('carries authoritative posting activity, including measured zeros, separately from legacy rows', async () => {
    const fetchImpl = vi.fn().mockResolvedValue(jsonResponse({
      profile_id: 'profile-1',
      items: [
        { ...record, status: 'COMPLETED', errors: [], results: 0, new_jobs: 0, duplicates: 0,
          posting_activity: { new: 0, unchanged: 0, updated: 0 } },
        { ...record, id: 'legacy-run', status: 'COMPLETED', errors: [], results: 8, new_jobs: 2,
          duplicates: 6 },
      ],
      next_cursor: null,
    }));
    const client = createSearchHistoryClient({ fetchImpl });

    const result = await client.loadHistory('profile-1');

    expect(result.items[0].posting_activity).toEqual({ new: 0, unchanged: 0, updated: 0 });
    expect(result.items[1]).not.toHaveProperty('posting_activity');
    expect(result.items[1].duplicates).toBe(6);
  });

  it.each([
    { duplicates: null, posting_activity: { new: 0, unchanged: 3, updated: 0 } },
    { duplicates: 0, posting_activity: { new: 0, unchanged: 3, updated: 0 } },
    { duplicates: 2, posting_activity: { new: 1, unchanged: 1, updated: 1 } },
  ])('preserves duplicates=$duplicates independently of unchanged postings', async ({ duplicates, posting_activity }) => {
    const client = createSearchHistoryClient({
      fetchImpl: vi.fn().mockResolvedValue(jsonResponse({
        profile_id: 'profile-1',
        items: [{ ...record, status: 'COMPLETED', errors: [], results: 3, new_jobs: posting_activity.new,
          duplicates, posting_activity }],
        next_cursor: null,
      })),
    });

    const result = await client.loadHistory('profile-1', { limit: 1 });

    expect(result.items[0]).toMatchObject({ status: 'COMPLETED', results: 3, duplicates, posting_activity });
  });

  it.each([undefined, -1, 0.5, '3', false, Number.MAX_SAFE_INTEGER + 1])(
    'rejects invalid duplicates=%s even with valid posting activity', async duplicates => {
      const client = createSearchHistoryClient({
        fetchImpl: vi.fn().mockResolvedValue(jsonResponse({
          profile_id: 'profile-1',
          items: [{ ...record, status: 'COMPLETED', errors: [], duplicates,
            posting_activity: { new: 2, unchanged: 7, updated: 3 } }],
          next_cursor: null,
        })),
      });

      await expect(client.loadHistory('profile-1'))
        .rejects.toMatchObject({ kind: 'INVALID_RESPONSE', retryable: false });
    });

  it.each([
    ['missing key', { new: 1, unchanged: 1 }],
    ['extra key', { new: 1, unchanged: 1, updated: 0, other: 0 }],
    ['negative count', { new: -1, unchanged: 1, updated: 0 }],
    ['fractional count', { new: 1.5, unchanged: 0, updated: 0 }],
    ['unsafe count', { new: Number.MAX_SAFE_INTEGER + 1, unchanged: 0, updated: 0 }],
    ['inconsistent total', { new: 1, unchanged: 1, updated: 1 }],
    ['null unchanged count', { new: 2, unchanged: null, updated: 10 }],
    ['above backend counter limit', { new: 1_000_000_001, unchanged: 0, updated: 0 }],
  ])('rejects malformed posting activity (%s)', async (_case, posting_activity) => {
    const client = createSearchHistoryClient({
      fetchImpl: vi.fn().mockResolvedValue(jsonResponse({
        profile_id: 'profile-1',
        items: [{ ...record, status: 'COMPLETED', errors: [], posting_activity }],
        next_cursor: null,
      })),
    });

    await expect(client.loadHistory('profile-1'))
      .rejects.toMatchObject({ kind: 'INVALID_RESPONSE', retryable: false });
  });

  it.each(['FAILED', 'CANCELLED'])('rejects posting activity on %s runs', async status => {
    const client = createSearchHistoryClient({
      fetchImpl: vi.fn().mockResolvedValue(jsonResponse({
        profile_id: 'profile-1',
        items: [{ ...record, status, posting_activity: { new: 2, unchanged: 8, updated: 2 } }],
        next_cursor: null,
      })),
    });

    await expect(client.loadHistory('profile-1'))
      .rejects.toMatchObject({ kind: 'INVALID_RESPONSE', retryable: false });
  });

  it('preserves optional saved-search identity while legacy rows remain valid', async () => {
    const fetchImpl = vi.fn().mockResolvedValue(jsonResponse({
      profile_id: 'profile-1',
      items: [
        { ...record, search_profile_id: 'search-7' },
        { ...record, id: 'legacy-run' },
      ],
      next_cursor: null,
    }));
    const client = createSearchHistoryClient({ fetchImpl });

    const result = await client.loadHistory('profile-1');

    expect(result.items[0].search_profile_id).toBe('search-7');
    expect(result.items[1]).not.toHaveProperty('search_profile_id');
  });

  it.each([65, 128])('reads a saved-search ID with %i supplementary code points from history', async length => {
    const search_profile_id = '\u{1f680}'.repeat(length);
    const client = createSearchHistoryClient({
      fetchImpl: vi.fn().mockResolvedValue(jsonResponse({
        profile_id: 'profile-1', items: [{ ...record, search_profile_id }], next_cursor: null,
      })),
    });

    await expect(client.loadHistory('profile-1')).resolves.toMatchObject({
      items: [{ search_profile_id }],
    });
  });

  it.each(['\u{1f680}'.repeat(129), '', ' \t ', 'search\u0000id', 'search\u007fid', null])
    ('rejects invalid saved-search IDs in history records', async search_profile_id => {
      const client = createSearchHistoryClient({
        fetchImpl: vi.fn().mockResolvedValue(jsonResponse({
          profile_id: 'profile-1', items: [{ ...record, search_profile_id }], next_cursor: null,
        })),
      });

      await expect(client.loadHistory('profile-1'))
        .rejects.toMatchObject({ kind: 'INVALID_RESPONSE', retryable: false });
    });

  it('rejects invalid page sizes and cursors before making a request', async () => {
    const fetchImpl = vi.fn();
    const client = createSearchHistoryClient({ fetchImpl });

    for (const options of [
      { limit: 0 }, { limit: 101 }, { limit: 1.5 }, { cursor: '' }, { cursor: 'x'.repeat(513) },
      { search_profile_id: '' }, { search_profile_id: 'x'.repeat(129) },
      { search_profile_id: '\u{1f680}'.repeat(129) }, { search_profile_id: '   ' },
      { search_profile_id: 'search\n7' }, { search_profile_id: 'search\u007f7' },
    ]) {
      await expect(client.loadHistory('profile-1', options))
        .rejects.toMatchObject({ kind: 'INVALID_REQUEST', retryable: false });
    }
    expect(fetchImpl).not.toHaveBeenCalled();
  });

  it.each([' infra ', 'infra', ' ' + '\u{1f680}'.repeat(126) + ' '])(
    'uses the exact saved-search ID in the scoped request and response', async search_profile_id => {
      const fetchImpl = vi.fn().mockResolvedValue(jsonResponse({
        profile_id: 'profile-1', items: [{ ...record, search_profile_id }], next_cursor: null,
      }));
      const client = createSearchHistoryClient({ fetchImpl });
      await expect(client.loadHistory('profile-1', { limit: 1, search_profile_id })).resolves.toMatchObject({
        items: [{ search_profile_id }],
      });
      const [url] = fetchImpl.mock.calls[0];
      expect(new URL(url, 'http://local.test').searchParams.get('search_profile_id')).toBe(search_profile_id);
    },
  );

  it('rejects a scoped receipt with a different saved-search ID', async () => {
    const client = createSearchHistoryClient({
      fetchImpl: vi.fn().mockResolvedValue(jsonResponse({
        profile_id: 'profile-1', items: [{ ...record, search_profile_id: 'infra' }], next_cursor: null,
      })),
    });
    await expect(client.loadHistory('profile-1', { search_profile_id: ' infra ' }))
      .rejects.toMatchObject({ kind: 'SCOPE_MISMATCH', retryable: false });
  });

  it('preserves exact search identity across cursor requests and rejects a different receipt', async () => {
    const search = ' infra ';
    const fetchImpl = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(Response.json({
        profile_id: 'profile-1', items: [{ ...record, search_profile_id: search }], next_cursor: 'next',
      }))
      .mockResolvedValueOnce(Response.json({
        profile_id: 'profile-1', items: [{ ...record, search_profile_id: search.trim() }], next_cursor: null,
      }));
    const client = createSearchHistoryClient({ fetchImpl });

    const first = await client.loadHistory('profile-1', { search_profile_id: search, limit: 1 });
    expect(first.items[0].search_profile_id).toBe(search);
    await expect(client.loadHistory('profile-1', { search_profile_id: search, cursor: first.next_cursor }))
      .rejects.toMatchObject({ kind: 'SCOPE_MISMATCH' });
    const request = new URL(String(fetchImpl.mock.calls[1][0]), 'http://localhost');
    expect(request.searchParams.get('search_profile_id')).toBe(search);
    expect(request.searchParams.get('cursor')).toBe('next');
  });

  it('rejects foreign-profile, invalid-pagination, and malformed record responses', async () => {
    const invalidBodies = [
      { profile_id: 'profile-2', items: [{ ...record, profile_id: 'profile-2' }], next_cursor: null },
      { profile_id: 'profile-1', items: [{ ...record, profile_id: 'profile-2' }], next_cursor: null },
      { profile_id: 'profile-1', items: [record], next_cursor: '' },
      { profile_id: 'profile-1', items: [{ ...record, errors: 'not-an-array' }], next_cursor: null },
    ];

    for (const body of invalidBodies) {
      const client = createSearchHistoryClient({
        fetchImpl: vi.fn().mockResolvedValue(jsonResponse(body)),
      });
      await expect(client.loadHistory('profile-1'))
        .rejects.toBeInstanceOf(SearchHistoryClientError);
    }
  });

  it('maps HTTP errors without reading or exposing raw server error bodies', async () => {
    const rawBodyReader = vi.fn().mockRejectedValue(new Error('server token=secret'));
    const fetchImpl = vi.fn().mockResolvedValue({
      ok: false, status: 503, json: rawBodyReader,
    } as unknown as Response);
    const client = createSearchHistoryClient({ fetchImpl });

    try {
      await client.loadHistory('profile-1');
      throw new Error('expected HTTP error');
    } catch (error) {
      expect(error).toBeInstanceOf(SearchHistoryClientError);
      expect(error).toMatchObject({ kind: 'HTTP_ERROR', status: 503, retryable: true });
      expect((error as Error).message).not.toContain('server token=secret');
    }
    expect(rawBodyReader).not.toHaveBeenCalled();
  });

  it('sanitizes network failures and bounded per-run error details', async () => {
    const fetchImpl = vi.fn()
      .mockRejectedValueOnce(new Error('offline token=private'))
      .mockResolvedValueOnce(jsonResponse({
        profile_id: 'profile-1',
        items: [{ ...record, errors: ['token=private\nconnection reset'] }],
        next_cursor: null,
      }));
    const client = createSearchHistoryClient({ fetchImpl });

    try {
      await client.loadHistory('profile-1');
      throw new Error('expected network error');
    } catch (error) {
      expect(error).toMatchObject({ kind: 'NETWORK', status: null, retryable: true });
      expect((error as Error).message).not.toContain('offline token=private');
    }
    const loaded = await client.loadHistory('profile-1');
    expect(loaded.items[0].errors).toBe(1);
    expect(loaded.items[0].error_detail).toBe('1 recorded error.');
    expect(loaded.items[0].error_detail).not.toContain('token=private');
  });

  it.each([
    ['201 ASCII code points', 'a'.repeat(201)],
    ['256 ASCII code points', 'b'.repeat(256)],
    ['256 mixed Unicode code points', 'c'.repeat(128) + '\u{1f680}'.repeat(128)],
  ])('preserves backend-valid source lengths: %s', async (_case, source) => {
    const client = createSearchHistoryClient({
      fetchImpl: vi.fn().mockResolvedValue(jsonResponse({
        profile_id: 'profile-1', items: [{ ...record, source }], next_cursor: null,
      })),
    });

    await expect(client.loadHistory('profile-1')).resolves.toMatchObject({
      items: [{ id: record.id, source }],
    });
  });

  it('rejects source labels above 256 Unicode code points', async () => {
    for (const source of [
      'a'.repeat(257),
      'b'.repeat(128) + '\u{1f680}'.repeat(129),
    ]) {
      const client = createSearchHistoryClient({
        fetchImpl: vi.fn().mockResolvedValue(jsonResponse({
          profile_id: 'profile-1', items: [{ ...record, source }], next_cursor: null,
        })),
      });

      await expect(client.loadHistory('profile-1'))
        .rejects.toMatchObject({ kind: 'INVALID_RESPONSE', retryable: false });
    }
  });

  it('preserves existing blank and control-character source rejection', async () => {
    for (const source of ['', '   ', '\t', 'source\nlabel', 'source\u0000label', 'source\u007flabel']) {
      const client = createSearchHistoryClient({
        fetchImpl: vi.fn().mockResolvedValue(jsonResponse({
          profile_id: 'profile-1', items: [{ ...record, source }], next_cursor: null,
        })),
      });

      await expect(client.loadHistory('profile-1'))
        .rejects.toMatchObject({ kind: 'INVALID_RESPONSE', retryable: false });
    }
  });
});
