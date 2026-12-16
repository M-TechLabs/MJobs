import type {
  RouteSaveDiscoveryUnavailable,
  VerifiedRouteDiscoveryIntentReceipt,
} from './application-route-discovery';

export type RouteSaveRawIntent = { request_id?: unknown; status?: unknown } | undefined;

// Settles a successful verified-destination save. The job detail is always
// refreshed, so the saved route is selectable even when no discovery intent exists.
export async function settleVerifiedDestinationSave(input: {
  rawIntent: RouteSaveRawIntent;
  canReadIntent: boolean;
  readIntent: (requestId: string) => Promise<VerifiedRouteDiscoveryIntentReceipt>;
  matchesScope: (intent: VerifiedRouteDiscoveryIntentReceipt) => boolean;
  refreshJob: () => Promise<void>;
  isCurrent: () => boolean;
}): Promise<VerifiedRouteDiscoveryIntentReceipt | RouteSaveDiscoveryUnavailable | null> {
  const unavailable = input.rawIntent?.status === 'UNSUPPORTED_PROVIDER';
  let intent: VerifiedRouteDiscoveryIntentReceipt | null = null;
  if (!unavailable && input.canReadIntent && typeof input.rawIntent?.request_id === 'string') {
    intent = await input.readIntent(input.rawIntent.request_id);
    if (!input.isCurrent() || !input.matchesScope(intent)) {
      throw new Error('STALE_OR_FOREIGN_ROUTE_INTENT');
    }
  }
  await input.refreshJob();
  return unavailable ? { discovery: 'UNAVAILABLE_PROVIDER' } : intent;
}
