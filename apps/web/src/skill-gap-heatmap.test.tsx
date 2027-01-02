import { readFileSync } from 'node:fs';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { LearningNoProfileState, SkillGapHeatmap, type SkillGapHeatmapData } from './skill-gap-heatmap';

const sample: SkillGapHeatmapData = {
  profile_version: 'a'.repeat(64),
  jobs_examined: 3,
  unknown_requirements_job_count: 1,
  skills: [
    {
      skill_id: 'python',
      skill: 'Python',
      job_count: 3,
      required_job_count: 2,
      preferred_job_count: 1,
      nice_to_have_job_count: 0,
      unknown_posting_metadata_job_count: 1,
      no_approved_evidence_job_count: 2,
      approved_evidence_job_count: 1,
      applied_job_count: 1,
      interview_job_count: 1,
      no_evidence_required_job_count: 2,
      no_evidence_applied_job_count: 1,
      no_evidence_interview_job_count: 1,
      evidence_job_count: 1,
      evidence_jobs: [
        {
          job_id: 'job-python',
          title: 'Systems Engineer',
          company: 'Example Employer',
          posting_strengths: ['REQUIRED'],
          profile_evidence: ['NO_APPROVED_EVIDENCE'],
          user_reported_applied: true,
          user_reported_interview: false,
        },
      ],
    },
  ],
};

