// @vitest-environment jsdom
import React, { act } from 'react';
import type { Root } from 'react-dom/client';
import { createRoot } from 'react-dom/client';
import { fireEvent, getByRole } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { JobDecisionBrief, type JobDecisionBriefData } from './job-decision-brief';

const brief: JobDecisionBriefData = {
  schema_version: 2,
  scope: {
    job_id: 'job-1',
    profile_id: 'profile-1',
    profile_version: 'p'.repeat(64),
    source_version: 's'.repeat(64),
  },
  title: 'Systems Engineer',
  responsibilities: [
    {
      text: 'Maintain production systems.',
      evidence_ref: '/description_revision/description',
      attribution: 'SOURCE_FACT',
    },
  ],
  requirements: [
    {
      text: 'Python',
      evidence_ref: '/canonical_job/attributes/required_skills/0',
      attribution: 'SOURCE_FACT',
      strength: 'REQUIRED',
      strength_attribution: 'STRUCTURED_FIELD',
    },
  ],
  risks: [
    {
      text: 'Must already be authorized to work.',
      evidence_ref: '/description_revision/description',
      attribution: 'SOURCE_FACT',
    },
  ],
  compensation: {
    state: 'KNOWN',
    minimum: 90000,
    maximum: 110000,
    currency: 'USD',
    period: 'YEAR',
  },
  match_rationale: {
    state: 'READY',
    factors: [
      {
        dimension: 'skills',
        state: 'POSITIVE_MATCH_INFERENCE',
        inference: 'Python matches an approved fact.',
        profile_fact_ref: 'career_facts:python',
        attribution: 'INFERENCE_FROM_APPROVED_PROFILE_FACT',
      },
    ],
  },
  unknowns: ['RISKS_MISSING'],
};

let container: HTMLDivElement;
let root: Root;
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
});
afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
});

