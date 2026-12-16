import { describe, expect, it, vi } from 'vitest';
import { settleVerifiedDestinationSave } from './route-save-outcome';
import type { VerifiedRouteDiscoveryIntentReceipt } from './application-route-discovery';

const intent = {
  id: 'intent-1', request_id: 'request-1', profile_id: 'profile-a', profile_version: 'v1',
  job_id: 'job-1', company_id: 'company-1', source_route_id: 'route-a', destination_route_id: 'route-b',
  provider: 'greenhouse', tenant: 'routefeedback', state: 'NEEDS_ORIGIN_REVIEW', revision: 1,
  operation_id: null, can_approve: false,
} as VerifiedRouteDiscoveryIntentReceipt;

function input(overrides: Partial<Parameters<typeof settleVerifiedDestinationSave>[0]> = {}) {
  return {
    rawIntent: undefined,
    canReadIntent: true,
    readIntent: vi.fn(async () => intent),
    matchesScope: () => true,
    refreshJob: vi.fn(async () => undefined),
    isCurrent: () => true,
    ...overrides,
  };
}

describe('settleVerifiedDestinationSave', () => {
  it('refreshes the job before reporting an unsupported provider so the saved route is selectable', async () => {
    const order: string[] = [];
    const readIntent = vi.fn(async () => { order.push('read'); return intent; });
    const refreshJob = vi.fn(async () => { order.push('refresh'); });
    const outcome = await settleVerifiedDestinationSave(input({
      rawIntent: { status: 'UNSUPPORTED_PROVIDER' }, readIntent, refreshJob,
    }));
    expect(outcome).toEqual({ discovery: 'UNAVAILABLE_PROVIDER' });
    expect(readIntent).not.toHaveBeenCalled();
    expect(refreshJob).toHaveBeenCalledTimes(1);
    expect(order).toEqual(['refresh']);
  });

  it('reads the created intent and refreshes the job for a discovery-eligible save', async () => {
    const order: string[] = [];
    const readIntent = vi.fn(async () => { order.push('read'); return intent; });
    const refreshJob = vi.fn(async () => { order.push('refresh'); });
    const outcome = await settleVerifiedDestinationSave(input({
      rawIntent: { request_id: 'request-1' }, readIntent, refreshJob,
    }));
    expect(outcome).toBe(intent);
    expect(order).toEqual(['read', 'refresh']);
  });

  it('rejects a foreign intent before refreshing or reporting success', async () => {
    const refreshJob = vi.fn(async () => undefined);
    await expect(settleVerifiedDestinationSave(input({
      rawIntent: { request_id: 'request-1' }, matchesScope: () => false, refreshJob,
    }))).rejects.toThrow('STALE_OR_FOREIGN_ROUTE_INTENT');
    expect(refreshJob).not.toHaveBeenCalled();
  });
});
