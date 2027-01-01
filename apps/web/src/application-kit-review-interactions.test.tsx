// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getByRole, queryByRole, waitFor } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from './api';
import {
  ApplicationKitReview,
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
const DOWNLOAD_ERROR = 'The selected kit artifact could not be downloaded. ' +
  'No file was saved. Reload the kit and try again.';

function makeManifest(
  applicationId: string,
  version: number,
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
      follow_up: {
        artifact_type: 'follow_up',
        state: 'ready',
        review_required: false,
        artifact_id: 'f'.repeat(64),
        version,
        ...binding,
        sha256: { txt: '8'.repeat(64) },
      },
    },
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

describe('ApplicationKitReview mounted interaction guards', () => {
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

  it('locks Prepare and artifact download controls while the prepare POST is pending', async () => {
    const pendingPrepare = deferred<ApplicationKitManifest>();
    mockedApi.mockImplementation((_path, init) => {
      if (init?.method === 'POST') return pendingPrepare.promise;
      return Promise.resolve(makeManifest('app-1', 1));
    });
    const fetchArtifact = vi.fn(async () => (
      new Blob(['SYNTHETIC_DOWNLOAD'], { type: 'text/plain' })
    ));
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
    const prepare = getByRole(container, 'button', {
      name: 'Prepare kit for review',
    }) as HTMLButtonElement;
    const download = getByRole(container, 'button', {
      name: 'Download Follow-up draft TXT',
    }) as HTMLButtonElement;
    expect(prepare.disabled).toBe(false);
    expect(download.disabled).toBe(false);

    await act(async () => {
      fireEvent.click(prepare);
    });
    const postCalls = () => mockedApi.mock.calls.filter(
      ([, init]) => init?.method === 'POST',
    );
    expect(postCalls()).toHaveLength(1);
    const preparing = getByRole(container, 'button', {
      name: 'Preparing kit…',
    }) as HTMLButtonElement;
    expect(preparing.disabled).toBe(true);
    expect(download.disabled).toBe(true);

    await act(async () => {
      fireEvent.click(preparing);
      fireEvent.click(download);
    });
    expect(postCalls()).toHaveLength(1);
    expect(fetchArtifact).not.toHaveBeenCalled();

    await act(async () => {
      pendingPrepare.resolve(makeManifest('app-1', 2));
      await Promise.resolve();
    });
    await waitFor(() => {
      expect(container.textContent).toContain('Saved kit version 2');
    });
    const updatedPrepare = getByRole(container, 'button', {
      name: 'Prepare kit for review',
    }) as HTMLButtonElement;
    const updatedDownload = getByRole(container, 'button', {
      name: 'Download Follow-up draft TXT',
    }) as HTMLButtonElement;
    expect(updatedPrepare.disabled).toBe(false);
    expect(updatedDownload.disabled).toBe(false);
  });

  it('clears a fixed download error when selecting a different application kit', async () => {
    mockedApi.mockImplementation(async path => (
      String(path).includes('/app-2/')
        ? makeManifest('app-2', 2)
        : makeManifest('app-1', 1)
    ));
    const fetchArtifact = vi.fn(async () => {
      throw new Error('SYNTHETIC_DOWNLOAD_FAILURE');
    });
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
      fireEvent.click(getByRole(container, 'button', {
        name: 'Download Follow-up draft TXT',
      }));
    });
    await waitFor(() => {
      expect(getByRole(container, 'alert').textContent).toBe(DOWNLOAD_ERROR);
    });
    expect(saveArtifact).not.toHaveBeenCalled();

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
      expect(queryByRole(container, 'alert')).toBeNull();
    });
    expect(container.textContent).not.toContain(
      'could not be downloaded',
    );
  });

  it('clears a fixed download error when a newer kit version replaces the manifest', async () => {
    mockedApi.mockImplementation(async (_path, init) => (
      init?.method === 'POST'
        ? makeManifest('app-1', 2)
        : makeManifest('app-1', 1)
    ));
    const fetchArtifact = vi.fn(async () => {
      throw new Error('SYNTHETIC_DOWNLOAD_FAILURE');
    });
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
      fireEvent.click(getByRole(container, 'button', {
        name: 'Download Follow-up draft TXT',
      }));
    });
    await waitFor(() => {
      expect(getByRole(container, 'alert').textContent).toBe(DOWNLOAD_ERROR);
    });

    await act(async () => {
      fireEvent.click(getByRole(container, 'button', {
        name: 'Prepare kit for review',
      }));
    });
    await waitFor(() => {
      expect(container.textContent).toContain('Saved kit version 2');
      expect(queryByRole(container, 'alert')).toBeNull();
    });
    expect(saveArtifact).not.toHaveBeenCalled();
  });

  it('clears the fixed download error and saves bytes after a successful retry', async () => {
    mockedApi.mockImplementation(async () => makeManifest('app-1', 1));
    const fetchArtifact = vi.fn()
      .mockRejectedValueOnce(new Error('SYNTHETIC_FIRST_FAILURE'))
      .mockResolvedValueOnce(
        new Blob(['SYNTHETIC_RETRY_BYTES'], { type: 'text/plain' }),
      );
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
      fireEvent.click(getByRole(container, 'button', {
        name: 'Download Follow-up draft TXT',
      }));
    });
    await waitFor(() => {
      expect(getByRole(container, 'alert').textContent).toBe(DOWNLOAD_ERROR);
    });
    expect(saveArtifact).not.toHaveBeenCalled();
    const retry = getByRole(container, 'button', {
      name: 'Download Follow-up draft TXT',
    }) as HTMLButtonElement;
    expect(retry.disabled).toBe(false);

    await act(async () => {
      fireEvent.click(retry);
    });
    await waitFor(() => {
      expect(saveArtifact).toHaveBeenCalledTimes(1);
    });
    expect(fetchArtifact).toHaveBeenCalledTimes(2);
    expect(saveArtifact).toHaveBeenCalledWith(
      expect.any(Blob),
      'follow-up-kit-v1.txt',
    );
    expect(queryByRole(container, 'alert')).toBeNull();
  });
});
