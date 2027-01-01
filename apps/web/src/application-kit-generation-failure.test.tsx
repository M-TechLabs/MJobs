// @vitest-environment jsdom
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import {
  ApplicationKitReviewView,
  applicationKitArtifactDownloads,
  type ApplicationKitManifest,
} from './application-kit-review';

const PROFILE_ID = 'fixture';
const APPLICATION_ID = 'kit-app';
const PROFILE_VERSION = 'b'.repeat(64);
const JOB_FINGERPRINT = 'c'.repeat(64);
const BINDING = {
  profile_id: PROFILE_ID,
  profile_version: PROFILE_VERSION,
  job_id: 'kit-job',
  job_fingerprint: JOB_FINGERPRINT,
};

function failedGenerationManifest(): ApplicationKitManifest {
  return {
    manifest_id: 'd'.repeat(64),
    identity_sha256: 'd'.repeat(64),
    manifest_version: 2,
    created_at: '2026-12-27T00:00:00Z',
    application_id: APPLICATION_ID,
    profile: { id: PROFILE_ID, version: PROFILE_VERSION },
    job: { id: 'kit-job', fingerprint: JOB_FINGERPRINT },
    review_required: true,
    mode: 'PREPARATION_ONLY',
    submission_authorized: false,
    send_authorized: false,
    artifacts: {
      tailored_resume: {
        artifact_type: 'tailored_resume', state: 'missing', review_required: true,
        states: ['generation_failed'],
      },
      cover_letter: {
        artifact_type: 'cover_letter', state: 'missing', review_required: true,
        states: ['generation_failed'],
      },
      draft_answers: {
        artifact_type: 'draft_answers', state: 'review_required', review_required: true,
        states: ['generation_failed', 'unsupported'],
        artifact_id: 'prior-answers-id', version: 1, ...BINDING,
        sha256: { txt: '1'.repeat(64) },
        answers: [{ answer_id: 'prior-answers-id#1', version: 1, review_required: false }],
      },
      follow_up: {
        artifact_type: 'follow_up', state: 'missing', review_required: false,
      },
    },
  };
}

describe('application kit generation failure review', () => {
  it('never offers a download for generation-failed artifacts and labels the state', () => {
    const manifest = failedGenerationManifest();
    expect(applicationKitArtifactDownloads(manifest, PROFILE_ID, APPLICATION_ID)).toEqual([]);
    const html = renderToStaticMarkup(
      <ApplicationKitReviewView
        manifest={manifest}
        error={null}
        loading={false}
        onPrepare={() => {}}
        profileId={PROFILE_ID}
        applicationId={APPLICATION_ID}
      />,
    );
    expect(html).toContain('Generation failed. Check your inputs and try again.');
    expect(html).toContain('Not prepared yet (missing)');
    expect(html).not.toContain('Download Draft answers');
    expect(html).not.toContain('Download Tailored resume');
    expect(html).toContain('Submission and sending are not authorized from this review.');
  });
});
