// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';

import {
  ApplicationPreviewConfidence,
  derivePreviewConfidence,
  type PreviewConfidenceApplication,
  type PreviewConfidenceDocument,
} from './application-preview-confidence';

const profileId = 'profile-fixture';
const profileVersion = 'a'.repeat(64);
const applicationId = 'app'.repeat(20);

const completeApplication: PreviewConfidenceApplication = {
  id: applicationId,
  profile_id: profileId,
  job_id: 'job-fixture',
  state: 'PREPARED',
  profile_version: profileVersion,
  document_version: 1,
  route_id: 'route-fixture',
  route_choices: [{route_id: 'route-fixture', requested_mode: 'DEFAULT', state: 'PLANNED'}],
  question_preflight: {
    result: 'PASS',
    reason: null,
    observed_at: '2026-12-14T05:00:00Z',
    is_current: true,
    profile_version: profileVersion,
    document_version: 1,
    route_id: 'route-fixture',
    missing: [],
  },
  adapter_knowledge: {provider: 'mock-ats', adapter_status: 'FIXTURE_ONLY', external_submission_enabled: false},
};

const completeDocuments: PreviewConfidenceDocument[] = [
  {
    id: 'resume-doc', kind: 'resume', version: 1, profile_id: profileId,
    preview_text: 'Synthetic resume text.', preview_error: null, avoid_list_error: null, missing_fact_ids: [],
  },
  {
    id: 'letter-doc', kind: 'cover-letter', version: 1, profile_id: profileId,
    preview_text: 'Synthetic cover letter text.', preview_error: null, avoid_list_error: null, missing_fact_ids: [],
  },
  {
    id: 'answer-export-doc', kind: 'application-answer-export', version: 1, profile_id: profileId,
    preview_text: null, preview_error: null, avoid_list_error: null, missing_fact_ids: [],
  },
];

const completeAnswerExport = {documentId: 'answer-export-doc', text: 'Question\nFictional answer.'};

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
  vi.restoreAllMocks();
});

async function mount(element: React.ReactElement) {
  await act(async () => root.render(element));
  return container;
}

function renderConfidence(
  application: PreviewConfidenceApplication,
  documents: PreviewConfidenceDocument[],
  answerExportText: {documentId: string; text: string | null} | null,
  expectedProfileId = profileId,
) {
  return mount(
    <dl>
      <ApplicationPreviewConfidence
        application={application}
        documents={documents}
        answerExportText={answerExportText}
        expectedProfileId={expectedProfileId}
      />
    </dl>,
  );
}

