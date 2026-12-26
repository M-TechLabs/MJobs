// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getByLabelText, getByRole, getByText, queryByText } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApplicationAutomationModePreference } from './application-automation-mode-preference';

const modes = [
  {mode: 'MANUAL', available: true},
  {mode: 'ASSISTED', available: true},
  {mode: 'REVIEW_BEFORE_SUBMIT', available: true},
  {mode: 'AUTO_SUBMIT', available: false, reason: 'EXTERNAL_SUBMISSION_DISABLED'},
];
const projection = (profile_id: string, application_id: string, mode: string | null = null, revision = 0) => ({
  profile_id, application_id, mode, revision, available_modes: modes, external_submission_enabled: false,
});

let container: HTMLDivElement;
let root: Root | null;

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('crypto', {randomUUID: () => 'request-id-1'});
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

async function render(profileId: string, applicationId: string,
  request: (path: string, init?: RequestInit) => Promise<unknown>) {
  await act(async () => root!.render(<ApplicationAutomationModePreference
    profileId={profileId} applicationId={applicationId} request={request} />));
}

async function click(element: HTMLElement) { await act(async () => fireEvent.click(element)); }

describe('application automation mode preference', () => {
  it('loads legacy null, exposes AUTO_SUBMIT as unavailable, and saves only after explicit action', async () => {
    let reads = 0;
    const request = vi.fn(async (_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') return {...projection('profile-a', 'application-a', 'ASSISTED', 1), replayed: false};
      reads += 1;
      return reads === 1 ? projection('profile-a', 'application-a')
        : projection('profile-a', 'application-a', 'ASSISTED', 1);
    });
    await render('profile-a', 'application-a', request);
    const region = getByRole(container, 'region', {name: 'Application automation preference'});
    expect(getByText(region, 'No automation mode preference is saved.')).toBeTruthy();
    expect(region.textContent).not.toContain('EXTERNAL_SUBMISSION_DISABLED');
    expect(region.textContent).toContain('Auto-submit is unavailable in MJobs 1.0.');
    expect(region.textContent).toContain('80/100');
    expect(region.textContent).toContain('96/100');
    expect(region.textContent).toContain('submit it yourself');
    expect(region.textContent).toContain('Application actions still use their own approval controls.');
    const select = getByLabelText(region, 'Preferred application mode') as HTMLSelectElement;
    expect(select.querySelector('option[value="AUTO_SUBMIT"]')?.hasAttribute('disabled')).toBe(true);
    const save = getByRole(region, 'button', {name: 'Save preference'}) as HTMLButtonElement;
    expect(save.disabled).toBe(true);
    await act(async () => fireEvent.change(select, {target: {value: 'ASSISTED'}}));
    expect(save.disabled).toBe(false);
    expect(request).toHaveBeenCalledTimes(1);
    await click(save);
    expect(request).toHaveBeenCalledTimes(3);
    expect(request.mock.calls[0][0]).toBe('/profiles/profile-a/applications/application-a/automation-mode');
    expect(request.mock.calls[1][1]?.method).toBe('PUT');
    expect(JSON.parse(String(request.mock.calls[1][1]?.body))).toEqual({
      mode: 'ASSISTED', expected_revision: 0, request_id: 'request-id-1',
    });
    expect(getByRole(region, 'status').textContent).toBe('Preference saved.');
    expect(region.textContent).toContain('Profile profile-a · application application-a');
  });

  it('reuses the exact request id and body when save may have committed but readback failed', async () => {
    let gets = 0;
    let puts = 0;
    const request = vi.fn(async (_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        puts += 1;
        return {...projection('profile-a', 'application-a', 'REVIEW_BEFORE_SUBMIT', 1), replayed: puts > 1};
      }
      gets += 1;
      if (gets === 2) throw new Error('ambiguous readback failure');
      return gets === 1 ? projection('profile-a', 'application-a')
        : projection('profile-a', 'application-a', 'REVIEW_BEFORE_SUBMIT', 1);
    });
    await render('profile-a', 'application-a', request);
    const region = getByRole(container, 'region', {name: 'Application automation preference'});
    const select = getByLabelText(region, 'Preferred application mode');
    await act(async () => fireEvent.change(select, {target: {value: 'REVIEW_BEFORE_SUBMIT'}}));
    await click(getByRole(region, 'button', {name: 'Save preference'}));
    expect(getByRole(region, 'alert').textContent).toContain('could not be confirmed');
    await click(getByRole(region, 'button', {name: 'Save preference'}));
    const bodies = request.mock.calls.filter(([, init]) => init?.method === 'PUT')
      .map(([, init]) => JSON.parse(String(init?.body)));
    expect(bodies).toHaveLength(2);
    expect(bodies[0]).toEqual(bodies[1]);
    expect(bodies[0]).toEqual({mode: 'REVIEW_BEFORE_SUBMIT', expected_revision: 0, request_id: 'request-id-1'});
    expect(getByRole(region, 'status').textContent).toBe('Preference saved.');
  });

  it('aborts old profile writes and prevents stale completion from issuing a readback', async () => {
    let resolveWrite!: (value: unknown) => void;
    let signal: AbortSignal | undefined;
    const pending = new Promise<unknown>(resolve => { resolveWrite = resolve; });
    const request = vi.fn((path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') { signal = init.signal ?? undefined; return pending; }
      const profile = path.includes('/profiles/other/') ? 'other' : 'profile-a';
      return Promise.resolve(projection(profile, 'application-a'));
    });
    await render('profile-a', 'application-a', request);
    let region = getByRole(container, 'region', {name: 'Application automation preference'});
    await act(async () => fireEvent.change(getByLabelText(region, 'Preferred application mode'), {target: {value: 'ASSISTED'}}));
    await click(getByRole(region, 'button', {name: 'Save preference'}));
    expect(signal?.aborted).toBe(false);
    await render('other', 'application-a', request);
    expect(signal?.aborted).toBe(true);
    await act(async () => resolveWrite({...projection('profile-a', 'application-a', 'ASSISTED', 1), replayed: false}));
    region = getByRole(container, 'region', {name: 'Application automation preference'});
    expect(region.textContent).toContain('Profile other · application application-a');
    expect(queryByText(region, 'Preference saved.')).toBeNull();
    expect(request.mock.calls.filter(([path, init]) => path.startsWith('/profiles/profile-a/') && !init?.method))
      .toHaveLength(1);
    expect(request.mock.calls.filter(([path, init]) => path.startsWith('/profiles/other/') && !init?.method))
      .toHaveLength(1);
  });

  it('aborts an in-flight GET when the preference editor unmounts', async () => {
    let resolveGet!: (value: unknown) => void;
    let signal: AbortSignal | undefined;
    const pending = new Promise<unknown>(resolve => { resolveGet = resolve; });
    const request = vi.fn((_path: string, init?: RequestInit) => {
      signal = init?.signal ?? undefined;
      return pending;
    });
    await render('profile-a', 'application-a', request);
    await act(async () => root!.unmount());
    root = null;
    expect(signal?.aborted).toBe(true);
    await act(async () => resolveGet(projection('profile-a', 'application-a')));
    expect(container.textContent).toBe('');
  });

  it('does not reveal the first profile state during an A-B-A scope cycle', async () => {
    let aReads = 0;
    let resolveSecondA!: (value: unknown) => void;
    const secondA = new Promise<unknown>(resolve => { resolveSecondA = resolve; });
    const request = vi.fn((path: string): Promise<unknown> => {
      if (path.includes('/profiles/other/')) return Promise.resolve(projection('other', 'application-a'));
      aReads += 1;
      return aReads === 1 ? Promise.resolve(projection('profile-a', 'application-a', 'MANUAL', 1)) : secondA;
    });
    await render('profile-a', 'application-a', request);
    expect((getByLabelText(container, 'Preferred application mode') as HTMLSelectElement).value).toBe('MANUAL');
    await render('other', 'application-a', request);
    await render('profile-a', 'application-a', request);
    expect(getByRole(container, 'status').textContent).toContain('Loading saved preference');
    expect(queryByText(container, 'Profile profile-a · application application-a')).toBeNull();
    await act(async () => resolveSecondA(projection('profile-a', 'application-a', 'ASSISTED', 2)));
    expect((getByLabelText(container, 'Preferred application mode') as HTMLSelectElement).value).toBe('ASSISTED');
    expect(aReads).toBe(2);
  });

  it('fails closed when a response belongs to another application', async () => {
    const request = vi.fn().mockResolvedValue(projection('profile-a', 'wrong-application'));
    await render('profile-a', 'application-a', request);
    expect(getByRole(container, 'alert').textContent).toContain('could not be loaded');
    expect(queryByText(container, 'Save preference')).toBeNull();
  });
});
