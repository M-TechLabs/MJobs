// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getByLabelText, getByRole, getByText, queryByText } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  SourceSubmissionPolicyEditor,
  type SourceSubmissionPolicyValue,
} from './source-submission-policy';

const version = (value: string) => value.repeat(64);
const initialPolicy: SourceSubmissionPolicyValue = {
  sources: {
    greenhouse: {autofill: true, autosubmit: true},
    lever: {autofill: true, autosubmit: true},
    workday: {autofill: true, autosubmit: false},
  },
  unknown: {autofill: true, autosubmit: false},
};
const response = (
  profile_id: string,
  policy: SourceSubmissionPolicyValue = initialPolicy,
  revision = 'a',
  external_submission_enabled = false,
) => ({
  profile_id,
  version: version(revision),
  policy,
  external_submission_enabled,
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
    <SourceSubmissionPolicyEditor
      profileId={profileId}
      profileName={profileName}
      request={request}
    />,
  ));
}

describe('source submission policy editor', () => {
  it('loads the saved policy, keeps external submission visibly OFF, and hides the raw profile ID', async () => {
    const request = vi.fn(async (_path: string) => response('profile-a'));
    await render('profile-a', request, 'Morgan Example');

    const region = getByRole(container, 'region', {name: 'Source submission policy'});
    expect(region.textContent).toContain('Morgan Example');
    expect(region.textContent).not.toContain('profile-a');
    expect(region.textContent).toContain('External submission OFF');
    expect(region.textContent).toContain('not submission consent');
    expect(region.textContent).toContain('Auto-submit is unavailable in MJobs 1.0');
    for (const [label, checked] of [
      ['greenhouse autofill', true],
      ['greenhouse autosubmit', true],
      ['lever autofill', true],
      ['lever autosubmit', true],
      ['workday autofill', true],
      ['workday autosubmit', false],
      ['Unknown fallback autofill', true],
      ['Unknown fallback autosubmit', false],
    ] as const) {
      expect((getByLabelText(region, label) as HTMLInputElement).checked).toBe(checked);
    }
    expect(region.textContent).toContain('3 configured sources');
    expect(region.textContent).toContain('Unknown');
    expect(region.textContent).toContain('Fallback for unlisted or unrecognized providers');
    expect(
      getByRole(region, 'button', {name: 'Save source policy'}).hasAttribute('disabled'),
    ).toBe(true);
    expect(request).toHaveBeenCalledTimes(1);
    expect(request.mock.calls[0][0]).toBe('/profiles/profile-a/source-submission-policy');
  });

  it('edits, adds, removes rows, saves with expected_version, and verifies readback', async () => {
    let savedPolicy: SourceSubmissionPolicyValue = {
      sources: {
        greenhouse: {...initialPolicy.sources.greenhouse},
        lever: {...initialPolicy.sources.lever},
        workday: {...initialPolicy.sources.workday},
      },
      unknown: {...initialPolicy.unknown},
    };
    let savedVersion = version('a');
    const request = vi.fn(async (_path: string, init?: RequestInit): Promise<unknown> => {
      if (init?.method === 'PUT') {
        const body = JSON.parse(String(init.body)) as {
          expected_version: string;
          policy: SourceSubmissionPolicyValue;
        };
        expect(body.expected_version).toBe(savedVersion);
        savedPolicy = body.policy;
        savedVersion = version('b');
        return response('profile-a', savedPolicy, 'b');
      }
      return response('profile-a', savedPolicy, savedVersion === version('a') ? 'a' : 'b');
    });

    await render('profile-a', request, 'Morgan Example');
    const region = getByRole(container, 'region', {name: 'Source submission policy'});

    await act(async () => fireEvent.click(getByLabelText(region, 'greenhouse autosubmit')));
    await act(async () => fireEvent.click(getByLabelText(region, 'workday autosubmit')));
    await act(async () => fireEvent.click(getByLabelText(region, 'Unknown fallback autofill')));
    await act(async () => fireEvent.click(getByRole(region, 'button', {name: 'Remove lever row'})));
    await act(async () => fireEvent.change(
      getByLabelText(region, 'New source provider'), {target: {value: '  Ashby  '}},
    ));
    await act(async () => fireEvent.click(getByRole(region, 'button', {name: 'Add source row'})));

    expect(getByText(region, 'Unsaved source policy changes.')).toBeTruthy();
    expect((getByLabelText(region, 'ashby autofill') as HTMLInputElement).checked).toBe(true);
    expect((getByLabelText(region, 'ashby autosubmit') as HTMLInputElement).checked).toBe(false);
    expect(request).toHaveBeenCalledTimes(1);

    const save = getByRole(region, 'button', {name: 'Save source policy'});
    expect(save.hasAttribute('disabled')).toBe(false);
    await act(async () => fireEvent.click(save));

    expect(request).toHaveBeenCalledTimes(3);
    expect(request.mock.calls[1][1]?.method).toBe('PUT');
    expect(JSON.parse(String(request.mock.calls[1][1]?.body))).toEqual({
      expected_version: version('a'),
      policy: {
        sources: {
          ashby: {autofill: true, autosubmit: false},
          greenhouse: {autofill: true, autosubmit: false},
          workday: {autofill: true, autosubmit: true},
        },
        unknown: {autofill: false, autosubmit: false},
      },
    });
    expect(request.mock.calls[2][0]).toBe('/profiles/profile-a/source-submission-policy');
    expect(getByRole(region, 'status').textContent).toBe(
      'Source submission policy saved and reloaded.',
    );
    expect(getByRole(region, 'button', {name: 'Save source policy'}).hasAttribute('disabled')).toBe(true);
    expect(queryByText(region, 'Unsaved source policy changes.')).toBeNull();
  });

  it('rejects invalid, duplicate, and reserved provider IDs before changing the draft', async () => {
    const request = vi.fn(async () => response('profile-a'));
    await render('profile-a', request);
    const region = getByRole(container, 'region', {name: 'Source submission policy'});

    for (const [value, message] of [
      ['Bad Provider!', 'Use a provider ID of lowercase letters'],
      ['unknown', 'Use a provider ID of lowercase letters'],
      ['greenhouse', 'That source already has a policy row.'],
    ] as const) {
      await act(async () => fireEvent.change(
        getByLabelText(region, 'New source provider'), {target: {value}},
      ));
      await act(async () => fireEvent.click(
        getByRole(region, 'button', {name: 'Add source row'}),
      ));
      expect(getByRole(region, 'alert').textContent).toContain(message);
      expect(request).toHaveBeenCalledTimes(1);
      expect(
        getByRole(region, 'button', {name: 'Save source policy'}).hasAttribute('disabled'),
      ).toBe(true);
    }
  });

  it('keeps the draft unsaved on rejection and recovers through reload', async () => {
    let failSave = true;
    const request = vi.fn(async (
      _path: string, init?: RequestInit,
    ): Promise<unknown> => {
      if (init?.method === 'PUT' && failSave) {
        throw Object.assign(new Error('SOURCE_SUBMISSION_POLICY_PROFILE_STALE'), {status: 409});
      }
      return response('profile-a');
    });
    await render('profile-a', request);
    const region = getByRole(container, 'region', {name: 'Source submission policy'});
    await act(async () => fireEvent.click(getByLabelText(region, 'workday autosubmit')));
    expect((getByLabelText(region, 'workday autosubmit') as HTMLInputElement).checked).toBe(true);
    await act(async () => fireEvent.click(
      getByRole(region, 'button', {name: 'Save source policy'}),
    ));
    expect(getByRole(region, 'alert').textContent).toContain('Policy update not confirmed');
    expect(queryByText(region, 'Source submission policy saved and reloaded.')).toBeNull();
    expect((getByLabelText(region, 'workday autosubmit') as HTMLInputElement).checked).toBe(true);

    failSave = false;
    await act(async () => fireEvent.click(
      getByRole(region, 'button', {name: 'Reload saved policy'}),
    ));
    expect((getByLabelText(region, 'workday autosubmit') as HTMLInputElement).checked).toBe(false);
    expect(queryByText(region, 'Unsaved source policy changes.')).toBeNull();
  });

  it('fails closed on malformed saved policy data and stale versions', async () => {
    let malformed = true;
    const request = vi.fn(async (): Promise<unknown> => malformed
      ? {
        profile_id: 'profile-a',
        version: version('a'),
        policy: {
          sources: {greenhouse: {autofill: true, autosubmit: 'yes'}},
          unknown: {autofill: true, autosubmit: false},
        },
        external_submission_enabled: false,
      }
      : response('profile-a'));
    await render('profile-a', request);
    let region = getByRole(container, 'region', {name: 'Source submission policy'});
    expect(getByRole(region, 'alert').textContent).toContain(
      'Could not load source submission policy',
    );
    malformed = false;
    await act(async () => fireEvent.click(
      getByRole(region, 'button', {name: 'Reload saved policy'}),
    ));
    region = getByRole(container, 'region', {name: 'Source submission policy'});
    expect((getByLabelText(region, 'greenhouse autosubmit') as HTMLInputElement).checked).toBe(true);
  });

  it('reloads policy state when the selected profile changes', async () => {
    const request = vi.fn(async (path: string): Promise<unknown> => {
      const second = path.includes('profile-b');
      return response(second ? 'profile-b' : 'profile-a', second
        ? {
          sources: {workday: {autofill: false, autosubmit: true}},
          unknown: {autofill: false, autosubmit: false},
        }
        : initialPolicy, second ? 'b' : 'a');
    });
    await render('profile-a', request, 'Profile A');
    let region = getByRole(container, 'region', {name: 'Source submission policy'});
    expect((getByLabelText(region, 'greenhouse autosubmit') as HTMLInputElement).checked).toBe(true);
    await render('profile-b', request, 'Profile B');
    region = getByRole(container, 'region', {name: 'Source submission policy'});
    expect(region.textContent).toContain('Profile B');
    expect((getByLabelText(region, 'workday autofill') as HTMLInputElement).checked).toBe(false);
    expect((getByLabelText(region, 'workday autosubmit') as HTMLInputElement).checked).toBe(true);
  });
});
