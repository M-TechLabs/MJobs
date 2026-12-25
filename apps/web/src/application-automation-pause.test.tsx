// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getByRole } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApplicationAutomationPauseControl } from './application-automation-pause';

const initial = {
  profile_id: 'profile/a', application_id: 'application&b', paused: false,
  daily_limit: 10, submission_enabled: false as const,
};

let container: HTMLDivElement;
let root: Root | null;

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('crypto', { randomUUID: () => 'pause-request-1' });
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  root = null;
  container.remove();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

async function render(request: (path: string, init?: RequestInit) => Promise<unknown>, disabled = false) {
  await act(async () => root!.render(<ApplicationAutomationPauseControl
    profileId={initial.profile_id} applicationId={initial.application_id} request={request} disabled={disabled}
  />));
}

async function click(button: HTMLElement) {
  await act(async () => fireEvent.click(button));
}

describe('per-application automation pause control', () => {
  it('loads durable state, pauses, confirms readback, and resumes the same application', async () => {
    let paused = false;
    const request = vi.fn(async (_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        const body = JSON.parse(String(init.body)) as { paused: boolean; daily_limit: number };
        paused = body.paused;
        expect(body.daily_limit).toBe(10);
        return { ...initial, paused };
      }
      return { ...initial, paused };
    });

    await render(request);
    const region = getByRole(container, 'region', { name: 'Application automation pause' });
    expect(getByRole(region, 'button', { name: 'Pause application' })).toBeTruthy();
    expect(request.mock.calls[0][0]).toBe(
      '/profiles/profile%2Fa/applications/application%26b/controlled-dry-run/controls',
    );
    expect(request.mock.calls[0][1]?.method).toBe('GET');

    await click(getByRole(region, 'button', { name: 'Pause application' }));
    expect(JSON.parse(String(request.mock.calls[1][1]?.body))).toEqual({
      request_id: 'pause-request-1', paused: true, daily_limit: 10,
    });
    expect(request.mock.calls[2][1]?.method).toBe('GET');
    expect(getByRole(region, 'button', { name: 'Resume application' })).toBeTruthy();
    expect(region.textContent).toContain('Application automation paused.');

    await click(getByRole(region, 'button', { name: 'Resume application' }));
    expect(JSON.parse(String(request.mock.calls[3][1]?.body)).paused).toBe(false);
    expect(getByRole(region, 'button', { name: 'Pause application' })).toBeTruthy();
    expect(region.textContent).toContain('Application automation resumed.');
  });

  it('fails closed on a wrong-scope control response and does not offer a toggle', async () => {
    const request = vi.fn(async () => ({ ...initial, application_id: 'another-application' }));
    await render(request);

    const region = getByRole(container, 'region', { name: 'Application automation pause' });
    expect(getByRole(region, 'alert').textContent).toContain('state could not be checked');
    expect(region.querySelector('button')).toBeNull();
  });

  it('keeps the control disabled when its containing application view is busy', async () => {
    const request = vi.fn(async () => initial);
    await render(request, true);

    expect((getByRole(container, 'button', { name: 'Pause application' }) as HTMLButtonElement).disabled).toBe(true);
    expect(request).toHaveBeenCalledTimes(1);
  });
});
