// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getByRole, queryByRole, waitFor } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from './api';
import {
  ApplicationKitReview,
  ApplicationKitReviewView,
  type ApplicationKitManifest,
} from './application-kit-review';

vi.mock('./api', async importOriginal => {
  const actual = await importOriginal<typeof import('./api')>();
  return { ...actual, api: vi.fn() };
});
const mockedApi = vi.mocked(api);

const PROFILE_ID = 'fixture-profile';
const PROFILE_VERSION = 'b'.repeat(64);
const JOB_ID = 'fixture-job';
const JOB_FINGERPRINT = 'c'.repeat(64);

function makeManifest(
  applicationId: string,
  version: number,
  overrides: Partial<ApplicationKitManifest> = {},
): ApplicationKitManifest {
  const binding = {
    profile_id: PROFILE_ID,
    profile_version: PROFILE_VERSION,
    job_id: JOB_ID,
    job_fingerprint: JOB_FINGERPRINT,
  };
  return {
    manifest_id: String(version).padStart(64, 'a'),
    identity_sha256: String(version).padStart(64, 'a'),
    manifest_version: version,
    created_at: `2026-12-27T00:00:0${version}Z`,
    application_id: applicationId,
    profile: { id: PROFILE_ID, version: PROFILE_VERSION },
    job: { id: JOB_ID, fingerprint: JOB_FINGERPRINT },
    review_required: false,
    mode: 'PREPARATION_ONLY',
    submission_authorized: false,
    send_authorized: false,
    artifacts: {
      tailored_resume: {
        artifact_type: 'tailored_resume',
        state: 'ready',
        review_required: false,
        artifact_id: `resume-${applicationId}-v${version}`,
        version,
        ...binding,
        sha256: { txt: '1'.repeat(64) },
      },
      draft_answers: {
        artifact_type: 'draft_answers',
        state: 'ready',
        review_required: false,
        artifact_id: `answers-${applicationId}-v${version}`,
        version,
        ...binding,
        sha256: { txt: '2'.repeat(64) },
        answers: [{ answer_id: 'ans#1', version, review_required: false }],
      },
    },
    ...overrides,
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe('ApplicationKitReview mounted safeguards and controls', () => {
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

  it.each([
    ['submission_authorized=true', { submission_authorized: true as unknown as false }],
    ['send_authorized=true', { send_authorized: true as unknown as false }],
    ['mode=LIVE', { mode: 'LIVE' }],
  ])('ignores an unsafe GET /latest manifest (%s) and keeps Prepare enabled', async (_label, patch) => {
    mockedApi.mockImplementation(async path => {
      if (String(path).endsWith('/application-kit-manifests/latest')) return makeManifest('app-1', 1, patch) as never;
      return { id: 'app-1', job_id: JOB_ID, profile_version: PROFILE_VERSION } as never;
    });
    await act(async () => {
      root.render(<ApplicationKitReview profileId={PROFILE_ID} applicationId="app-1" />);
    });
    expect(container.textContent).not.toContain('Saved kit version');
    expect(queryByRole(container, 'button', { name: 'Download kit manifest' })).toBeNull();
    expect(queryByRole(container, 'button', { name: /Download Tailored resume/i })).toBeNull();
    const prepareButton = getByRole(container, 'button', {
      name: 'Prepare kit for review',
    }) as HTMLButtonElement;
    expect(prepareButton.disabled).toBe(false);
  });

  it.each([
    ['submission_authorized=true', { submission_authorized: true as unknown as false }],
    ['send_authorized=true', { send_authorized: true as unknown as false }],
    ['mode=AUTO_SUBMIT', { mode: 'AUTO_SUBMIT' }],
  ])('rejects an unsafe POST prepare manifest (%s) without replacing the safe kit', async (_label, patch) => {
    const safe = makeManifest('app-1', 1);
    mockedApi.mockImplementation(async (_path, init) => {
      if (init?.method === 'POST') return makeManifest('app-1', 2, patch);
      return safe;
    });
    await act(async () => {
      root.render(<ApplicationKitReview profileId={PROFILE_ID} applicationId="app-1" />);
    });
    await waitFor(() => {
      expect(container.textContent).toContain('Saved kit version 1');
    });
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Prepare kit for review' }));
    });
    await waitFor(() => {
      expect(getByRole(container, 'alert').textContent).toBe(
        'The application kit could not be prepared. Try again.',
      );
    });
    expect(container.textContent).toContain('Saved kit version 1');
    expect(container.textContent).not.toContain('Saved kit version 2');
    expect(queryByRole(container, 'button', { name: /submit|send|apply/i })).toBeNull();
  });

  it('ignores a late GET /latest response after switching applications', async () => {
    const slowApp1 = deferred<ApplicationKitManifest>();
    const fastApp2 = deferred<ApplicationKitManifest>();
    mockedApi.mockImplementation(path => {
      if (String(path).includes('/app-1/')) return slowApp1.promise;
      return fastApp2.promise;
    });
    await act(async () => {
      root.render(<ApplicationKitReview profileId={PROFILE_ID} applicationId="app-1" />);
    });
    await act(async () => {
      root.render(<ApplicationKitReview profileId={PROFILE_ID} applicationId="app-2" />);
    });
    await act(async () => {
      fastApp2.resolve(makeManifest('app-2', 4));
      await Promise.resolve();
    });
    await waitFor(() => {
      expect(container.textContent).toContain('Saved kit version 4');
    });
    await act(async () => {
      slowApp1.resolve(makeManifest('app-1', 1));
      await Promise.resolve();
    });
    expect(container.textContent).toContain('Saved kit version 4');
    expect(container.textContent).not.toContain('Saved kit version 1');
  });

  it('ignores a late GET /latest response after a newer POST prepare completes', async () => {
    const slowLatest = deferred<ApplicationKitManifest>();
    mockedApi.mockImplementation(async (_path, init) => {
      if (init?.method === 'POST') return makeManifest('app-1', 3);
      return slowLatest.promise;
    });
    await act(async () => {
      root.render(<ApplicationKitReview profileId={PROFILE_ID} applicationId="app-1" />);
    });
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Prepare kit for review' }));
    });
    await waitFor(() => {
      expect(container.textContent).toContain('Saved kit version 3');
    });
    await act(async () => {
      slowLatest.resolve(makeManifest('app-1', 1));
      await Promise.resolve();
    });
    expect(container.textContent).toContain('Saved kit version 3');
    expect(container.textContent).not.toContain('Saved kit version 1');
  });

  it('serializes artifact downloads and locks Prepare until the active download finishes', async () => {
    const pendingDownload = deferred<Blob>();
    mockedApi.mockResolvedValue(makeManifest('app-1', 2));
    const fetchArtifact = vi.fn(() => pendingDownload.promise);
    const saveArtifact = vi.fn();
    await act(async () => {
      root.render(
        <ApplicationKitReview
          profileId={PROFILE_ID}
          applicationId="app-1"
          fetchArtifact={fetchArtifact}
          saveArtifact={saveArtifact}
        />,
      );
    });
    await waitFor(() => {
      expect(container.textContent).toContain('Saved kit version 2');
    });
    const resumeBtn = getByRole(container, 'button', {
      name: 'Download Tailored resume TXT',
    }) as HTMLButtonElement;
    const answersBtn = getByRole(container, 'button', {
      name: 'Download Draft answers TXT',
    }) as HTMLButtonElement;
    const prepareBtn = getByRole(container, 'button', {
      name: 'Prepare kit for review',
    }) as HTMLButtonElement;

    await act(async () => {
      fireEvent.click(resumeBtn);
    });
    expect(fetchArtifact).toHaveBeenCalledTimes(1);
    expect(resumeBtn.disabled).toBe(true);
    expect(prepareBtn.disabled).toBe(true);

    await act(async () => {
      fireEvent.click(answersBtn);
    });
    expect(fetchArtifact).toHaveBeenCalledTimes(1);

    await act(async () => {
      pendingDownload.resolve(new Blob(['SYNTHETIC_BYTES'], { type: 'text/plain' }));
      await Promise.resolve();
    });
    await waitFor(() => {
      expect(saveArtifact).toHaveBeenCalledTimes(1);
    });
    expect(resumeBtn.disabled).toBe(false);
    expect(prepareBtn.disabled).toBe(false);
  });

  it('suppresses a late download blob when a newer manifest version replaces the kit', async () => {
    const pendingDownload = deferred<Blob>();
    mockedApi.mockImplementation(async (path, init) => {
      if (init?.method === 'POST') return makeManifest('app-1', 2);
      if (String(path).endsWith('/application-kit-manifests/latest')) return makeManifest('app-1', 1);
      return { id: 'app-1', job_id: JOB_ID, profile_version: PROFILE_VERSION } as never;
    });
    const fetchArtifact = vi.fn(() => pendingDownload.promise);
    const saveArtifact = vi.fn();
    await act(async () => {
      root.render(
        <ApplicationKitReview
          profileId={PROFILE_ID}
          applicationId="app-1"
          fetchArtifact={fetchArtifact}
          saveArtifact={saveArtifact}
        />,
      );
    });
    await waitFor(() => {
      expect(container.textContent).toContain('Saved kit version 1');
    });
    await act(async () => {
      fireEvent.click(getByRole(container, 'button', { name: 'Download Tailored resume TXT' }));
    });
    expect(fetchArtifact).toHaveBeenCalledTimes(1);

    // Replace manifest with version 2 directly via another profile/app switch.
    mockedApi.mockImplementation(async (path, init) => {
      if (init?.method === 'POST') return makeManifest('app-2', 2);
      if (String(path).endsWith('/application-kit-manifests/latest')) return makeManifest('app-2', 2);
      return { id: 'app-2', job_id: JOB_ID, profile_version: PROFILE_VERSION } as never;
    });
    await act(async () => {
      root.render(
        <ApplicationKitReview
          profileId={PROFILE_ID}
          applicationId="app-2"
          fetchArtifact={fetchArtifact}
          saveArtifact={saveArtifact}
        />,
      );
    });
    await waitFor(() => {
      expect(container.textContent).toContain('Saved kit version 2');
    });
    await act(async () => {
      pendingDownload.resolve(new Blob(['STALE_V1_BYTES'], { type: 'text/plain' }));
      await Promise.resolve();
    });
    expect(saveArtifact).not.toHaveBeenCalled();
  });

  it('rejects an empty Blob without saving bytes and shows the fixed download error', async () => {
    mockedApi.mockResolvedValue(makeManifest('app-1', 1));
    const fetchArtifact = vi.fn(async () => new Blob([], { type: 'text/plain' }));
    const saveArtifact = vi.fn();
    await act(async () => {
      root.render(
        <ApplicationKitReview
          profileId={PROFILE_ID}
          applicationId="app-1"
          fetchArtifact={fetchArtifact}
          saveArtifact={saveArtifact}
        />,
      );
    });
    await waitFor(() => {
      expect(container.textContent).toContain('Saved kit version 1');
    });
    const btn = getByRole(container, 'button', {
      name: 'Download Tailored resume TXT',
    }) as HTMLButtonElement;
    await act(async () => {
      fireEvent.click(btn);
    });
    await waitFor(() => {
      expect(getByRole(container, 'alert').textContent).toBe(
        'The selected kit artifact could not be downloaded. No file was saved. Reload the kit and try again.',
      );
    });
    expect(saveArtifact).not.toHaveBeenCalled();
    expect(btn.disabled).toBe(false);
  });

  it('renders all-ready copy, non-sensitive answer labels, and deduplicated review state labels', async () => {
    const allReady = makeManifest('app-1', 5);
    await act(async () => {
      root.render(
        <ApplicationKitReviewView
          manifest={allReady}
          error={null}
          loading={false}
          onPrepare={() => {}}
          profileId={PROFILE_ID}
          applicationId="app-1"
        />,
      );
    });
    expect(container.textContent).toContain('All items are ready for your review.');
    expect(container.textContent).not.toContain('Some items need your review before use.');
    expect(container.textContent).toContain('Reviewed export (ans#1)');
    expect(container.textContent).not.toContain('sensitive answers flagged for review');
    expect(container.textContent).toContain('2026-12-27T00:00:05Z');

    const withStates = makeManifest('app-1', 6, {
      review_required: true,
      artifacts: {
        tailored_resume: {
          artifact_type: 'tailored_resume',
          state: 'review_required',
          review_required: true,
          states: [
            'missing_source',
            'missing_source',
            'foreign_source',
            'stale_source',
            'unsupported_source',
            'unsupported_context',
            'custom_unmapped_state',
          ],
        },
      },
    });
    await act(async () => {
      root.render(
        <ApplicationKitReviewView
          manifest={withStates}
          error={null}
          loading={false}
          onPrepare={() => {}}
          profileId={PROFILE_ID}
          applicationId="app-1"
        />,
      );
    });
    const detailsList = getByRole(container, 'list', {
      name: 'Tailored resume review details',
    });
    const labels = Array.from(detailsList.querySelectorAll('li')).map(li => li.textContent);
    expect(labels).toEqual([
      'Missing source fact',
      'Source fact belongs to another profile',
      'Source fact changed',
      'Unsupported source fact',
      'Unsupported context',
      'custom_unmapped_state',
    ]);
  });
});
