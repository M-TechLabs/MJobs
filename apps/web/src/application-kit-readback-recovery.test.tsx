// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { fireEvent, getByRole, queryByRole, waitFor } from '@testing-library/dom';
import { afterEach, expect, it, vi } from 'vitest';
import { api } from './api';
import { ApplicationKitReview } from './application-kit-review';

vi.mock('./api', async importOriginal => ({ ...await importOriginal<typeof import('./api')>(), api: vi.fn() }));
const mockedApi = vi.mocked(api);
afterEach(() => { vi.unstubAllGlobals(); mockedApi.mockReset(); });

it('reports a saved-kit readback failure and lets the user retry without exposing server detail', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  let manifestCalls = 0;
  mockedApi.mockImplementation(async path => {
    if (String(path).endsWith('/application-kit-manifests/latest')) {
      manifestCalls += 1;
      if (manifestCalls === 1) throw Object.assign(new Error('PRIVATE DETAIL'), { status: 503 });
      throw Object.assign(new Error('missing'), { status: 404, code: 'APPLICATION_KIT_MANIFEST_NOT_FOUND' });
    }
    return { id: 'app', job_id: 'job', profile_version: 'v1' } as never;
  });
  const container = document.createElement('div');
  document.body.append(container);
  const root = createRoot(container);
  try {
    await act(async () => { root.render(<ApplicationKitReview profileId="fixture" applicationId="app" />); });
    await waitFor(() => expect(getByRole(container, 'alert').textContent).toBe('The saved application kit could not be loaded. Try again.'));
    expect(container.textContent).not.toContain('PRIVATE DETAIL');
    await act(async () => { fireEvent.click(getByRole(container, 'button', { name: 'Retry loading saved kit' })); });
    await waitFor(() => expect(manifestCalls).toBe(2));
    expect(queryByRole(container, 'alert')).toBeNull();
    expect(getByRole(container, 'button', { name: 'Prepare kit for review' })).toBeTruthy();
  } finally { await act(async () => root.unmount()); container.remove(); }
});

it('clears a pending prepare when the selected application changes', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  let finishPrepare!: (value: unknown) => void;
  const pending = new Promise(resolve => { finishPrepare = resolve; });
  const missing = Object.assign(new Error('missing'), { status: 404, code: 'APPLICATION_KIT_MANIFEST_NOT_FOUND' });
  mockedApi.mockImplementation((_path, init) => init?.method === 'POST' ? pending as never : Promise.reject(missing));
  const container = document.createElement('div');
  document.body.append(container);
  const root = createRoot(container);
  try {
    await act(async () => { root.render(<ApplicationKitReview profileId="fixture" applicationId="first" />); });
    await act(async () => { fireEvent.click(getByRole(container, 'button', { name: 'Prepare kit for review' })); });
    expect((getByRole(container, 'button', { name: 'Preparing kit…' }) as HTMLButtonElement).disabled).toBe(true);
    await act(async () => { root.render(<ApplicationKitReview profileId="fixture" applicationId="second" />); });
    expect((getByRole(container, 'button', { name: 'Prepare kit for review' }) as HTMLButtonElement).disabled).toBe(false);
    await act(async () => { finishPrepare({ mode: 'PREPARATION_ONLY', submission_authorized: false, send_authorized: false }); });
    expect(queryByRole(container, 'status')).toBeNull();
  } finally { await act(async () => root.unmount()); container.remove(); }
});
