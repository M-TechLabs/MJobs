// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getByLabelText, getByRole, getByText } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AutomationGlobalSwitches } from './automation-global-switches';

const defaults = {
  discovery_enabled: true,
  company_discovery_enabled: true,
  ai_processing_enabled: false,
  document_generation_enabled: true,
  application_prep_enabled: true,
  auto_submit_enabled: false,
};
const version = (value: string) => value.repeat(64);
const response = (profile_id: string, switches = defaults, revision = 'a') => ({
  profile_id, version: version(revision), switches,
});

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

async function render(
  profileId: string,
  request: (path: string, init?: RequestInit) => Promise<unknown>,
  profileName?: string,
) {
  await act(async () => root!.render(
    <AutomationGlobalSwitches
      profileId={profileId}
      profileName={profileName}
      request={request}
    />,
  ));
}

describe('global automation switches', () => {
  it('shows all current states and saves changes only after explicit confirmation', async () => {
    let savedSwitches = {...defaults};
    let savedVersion = version('a');
    const request = vi.fn(async (_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        const body = JSON.parse(String(init.body)) as {
          expected_version: string;
          switches: typeof defaults;
        };
        expect(body.expected_version).toBe(savedVersion);
        savedSwitches = body.switches;
        savedVersion = version('b');
        return response('profile-a', savedSwitches, 'b');
      }
      return response('profile-a', savedSwitches,
        savedVersion === version('a') ? 'a' : 'b');
    });

    await render('profile-a', request, 'Morgan Example');
    const region = getByRole(container, 'region', {name: 'Automation global switches'});
    expect(region.textContent).toContain('Morgan Example');
    expect(region.textContent).not.toContain('profile-a');
    for (const [label, enabled] of [
      ['Discovery', true], ['Company Discovery', true], ['AI Processing', false],
      ['Document Generation', true], ['Application Prep', true], ['Auto Submit', false],
    ] as const) {
      expect((getByLabelText(region, `${label} switch`) as HTMLInputElement).checked).toBe(enabled);
      expect(getByText(region, label === 'Auto Submit' ? 'Unavailable' : `${label}: ${enabled ? 'ON' : 'OFF'}`)).toBeTruthy();
    }
    expect(region.textContent).toContain(
      'External submission remains OFF. Saving preferences cannot enable auto-submit in MJobs 1.0.',
    );
    expect(getByRole(region, 'button', {name: 'Save automation switches'}).hasAttribute('disabled')).toBe(true);

    await act(async () => fireEvent.click(getByLabelText(region, 'Discovery switch')));
    await act(async () => fireEvent.click(getByLabelText(region, 'Auto Submit switch')));
    const save = getByRole(region, 'button', {name: 'Save automation switches'});
    expect(save.hasAttribute('disabled')).toBe(false);
    expect(request).toHaveBeenCalledTimes(1);

    await act(async () => fireEvent.click(save));

    expect(request).toHaveBeenCalledTimes(3);
    expect(request.mock.calls[0][0]).toBe('/profiles/profile-a/automation-switches');
    expect(request.mock.calls[1][1]?.method).toBe('PUT');
    expect(JSON.parse(String(request.mock.calls[1][1]?.body))).toEqual({
      expected_version: version('a'),
      switches: {
        ...defaults, discovery_enabled: false, auto_submit_enabled: true,
      },
    });
    expect(getByText(region, 'Discovery: OFF')).toBeTruthy();
    expect(getByText(region, 'Unavailable')).toBeTruthy();
    expect(region.textContent).not.toContain('Auto Submit: ON');
    expect((getByLabelText(region, 'Auto Submit switch') as HTMLInputElement).checked).toBe(true);
    expect(getByRole(region, 'status').textContent).toBe('Automation switches saved and reloaded.');
  });

  it('does not leak the raw profile ID when profileName is omitted', async () => {
    const request = vi.fn(async () => response('ui-audit-fictional-profile'));
    await render('ui-audit-fictional-profile', request);

    const region = getByRole(container, 'region', {name: 'Automation global switches'});
    expect(region.textContent).toContain('Selected profile');
    expect(region.textContent).not.toContain('ui-audit-fictional-profile');
  });

  it('reloads switch state when the active profile changes', async () => {
    const request = vi.fn(async (path: string): Promise<unknown> => {
      const profile = path.includes('profile-b') ? 'profile-b' : 'profile-a';
      return response(profile, {
        ...defaults,
        discovery_enabled: profile === 'profile-b',
        ai_processing_enabled: profile === 'profile-b',
      });
    });

    await render('profile-a', request, 'Profile A');
    let region = getByRole(container, 'region', {name: 'Automation global switches'});
    expect((getByLabelText(region, 'Discovery switch') as HTMLInputElement).checked).toBe(false);
    await render('profile-b', request, 'Profile B');
    region = getByRole(container, 'region', {name: 'Automation global switches'});
    expect((getByLabelText(region, 'Discovery switch') as HTMLInputElement).checked).toBe(true);
    expect((getByLabelText(region, 'AI Processing switch') as HTMLInputElement).checked).toBe(true);
  });

  it('renders a recoverable ErrorState when loading switches fails', async () => {
    let fail = true;
    const request = vi.fn(async () => {
      if (fail) throw new Error('network down');
      return response('profile-a');
    });

    await render('profile-a', request, 'Morgan Example');
    const region = getByRole(container, 'region', {name: 'Automation global switches'});
    expect(getByRole(region, 'alert').textContent).toContain(
      'Automation switches could not be loaded. Reload to check the saved state.',
    );

    fail = false;
    await act(async () => fireEvent.click(getByRole(region, 'button', {name: 'Reload saved switches'})));
    expect((getByLabelText(region, 'Discovery switch') as HTMLInputElement).checked).toBe(true);
  });

  it('does not expose editable switches without a selected profile', async () => {
    const request = vi.fn();
    await render('', request);

    const region = getByRole(container, 'region', {name: 'Automation global switches'});
    expect(region.textContent).toContain('Select a profile to manage its automation switches.');
    expect(region.querySelector('input[type="checkbox"]')).toBeNull();
    expect(request).not.toHaveBeenCalled();
  });
});
