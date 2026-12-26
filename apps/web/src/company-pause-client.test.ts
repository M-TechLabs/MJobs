import { describe, expect, it, vi } from 'vitest';
import {
  companyPauseErrorInfo,
  companyPausePath,
  parseCompanyPauseState,
  readCompanyPause,
  writeCompanyPause,
  type CompanyPauseState,
} from './company-pause-client';

const saved: CompanyPauseState = {
  profile_id: 'profile/a',
  company_id: 'company&b',
  paused: true,
  revision: 3,
  reason: 'Waiting on referral',
  updated_at: '2026-12-26T06:00:00Z',
};

describe('company pause client', () => {
  it('encodes profile and authoritative company identifiers without using a source id', () => {
    expect(companyPausePath('profile/a', 'company&b')).toBe(
      '/profiles/profile%2Fa/companies/company%26b/pause',
    );
    expect(() => companyPausePath('profile/a', '  ')).toThrow('Company identifier is unavailable.');
    expect(() => companyPausePath('profile/a', ' company ')).toThrow('Company identifier is unavailable.');
    expect(() => companyPausePath('', 'company')).toThrow('Profile identifier is unavailable.');
  });

  it('reads state with no-store and rejects a response for another profile or company', async () => {
    const request = vi.fn(async () => saved);
    await expect(readCompanyPause('profile/a', 'company&b', request)).resolves.toEqual(saved);
    expect(request).toHaveBeenCalledWith(
      '/profiles/profile%2Fa/companies/company%26b/pause',
      { method: 'GET', cache: 'no-store' },
    );
    await expect(readCompanyPause('profile/a', 'company-b', async () => saved))
      .rejects.toThrow('did not match the selected profile and company');
    await expect(readCompanyPause('other', 'company&b', async () => saved))
      .rejects.toThrow('did not match the selected profile and company');
    expect(() => parseCompanyPauseState({ ...saved, revision: -1 }, 'profile/a', 'company&b'))
      .toThrow('did not match');
    expect(() => parseCompanyPauseState({ ...saved, paused: 'yes' }, 'profile/a', 'company&b'))
      .toThrow('did not match');
  });

  it('writes expected revision, validates the returned revision, and preserves error metadata', async () => {
    const request = vi.fn(async (_path: string, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
      return { ...saved, paused: body.paused, revision: 4 };
    });
    const result = await writeCompanyPause('profile/a', 'company&b', {
      paused: false, expectedRevision: 3,
    }, request);
    expect(result.revision).toBe(4);
    expect(result.paused).toBe(false);
    expect(request).toHaveBeenCalledWith(
      '/profiles/profile%2Fa/companies/company%26b/pause',
      { method: 'PUT', body: JSON.stringify({ paused: false, expected_revision: 3 }) },
    );

    await expect(writeCompanyPause('profile/a', 'company&b', {
      paused: true, expectedRevision: 3,
    }, async () => ({ ...saved, paused: true, revision: 5 })))
      .rejects.toThrow('change was not confirmed');
    await expect(writeCompanyPause('profile/a', 'company&b', {
      paused: true, expectedRevision: -1,
    }, request)).rejects.toThrow('pause revision is invalid');
    expect(companyPauseErrorInfo(Object.assign(new Error('conflict'), {
      status: 409, code: 'COMPANY_PAUSE_REVISION_CONFLICT',
    }))).toEqual({ status: 409, code: 'COMPANY_PAUSE_REVISION_CONFLICT' });
    expect(companyPauseErrorInfo('unknown')).toEqual({ status: null, code: null });
  });
});
