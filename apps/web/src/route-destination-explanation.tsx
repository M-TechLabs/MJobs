import React from 'react';

export type RouteDestinationLabelData = {
  kind?: string | null;
  label?: string | null;
  provider?: string | null;
  tenant?: string | null;
  requisition?: string | null;
  host?: string | null;
};

export type RouteSourceListingData = {
  posting_id?: string | null;
  source?: string | null;
  source_job_id?: string | null;
  application_url?: string | null;
  destination_key?: string | null;
  destination_keys?: string[] | null;
  reason?: string | null;
};

export type RouteDestinationData = {
  destination_key?: string | null;
  destination?: RouteDestinationLabelData | null;
  route_ids?: string[] | null;
  route_providers?: string[] | null;
  route_authorities?: string[] | null;
  source_listing_count?: number | null;
  source_posting_ids?: string[] | null;
  resolution_basis?: string | null;
  explanation?: string | null;
  persisted_route_choice_count?: number | null;
  persisted_route_choices?: unknown[] | null;
  selected_for_application?: boolean | null;
  primary_for_application?: boolean | null;
};

export type RouteExplanationData = {
  schema_version?: number;
  destination_count?: number | null;
  source_listing_count?: number | null;
  unmatched_source_listing_count?: number | null;
  destinations?: RouteDestinationData[] | null;
  source_listings?: RouteSourceListingData[] | null;
  explanation?: string | null;
  explanation_scope?: string | null;
  application_count?: number | null;
  route_choice_count?: number | null;
  requested_mode?: string | null;
  requested_modes?: string[] | null;
  selected_route_id?: string | null;
  selected_route_known?: boolean | null;
  primary_destination_key?: string | null;
};

function text(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null;
}

function count(value: unknown): number | null {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0 ? value : null;
}

function listingLabel(listing: RouteSourceListingData): string {
  const source = text(listing.source) || 'Unknown source';
  const sourceJobId = text(listing.source_job_id);
  return sourceJobId ? `${source} · ${sourceJobId}` : source;
}

function listingReason(reason: unknown): string {
  const code = text(reason);
  if (code === 'AMBIGUOUS_SAVED_ROUTE_URL') return 'matched more than one saved route';
  if (code === 'UNMATCHED_SOURCE_RECORD') return 'could not be matched to a saved route';
  return code || 'unresolved';
}

function listingMapsToDestination(
  listing: RouteSourceListingData,
  destination: RouteDestinationData,
  destinationKey: string | null,
): boolean {
  if (destinationKey && text(listing.destination_key) === destinationKey) return true;
  if (
    destinationKey
    && Array.isArray(listing.destination_keys)
    && listing.destination_keys.some(key => text(key) === destinationKey)
  ) return true;
  const postingId = text(listing.posting_id);
  return Boolean(
    postingId
    && Array.isArray(destination.source_posting_ids)
    && destination.source_posting_ids.map(String).includes(postingId),
  );
}

function listingIsMatched(listing: RouteSourceListingData): boolean {
  return Boolean(
    text(listing.destination_key)
    || (Array.isArray(listing.destination_keys)
      && listing.destination_keys.some(key => text(key))),
  );
}

/**
 * Render the saved destination-resolution explanation produced by the API.
 * This component performs no reads or writes and never interprets route
 * metadata as proof of submission, employer receipt, or verified ATS support.
 */
