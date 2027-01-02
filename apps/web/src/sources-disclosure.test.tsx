import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { CompanySources } from './company-sources';
import { SourceHealthDashboard } from './source-health-dashboard';
import { SourceCandidateReviewPanel } from './source-candidate-review-panel';

const companySource = {
  id: 'source-1', company_id: 'acme', profile_id: 'profile-1',
  profile_company_associated: true, company_name: 'Harborlight Example',
  official_domain: null, career_url: 'https://harborlight-synthetic.example/careers',
  provider: 'rss', tenant: 'harborlight', collection_strategy: 'RSS',
  confidence: 0.82, priority: 'USER_PINNED', enabled: true,
  origin: 'USER_WATCHED', discovered_automatically: true,
  status: 'COMPANY_SOURCE_REVIEW_REQUIRED', jobs_found: 2, relevant_jobs: 1,
  applications: 0, last_checked: null, next_check: null,
  provenance: {events: [], tenant_evidence: [], source_linked_history_available: false},
};

describe('Sources presentation disclosure', () => {
  it('keeps company source status, safety rules, and browse actions visible while details collapse', () => {
    const html = renderToStaticMarkup(<CompanySources
      rows={[companySource]}
      busy={false}
      profileSelected
      selectedProfileId="profile-1"
      onSet={async () => {}}
    />);
    expect(html).toContain('status-chip status-chip-stale');
    expect(html).toContain('Review required');
    expect(html).toContain('1 need review');
    expect(html).toContain('1 enrolled');
    expect(html).toContain('External application submission remains OFF.');
    expect(html).toContain('company-source-summary');
    expect(html).toContain('Unpin Harborlight Example source');
    expect(html).toContain('Disable Harborlight Example source');
    expect(html).toContain('Unwatch Harborlight Example source');
    expect(html).toMatch(/<details class="company-disclosure company-source-facts-disclosure">/);
    expect(html).toContain('<summary>Source details and fields</summary>');
    expect(html).toContain('<dt>Source Priority</dt>');
    expect(html).toMatch(/<details class="company-disclosure company-advisor-disclosure">/);
    expect(html).toContain('<summary>Company advisor report and date filters</summary>');
    expect(html.indexOf('Source details and fields')).toBeLessThan(html.indexOf('View Evidence'));
  });

  it('keeps health status counts and pagination visible while health tables open on demand', () => {
    const html = renderToStaticMarkup(<SourceHealthDashboard
      globalSources={[{
        id: 'global-1', name: 'Public Feed', provider: 'arbeitnow', strategy: 'PUBLIC_JSON',
        enabled: true, health_status: 'HEALTHY', last_success: null, jobs_seen: 4,
      }]}
      companySources={[{
        id: 'company-1', company_name: 'Harborlight Example', provider: 'rss',
        ats_provider: null, collection_strategy: 'RSS', enabled: true,
        status: 'COMPANY_SOURCE_REVIEW_REQUIRED', jobs_found: 2, relevant_jobs: 1,
        priority: 'USER_PINNED', profile_id: 'profile-1', last_checked: null,
        last_success: null, next_check: null,
      }]}
      companyPagination={{
        totalCount: 3, pageNumber: 1, hasMore: true, loading: false,
        onNextPage: vi.fn(),
      }}
    />);
    expect(html).toContain('sources-health-summary');
    expect(html).toContain('1 active');
    expect(html).toContain('1 review required');
    expect(html).toContain('Company source tables show Page 1 (1 of 3 total enrolled).');
    expect(html).toContain('Source health tables and measured evidence');
    expect(html).toMatch(/<details class="sources-disclosure sources-health-details">/);
    expect(html).toMatch(/sources-health-details[\s\S]*?<table aria-label="Global Sources health table">/);
    expect(html).toMatch(/sources-health-details[\s\S]*?<table aria-label="Company health dashboard table">/);
    expect(html).toContain('role="region" aria-label="Source health company pagination"');
    expect(html.indexOf('Source health company pagination')).toBeGreaterThan(html.indexOf('Source health tables and measured evidence'));
    expect(html).toContain('Unmeasured fields are not zero');
  });

  it('keeps candidate browse visible and puts secondary filters behind a native disclosure', () => {
    const html = renderToStaticMarkup(<SourceCandidateReviewPanel
      profileId="profile-1"
      client={{list: vi.fn().mockResolvedValue([]), review: vi.fn()}}
    />);
    expect(html).toMatch(/<details class="sources-disclosure source-candidate-filters-disclosure">/);
    expect(html).toContain('<summary class="sources-disclosure-summary">');
    expect(html).toContain('Filter source candidates');
    expect(html).toContain('Showing 0 of 0');
    expect(html).toContain('aria-label="Filter by review state"');
    expect(html).toContain('aria-label="Filter by source name or domain"');
    expect(html).toContain('Sorted by review priority, then source domain');
    expect(html).toContain('Source candidate review queue');
    expect(html.indexOf('Source candidate review queue')).toBeGreaterThan(html.indexOf('Filter source candidates'));
  });

  it('keeps Sources disclosure CSS token-based', () => {
    const css = readFileSync(fileURLToPath(new URL('./sources-disclosure.css', import.meta.url)), 'utf8');
    expect(css).not.toMatch(/#[0-9a-fA-F]{3,8}\b/);
    expect(css).not.toContain('!important');
    expect(css).not.toMatch(/[\s:]-(?:clamp|min|max|var)\(/);
    expect(css).not.toMatch(/border-left\s*:/);
    expect(css).toContain('var(--color-border)');
    expect(css).toContain('prefers-reduced-motion');
  });
});
