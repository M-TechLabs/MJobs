import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { ApplicationAdapterKnowledgePanel } from './application-adapter-knowledge';

describe('application adapter knowledge', () => {
  it('distinguishes company-level knowledge from a verified application route', () => {
    const html = renderToStaticMarkup(<ApplicationAdapterKnowledgePanel knowledge={{
      provider: 'greenhouse', tenant_identifier: 'acme', basis: 'COMPANY_DISCOVERY',
      adapter_status: 'UNSUPPORTED', adapter_key: null, external_submission_enabled: false,
    }} />);

    expect(html).toContain('Greenhouse');
    expect(html).toContain('acme');
    expect(html).toContain('Company discovery');
    expect(html).toContain('current application URL has not been verified');
    expect(html).toContain('No supported MJobs application adapter is available');
    expect(html).toContain('External application submission remains OFF');
  });

  it('identifies an exact discovered mock route as fixture-only', () => {
    const html = renderToStaticMarkup(<ApplicationAdapterKnowledgePanel knowledge={{
      provider: 'mock-ats', tenant_identifier: 'fixture', basis: 'ROUTE_AND_DISCOVERY',
      adapter_status: 'FIXTURE_ONLY', adapter_key: 'mock-ats',
      external_submission_enabled: false,
    }} />);

    expect(html).toContain('Selected route matches saved ATS discovery evidence');
    expect(html).toContain('Fictional local mock adapter');
    expect(html).toContain('fixture only');
    expect(html).toContain('contact an employer');
  });

  it('names the registered review-first adapter without implying submission', () => {
    const html = renderToStaticMarkup(<ApplicationAdapterKnowledgePanel knowledge={{
      provider: 'greenhouse', tenant_identifier: 'acme', basis: 'ROUTE_AND_DISCOVERY',
      adapter_status: 'REVIEW_REQUIRED', adapter_key: 'greenhouse',
      adapter_capabilities: {
        route_normalization: true, form_metadata_extraction: true,
        submission: false, live_form_interaction: false, document_upload: false,
      },
      external_submission_enabled: false,
    }} />);

    expect(html).toContain('Greenhouse application adapter is available for review-first checks only');
    expect(html).toContain('human review is required');
    expect(html).toContain('External application submission remains OFF');
    expect(html).not.toContain('No supported MJobs application adapter');
    expect(html).not.toContain('did not choose a provider or adapter');
  });

  it('surfaces a recognized adapter that cannot list saved-page fields as manual', () => {
    const html = renderToStaticMarkup(<ApplicationAdapterKnowledgePanel knowledge={{
      provider: 'bamboohr', tenant_identifier: 'acme', basis: 'ROUTE',
      adapter_status: 'REVIEW_REQUIRED', adapter_key: 'bamboohr',
      saved_page_field_review: false, external_submission_enabled: false,
    }} />);

    expect(html).toContain('cannot list its form fields from a saved page');
    expect(html).toContain('Complete the form manually');
    expect(html).not.toContain('available for review-first checks');
  });

  it('does not choose among ambiguous ATS discovery candidates', () => {
    const html = renderToStaticMarkup(<ApplicationAdapterKnowledgePanel knowledge={{
      provider: null, tenant_identifier: null, basis: 'AMBIGUOUS',
      adapter_status: 'REVIEW_REQUIRED', adapter_key: null,
      external_submission_enabled: false,
    }} />);

    expect(html).toContain('More than one ATS identity is available');
    expect(html).toContain('MJobs did not choose a provider or adapter');
    expect(html).toContain('needs review');
  });

  it('shows missing knowledge as unknown without implying adapter support', () => {
    const html = renderToStaticMarkup(<ApplicationAdapterKnowledgePanel />);

    expect(html).toContain('UNKNOWN');
    expect(html).toContain('No supported application adapter is confirmed');
    expect(html).toContain('External application submission remains OFF');
  });
});
