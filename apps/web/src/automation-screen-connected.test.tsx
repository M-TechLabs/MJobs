// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getByRole } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AutomationScreenConnected } from './automation-screen-connected';
import type { AutomationScreenConnectedProps } from './automation-screen-connected';

let container: HTMLDivElement;
let root: Root | null;

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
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

async function settle(ticks = 12) {
  await act(async () => {
    for (let index = 0; index < ticks; index += 1) await Promise.resolve();
  });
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

function baseProps(overrides: Partial<AutomationScreenConnectedProps> = {}): AutomationScreenConnectedProps {
  return {
    profileId: 'profile-a',
    profileName: 'Morgan Example',
    schedulerReady: true,
    queueDepth: { queued: 0, running: 0, total: 0 },
    pendingApplications: 0,
    dailySubmissionCount: 0,
    countScope: 'selected profile',
    externalSubmissionEnabled: false,
    limits: { hourly: 3, daily: 10, company: 1 },
    sourceSchedules: [],
    savedSearchSchedules: [],
    companySchedules: [{
      id: 'source-a',
      companyId: 'company/a',
      companyName: 'Example Systems',
      enabled: true,
      intervalSeconds: 3600,
      status: 'SCHEDULED',
      nextDue: '2026-12-26T12:00:00Z',
    }],
    ...overrides,
  };
}

function stateFor(
  profileId = 'profile-a', companyId = 'company/a', paused = false, revision = 0,
) {
  return {
    profile_id: profileId,
    company_id: companyId,
    paused,
    revision,
    reason: null,
    updated_at: null,
  };
}

async function render(props: AutomationScreenConnectedProps) {
  await act(async () => root!.render(<AutomationScreenConnected {...props} />));
  await settle();
}

function pauseButton(name: string): HTMLButtonElement {
  return getByRole(container, 'button', { name }) as HTMLButtonElement;
}

describe('connected Automation company pause', () => {
  it('loads, pauses with expected revision, and confirms readback through authoritative company_id', async () => {
    let saved = stateFor('profile-a', 'company/a', false, 2);
    const request = vi.fn(async (_path: string, init?: RequestInit) => {
      if (init?.method === 'PUT') {
        const body = JSON.parse(String(init.body)) as { paused: boolean; expected_revision: number };
        expect(body).toEqual({ paused: true, expected_revision: 2 });
        saved = { ...saved, paused: body.paused, revision: body.expected_revision + 1 };
        return saved;
      }
      return saved;
    });
    await render(baseProps({ request }));
    expect(request).toHaveBeenCalledTimes(1);
    expect(request.mock.calls[0][0]).toBe('/profiles/profile-a/companies/company%2Fa/pause');
    expect(request.mock.calls[0][1]).toEqual({ method: 'GET', cache: 'no-store' });

    const button = pauseButton('Pause all automation for Example Systems');
    expect(button.disabled).toBe(false);
    await act(async () => fireEvent.click(button));
    await settle();

    expect(request.mock.calls.map(call => call[1]?.method ?? 'GET')).toEqual(['GET', 'PUT', 'GET']);
    for (const call of request.mock.calls) {
      expect(call[0]).not.toContain('source-a');
      expect(call[0]).toBe('/profiles/profile-a/companies/company%2Fa/pause');
    }
    const table = getByRole(container, 'table', { name: 'Company discovery schedule' });
    expect(table.textContent).toContain('Company paused');
    expect(table.textContent).toContain('PAUSED');
    expect(container.textContent).toContain('Company-wide pause');
    expect(container.textContent).toContain('associated profiles');
    expect(container.textContent).toContain('Source-level pauses, monitoring settings');
    expect(container.textContent).toContain('External submission remains OFF');
    expect(pauseButton('Resume all automation for Example Systems')).toBeTruthy();
  });

  it('ignores an original profile read that resolves after an A to B to A activation', async () => {
    const originalRead = deferred<unknown>();
    let profileAGets = 0;
    let saved = stateFor('profile-a', 'company/a', false, 7);
    const request = vi.fn(async (path: string, init?: RequestInit) => {
      if (path.startsWith('/profiles/profile-a/')) {
        if (init?.method === 'PUT') {
          const body = JSON.parse(String(init.body)) as { paused: boolean; expected_revision: number };
          expect(body).toEqual({ paused: true, expected_revision: 7 });
          saved = { ...saved, paused: body.paused, revision: body.expected_revision + 1 };
          return saved;
        }
        profileAGets += 1;
        if (profileAGets === 1) return originalRead.promise;
        return saved;
      }
      if (path.startsWith('/profiles/profile-b/')) {
        return stateFor('profile-b', 'company/a', false, 0);
      }
      throw new Error(`unexpected request ${path}`);
    });
    await render(baseProps({ request, profileId: 'profile-a' }));
    expect(pauseButton('Pause all automation for Example Systems').disabled).toBe(true);

    await act(async () => root!.render(
      <AutomationScreenConnected {...baseProps({ request, profileId: 'profile-b' })} />,
    ));
    await settle();
    expect(pauseButton('Pause all automation for Example Systems').disabled).toBe(false);

    await act(async () => root!.render(
      <AutomationScreenConnected {...baseProps({ request, profileId: 'profile-a' })} />,
    ));
    await settle();
    expect(profileAGets).toBe(2);
    expect(pauseButton('Pause all automation for Example Systems').disabled).toBe(false);

    await act(async () => {
      originalRead.resolve(stateFor('profile-a', 'company/a', true, 1));
      for (let index = 0; index < 12; index += 1) await Promise.resolve();
    });
    await settle();
    const table = getByRole(container, 'table', { name: 'Company discovery schedule' });
    expect(table.textContent).not.toContain('Company paused');
    expect(pauseButton('Pause all automation for Example Systems').disabled).toBe(false);

    await act(async () => fireEvent.click(
      pauseButton('Pause all automation for Example Systems'),
    ));
    await settle();
    const putBodies = request.mock.calls
      .filter(([, init]) => init?.method === 'PUT')
      .map(([, init]) => JSON.parse(String(init?.body)));
    expect(putBodies).toEqual([{ paused: true, expected_revision: 7 }]);
    expect(table.textContent).toContain('Company paused');
  });

  it('refreshes the live associated peer after a pending shared company write settles', async () => {
    let shared = stateFor('profile-a', 'company/a', false, 0);
    const delayedPut = deferred<unknown>();
    const peerInitialRead = deferred<unknown>();
    let profileAGets = 0;
    let profileBGets = 0;
    let puts = 0;
    const request = vi.fn(async (path: string, init?: RequestInit) => {
      const profileId = path.includes('/profiles/profile-b/') ? 'profile-b' : 'profile-a';
      if (init?.method === 'PUT') {
        puts += 1;
        const body = JSON.parse(String(init.body)) as { paused: boolean; expected_revision: number };
        if (body.paused) {
          expect(body).toEqual({ paused: true, expected_revision: 0 });
          return delayedPut.promise.then(() => {
            shared = { ...shared, paused: true, revision: 1 };
            return stateFor('profile-a', shared.company_id, true, 1);
          });
        }
        expect(body).toEqual({ paused: false, expected_revision: 1 });
        shared = { ...shared, paused: false, revision: 2 };
        return stateFor('profile-b', shared.company_id, false, 2);
      }
      if (profileId === 'profile-a') profileAGets += 1;
      else {
        profileBGets += 1;
        if (profileBGets === 1) return peerInitialRead.promise;
      }
      return stateFor(profileId, shared.company_id, shared.paused, shared.revision);
    });
    await render(baseProps({ request, profileId: 'profile-a' }));
    const table = getByRole(container, 'table', { name: 'Company discovery schedule' });
    await act(async () => fireEvent.click(
      pauseButton('Pause all automation for Example Systems'),
    ));
    await settle(4);
    expect(puts).toBe(1);
    expect(profileAGets).toBe(1);

    await act(async () => root!.render(
      <AutomationScreenConnected {...baseProps({ request, profileId: 'profile-b' })} />,
    ));
    await settle();
    expect(profileBGets).toBe(1);
    expect(table.textContent).not.toContain('Company paused');
    expect(pauseButton('Pause all automation for Example Systems').disabled).toBe(true);

    await act(async () => {
      delayedPut.resolve(undefined);
      for (let index = 0; index < 30; index += 1) await Promise.resolve();
    });
    await settle();
    expect(puts).toBe(1);
    expect(profileBGets).toBe(2);
    expect(table.textContent).toContain('Company paused');
    expect(table.textContent).not.toContain('could not be confirmed');
    expect(table.querySelector('[role="alert"]')).toBeNull();
    await act(async () => {
      peerInitialRead.resolve(stateFor('profile-b', 'company/a', false, 0));
      for (let index = 0; index < 12; index += 1) await Promise.resolve();
    });
    await settle();
    expect(profileBGets).toBe(2);
    expect(table.textContent).toContain('Company paused');
    const resume = pauseButton('Resume all automation for Example Systems');
    expect(resume.disabled).toBe(false);

    await act(async () => fireEvent.click(resume));
    await settle();
    expect(puts).toBe(2);
    expect(request.mock.calls.filter(([, init]) => init?.method === 'PUT').map(
      ([, init]) => JSON.parse(String(init?.body)),
    )).toEqual([
      { paused: true, expected_revision: 0 },
      { paused: false, expected_revision: 1 },
    ]);
    expect(table.textContent).toContain('Enabled');
  });

  it('does not apply a stale write completion after an A to B to A activation or report a failure', async () => {
    let shared = stateFor('profile-a', 'company/a', false, 0);
    const delayedPut = deferred<unknown>();
    let profileAGets = 0;
    let puts = 0;
    const request = vi.fn(async (path: string, init?: RequestInit) => {
      const profileId = path.includes('/profiles/profile-b/') ? 'profile-b' : 'profile-a';
      if (init?.method === 'PUT') {
        puts += 1;
        const body = JSON.parse(String(init.body)) as { paused: boolean; expected_revision: number };
        if (puts === 1) {
          expect(body).toEqual({ paused: true, expected_revision: 0 });
          return delayedPut.promise;
        }
        expect(body).toEqual({ paused: true, expected_revision: 4 });
        shared = { ...shared, paused: true, revision: 5 };
        return stateFor('profile-a', shared.company_id, true, 5);
      }
      if (profileId === 'profile-a') profileAGets += 1;
      return stateFor(profileId, shared.company_id, shared.paused, shared.revision);
    });
    await render(baseProps({ request, profileId: 'profile-a' }));
    await act(async () => fireEvent.click(
      pauseButton('Pause all automation for Example Systems'),
    ));
    await settle(4);
    expect(puts).toBe(1);
    expect(profileAGets).toBe(1);

    await act(async () => root!.render(
      <AutomationScreenConnected {...baseProps({ request, profileId: 'profile-b' })} />,
    ));
    await settle();
    await act(async () => root!.render(
      <AutomationScreenConnected {...baseProps({ request, profileId: 'profile-a' })} />,
    ));
    await settle();
    expect(profileAGets).toBe(2);
    shared = stateFor('profile-a', 'company/a', false, 4);
    await act(async () => {
      delayedPut.resolve(stateFor('profile-a', 'company/a', true, 1));
      for (let index = 0; index < 30; index += 1) await Promise.resolve();
    });
    await settle();
    expect(puts).toBe(1);
    expect(profileAGets).toBe(3);
    const table = getByRole(container, 'table', { name: 'Company discovery schedule' });
    expect(table.textContent).toContain('Enabled');
    expect(table.textContent).not.toContain('Company paused');
    expect(table.textContent).not.toContain('could not be confirmed');
    expect(table.querySelector('[role="alert"]')).toBeNull();
    expect(pauseButton('Pause all automation for Example Systems').disabled).toBe(false);

    await act(async () => fireEvent.click(
      pauseButton('Pause all automation for Example Systems'),
    ));
    await settle();
    expect(puts).toBe(2);
    expect(table.textContent).toContain('Company paused');
  });

  it('shows a per-profile refusal without offering a toggle after switching profiles', async () => {
    const request = vi.fn(async (path: string, _init?: RequestInit) => {
      if (path.includes('/profiles/profile-b/')) {
        throw Object.assign(new Error('not found'), { status: 404, code: 'COMPANY_NOT_FOUND' });
      }
      return stateFor('profile-a', 'company/a', false, 0);
    });
    await render(baseProps({ request }));
    expect(pauseButton('Pause all automation for Example Systems').disabled).toBe(false);
    const writesBefore = request.mock.calls.filter(([, init]) => init?.method === 'PUT').length;

    await act(async () => root!.render(<AutomationScreenConnected
      {...baseProps({ profileId: 'profile-b', request })}
    />));
    await settle();
    expect(request.mock.calls.some(([path]) =>
      path === '/profiles/profile-b/companies/company%2Fa/pause')).toBe(true);
    const table = getByRole(container, 'table', { name: 'Company discovery schedule' });
    expect(table.textContent).toContain('Unavailable for this profile');
    expect(table.querySelector('[role="alert"]')?.textContent).toContain(
      'Company-wide pause is unavailable for this profile.',
    );
    expect(table.querySelector('button')).toBeNull();
    expect(request.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(writesBefore);
  });

  it('reloads the latest state after a stale revision conflict and retries with the new revision', async () => {
    let saved = stateFor('profile-a', 'company/a', true, 1);
    let conflictOnNextWrite = true;
    const request = vi.fn(async (_path: string, init?: RequestInit) => {
      if (init?.method === 'PUT') {
        if (conflictOnNextWrite) {
          conflictOnNextWrite = false;
          saved = { ...saved, paused: false, revision: 2 };
          throw Object.assign(new Error('conflict'), {
            status: 409, code: 'COMPANY_PAUSE_REVISION_CONFLICT',
          });
        }
        const body = JSON.parse(String(init.body)) as { paused: boolean; expected_revision: number };
        saved = { ...saved, paused: body.paused, revision: body.expected_revision + 1 };
        return saved;
      }
      return saved;
    });
    await render(baseProps({ request }));
    await act(async () => fireEvent.click(
      pauseButton('Resume all automation for Example Systems'),
    ));
    await settle();

    expect(request.mock.calls.map(call => call[1]?.method ?? 'GET')).toEqual(['GET', 'PUT', 'GET']);
    expect(container.querySelector('.automation-company-pause-message[role="status"]')?.textContent).toContain(
      'Reloaded the latest state before retrying.',
    );
    const table = getByRole(container, 'table', { name: 'Company discovery schedule' });
    expect(table.textContent).not.toContain('Company paused');
    expect(table.textContent).toContain('Enabled');
    expect(pauseButton('Pause all automation for Example Systems')).toBeTruthy();

    await act(async () => fireEvent.click(
      pauseButton('Pause all automation for Example Systems'),
    ));
    await settle();
    expect(request.mock.calls.map(call => call[1]?.method ?? 'GET')).toEqual([
      'GET', 'PUT', 'GET', 'PUT', 'GET',
    ]);
    const putBodies = request.mock.calls
      .filter(([, init]) => init?.method === 'PUT')
      .map(([, init]) => JSON.parse(String(init?.body)));
    expect(putBodies).toEqual([
      { paused: false, expected_revision: 1 },
      { paused: true, expected_revision: 2 },
    ]);
    expect(getByRole(container, 'table', { name: 'Company discovery schedule' }).textContent)
      .toContain('Company paused');
  });

  it('resumes once and ignores duplicate clicks while a write is in flight', async () => {
    let saved = stateFor('profile-a', 'company/a', true, 1);
    const request = vi.fn(async (_path: string, init?: RequestInit) => {
      if (init?.method === 'PUT') {
        const body = JSON.parse(String(init.body)) as { paused: boolean; expected_revision: number };
        expect(body).toEqual({ paused: false, expected_revision: 1 });
        saved = { ...saved, paused: false, revision: 2 };
        return saved;
      }
      return saved;
    });
    await render(baseProps({ request }));
    const button = pauseButton('Resume all automation for Example Systems');
    await act(async () => {
      fireEvent.click(button);
      fireEvent.click(button);
      for (let index = 0; index < 12; index += 1) await Promise.resolve();
    });
    await settle();

    expect(request.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(1);
    expect(request.mock.calls.map(call => call[1]?.method ?? 'GET')).toEqual(['GET', 'PUT', 'GET']);
    expect(getByRole(container, 'table', { name: 'Company discovery schedule' }).textContent)
      .toContain('Enabled');
    expect(pauseButton('Pause all automation for Example Systems')).toBeTruthy();
  });

  it('never calls the API for a schedule without an authoritative companyId', async () => {
    const request = vi.fn(async () => stateFor());
    await render(baseProps({
      request,
      companySchedules: [{
        id: 'source-only',
        companyName: 'Unmapped Company',
        enabled: true,
        intervalSeconds: 3600,
        status: 'HEALTHY',
        nextDue: '2026-12-26T12:00:00Z',
      }],
    }));
    expect(request).not.toHaveBeenCalled();
    const table = getByRole(container, 'table', { name: 'Company discovery schedule' });
    expect(table.textContent).toContain('Company ID unavailable');
    expect(table.querySelector('button')).toBeNull();
  });

  it('fails closed without calling the API when no profile is selected', async () => {
    const request = vi.fn(async () => stateFor());
    await render(baseProps({ request, profileId: '' }));
    expect(request).not.toHaveBeenCalled();
    const table = getByRole(container, 'table', { name: 'Company discovery schedule' });
    expect(table.textContent).toContain('Unavailable for this profile');
    expect(table.querySelector('[role="alert"]')?.textContent).toContain(
      'Select a profile to manage company-wide pause.',
    );
    expect(table.querySelector('button')).toBeNull();
  });

  it('keeps a pending shared write disabled across a route remount and reloads the live peer', async () => {
    let shared = stateFor('profile-a', 'company/a', false, 0);
    const delayedPut = deferred<unknown>();
    let puts = 0;
    let peerGets = 0;
    const request = vi.fn(async (path: string, init?: RequestInit) => {
      const profileId = path.includes('/profiles/peer/') ? 'peer' : 'profile-a';
      if (init?.method === 'PUT') {
        puts += 1;
        const body = JSON.parse(String(init.body)) as { paused: boolean; expected_revision: number };
        if (puts === 1) {
          expect(body).toEqual({ paused: true, expected_revision: 0 });
          return delayedPut.promise.then(() => {
            shared = { ...shared, paused: true, revision: 1 };
            return stateFor('profile-a', shared.company_id, true, 1);
          });
        }
        expect(body).toEqual({ paused: false, expected_revision: 1 });
        shared = { ...shared, paused: false, revision: 2 };
        return stateFor('peer', shared.company_id, false, 2);
      }
      if (profileId === 'peer') peerGets += 1;
      return stateFor(profileId, shared.company_id, shared.paused, shared.revision);
    });
    await render(baseProps({ request, profileId: 'profile-a' }));
    await act(async () => fireEvent.click(
      pauseButton('Pause all automation for Example Systems'),
    ));
    await settle(4);
    expect(puts).toBe(1);

    await act(async () => root!.render(null));
    await act(async () => root!.render(
      <AutomationScreenConnected {...baseProps({ request, profileId: 'peer' })} />,
    ));
    await settle();
    expect(peerGets).toBe(1);
    const table = getByRole(container, 'table', { name: 'Company discovery schedule' });
    expect(table.textContent).not.toContain('Company paused');
    const peerButton = pauseButton('Pause all automation for Example Systems');
    expect(peerButton.disabled).toBe(true);
    peerButton.disabled = false;
    await act(async () => fireEvent.click(peerButton));
    await settle();
    expect(puts).toBe(1);

    await act(async () => {
      delayedPut.resolve(undefined);
      for (let index = 0; index < 30; index += 1) await Promise.resolve();
    });
    await settle();
    expect(puts).toBe(1);
    expect(peerGets).toBe(2);
    expect(table.textContent).toContain('Company paused');
    expect(table.textContent).not.toContain('could not be confirmed');
    expect(table.querySelector('[role="alert"]')).toBeNull();
    const resume = pauseButton('Resume all automation for Example Systems');
    expect(resume.disabled).toBe(false);

    await act(async () => fireEvent.click(resume));
    await settle();
    expect(puts).toBe(2);
    expect(request.mock.calls.filter(([, init]) => init?.method === 'PUT').map(
      ([, init]) => JSON.parse(String(init?.body)),
    )).toEqual([
      { paused: true, expected_revision: 0 },
      { paused: false, expected_revision: 1 },
    ]);
    expect(table.textContent).toContain('Enabled');
  });

  it('scopes pending shared writes by client identity and authoritative company key', async () => {
    const delayedPut = deferred<unknown>();
    const requestA = vi.fn(async (path: string, init?: RequestInit) => {
      if (init?.method === 'PUT') {
        expect(JSON.parse(String(init.body))).toEqual({ paused: true, expected_revision: 0 });
        return delayedPut.promise.then(() => stateFor('profile-a', 'company/a', true, 1));
      }
      const companyId = path.includes('company%2Fb') ? 'company/b' : 'company/a';
      return stateFor('profile-a', companyId, false, 0);
    });
    const requestB = vi.fn(async (_path: string, init?: RequestInit) => {
      if (init?.method === 'PUT') throw new Error('unexpected write for another client');
      return stateFor('profile-a', 'company/a', false, 0);
    });
    const twoCompanies = [
      {
        id: 'source-a', companyId: 'company/a', companyName: 'Example Systems',
        enabled: true, intervalSeconds: 3600, status: 'SCHEDULED',
        nextDue: '2026-12-26T12:00:00Z',
      },
      {
        id: 'source-b', companyId: 'company/b', companyName: 'Other Systems',
        enabled: true, intervalSeconds: 3600, status: 'SCHEDULED',
        nextDue: '2026-12-26T12:00:00Z',
      },
    ];
    await render(baseProps({ request: requestA, companySchedules: twoCompanies }));
    await act(async () => fireEvent.click(
      pauseButton('Pause all automation for Example Systems'),
    ));
    await settle(4);
    expect(pauseButton('Pause all automation for Other Systems').disabled).toBe(false);

    await act(async () => root!.render(null));
    await act(async () => root!.render(
      <AutomationScreenConnected
        {...baseProps({ request: requestB, companySchedules: twoCompanies })}
      />,
    ));
    await settle();
    expect(requestB).toHaveBeenCalled();
    expect(requestB.mock.calls.every(([, init]) => init?.method !== 'PUT')).toBe(true);
    expect(pauseButton('Pause all automation for Example Systems').disabled).toBe(false);
    await act(async () => {
      delayedPut.resolve(undefined);
      for (let index = 0; index < 12; index += 1) await Promise.resolve();
    });
    await settle();
  });
});
