// @vitest-environment jsdom
import React, { act } from 'react';
import { JSDOM } from 'jsdom';
import { createRoot } from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import { fireEvent, getByRole } from '@testing-library/dom';
import { describe, expect, it, vi } from 'vitest';
import { JobCard, matchGradeLevel, moveJobsListFocus, type JobCardData } from './job-card';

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
  it('shows concise ledger columns, visible salary provenance, one grade meter + score, and evidence-backed chips', () => {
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
    expect(button.textContent).toContain('Source-reported (not verified)');
    const payEl = button.querySelector('.job-ledger-pay');
    expect(payEl?.textContent).toContain('Source-reported (not verified)');
    expect(button.textContent).toContain('Posted 6h ago');
    expect(button.textContent).toContain('91/100 — Excellent Match');
    expect(button.textContent?.match(/91\/100/g)).toHaveLength(1);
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

  it('exposes estimated and unspecified salary provenance inside the accessible description', () => {
    const estimatedHtml = renderToStaticMarkup(<JobCard
      job={{...exampleJob, salary_source: 'ESTIMATED'}}
      onActivate={() => undefined}
    />);
    const estimatedPay = new JSDOM(estimatedHtml).window.document.querySelector('.job-ledger-pay');
    expect(estimatedPay?.textContent).toContain('Estimated (not employer-confirmed)');

    const unknownProvHtml = renderToStaticMarkup(<JobCard
      job={{...exampleJob, salary_source: null}}
      onActivate={() => undefined}
    />);
    const unknownProvPay = new JSDOM(unknownProvHtml).window.document.querySelector('.job-ledger-pay');
    expect(unknownProvPay?.textContent).toContain('Provenance not specified');
  });

  it('keeps missing posting, salary, route, and score data explicitly unknown with Not scored meter', () => {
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
    expect(button?.querySelector('[aria-label="Not scored"]')?.querySelectorAll('.is-filled')).toHaveLength(0);
    expect(button?.querySelector('[aria-label="Grade level 0 of 3"]')).toBeNull();
    expect(button?.textContent).toContain('0 sources');
    expect(button?.textContent).not.toContain('Direct employer');
    expect(button?.textContent).not.toContain('Review required');
    expect(button?.textContent).not.toContain('New');
  });

  it('uses Grade level 0 of 3 for a low numeric score (distinct from unscored)', () => {
    const html = renderToStaticMarkup(<JobCard
      job={{...exampleJob, match_score: 25}}
      onActivate={() => undefined}
    />);
    const button = new JSDOM(html).window.document.querySelector('button');
    expect(button?.querySelector('[aria-label="Grade level 0 of 3"]')).toBeTruthy();
    expect(button?.querySelector('[aria-label="Not scored"]')).toBeNull();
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

describe('JobCard unscored reasons', () => {
  const unscoredCases: [string, Pick<JobCardData, 'match_score' | 'match_components'>][] = [
    ['No detected skills', {
      match_score: null,
      match_components: {
        skill_evidence_coverage: {covered_weight: 0, possible_weight: 0, percentage: null},
        detected: [],
      },
    }],
    ['Not matched yet — Refresh matches', {match_score: null, match_components: null}],
    ['Match data incomplete — Refresh matches', {match_score: null, match_components: {}}],
  ];
  it.each(unscoredCases)('shows %s visibly and in the accessible description, never a number', (reason, scoreData) => {
    const html = renderToStaticMarkup(<JobCard
      job={{...exampleJob, ...scoreData}}
      onActivate={() => undefined}
    />);
    const document = new JSDOM(html).window.document;
    const button = getByRole(document.body, 'button', {name: 'Acme Systems Platform Engineer'});
    const reasonEl = button.querySelector('.job-ledger-score-reason');

    expect(reasonEl?.textContent).toBe(reason);
    expect(button.textContent).toContain('Unscored');
    expect(button.textContent).not.toMatch(/\d(%|\/100)/);
    const descriptionIds = button.getAttribute('aria-describedby')?.split(/\s+/) ?? [];
    expect(descriptionIds.filter(id => !document.getElementById(id))).toEqual([]);
    const description = descriptionIds.map(id => document.getElementById(id)?.textContent ?? '').join(' ');
    expect(description).toContain(reason);
  });

  it('asks for a profile instead of Refresh matches when no profile is selected', () => {
    const html = renderToStaticMarkup(<JobCard
      job={{...exampleJob, match_score: null, match_components: null}}
      profileSelected={false}
      onActivate={() => undefined}
    />);
    const button = new JSDOM(html).window.document.querySelector('button');
    expect(button?.querySelector('.job-ledger-score-reason')?.textContent).toBe(
      'Select a profile to score');
  });

  it('does not add an unscored reason when a valid numeric score is present', () => {
    const html = renderToStaticMarkup(<JobCard
      job={exampleJob}
      onActivate={() => undefined}
    />);
    const button = new JSDOM(html).window.document.querySelector('button');
    expect(button?.querySelector('.job-ledger-score-reason')).toBeNull();
  });
});

describe('moveJobsListFocus listbox keyboard navigation', () => {
  it('moves focus across job rows with ArrowDown, ArrowUp, Home, End, clamps at boundaries, and selects via click', () => {
    const onActivate = vi.fn();
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    const jobs = [
      {...exampleJob, id: 'j1', title: 'Alpha Role'},
      {...exampleJob, id: 'j2', title: 'Beta Role'},
      {...exampleJob, id: 'j3', title: 'Gamma Role'},
    ];

    act(() => root.render(
      <div className="job-list" onKeyDown={moveJobsListFocus}>
        {jobs.map(job => (
          <JobCard key={job.id} job={job} onActivate={() => onActivate(job.id)}/>
        ))}
      </div>
    ));

    const buttons = Array.from(host.querySelectorAll<HTMLButtonElement>('.job-card'));
    expect(buttons).toHaveLength(3);

    buttons[0].focus();
    expect(document.activeElement).toBe(buttons[0]);

    // ArrowUp at top clamps to first row.
    fireEvent.keyDown(buttons[0], { key: 'ArrowUp' });
    expect(document.activeElement).toBe(buttons[0]);

    // ArrowDown moves 0 -> 1 -> 2.
    fireEvent.keyDown(buttons[0], { key: 'ArrowDown' });
    expect(document.activeElement).toBe(buttons[1]);
    fireEvent.keyDown(buttons[1], { key: 'ArrowDown' });
    expect(document.activeElement).toBe(buttons[2]);

    // ArrowDown at bottom clamps to last row.
    fireEvent.keyDown(buttons[2], { key: 'ArrowDown' });
    expect(document.activeElement).toBe(buttons[2]);

    // Home jumps to first row; End jumps to last row.
    fireEvent.keyDown(buttons[2], { key: 'Home' });
    expect(document.activeElement).toBe(buttons[0]);
    fireEvent.keyDown(buttons[0], { key: 'End' });
    expect(document.activeElement).toBe(buttons[2]);

    // Modifier keys are ignored.
    fireEvent.keyDown(buttons[2], { key: 'ArrowUp', ctrlKey: true });
    expect(document.activeElement).toBe(buttons[2]);
    fireEvent.keyDown(buttons[2], { key: 'Home', altKey: true });
    expect(document.activeElement).toBe(buttons[2]);
    fireEvent.keyDown(buttons[2], { key: 'ArrowUp', shiftKey: true });
    expect(document.activeElement).toBe(buttons[2]);
    fireEvent.keyDown(buttons[2], { key: 'ArrowUp', metaKey: true });
    expect(document.activeElement).toBe(buttons[2]);

    // ArrowUp moves 2 -> 1 and native activation triggers onActivate with that job id.
    fireEvent.keyDown(buttons[2], { key: 'ArrowUp' });
    expect(document.activeElement).toBe(buttons[1]);
    fireEvent.click(buttons[1]);
    expect(onActivate).toHaveBeenCalledWith('j2');

    act(() => root.unmount());
    host.remove();
  });

  it('does nothing when focus is not on a job row or when the list is empty', () => {
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);

    act(() => root.render(
      <div className="job-list" onKeyDown={moveJobsListFocus}>
        <input type="checkbox" aria-label="Outside row"/>
        <JobCard job={exampleJob} onActivate={() => undefined}/>
      </div>
    ));

    const checkbox = host.querySelector<HTMLInputElement>('input[type="checkbox"]')!;
    checkbox.focus();
    fireEvent.keyDown(checkbox, { key: 'ArrowDown' });
    expect(document.activeElement).toBe(checkbox);

    act(() => root.render(<div className="job-list" onKeyDown={moveJobsListFocus}/>));
    const list = host.querySelector<HTMLDivElement>('.job-list')!;
    expect(() => fireEvent.keyDown(list, { key: 'ArrowDown' })).not.toThrow();

    act(() => root.unmount());
    host.remove();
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
