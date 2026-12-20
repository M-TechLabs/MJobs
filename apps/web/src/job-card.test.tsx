import React from 'react';
import { JSDOM } from 'jsdom';
import { renderToStaticMarkup } from 'react-dom/server';
import { getByRole } from '@testing-library/dom';
import { describe, expect, it } from 'vitest';
import { JobCard, matchGradeLevel } from './job-card';

const exampleJob = {
  id: 'job-1',
  title: 'Platform Engineer',
  company: 'Acme Systems',
  location: 'Chicago, IL',
  remote_type: 'REMOTE_US',
  salary_min: 120000,
  salary_max: 150000,
  salary_currency: 'USD',
  salary_period: 'YEAR',
  salary_source: 'SOURCE_PROVIDED',
  match_score: 91,
  posting_count: 3,
  posting_sources: ['Greenhouse', 'Lever', 'Company Site'],
  attributes: {reported_posted_at: '2026-12-06T06:00:00Z'},
  routes: [
    {provider: 'greenhouse', authority: 'VERIFIED_ATS', adapter_knowledge: {
      provider: 'greenhouse', adapter_status: 'REVIEW_REQUIRED', external_submission_enabled: false,
    }},
    {provider: 'employer', authority: 'VERIFIED_EMPLOYER', adapter_knowledge: {
      provider: 'employer', adapter_status: 'REVIEW_REQUIRED', external_submission_enabled: false,
    }},
  ],
};

describe('Jobs ledger row (JobCard)', () => {
  it('shows concise ledger columns, one grade meter + score, and only evidence-backed chips', () => {
    const html = renderToStaticMarkup(<JobCard
      job={exampleJob}
      applicationStatus="APPLIED"
      now={new Date('2026-12-06T12:00:00Z')}
      provenance={{postingSources: exampleJob.posting_sources, routeProvider: 'greenhouse'}}
      onActivate={() => undefined}
    />);
    const document = new JSDOM(html).window.document;
    const button = getByRole(document.body, 'button', {name: 'Acme Systems Platform Engineer'});

    expect(button.textContent).toContain('Chicago, IL');
    expect(button.textContent).toContain('Remote (US)');
    expect(button.textContent).toContain('USD 120,000–150,000 per year');
    expect(button.textContent).toContain('Posted 6h ago');
    expect(button.textContent).toContain('91% · Excellent');
    // Match score appears exactly once (no duplicate score/pill noise).
    expect(button.textContent?.match(/91%/g)).toHaveLength(1);
    expect(button.textContent).not.toContain('EXCELLENT MATCH');
    expect(button.querySelector('[aria-label="Grade level 3 of 3"]')?.querySelectorAll('.is-filled')).toHaveLength(3);
    expect(button.textContent).toContain('3 sources');
    expect(button.textContent).toContain('Greenhouse (verified)');
    expect(button.textContent).toContain('Applied (reported)');
    expect(button.textContent).toContain('New');
    expect(button.textContent).toContain('Direct employer');
    expect(button.textContent).toContain('Review required');
    expect(button.textContent).toContain('DISCOVERY SOURCE');
    expect(button.textContent).toContain('APPLICATION PROVIDER');
    expect(button.textContent).not.toContain('AUTO-APPLY');

    const describedBy = button.getAttribute('aria-describedby');
    expect(describedBy).toBeTruthy();
    expect(describedBy?.split(/\s+/).filter(id => !document.getElementById(id))).toEqual([]);
    expect(button.querySelector('div,p,h1,h2,h3,h4,h5,h6')).toBeNull();
  });

  it('keeps missing posting, salary, route, and score data explicitly unknown', () => {
    const html = renderToStaticMarkup(<JobCard
      job={{...exampleJob, salary_min: null, salary_max: null, salary_source: null,
        match_score: null, posting_sources: [], attributes: {reported_posted_at: null}, routes: []}}
      applicationStatus={null}
      now={new Date('2026-12-06T12:00:00Z')}
      onActivate={() => undefined}
    />);
    const button = new JSDOM(html).window.document.querySelector('button');

    expect(button?.textContent).toContain('Not reported');
    expect(button?.textContent).toContain('Posted Unknown');
    expect(button?.textContent).toContain('Unscored');
    expect(button?.querySelector('[aria-label="Grade level 0 of 3"]')?.querySelectorAll('.is-filled')).toHaveLength(0);
    expect(button?.textContent).toContain('0 sources');
    expect(button?.textContent).not.toContain('Direct employer');
    expect(button?.textContent).not.toContain('Review required');
    expect(button?.textContent).not.toContain('New');
  });

  it('marks selected rows with aria-current and a check marker gutter', () => {
    const html = renderToStaticMarkup(<JobCard
      job={exampleJob}
      selected
      now={new Date('2026-12-06T12:00:00Z')}
      onActivate={() => undefined}
    />);
    const button = new JSDOM(html).window.document.querySelector('button');
    expect(button?.getAttribute('aria-current')).toBe('true');
    expect(button?.className).toContain('selected');
    expect(button?.querySelector('.job-ledger-check svg')).toBeTruthy();
  });

  it('does not mark a posting new once its source-reported age exceeds 24 hours', () => {
    const html = renderToStaticMarkup(<JobCard
      job={{...exampleJob, attributes: {reported_posted_at: '2026-12-05T06:00:00Z'}}}
      now={new Date('2026-12-06T12:00:00Z')}
      onActivate={() => undefined}
    />);
    const button = new JSDOM(html).window.document.querySelector('button');

    expect(button?.textContent).toContain('Posted 1d ago');
    expect(button?.textContent).not.toContain('New');
  });

  it('counts distinct sources case-insensitively instead of counting repeated postings', () => {
    const html = renderToStaticMarkup(<JobCard
      job={{...exampleJob, posting_count: 9, posting_sources: ['Board A', 'board a', 'Partner Site']}}
      now={new Date('2026-12-06T12:00:00Z')}
      onActivate={() => undefined}
    />);
    const button = new JSDOM(html).window.document.querySelector('button');

    expect(button?.textContent).toContain('2 sources');
    expect(button?.textContent).not.toContain('9 sources');
  });

  it('maps match scores to the 3-step Career Ledger grade meter', () => {
    expect(matchGradeLevel(null)).toBe(0);
    expect(matchGradeLevel(25)).toBe(0);
    expect(matchGradeLevel(45)).toBe(1);
    expect(matchGradeLevel(72)).toBe(2);
    expect(matchGradeLevel(91)).toBe(3);
  });
});

describe('JobCard bulk selection composition', () => {
  it.each([false, true])('retains metadata and forwards selection with disabled=%s', disabled => {
    const html = renderToStaticMarkup(<JobCard
      job={exampleJob}
      applicationStatus="INTERVIEW"
      onActivate={() => undefined}
      bulkSelection={{id: exampleJob.id, selected: true, disabled, onChange: () => undefined}}
    />);
    const document = new JSDOM(html).window.document;
    const checkbox = getByRole(document.body, 'checkbox', {
      name: 'Select Acme Systems Platform Engineer for bulk actions',
    }) as HTMLInputElement;
    const card = getByRole(document.body, 'button');
    expect(checkbox.checked).toBe(true);
    expect(checkbox.disabled).toBe(disabled);
    expect(card.contains(checkbox)).toBe(false);
    expect(card.textContent).toContain('Interview (reported)');
    expect(card.textContent).toContain('3 sources');
  });
});