describe('skill gap heatmap', () => {
  it('announces a loading state accessibly', () => {
    const html = renderToStaticMarkup(<SkillGapHeatmap status="loading" />);

    expect(html).toContain('role="status"');
    expect(html).toContain('aria-busy="true"');
    expect(html).toContain('Loading skill gap heatmap');
  });

  it('shows a recoverable error and exposes the retry action', () => {
    const html = renderToStaticMarkup(
      <SkillGapHeatmap status="error" error="Heatmap unavailable" onRetry={() => {}} />,
    );

    expect(html).toContain('role="alert"');
    expect(html).toContain('Heatmap unavailable');
    expect(html).toContain('Retry');
  });

  it('distinguishes no analyzed jobs from an analyzed result with no recurring skills', () => {
    const noJobs = renderToStaticMarkup(
      <SkillGapHeatmap status="ready" data={{ ...sample, jobs_examined: 0, skills: [] }} />,
    );
    const noSkills = renderToStaticMarkup(
      <SkillGapHeatmap status="ready" data={{ ...sample, skills: [] }} />,
    );

    expect(noJobs).toContain('No scored jobs to summarize');
    expect(noSkills).toContain('No recurring skill requirements found');
    expect(noSkills).toContain('3 scored jobs examined');
    expect(noJobs).not.toContain('Requirements metadata is missing or unclassifiable');
    expect(noSkills).toContain('Requirements metadata is missing or unclassifiable for 1 job.');
  });

  it('bounds the incomplete metadata count to jobs examined', () => {
    const html = renderToStaticMarkup(<SkillGapHeatmap status="ready" data={{
      ...sample,
      jobs_examined: 2,
      unknown_requirements_job_count: 9,
      skills: [],
    }} />);

    expect(html).toContain('Requirements metadata is missing or unclassifiable for 2 jobs.');
  });

  it('separates unknown posting metadata from missing approved evidence and labels user reports', () => {
    const html = renderToStaticMarkup(<SkillGapHeatmap status="ready" data={sample} />);

    expect(html).toContain('Skills without approved profile evidence');
    expect(html).toContain('It does not confirm that you lack the skill.');
    expect(html).toContain('Posting skill data unavailable');
    expect(html).toContain('Requirements metadata is missing or unclassifiable for 1 job.');
    expect(html).toContain('Explicitly empty requirement lists are not counted.');
    expect(html).toContain('1 of 3 jobs have unknown posting skill metadata for this skill.');
    expect(html).toContain('2 of 3 jobs have no approved profile evidence for this skill.');
    expect(html).toContain('Applications (reported by you)');
    expect(html).toContain('Interviews (reported by you)');
    expect(html).toContain('No approved evidence in 1 job with a user-reported application and 1 job with a user-reported interview.');
    expect(html).toContain('Priority order: interview-reported gaps, applied-reported gaps, required-gap frequency, then total gap frequency.');
    expect(html).toContain('This activity is based on statuses you reported; it does not verify employer receipt or interview attendance.');
    expect(html).toContain('<h3>Python</h3>');
    expect(html).toContain('View 1 job behind this skill');
    expect(html).toContain('Systems Engineer');
    expect(html).toContain('Example Employer');
    expect(html).toContain('Required; no approved profile evidence');
    expect(html).toContain('Application reported by you');
  });

  it('visualizes raw gap, application, and interview counts on the scored-job scale', () => {
    const html = renderToStaticMarkup(<SkillGapHeatmap status="ready" data={sample} />);

    expect(html).toContain('aria-label="Evidence-gap frequency: 2 of 3 scored jobs"');
    expect(html).toContain('aria-label="Application-reported gaps: 1 of 3 scored jobs"');
    expect(html).toContain('aria-label="Interview-reported gaps: 1 of 3 scored jobs"');
    expect(html).toContain('max="3" value="2"');
    expect(html).toContain('max="3" value="1"');
    expect(html).toContain('Heatmap bars show raw distinct-job counts on a shared scored-job scale');
    expect(html).toContain('Priority order: interview-reported gaps, applied-reported gaps, required-gap frequency, then total gap frequency.');
    expect(html).not.toContain('weighted score');
  });

  it('caps visual meter values at the number of scored jobs', () => {
    const html = renderToStaticMarkup(<SkillGapHeatmap status="ready" data={{
      ...sample,
      skills: [{ ...sample.skills[0], no_evidence_interview_job_count: 9 }],
    }} />);

    expect(html).toContain('aria-label="Interview-reported gaps: 3 of 3 scored jobs"');
    expect(html).toContain('max="3" value="3"');
  });

  it('renders only existing heatmap skills in opt-in learning themes', () => {
    const html = renderToStaticMarkup(<SkillGapHeatmap
      status="ready"
      data={sample}
      learningPlanStatus="READY"
      learningPlan={{
        themes: [
          { stage: 'FOUNDATIONS', label: 'Foundations', skill_ids: ['python', 'FAKE'] },
          { stage: 'PRACTICE', label: 'Guided practice', skill_ids: ['python'] },
        ],
      }}
      onGenerateLearningPlan={() => {}}
    />);

    expect(html).toContain('Foundations');
    expect(html).toContain('Python');
    expect(html).not.toContain('FAKE');
    expect(html).not.toContain('Guided practice');
  });

  it('keeps the heatmap and exposes unavailable fallback', () => {
    const html = renderToStaticMarkup(<SkillGapHeatmap
      status="ready"
      data={sample}
      learningPlanStatus="UNAVAILABLE"
      onGenerateLearningPlan={() => {}}
    />);

    expect(html).toContain('Python');
    expect(html).toContain('Learning plan unavailable.');
    expect(html).toContain('The skill-gap heatmap remains available.');
  });

  it('uses Career Ledger layout primitives, collapsible guide, and status chips', () => {
    const html = renderToStaticMarkup(<SkillGapHeatmap
      status="ready"
      data={{
        ...sample,
        skills: [
          sample.skills[0],
          {
            ...sample.skills[0],
            skill_id: 'sql',
            skill: 'SQL',
            no_approved_evidence_job_count: 0,
            approved_evidence_job_count: 3,
          },
        ],
      }}
      onGenerateLearningPlan={() => {}}
    />);

    expect(html).toContain('class="learning-ledger"');
    expect(html).toContain('class="learning-scope-strip"');
    expect(html).toContain('class="ledger-section"');
    expect(html).toContain('<details class="learning-guide" aria-label="How to read this heatmap">');
    expect(html).toContain('aria-label="AI learning plan"');
    expect(html).toContain('2 gaps');
    expect(html).toContain('Evidence on file');
    expect(html).toContain('Works without AI');
  });

  it('renders disabled and empty learning plan fallbacks without hiding the heatmap', () => {
    const disabled = renderToStaticMarkup(<SkillGapHeatmap
      status="ready"
      data={sample}
      learningPlanStatus="DISABLED"
      onGenerateLearningPlan={() => {}}
    />);
    const empty = renderToStaticMarkup(<SkillGapHeatmap
      status="ready"
      data={sample}
      learningPlanStatus="EMPTY"
      onGenerateLearningPlan={() => {}}
    />);

    expect(disabled).toContain('AI learning plan is disabled.');
    expect(disabled).toContain('Python');
    expect(empty).toContain('No learning plan items are available from this heatmap.');
    expect(empty).toContain('Python');
  });

  it('renders the no-profile state with EmptyState', () => {
    const html = renderToStaticMarkup(<LearningNoProfileState />);

    expect(html).toContain('class="learning-ledger"');
    expect(html).toContain('class="empty-state"');
    expect(html).toContain('Learning and match insights');
    expect(html).toContain('Select a profile to view profile-scoped match evidence and recurring skill gaps.');
  });

  it('keeps learning-screen.css token-only with no raw hex colors or negated CSS functions', () => {
    const css = readFileSync(new URL('./learning-screen.css', import.meta.url), 'utf8')
      .replace(/\/\*[\s\S]*?\*\//g, '');

    expect(css).not.toMatch(/#[0-9a-fA-F]{3,8}\b/);
    expect(css).not.toMatch(/\brgba?\(/i);
    expect(css).not.toMatch(/\bhsla?\(/i);
    expect(css).not.toMatch(/[\s:]-(?:clamp|min|max|var)\(/);
    expect(css).toContain('var(--color-primary)');
    expect(css).toContain('var(--color-border)');
  });

  it('keeps deterministic evidence first and presents the optional AI learning plan as a secondary suggestion', () => {
    const html = renderToStaticMarkup(<SkillGapHeatmap
      status="ready"
      data={sample}
      learningPlanStatus="READY"
      learningPlan={{
        themes: [{ stage: 'FOUNDATIONS', label: 'Foundations', skill_ids: ['python'] }],
      }}
      onGenerateLearningPlan={() => {}}
    />);

    expect(html.indexOf('Skills without approved profile evidence'))
      .toBeLessThan(html.indexOf('aria-label="AI learning plan"'));
    expect(html.indexOf('learning-footer-note'))
      .toBeLessThan(html.indexOf('aria-label="AI learning plan"'));
    expect(html).toContain('<section class="learning-plan-region" aria-label="AI learning plan">');
    expect(html).toContain('<h3>Optional learning plan</h3>');
    expect(html).toContain('Suggested improvement');
    expect(html).toContain('This is not a capability judgment.');
    expect(html).toContain('class="ui-button ui-button-secondary');
    expect(html).toContain('Works without AI');
    expect(html).toContain('Foundations learning skills');
  });

  it('keeps aggregate job counts in compact closed disclosures and separates reported history', () => {
    const html = renderToStaticMarkup(<SkillGapHeatmap status="ready" data={sample} />);

    expect(html).toContain('<details class="learning-counts-details"><summary aria-label="View all job counts for Python">View all job counts</summary>');
    expect(html).not.toContain('<details class="learning-counts-details" open');
    expect(html).not.toContain('<details class="learning-counts-details" open="">');
    expect(html).toContain('aria-label="Python scored-job evidence counts"');
    expect(html).toContain('<h4>Scored-job evidence</h4>');
    expect(html).toContain('aria-label="Python reported history counts"');
    expect(html).toContain('<h4>Your reported history</h4>');
    expect(html).toContain('<span class="learning-activity-label">Your reported history:</span>');
    expect(html).toContain('Based on statuses you reported; not employer-verified.');
    expect(html).toContain('Required mentions without approved evidence');
    expect(html).toContain('Approved profile evidence found');
    expect(html).toContain('Posting skill data unavailable');
    expect(html).toContain('Applications (reported by you)');
    expect(html).toContain('Interviews (reported by you)');
    expect(html).toContain('This activity is based on statuses you reported; it does not verify employer receipt or interview attendance.');
    expect(html).toContain('<details class="learning-evidence-details"><summary aria-label="View 1 job behind this skill for Python">View 1 job behind this skill</summary>');
  });

  it('keeps disclosure summaries focus-visible, touch-sized, and reduced-motion safe', () => {
    const css = readFileSync(new URL('./learning-screen.css', import.meta.url), 'utf8')
      .replace(/\/\*[\s\S]*?\*\//g, '');

    expect(css).toContain('.learning-guide summary:focus-visible');
    expect(css).toContain('.learning-counts-details summary:focus-visible');
    expect(css).toContain('.learning-evidence-details summary:focus-visible');
    expect(css).toContain('outline: 3px solid var(--color-focus)');
    expect(css).toContain('min-height: var(--height-control-touch)');
    expect(css).toContain('@media (prefers-reduced-motion: reduce)');
    expect(css).toContain('transition: none !important');
    expect(css).toContain('animation: none !important');
  });
});
