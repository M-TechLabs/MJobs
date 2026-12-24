// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getByRole } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { api } from './api';
import {
  ApplicationKitReview,
  ApplicationKitReviewView,
  applicationKitLatestManifestPath,
  applicationKitManifestDownloadName,
  applicationKitManifestPath,
  serializeApplicationKitManifest,
  type ApplicationKitManifest,
} from './application-kit-review';

vi.mock('./api', () => ({ api: vi.fn() }));
const mockedApi = vi.mocked(api);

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
    expect(applicationKitLatestManifestPath('p 1', 'a/2'))
      .toBe('/profiles/p%201/applications/a%2F2/application-kit-manifests/latest');
  });

  it('states that preparing is review-only and shows real item statuses', () => {
    const html = renderToStaticMarkup(
      <ApplicationKitReviewView manifest={manifest} error={null} loading={false} onPrepare={() => {}} />);
    expect(html).toContain('saves a versioned review manifest');
    expect(html).toContain('never generates documents, sends anything or submits an application');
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

  it('shows persisted version, unsupported/pending states and sensitive answer flags for review', () => {
    const saved: ApplicationKitManifest = {
      ...manifest,
      manifest_id: 'a'.repeat(64),
      manifest_version: 2,
      created_at: '2026-12-23T00:00:00Z',
      artifacts: {
        tailored_resume: {
          artifact_type: 'tailored_resume', state: 'review_required', review_required: true,
          states: ['unsupported', 'stale'],
        },
        cover_letter: { artifact_type: 'cover_letter', state: 'missing', review_required: false },
        draft_answers: {
          artifact_type: 'draft_answers', state: 'review_required', review_required: true,
          states: ['unsupported', 'sensitive_review'],
          answers: [{ answer_id: 'x#1', review_required: true }],
        },
        follow_up: {
          artifact_type: 'follow_up', state: 'review_required', review_required: true,
          states: ['pending_fact'],
        },
      },
    };
    const onDownload = vi.fn();
    const html = renderToStaticMarkup(
      <ApplicationKitReviewView manifest={saved} error={null} loading={false}
        onPrepare={() => {}} onDownload={onDownload} />);
    expect(html).toContain('Saved kit version 2');
    expect(html).toContain('Unsupported artifact');
    expect(html).toContain('Stale profile or job input');
    expect(html).toContain('Pending fact approval');
    expect(html).toContain('Sensitive answer review required');
    expect(html).toContain('Sensitive answer — review required (x#1)');
    expect(html).toContain('Download kit manifest');
    expect((html.match(/<button/g) ?? []).length).toBe(2);
  });

  it('serializes a stable manifest download name and content without answer values', () => {
    const saved: ApplicationKitManifest = { ...manifest, manifest_id: 'a'.repeat(64), manifest_version: 3 };
    expect(applicationKitManifestDownloadName(saved)).toBe('application-kit-manifest-v3.json');
    expect(applicationKitManifestDownloadName({ ...saved, manifest_version: undefined }))
      .toBe('application-kit-manifest.json');
    expect(JSON.parse(serializeApplicationKitManifest(saved))).toEqual(saved);
    expect(serializeApplicationKitManifest(saved)).not.toContain('secret');
  });
});

describe('ApplicationKitReview connected', () => {
  let container: HTMLDivElement;
  let root: Root;
  beforeEach(() => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    container = document.createElement('div');
    document.body.append(container);
    root = createRoot(container);
    mockedApi.mockReset();
  });
  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });

  it('loads the latest persisted version and one-click Prepare persists via POST', async () => {
    const saved: ApplicationKitManifest = {
      ...manifest, manifest_id: 'b'.repeat(64), manifest_version: 2,
    };
    mockedApi.mockResolvedValue(saved);
    await act(async () => {
      root.render(<ApplicationKitReview profileId="p 1" applicationId="a/2" />);
    });
    expect(mockedApi).toHaveBeenCalledWith(
      '/profiles/p%201/applications/a%2F2/application-kit-manifests/latest');
    expect(container.textContent).toContain('Saved kit version 2');

    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Prepare kit for review' }));
    });
    expect(mockedApi).toHaveBeenCalledWith(
      '/profiles/p%201/applications/a%2F2/application-kit-manifest', { method: 'POST' });
    expect(container.textContent).toContain('Saved kit version 2');
  });
});
