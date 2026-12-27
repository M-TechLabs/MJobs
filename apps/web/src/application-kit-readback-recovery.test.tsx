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
  mockedApi.mockRejectedValueOnce(Object.assign(new Error('PRIVATE DETAIL'), { status: 503 }));
  mockedApi.mockRejectedValueOnce(Object.assign(new Error('missing'), { status: 404, code: 'APPLICATION_KIT_MANIFEST_NOT_FOUND' }));
  const container = document.createElement('div');
  document.body.append(container);
  const root = createRoot(container);
  try {
    await act(async () => { root.render(<ApplicationKitReview profileId="fixture" applicationId="app" />); });
    await waitFor(() => expect(getByRole(container, 'alert').textContent).toBe('The saved application kit could not be loaded. Try again.'));
    expect(container.textContent).not.toContain('PRIVATE DETAIL');
    await act(async () => { fireEvent.click(getByRole(container, 'button', { name: 'Retry loading saved kit' })); });
    await waitFor(() => expect(mockedApi).toHaveBeenCalledTimes(2));
    expect(queryByRole(container, 'alert')).toBeNull();
    expect(getByRole(container, 'button', { name: 'Prepare kit for review' })).toBeTruthy();
  } finally { await act(async () => root.unmount()); container.remove(); }
});
