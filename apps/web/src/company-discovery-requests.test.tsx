import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { CompanyDiscoveryRequests, discoveryRequestReadbackIsCurrent, identityConfirmationMatches, type DiscoveryRequest, type IdentityConfirmationDraft } from './company-discovery-requests';

const row: DiscoveryRequest = {id:'request-1', revision:2, company_name:'Example Systems', job_title:'Python Engineer',
  reasons:['PREVIOUSLY_UNSEEN_COMPANY','HIGH_MATCH_JOB'], highest_match_score:91, status:'NEEDS_ORIGIN_REVIEW',
  reason:null, selected_website:null, authorization:null, operation_id:null, last_seen_at:'2026-10-03T12:00:00Z'};

describe('company discovery requests', () => {
  it('renders plain reasons, review safety copy, and the required website form', () => {
    const html = renderToStaticMarkup(<CompanyDiscoveryRequests rows={[row]} busy={false} onReview={vi.fn()} onDismiss={vi.fn()} />);
    expect(html).toContain('Company discovery requests');
    expect(html).toContain('Company not seen before');
    expect(html).toContain('Strong job match');
    expect(html).toContain('Website to review (HTTPS)');
    expect(html).toContain('<form>');
    expect(html).toContain('type="url" required="" pattern="https://.*"');
    expect(html).toContain('type="submit"');
    expect(html).toContain('Review website and discover');
    expect(html).toContain('Dismiss request');
    expect(html).toContain('Reviewing a site does not verify employer ownership');
    expect(html).not.toContain('PREVIOUSLY_UNSEEN_COMPANY');
  });

  it('ranks high matches first with stable ties and says origin review is still required', () => {
    const highB = {...row, id:'high-b', company_name:'High B Systems', last_seen_at:'2026-12-12T10:00:00Z'};
    const highA = {...row, id:'high-a', company_name:'High A Systems', last_seen_at:'2026-12-12T10:00:00Z'};
    const newerNormal = {...row, id:'normal-new', company_name:'Normal New Systems',
      reasons:['PREVIOUSLY_UNSEEN_COMPANY'], last_seen_at:'2026-12-12T11:00:00Z'};
    const html = renderToStaticMarkup(<CompanyDiscoveryRequests rows={[highB, newerNormal, highA]} busy={false} onReview={vi.fn()} onDismiss={vi.fn()} />);
    expect(html.indexOf('High A Systems')).toBeLessThan(html.indexOf('High B Systems'));
    expect(html.indexOf('High B Systems')).toBeLessThan(html.indexOf('Normal New Systems'));
    expect(html).toContain('High priority · website review required before discovery can run.');
    expect(html).toContain('Needs website review');
    expect(html).toContain('A website must be reviewed before discovery can continue.');
  });

  it('rejects a readback after a profile switch or a newer request', () => {
    expect(discoveryRequestReadbackIsCurrent('fixture', 'fixture', 4, 4)).toBe(true);
    expect(discoveryRequestReadbackIsCurrent('fixture', 'other-profile', 4, 4)).toBe(false);
    expect(discoveryRequestReadbackIsCurrent('fixture', 'fixture', 4, 5)).toBe(false);
    expect(discoveryRequestReadbackIsCurrent(null, null, 4, 4)).toBe(false);
  });

  it('leaves company identity confirmation unchecked and explains its limited meaning', () => {
    const html = renderToStaticMarkup(<CompanyDiscoveryRequests rows={[row]} busy={false} onReview={vi.fn()} onDismiss={vi.fn()} />);
    expect(html).toContain('I confirm this website belongs to Example Systems');
    expect(html).toContain('exact website above');
    expect(html).toContain('exact company name shown');
    expect(html).toContain('user-confirmed identity');
    expect(html).toContain('independent verification');
    expect(html).toContain('No application will be submitted');
    expect(html).not.toContain('type="checkbox" checked');
  });

  it('accepts identity confirmation only for the same request, revision, and exact website', () => {
    const draft: IdentityConfirmationDraft = {
      requestId: 'request-1', revision: 2, sourceWebsite: '', website: 'https://employer.example',
      companyName: 'Example Systems', confirmed: true,
    };
    expect(identityConfirmationMatches(row, 'https://employer.example', draft)).toBe(true);
    expect(identityConfirmationMatches(row, 'https://other.example', draft)).toBe(false);
    expect(identityConfirmationMatches({...row, revision: 3}, 'https://employer.example', draft)).toBe(false);
    expect(identityConfirmationMatches({...row, id: 'request-2'}, 'https://employer.example', draft)).toBe(false);
    expect(identityConfirmationMatches({...row, selected_website: 'https://approved.example'}, 'https://employer.example', draft)).toBe(false);
    expect(identityConfirmationMatches({...row, company_name: 'Renamed Employer'}, 'https://employer.example', draft)).toBe(false);
    expect(identityConfirmationMatches(row, 'https://employer.example', undefined)).toBe(false);
  });
  it('retains a selected website value and makes completed rows non-actionable', () => {
    const failed = renderToStaticMarkup(<CompanyDiscoveryRequests rows={[{...row, status:'FAILED', selected_website:'https://employer.example'}]} busy={false} onReview={vi.fn()} onDismiss={vi.fn()} />);
    expect(failed).toContain('value="https://employer.example"');
    expect(failed).toContain('Review website and discover');
    const completed = renderToStaticMarkup(<CompanyDiscoveryRequests rows={[{...row, status:'COMPLETED', selected_website:'https://employer.example'}]} busy={false} onReview={vi.fn()} onDismiss={vi.fn()} />);
    expect(completed).not.toContain('Review website and discover');
    expect(completed).toContain('needs no further action');
  });

  it('explains an unknown request without inventing a verification state', () => {
    const html = renderToStaticMarkup(<CompanyDiscoveryRequests rows={[{...row, status:'UNEXPECTED', reasons:[], reason:null}]} busy={true} onReview={vi.fn()} onDismiss={vi.fn()} />);
    expect(html).toContain('Status unavailable');
    expect(html).toContain('No reason recorded');
    expect(html).not.toContain('Verified');
  });

  it('renders Highest observed match in the canonical MJ-REQ-112 format instead of a bare percentage', () => {
    const html = renderToStaticMarkup(<CompanyDiscoveryRequests rows={[row]} busy={false} onReview={vi.fn()} onDismiss={vi.fn()} />);
    expect(html).toContain('<strong>Highest observed match:</strong> 91/100 — Excellent Match');
    expect(html).not.toContain('91%');

    const zeroHtml = renderToStaticMarkup(<CompanyDiscoveryRequests rows={[{...row, highest_match_score: 0}]} busy={false} onReview={vi.fn()} onDismiss={vi.fn()} />);
    expect(zeroHtml).toContain('<strong>Highest observed match:</strong> 0/100 — Poor Match');
  });

  it('renders Unscored with an honest reason when highest_match_score is null or invalid', () => {
    const nullHtml = renderToStaticMarkup(<CompanyDiscoveryRequests rows={[{...row, highest_match_score: null}]} busy={false} onReview={vi.fn()} onDismiss={vi.fn()} />);
    expect(nullHtml).toContain('<strong>Highest observed match:</strong> Unscored — no match score recorded for this request.');
    expect(nullHtml).not.toMatch(/\d(%|\/100)/);

    const invalidHtml = renderToStaticMarkup(<CompanyDiscoveryRequests rows={[{...row, highest_match_score: 150}]} busy={false} onReview={vi.fn()} onDismiss={vi.fn()} />);
    expect(invalidHtml).toContain('<strong>Highest observed match:</strong> Unscored — recorded match score is invalid.');
    expect(invalidHtml).not.toMatch(/150(%|\/100)/);
  });
});