describe('application preview reviewed-input confidence', () => {
  it('renders COMPLETE from current, agreeing, validated reviewed inputs without a score or writes', async () => {
    const fetchSpy = vi.fn(() => { throw new Error('The confidence row must not perform any request.'); });
    vi.stubGlobal('fetch', fetchSpy);

    const mounted = await renderConfidence(completeApplication, completeDocuments, completeAnswerExport);
    const text = mounted.textContent ?? '';

    expect(text).toContain('Automation confidence');
    expect(text).toContain('COMPLETE');
    expect(text).toContain('reviewed-input evidence, not a calibrated score');
    expect(text).toContain('No calibrated automation-confidence score is produced or saved');
    expect(text).toContain('External submission remains OFF');
    expect(text).toContain('Question preflight: PASS (current)');
    expect(text).toContain('RESUME · PASS');
    expect(text).toContain('COVER_LETTER · PASS');
    expect(text).toContain('ANSWER_EXPORT · PASS');
    expect(text).not.toContain('BLOCKED');
    expect(text).not.toContain('STALE');
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it('renders BLOCKED when saved evidence exists but failed validation', async () => {
    const failedLetter = {
      ...completeDocuments[1],
      preview_error: 'Cover-letter validation failed. Revise and prepare a new version before using this file.',
    };
    const documents = [completeDocuments[0], failedLetter, completeDocuments[2]];

    const text = (await renderConfidence(completeApplication, documents, completeAnswerExport)).textContent ?? '';

    expect(text).toContain('BLOCKED');
    expect(text).toContain('COVER_LETTER_VALIDATION_FAILED');
    expect(text).toContain('Saved evidence is present but failed validation.');
    expect(text).not.toContain('COMPLETE');
    expect(text).toContain('Question preflight: PASS (current)');
  });

  it('renders UNKNOWN when required evidence is missing and keeps preflight separately labeled', async () => {
    const text = (await renderConfidence(completeApplication, [], null)).textContent ?? '';

    expect(text).toContain('UNKNOWN');
    expect(text).toContain('RESUME_ABSENT');
    expect(text).toContain('COVER_LETTER_ABSENT');
    expect(text).toContain('ANSWER_EXPORT_ABSENT');
    // A passing, current preflight is reported on its own line and still does
    // not upgrade missing document or answer evidence to COMPLETE.
    expect(text).toContain('Question preflight: PASS (current)');
    expect(text).not.toContain('COMPLETE');

    const withoutPreflight = {...completeApplication, question_preflight: null};
    const absentText = (await renderConfidence(withoutPreflight, [], null)).textContent ?? '';
    expect(absentText).toContain('QUESTION_PREFLIGHT_ABSENT');
    expect(absentText).toContain('Question preflight: NOT RECORDED');
    expect(absentText).not.toContain('COMPLETE');
  });

  it('never reads noncurrent evidence as COMPLETE', async () => {
    const staleApplication = structuredClone(completeApplication);
    staleApplication.question_preflight = {...staleApplication.question_preflight!, is_current: false};
    const staleDocuments = [
      {...completeDocuments[0], version: 2},
      completeDocuments[1],
      completeDocuments[2],
    ];

    const text = (await renderConfidence(staleApplication, staleDocuments, completeAnswerExport)).textContent ?? '';

    expect(text).toContain('STALE');
    expect(text).toContain('QUESTION_PREFLIGHT_NONCURRENT');
    expect(text).toContain('RESUME_REVISION_NONCURRENT');
    expect(text).toContain('Saved evidence is not current for the selected profile, document or route revision.');
    expect(text).not.toContain('COMPLETE');
    expect(text).toContain('Question preflight: PASS (not current)');
  });

  it('never reads an ambiguous preparation route binding as COMPLETE', async () => {
    const ambiguous = structuredClone(completeApplication);
    ambiguous.route_choices = [{...ambiguous.route_choices![0], state: 'PREPARATION_AMBIGUOUS'}];

    const confidence = derivePreviewConfidence({
      application: ambiguous,
      documents: completeDocuments,
      answerExportText: completeAnswerExport,
      expectedProfileId: profileId,
    });
    expect(confidence.state).toBe('BLOCKED');
    expect(confidence.evidence.map(item => item.code)).toContain('ROUTE_BINDING_AMBIGUOUS');

    const text = (await renderConfidence(ambiguous, completeDocuments, completeAnswerExport)).textContent ?? '';
    expect(text).toContain('BLOCKED');
    expect(text).toContain('ROUTE_BINDING_AMBIGUOUS');
    expect(text).not.toContain('COMPLETE');
  });

  it('never reads an unresolved preparation route binding as COMPLETE', async () => {
    const unresolved = structuredClone(completeApplication);
    unresolved.route_choices = [{...unresolved.route_choices![0], state: 'PREPARATION_UNRESOLVED'}];

    const confidence = derivePreviewConfidence({
      application: unresolved,
      documents: completeDocuments,
      answerExportText: completeAnswerExport,
      expectedProfileId: profileId,
    });
    expect(confidence.state).toBe('BLOCKED');
    expect(confidence.evidence.map(item => item.code)).toContain('ROUTE_BINDING_UNRESOLVED');

    const text = (await renderConfidence(unresolved, completeDocuments, completeAnswerExport)).textContent ?? '';
    expect(text).toContain('BLOCKED');
    expect(text).toContain('ROUTE_BINDING_UNRESOLVED');
    expect(text).not.toContain('COMPLETE');
  });

  it('does not read an unconfirmed ATS candidate route binding as COMPLETE', async () => {
    const candidate = structuredClone(completeApplication);
    candidate.route_choices = [{...candidate.route_choices![0], state: 'PREPARATION_ATS_CANDIDATE_FOUND'}];

    const confidence = derivePreviewConfidence({
      application: candidate,
      documents: completeDocuments,
      answerExportText: completeAnswerExport,
      expectedProfileId: profileId,
    });
    expect(confidence.state).toBe('BLOCKED');
    expect(confidence.evidence.map(item => item.code)).toContain('ROUTE_BINDING_UNCONFIRMED');
  });

  it('never reads a non-prepared application state as COMPLETE', async () => {
    const draft = {...structuredClone(completeApplication), state: 'DRAFT'};

    const confidence = derivePreviewConfidence({
      application: draft,
      documents: completeDocuments,
      answerExportText: completeAnswerExport,
      expectedProfileId: profileId,
    });
    expect(confidence.state).toBe('UNKNOWN');
    expect(confidence.evidence.map(item => item.code)).toContain('PREPARATION_STATE_NOT_ESTABLISHED');
  });

  it('requires scoped document binding and profile revision agreement', async () => {
    const otherApplication = [
      {...completeDocuments[0], application_id: 'other-application'},
      completeDocuments[1],
      completeDocuments[2],
    ];
    const mismatchedApplication = derivePreviewConfidence({
      application: completeApplication,
      documents: otherApplication,
      answerExportText: completeAnswerExport,
      expectedProfileId: profileId,
    });
    expect(mismatchedApplication.state).toBe('BLOCKED');
    expect(mismatchedApplication.evidence.map(item => item.code)).toContain('DOCUMENT_APPLICATION_MISMATCH');

    const staleRevision = [
      {...completeDocuments[0], profile_version: 'b'.repeat(64)},
      completeDocuments[1],
      completeDocuments[2],
    ];
    const staleRevisionConfidence = derivePreviewConfidence({
      application: completeApplication,
      documents: staleRevision,
      answerExportText: completeAnswerExport,
      expectedProfileId: profileId,
    });
    expect(staleRevisionConfidence.state).toBe('STALE');
    expect(staleRevisionConfidence.evidence.map(item => item.code)).toContain('DOCUMENT_PROFILE_REVISION_MISMATCH');
  });

  it('refuses cross-profile evidence before reading any factor', async () => {
    const confidence = derivePreviewConfidence({
      application: completeApplication,
      documents: completeDocuments,
      answerExportText: completeAnswerExport,
      expectedProfileId: 'profile-other',
    });
    expect(confidence.state).toBe('UNKNOWN');
    expect(confidence.evidence).toEqual([]);
    expect(confidence.reasons).toEqual(['Evidence is scoped to another profile and was not read.']);

    const text = (await renderConfidence(completeApplication, completeDocuments, completeAnswerExport, 'profile-other')).textContent ?? '';
    expect(text).toContain('UNKNOWN');
    expect(text).toContain('Evidence is scoped to another profile and was not read.');
    expect(text).not.toContain('RESUME · PASS');
    expect(text).not.toContain('COMPLETE');
    expect(container.querySelector('[aria-label="Automation confidence evidence"]')).toBeNull();
  });

  it('reports no calibrated automation confidence and submission OFF for every state', () => {
    const states = [
      derivePreviewConfidence({
        application: completeApplication,
        documents: completeDocuments,
        answerExportText: completeAnswerExport,
        expectedProfileId: profileId,
      }),
      derivePreviewConfidence({
        application: {...completeApplication, question_preflight: null},
        documents: completeDocuments,
        answerExportText: completeAnswerExport,
        expectedProfileId: profileId,
      }),
    ];
    for (const confidence of states) {
      expect(confidence.calibratedAutomationConfidence.available).toBe(false);
      expect(confidence.calibratedAutomationConfidence.value).toBeNull();
      expect(confidence.externalSubmission).toBe('OFF');
    }
  });
});