describe('job decision brief', () => {
  it('reads the selected profile/job and distinguishes source evidence from inference', async () => {
    const load = vi.fn().mockResolvedValue(brief);
    await act(async () =>
      root.render(<JobDecisionBrief profileId="profile / 1" jobId="job #1" load={load} />),
    );

    expect(load).toHaveBeenCalledWith('/profiles/profile%20%2F%201/jobs/job%20%231/decision-brief');
    expect(getByRole(container, 'region', { name: 'Job decision brief' })).toBeTruthy();
    expect(container.textContent).toContain('Maintain production systems.');
    expect(container.textContent).toContain('Source: /description_revision/description');
    expect(container.textContent).toContain('90,000–110,000 USD per year');
    expect(container.textContent).toContain('Python matches an approved fact.');
    expect(container.textContent).toContain('career_facts:python');
    expect(container.textContent).toContain('risks missing');
    expect(container.textContent).toContain('Source version ssssssssssss');
  });

  it('keeps absent compensation and unavailable evidence explicit', async () => {
    const load = vi.fn().mockResolvedValue({
      ...brief,
      responsibilities: [],
      requirements: [],
      risks: [],
      unknowns: [],
      compensation: { state: 'UNKNOWN' },
      match_rationale: { state: 'UNKNOWN', factors: [] },
    });
    await act(async () =>
      root.render(<JobDecisionBrief profileId="profile-1" jobId="job-1" load={load} />),
    );

    expect(container.textContent).toContain('Compensation is not stated in the saved sources.');
    expect(container.textContent).toContain('No responsibilities could be verified');
    expect(container.textContent).toContain('Match rationale is unknown');
  });

  it('shows a safe retry message without exposing the API error', async () => {
    const load = vi
      .fn()
      .mockRejectedValueOnce(new Error('private response payload'))
      .mockResolvedValueOnce(brief);
    await act(async () =>
      root.render(<JobDecisionBrief profileId="profile-1" jobId="job-1" load={load} />),
    );
    expect(getByRole(container, 'alert').textContent).toContain('could not be loaded');
    expect(container.textContent).not.toContain('private response payload');
    await act(async () => fireEvent.click(getByRole(container, 'button', { name: 'Try again' })));
    expect(container.textContent).toContain('Maintain production systems.');
    expect(load).toHaveBeenCalledTimes(2);
  });

  it('shows the grounded summary, fit and gaps with their job and profile evidence', async () => {
    const load = vi.fn().mockResolvedValue({
      ...brief,
      schema_version: 3,
      summary: {
        method: 'DETERMINISTIC_EXTRACTIVE',
        state: 'READY',
        highlights: [
          {
            section: 'RESPONSIBILITIES',
            text: 'Maintain production systems.',
            evidence_ref: '/description_revision/description',
            attribution: 'SOURCE_FACT',
          },
        ],
      },
      decision_support: {
        state: 'ASSESSED',
        limitations: [],
        fit: [
          {
            skill: 'Python',
            strength: 'REQUIRED',
            job_evidence_ref: '/canonical_job/attributes/required_skills/0',
            status: 'EVIDENCED_IN_APPROVED_PROFILE',
            profile_evidence_refs: ['career_facts:python'],
            decision_effect: 'SUPPORTS_PURSUE',
          },
        ],
        gaps: [
          {
            skill: 'Terraform',
            strength: 'PREFERRED',
            job_evidence_ref: '/canonical_job/attributes/preferred_skills/0',
            status: 'NOT_EVIDENCED_IN_APPROVED_PROFILE',
            profile_evidence_refs: [],
            decision_effect: 'NEUTRAL',
          },
        ],
        unassessed_requirements: [],
        risks: [],
        next_actions: [
          {
            code: 'CHECK_UNEVIDENCED_SKILLS',
            action: 'Check these skills against your records; add a profile fact only if it is true.',
            evidence_refs: ['/canonical_job/attributes/preferred_skills/0'],
          },
        ],
      },
    });
    await act(async () =>
      root.render(<JobDecisionBrief profileId="profile-1" jobId="job-1" load={load} />),
    );

    expect(getByRole(container, 'region', { name: 'Description summary' }).textContent).toContain(
      'Source: /description_revision/description',
    );
    const fit = getByRole(container, 'region', { name: 'Fit and gaps' }).textContent ?? '';
    expect(fit).toContain('Python');
    expect(fit).toContain('Job source: /canonical_job/attributes/required_skills/0');
    expect(fit).toContain('Terraform');
    expect(fit).toContain('Check these skills against your records');
  });

  it('cites profile evidence, separates conflicting facts, and labels section inference', async () => {
    const load = vi.fn().mockResolvedValue({
      ...brief,
      schema_version: 3,
      summary: {
        method: 'DETERMINISTIC_EXTRACTIVE',
        state: 'READY',
        highlights: [
          {
            section: 'RISKS',
            text: 'Must already be authorized to work.',
            evidence_ref: '/description_revision/description',
            attribution: 'SOURCE_FACT',
            section_attribution: 'INFERENCE',
          },
        ],
      },
      decision_support: {
        state: 'ASSESSED',
        fit: [
          {
            skill: 'Python',
            strength: 'REQUIRED',
            job_evidence_ref: '/canonical_job/attributes/required_skills/0',
            status: 'EVIDENCED_IN_APPROVED_PROFILE',
            profile_evidence_refs: ['career_facts:python'],
            decision_effect: 'SUPPORTS_PURSUE',
          },
        ],
        gaps: [
          {
            skill: 'Go',
            strength: 'REQUIRED',
            job_evidence_ref: '/canonical_job/attributes/required_skills/1',
            status: 'CONFLICTING_PROFILE_EVIDENCE',
            profile_evidence_refs: ['career_facts:go-a', 'career_facts:go-b'],
            decision_effect: 'NEEDS_REVIEW',
          },
          {
            skill: 'Terraform',
            strength: 'PREFERRED',
            job_evidence_ref: '/canonical_job/attributes/preferred_skills/0',
            status: 'NOT_EVIDENCED_IN_APPROVED_PROFILE',
            profile_evidence_refs: [],
            decision_effect: 'NEUTRAL',
          },
        ],
        next_actions: [],
      },
    });
    await act(async () =>
      root.render(<JobDecisionBrief profileId="profile-1" jobId="job-1" load={load} />),
    );

    const support = getByRole(container, 'region', { name: 'Fit and gaps' }).textContent ?? '';
    expect(support).toContain('Profile evidence: career_facts:python');
    const conflictIndex = support.indexOf('Conflicting approved profile facts');
    const notEvidencedIndex = support.indexOf('Not evidenced in approved profile facts');
    expect(conflictIndex).toBeGreaterThan(-1);
    expect(notEvidencedIndex).toBeGreaterThan(-1);
    const notEvidencedBlock = support.slice(notEvidencedIndex, conflictIndex);
    const conflictBlock = support.slice(conflictIndex);
    expect(conflictBlock).toContain('Go');
    expect(conflictBlock).toContain('Profile evidence: career_facts:go-a, career_facts:go-b');
    expect(conflictBlock).not.toContain('Terraform');
    expect(notEvidencedBlock).toContain('Terraform');
    expect(notEvidencedBlock).not.toContain('Go');
    const summary = getByRole(container, 'region', { name: 'Description summary' }).textContent ?? '';
    expect(summary).toContain('section label is an inference');
  });
});
