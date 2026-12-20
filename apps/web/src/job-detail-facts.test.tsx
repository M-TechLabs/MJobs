import React from 'react';
import { JSDOM } from 'jsdom';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { JobDetailFacts, type JobDetailFactsData } from './job-detail-facts';

describe('job detail requirements and restrictions', () => {
  it('shows detected skills once in a section landmark without duplicating them in structured requirements', () => {
    const job: JobDetailFactsData = {
      skills: ['Python', 'PostgreSQL'],
      remote_type: 'REMOTE',
      attributes: {
        required_skills: ['Python'], preferred_skills: ['PostgreSQL'], nice_to_have_skills: [],
        experience_requirements: { requirements: [{ raw: '5+ years of backend experience',
          requirement_strength: 'REQUIRED', minimum_years: 5, maximum_years: null, preferred_years: null }] },
        education_requirement: 'BACHELORS_REQUIRED',
        education_requirement_raw: "Bachelor's degree required",
        certifications: [{ id: 'aws', name: 'AWS Certification', strength: 'PREFERRED' }],
        clearance: { level: 'NONE_STATED', raw: null, clause: null },
        work_authorization: { flags: ['NO_SPONSORSHIP'],
          statements: [{ flag: 'NO_SPONSORSHIP', raw: 'No visa sponsorship is available', clause: 'No visa sponsorship is available.' }] },
        remote_regions: ['US', 'CA'],
      },
    };

    const html = renderToStaticMarkup(<JobDetailFacts job={job}/>);
    const doc = new JSDOM(html).window.document;
    const text = doc.body.textContent || '';

    expect(doc.querySelector('section[aria-label="Job skills"]')).toBeTruthy();
    expect(doc.querySelector('section[aria-label="Job requirements"]')).toBeTruthy();
    expect(html).not.toContain('class="panel"');
    expect(text).toContain('Python — Required');
    expect(text.match(/Python — Required/g)).toHaveLength(1);
    expect(text).toContain('PostgreSQL — Preferred');
    expect(text.match(/PostgreSQL — Preferred/g)).toHaveLength(1);
    expect(text).toContain('5+ years of backend experience');
    expect(text).toContain("Bachelor's degree required");
    expect(text).toContain('AWS Certification — Preferred');
    expect(text).toContain('No visa sponsorship is available');
    expect(doc.querySelector('section[aria-label="Remote restrictions"]')).toBeTruthy();
    expect(text).toContain('US, CA');
  });

  it('does not claim no structured requirements exist when structured skill strengths are deduped', () => {
    const html = renderToStaticMarkup(<JobDetailFacts job={{
      skills: ['Python'],
      remote_type: 'REMOTE',
      attributes: { required_skills: ['Python'] },
    }}/>);
    const text = new JSDOM(html).window.document.body.textContent || '';

    expect(text).toContain('Python — Required');
    expect(text.match(/Python — Required/g)).toHaveLength(1);
    expect(text).not.toContain('No structured requirements were extracted from the saved job data.');
  });

  it('reports missing parsed restrictions as unknown rather than claiming none exist', () => {
    const html = renderToStaticMarkup(<JobDetailFacts job={{ skills: ['Go'], remote_type: 'REMOTE', attributes: {} }}/>);

    expect(html).toContain('Requirement strength not recorded');
    expect(html).toContain('No structured requirements were extracted from the saved job data.');
    expect(html).toContain('Remote work regions are not specified in the saved job data.');
  });

  it('shows known work authorization flags when parsed statements are unavailable', () => {
    const html = renderToStaticMarkup(<JobDetailFacts job={{
      attributes: { work_authorization: { flags: ['NO_SPONSORSHIP'], statements: [] } },
    }}/>);

    expect(html).toContain('Visa sponsorship not available');
    expect(html).not.toContain('No structured requirements were extracted from the saved job data.');
  });
});
