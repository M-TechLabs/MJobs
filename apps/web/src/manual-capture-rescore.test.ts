import { describe, expect, it, vi } from 'vitest';
import {
  isPausedRescoreRefusal,
  manualCaptureRescorePayload,
  startManualCaptureRescore,
} from './manual-capture-rescore';

describe('manual capture automatic rescore', () => {
  it('sends the automatic-after-capture flag with the authoritative company id', async () => {
    const base = { profile_id: 'profile-1', request_id: 'request-1' };
    const payload = manualCaptureRescorePayload(base, 'company-1');
    expect(payload).toEqual({
      profile_id: 'profile-1',
      request_id: 'request-1',
      automatic_after_capture: true,
      company_id: 'company-1',
    });
    expect(base).toEqual({ profile_id: 'profile-1', request_id: 'request-1' });

    const request = vi.fn(
      async (_path: string, _init: RequestInit) => ({ operation_id: 'operation-1' }),
    );
    const failed = await startManualCaptureRescore(request, base, 'company-1');
    expect(failed).toBe(false);
    expect(request).toHaveBeenCalledTimes(1);
    expect(request.mock.calls[0][0]).toBe('/matches');
    const init = request.mock.calls[0][1];
    expect(init.method).toBe('POST');
    expect(JSON.parse(String(init.body))).toEqual({
      profile_id: 'profile-1',
      request_id: 'request-1',
      automatic_after_capture: true,
      company_id: 'company-1',
    });
    expect(manualCaptureRescorePayload(base)).not.toHaveProperty('company_id');
  });

  it('treats profile and company pause refusals as an expected skipped rescore', async () => {
    for (const code of ['AUTOMATION_DISCOVERY_DISABLED', 'COMPANY_PAUSED']) {
      const refusal = Object.assign(new Error(code), { code });
      expect(isPausedRescoreRefusal(refusal)).toBe(true);
      const request = vi.fn(async (_path: string, _init: RequestInit) => {
        throw refusal;
      });
      expect(await startManualCaptureRescore(request, {}, 'company-1')).toBe(false);
    }
  });

  it('still reports genuine match-refresh failures', async () => {
    expect(isPausedRescoreRefusal(new Error('other failure'))).toBe(false);
    const request = vi.fn(async (_path: string, _init: RequestInit) => {
      throw Object.assign(new Error('server error'), { code: 'SERVER_ERROR' });
    });
    expect(await startManualCaptureRescore(request, {}, 'company-1')).toBe(true);
  });
});