export function RouteDestinationExplanation({
  explanation,
  variant = 'job',
}: {
  explanation?: RouteExplanationData | null;
  variant?: 'job' | 'application';
}) {
  if (!explanation || typeof explanation !== 'object') return null;
  const destinations = Array.isArray(explanation.destinations)
    ? explanation.destinations.filter(
      (destination): destination is RouteDestinationData =>
        Boolean(destination) && typeof destination === 'object',
    )
    : [];
  const listings = Array.isArray(explanation.source_listings)
    ? explanation.source_listings.filter(
      (listing): listing is RouteSourceListingData =>
        Boolean(listing) && typeof listing === 'object',
    )
    : [];
  const summary = text(explanation.explanation);
  if (summary === null && destinations.length === 0 && listings.length === 0) return null;

  const applicationScope = variant === 'application'
    || explanation.explanation_scope === 'PERSISTED_APPLICATION_ROUTE_CHOICES';
  const destinationCount = count(explanation.destination_count) ?? destinations.length;
  const sourceListingCount = count(explanation.source_listing_count) ?? listings.length;
  const unmatched = listings.filter(listing => !listingIsMatched(listing));
  const unmatchedCount = count(explanation.unmatched_source_listing_count) ?? unmatched.length;
  const selectedKnown = explanation.selected_route_known === true;
  const selectedRouteId = text(explanation.selected_route_id);
  const requestedMode = text(explanation.requested_mode);
  const routeChoiceCount = count(explanation.route_choice_count) ?? 0;
  const heading = applicationScope
    ? 'Why these sources resulted in this application'
    : 'Why these sources resolve to these destinations';

  return <section
    className="route-destination-explanation"
    aria-label={applicationScope
      ? 'Saved application destination explanation'
      : 'Destination resolution explanation'}
  >
    <h4>{heading}</h4>
    {summary && <p>{summary}</p>}
    {applicationScope && <p className="muted">
      {selectedKnown
        ? `Persisted application route: ${selectedRouteId || 'recorded route'}`
          + `${requestedMode ? ` · ${requestedMode}` : ''}`
          + ` · ${routeChoiceCount} persisted route choice(s).`
        : 'No primary destination claim is made for this saved application route.'}
    </p>}
    {!summary && <p className="muted">
      {sourceListingCount} source listing(s) · {destinationCount} resolved destination(s)
      {unmatchedCount > 0 ? ` · ${unmatchedCount} unmatched source listing(s)` : ''}.
    </p>}
    {destinations.length > 0 && <ul aria-label="Resolved application destinations">
      {destinations.map((destination, index) => {
        const destinationKey = text(destination.destination_key);
        const label = text(destination.destination?.label) || destinationKey || 'Unknown destination';
        const basis = text(destination.resolution_basis);
        const routeIds = Array.isArray(destination.route_ids)
          ? destination.route_ids.filter(item => text(item))
          : [];
        const providers = Array.isArray(destination.route_providers)
          ? destination.route_providers
            .map(item => text(item))
            .filter((item): item is string => item !== null)
          : [];
        const matching = listings.filter(listing =>
          listingMapsToDestination(listing, destination, destinationKey));
        const matchedCount = count(destination.source_listing_count) ?? matching.length;
        const persistedChoices = count(destination.persisted_route_choice_count);
        const selected = destination.selected_for_application === true
          || destination.primary_for_application === true;
        return <li key={destinationKey || `destination-${index}`}>
          <strong>{label}</strong>
          {applicationScope && selected && <span className="muted"> · selected application route</span>}
          {applicationScope && persistedChoices !== null
            && <span className="muted"> · {persistedChoices} persisted route choice(s)</span>}
          {basis && <span> — {basis}</span>}
          <span className="muted">
            {' '}· {matchedCount} source listing(s) · {routeIds.length} saved route(s)
            {providers.length > 0 ? ` (${providers.join(', ')})` : ''}.
          </span>
          {matching.length > 0
            ? <ul aria-label={`Source listings mapped to ${label}`}>
              {matching.map((listing, listingIndex) => <li key={
                text(listing.posting_id)
                || `${text(listing.source) || 'source'}-${listingIndex}`
              }>{listingLabel(listing)}</li>)}
            </ul>
            : <p className="muted">No source listings matched this saved route.</p>}
        </li>;
      })}
    </ul>}
    {unmatched.length > 0 && <div className="route-destination-unmatched">
      <p>Unmatched source listings are not counted toward any destination:</p>
      <ul aria-label="Unmatched source listings">
        {unmatched.map((listing, index) => <li key={
          text(listing.posting_id)
          || `${text(listing.source) || 'unmatched'}-${index}`
        }>{listingLabel(listing)} — {listingReason(listing.reason)}</li>)}
      </ul>
    </div>}
    <p className="muted">
      This is a destination-resolution explanation from saved route evidence only. Preparing creates a local application for review and does not submit it to an employer.
    </p>
  </section>;
}
