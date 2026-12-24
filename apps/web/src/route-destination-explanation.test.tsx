import React from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {describe, expect, it} from 'vitest';
import {RouteDestinationExplanation, type RouteExplanationData} from './route-destination-explanation';

const explanation: RouteExplanationData = {
  schema_version: 1,
  destination_count: 1,
  source_listing_count: 4,
  unmatched_source_listing_count: 1,
  explanation: 'Four source listings resolved to one destination.',
  destinations: [{
    destination_key: 'dest-greenhouse-123',
    destination: {label: 'Greenhouse · acme · req 123'},
    route_ids: ['route-dice', 'route-hiring'],
    route_providers: ['greenhouse'],
    source_listing_count: 3,
    source_posting_ids: ['p-dice', 'p-hiring', 'p-remote'],
    resolution_basis: 'Canonical ATS identity',
  }],
  source_listings: [
    {posting_id: 'p-dice', source: 'Dice', source_job_id: 'd-1', destination_key: 'dest-greenhouse-123'},
    {posting_id: 'p-hiring', source: 'HiringCafe', source_job_id: 'h-1', destination_key: 'dest-greenhouse-123'},
    {posting_id: 'p-remote', source: 'RemoteRocket', source_job_id: 'r-1', destination_key: 'dest-greenhouse-123'},
    {posting_id: 'p-orphan', source: 'Other', source_job_id: 'o-1', destination_key: null, reason: 'UNMATCHED_SOURCE_RECORD'},
  ],
};

describe('RouteDestinationExplanation', () => {
  it('renders nothing when no explanation is available', () => {
    expect(renderToStaticMarkup(<RouteDestinationExplanation explanation={null} />)).toBe('');
    expect(renderToStaticMarkup(<RouteDestinationExplanation explanation={undefined} />)).toBe('');
  });

  it('explains which source listings resolved to a single destination', () => {
    const html = renderToStaticMarkup(<RouteDestinationExplanation explanation={explanation} />);
    expect(html).toContain('Why these sources resolve to these destinations');
    expect(html).toContain('Four source listings resolved to one destination.');
    expect(html).toContain('Greenhouse · acme · req 123');
    expect(html).toContain('Dice · d-1');
    expect(html).toContain('HiringCafe · h-1');
    expect(html).toContain('RemoteRocket · r-1');
    expect(html).toContain('Canonical ATS identity');
  });

  it('lists unmatched source listings separately and never counts them toward a destination', () => {
    const html = renderToStaticMarkup(<RouteDestinationExplanation explanation={explanation} />);
    expect(html).toContain('Unmatched source listings are not counted toward any destination');
    expect(html).toContain('Other · o-1');
    expect(html).toContain('could not be matched to a saved route');
  });

  it('states that preparing does not submit to an employer', () => {
    const html = renderToStaticMarkup(<RouteDestinationExplanation explanation={explanation} />);
    expect(html).toContain('does not submit it to an employer');
  });

  it('lists every shared source listing under each destination sharing its match key', () => {
    const sharedKeyExplanation: RouteExplanationData = {
      ...explanation,
      destination_count: 2,
      source_listing_count: 2,
      unmatched_source_listing_count: 0,
      explanation: 'Two source listings resolved to two destinations.',
      destinations: [
        {
          destination_key: 'dest-a',
          destination: {label: 'Greenhouse · acme · 123'},
          source_listing_count: 2,
          source_posting_ids: ['p-dice', 'p-hiring'],
          resolution_basis: 'verified ATS identity',
        },
        {
          destination_key: 'dest-b',
          destination: {label: 'Greenhouse · beta · 123'},
          source_listing_count: 2,
          source_posting_ids: ['p-dice', 'p-hiring'],
          resolution_basis: 'verified ATS identity',
        },
      ],
      source_listings: [
        {
          posting_id: 'p-dice',
          source: 'Dice',
          source_job_id: 'd-1',
          destination_key: null,
          destination_keys: ['dest-a', 'dest-b'],
          reason: 'MATCHED_SAVED_ROUTE_URL',
        },
        {
          posting_id: 'p-hiring',
          source: 'HiringCafe',
          source_job_id: 'h-1',
          destination_key: null,
          destination_keys: ['dest-a', 'dest-b'],
          reason: 'MATCHED_SAVED_ROUTE_URL',
        },
      ],
    };
    const html = renderToStaticMarkup(
      <RouteDestinationExplanation explanation={sharedKeyExplanation} />,
    );
    expect(html).toContain('Greenhouse · acme · 123');
    expect(html).toContain('Greenhouse · beta · 123');
    expect(html.match(/Dice · d-1/g)).toHaveLength(2);
    expect(html.match(/HiringCafe · h-1/g)).toHaveLength(2);
    expect(html).not.toContain('Unmatched source listings');
  });

  it('uses the application heading and makes no primary claim for an unknown saved route', () => {
    const html = renderToStaticMarkup(
      <RouteDestinationExplanation
        variant="application"
        explanation={{...explanation, explanation_scope: 'PERSISTED_APPLICATION_ROUTE_CHOICES', selected_route_known: false}}
      />,
    );
    expect(html).toContain('Why these sources resulted in this application');
    expect(html).toContain('No primary destination claim is made');
  });

  it('escapes source-provided text instead of injecting markup', () => {
    const html = renderToStaticMarkup(
      <RouteDestinationExplanation
        explanation={{
          ...explanation,
          destinations: [],
          source_listings: [{posting_id: 'x', source: '<img src=x onerror=alert(1)>', destination_key: null}],
        }}
      />,
    );
    expect(html).not.toContain('<img');
    expect(html).toContain('&lt;img');
  });
});
