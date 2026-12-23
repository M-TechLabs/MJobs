// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { ApplicationKitReviewView, applicationKitManifestPath, type ApplicationKitManifest } from './application-kit-review';

vi.mock('./api', () => ({ api: vi.fn() }));

const manifest: ApplicationKitManifest = {
  manifest_id: 'abc', review_required: true, mode: 'PREPARATION_ONLY',
  submission_authorized: false, send_authorized: false,
  artifacts: {
    tailored_resume: { artifact_type: 'tailored_resume', state: 'review_required', review_required: true, states: ['unsupported'] },
    cover_letter: { artifact_type: 'cover_letter', state: 'missing', review_required: false },
    draft_answers: { artifact_type: 'draft_answers', state: 'review_required', review_required: true,
      answers: [{ answer_id: 'x#1', review_required: true }] },
  },
};

describe('application kit review', () => {
  it('builds a profile- and application-scoped manifest path', () => {
    expect(applicationKitManifestPath('p 1', 'a/2'))
      .toBe('/profiles/p%201/applications/a%2F2/application-kit-manifest');
  });

  it('states that preparing is review-only and shows real item statuses', () => {
    const html = renderToStaticMarkup(
      <ApplicationKitReviewView manifest={manifest} error={null} loading={false} onPrepare={() => {}} />);
    expect(html).toContain('Nothing is saved, sent or submitted by MJobs.');
    expect(html).toContain('Submission and sending are not authorized from this review.');
    expect(html).toContain('Tailored resume');
    expect(html).toContain('Not prepared yet');
    expect(html).toContain('sensitive answers flagged for review');
  });

  it('shows the prepare button before a manifest exists and reports errors', () => {
    const html = renderToStaticMarkup(
      <ApplicationKitReviewView manifest={null} error="The application kit could not be prepared. Try again." loading={false} onPrepare={() => {}} />);
    expect(html).toContain('Prepare kit for review');
    expect(html).toContain('role="alert"');
  });
});
