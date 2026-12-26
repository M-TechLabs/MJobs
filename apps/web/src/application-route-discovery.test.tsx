// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getByRole, queryByRole, queryByText } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApplicationRouteDiscovery, safeCandidateUrl, validateBlockedAtsDiscoveryReceipt,
  type ApplicationRouteDiscoveryResult, type BlockedAtsDiscoveryReceipt,
  type VerifiedRouteDiscoveryIntentReceipt } from './application-route-discovery';

type Props = Parameters<typeof ApplicationRouteDiscovery>[0];
const destinationA: ApplicationRouteDiscoveryResult = {
  source_route_id: 'aggregator-a', status: 'RESOLVED_ATS_ROUTE',
  candidate_url: 'https://boards.greenhouse.io/routefeedback/jobs/1',
  provider: 'greenhouse', tenant: 'routefeedback',
};
const destinationB: ApplicationRouteDiscoveryResult = {
  ...destinationA, source_route_id: 'aggregator-b',
  candidate_url: 'https://boards.greenhouse.io/routefeedback/jobs/2',
};
const pendingRouteIntent: VerifiedRouteDiscoveryIntentReceipt = {
  id: 'route-intent-1', request_id: 'route-request-1', profile_id: 'profile-a',
  profile_version: 'profile-version-1', job_id: 'job-1', company_id: 'company-1',
  source_route_id: destinationA.source_route_id, destination_route_id: 'ats-route-1',
  provider: 'greenhouse', tenant: 'routefeedback', state: 'NEEDS_ORIGIN_REVIEW',
  revision: 1, operation_id: null, can_approve: true,
};
const queuedOutcome = {status: 'queued' as const, reason: null, operation_state: 'QUEUED', updated_at: null};
const checkLabel = 'Check employer route';
const saveLabel = 'Save detected destination as selectable route';
const savedText = /Saved as a selectable route\./;
let container: HTMLDivElement;
let root: Root;

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: Error) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return {promise, resolve, reject};
}
function props(overrides: Partial<Props> = {}): Props {
  return {routeId: destinationA.source_route_id, routeLabel: 'Synthetic board A',
    onCheck: vi.fn(async () => destinationA), onSaveDestination: vi.fn(async () => null),
    ...overrides};
}
function button(name: string) { return getByRole(container, 'button', {name}) as HTMLButtonElement; }
async function render(value: Props, key?: string) {
  await act(async () => root.render(<ApplicationRouteDiscovery key={key} {...value}/>));
}
async function click(name: string) {
  await act(async () => { fireEvent.click(button(name)); });
}
function snapshot() {
  return {destination: queryByRole(container, 'link')?.getAttribute('href') ?? null,
    saved: queryByText(container, savedText) !== null,
    saveAvailable: !(queryByRole(container, 'button', {name: saveLabel}) as HTMLButtonElement | null)?.disabled
      && queryByRole(container, 'button', {name: saveLabel}) !== null};
}
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  container = document.createElement('div'); document.body.append(container); root = createRoot(container);
});
afterEach(async () => {
  await act(async () => root.unmount()); container.remove();
  vi.restoreAllMocks(); vi.unstubAllGlobals();
});

describe('application route discovery', () => {
  it('checks only when requested and leaves the saved selection unchanged', async () => {
    const value = props(); await render(value);
    expect(container.textContent).toContain('Check only when requested');
    expect(container.textContent).toContain('never changes the selected route or submits');
    expect(value.onCheck).not.toHaveBeenCalled();
    expect(button(checkLabel).disabled).toBe(false);
  });

  it('recovers a saved review on a fresh mount without checking or saving a route', async () => {
    const queued = {...pendingRouteIntent, state: 'QUEUED' as const,
      operation_id: 'operation-route-1', revision: 2, can_approve: false, outcome: queuedOutcome};
    const onCheck = vi.fn<Props['onCheck']>().mockResolvedValue(destinationA);
    const onSaveDestination = vi.fn<NonNullable<Props['onSaveDestination']>>().mockResolvedValue(pendingRouteIntent);
    const onReadVerifiedRouteIntents = vi.fn<NonNullable<Props['onReadVerifiedRouteIntents']>>()
      .mockResolvedValue([pendingRouteIntent]);
    const onApproveVerifiedRouteIntent = vi.fn<NonNullable<Props['onApproveVerifiedRouteIntent']>>()
      .mockResolvedValue(queued);
    const value = props({profileId: pendingRouteIntent.profile_id, jobId: pendingRouteIntent.job_id,
      onCheck, onSaveDestination, onReadVerifiedRouteIntents,
      onApproveVerifiedRouteIntent});
    await render(value, 'first-mount');
    expect(onReadVerifiedRouteIntents).toHaveBeenCalledExactlyOnceWith(destinationA.source_route_id);
    expect(container.textContent).toContain('routefeedback');
    expect(button('Approve employer discovery').disabled).toBe(false);
    expect(onCheck).not.toHaveBeenCalled();
    expect(onSaveDestination).not.toHaveBeenCalled();
    await click('Approve employer discovery');
    expect(onApproveVerifiedRouteIntent).toHaveBeenCalledExactlyOnceWith(
      pendingRouteIntent.request_id, pendingRouteIntent.revision,
    );
    expect(container.textContent).toContain('approved and queued');
    await render(value, 'fresh-mount');
    expect(onReadVerifiedRouteIntents).toHaveBeenCalledTimes(2);
    expect(onCheck).not.toHaveBeenCalled();
    expect(onSaveDestination).not.toHaveBeenCalled();
  });

  it('does not let an older mount readback overwrite a successful save receipt', async () => {
    const read = deferred<VerifiedRouteDiscoveryIntentReceipt[]>();
    const save = deferred<VerifiedRouteDiscoveryIntentReceipt | null>();
    const onReadVerifiedRouteIntents = vi.fn<NonNullable<Props['onReadVerifiedRouteIntents']>>()
      .mockReturnValue(read.promise);
    const onSaveDestination = vi.fn<NonNullable<Props['onSaveDestination']>>()
      .mockReturnValue(save.promise);
    const onApproveVerifiedRouteIntent = vi.fn<NonNullable<Props['onApproveVerifiedRouteIntent']>>()
      .mockResolvedValue({...pendingRouteIntent, state: 'QUEUED', operation_id: 'operation-race-1',
        revision: 2, can_approve: false, outcome: queuedOutcome});
    const value = props({profileId: pendingRouteIntent.profile_id, jobId: pendingRouteIntent.job_id,
      onReadVerifiedRouteIntents, onSaveDestination, onApproveVerifiedRouteIntent});
    await render(value);
    expect(onReadVerifiedRouteIntents).toHaveBeenCalledExactlyOnceWith(destinationA.source_route_id);
    await click(checkLabel);
    await click(saveLabel);
    await act(async () => save.resolve(pendingRouteIntent));
    expect(container.textContent).toContain('is saved for this profile and job');
    expect(button('Approve employer discovery').disabled).toBe(false);
    await act(async () => read.resolve([]));
    expect(container.textContent).toContain('is saved for this profile and job');
    expect(button('Approve employer discovery').disabled).toBe(false);
  });

  it('rejects unsafe destination schemes, credentials, query strings and fragments', () => {
    for (const url of ['javascript:alert(1)', 'https://user:private@ats.example/job',
      'https://ats.example/job?token=private', 'https://ats.example/job#private']) {
      expect(safeCandidateUrl(url)).toBeNull();
    }
    expect(safeCandidateUrl('https://ats.example/job')).toBe('https://ats.example/job');
  });

  it('keeps a pending save bound across attempted and subsequent rechecks', async () => {
    const pending = deferred<null>();
    const later = {...destinationA, candidate_url: destinationB.candidate_url};
    const onCheck = vi.fn< Props['onCheck'] >().mockResolvedValueOnce(destinationA).mockResolvedValue(later);
    const value = props({onCheck, onSaveDestination: vi.fn(() => pending.promise)});
    await render(value); await click(checkLabel); await click(saveLabel);
    expect(button(checkLabel).disabled).toBe(true);
    expect(button('Saving verified destination…').disabled).toBe(true);
    await click(checkLabel);
    expect(onCheck).toHaveBeenCalledTimes(1);
    expect(snapshot()).toEqual({destination: destinationA.candidate_url, saved: false, saveAvailable: false});
    await act(async () => pending.resolve(null));
    expect(snapshot()).toEqual({destination: destinationA.candidate_url, saved: true, saveAvailable: false});
    await click(checkLabel);
    expect(snapshot()).toEqual({destination: destinationB.candidate_url, saved: false, saveAvailable: true});
    expect(value.onSaveDestination).toHaveBeenCalledExactlyOnceWith(destinationA.source_route_id, expect.any(String));
  });

  it('admits one same-turn check and one same-turn save with real React state batching', async () => {
    const check = deferred<ApplicationRouteDiscoveryResult>(); const save = deferred<null>();
    const value = props({onCheck: vi.fn(() => check.promise), onSaveDestination: vi.fn(() => save.promise)});
    await render(value);
    const checkButton = button(checkLabel);
    await act(async () => { fireEvent.click(checkButton); fireEvent.click(checkButton); });
    expect(value.onCheck).toHaveBeenCalledTimes(1);
    await act(async () => check.resolve(destinationA));
    const saveButton = button(saveLabel);
    await act(async () => { fireEvent.click(saveButton); fireEvent.click(saveButton); });
    expect(value.onSaveDestination).toHaveBeenCalledTimes(1);
    await act(async () => save.resolve(null));
    expect(snapshot().saved).toBe(true);
  });

  it('recovers from check and save failures without exposing private diagnostics', async () => {
    const onCheck = vi.fn<Props['onCheck']>().mockRejectedValueOnce(new Error('PRIVATE_CHECK')).mockResolvedValue(destinationA);
    const onSaveDestination = vi.fn<NonNullable<Props['onSaveDestination']>>()
      .mockRejectedValueOnce(new Error('PRIVATE_SAVE')).mockResolvedValue(null);
    await render(props({onCheck, onSaveDestination}));
    await click(checkLabel);
    expect(container.textContent).toContain('This route could not be checked.');
    expect(container.textContent).not.toContain('PRIVATE_CHECK');
    expect(button(checkLabel).disabled).toBe(false);
    await click(checkLabel); await click(saveLabel);
    expect(getByRole(container, 'alert').textContent).toContain('The destination could not be saved.');
    expect(container.textContent).not.toContain('PRIVATE_SAVE');
    expect(button(saveLabel).disabled).toBe(false);
    await click(saveLabel);
    expect(snapshot().saved).toBe(true);
    expect(queryByRole(container, 'alert')).toBeNull();
    expect(onCheck).toHaveBeenCalledTimes(2);
    expect(onSaveDestination).toHaveBeenCalledTimes(2);
  });

  it('approves a profile and route bound typed intent using its returned revision', async () => {
    const queued = {...pendingRouteIntent, state: 'QUEUED' as const,
      revision: 2, operation_id: 'operation-1', can_approve: false, outcome: queuedOutcome};
    const onApproveVerifiedRouteIntent = vi.fn(async () => queued);
    const value = props({
      profileId: 'profile-a', jobId: 'job-1',
      onSaveDestination: vi.fn(async () => pendingRouteIntent),
      onApproveVerifiedRouteIntent,
    });
    await render(value); await click(checkLabel); await click(saveLabel);
    expect(button('Approve employer discovery').disabled).toBe(false);
    await click('Approve employer discovery');
    expect(onApproveVerifiedRouteIntent).toHaveBeenCalledExactlyOnceWith('route-request-1', 1);
    expect(container.textContent).toContain('Employer discovery was approved and queued');
  });

  it('keeps unproven origin pending and allows an explicit profile fenced dismissal', async () => {
    const unproven = {...pendingRouteIntent, can_approve: false};
    const dismissed = {...unproven, state: 'DISMISSED' as const,
      revision: 2, can_approve: false};
    const onDismissVerifiedRouteIntent = vi.fn(async () => dismissed);
    const value = props({
      profileId: 'profile-a', jobId: 'job-1',
      onSaveDestination: vi.fn(async () => unproven),
      onApproveVerifiedRouteIntent: vi.fn(async () => pendingRouteIntent),
      onDismissVerifiedRouteIntent,
    });
    await render(value); await click(checkLabel); await click(saveLabel);
    expect(button('Approve employer discovery').disabled).toBe(true);
    expect(container.textContent).toContain('shared ATS host cannot establish employer ownership');
    await click('Dismiss discovery review');
    expect(onDismissVerifiedRouteIntent).toHaveBeenCalledExactlyOnceWith('route-request-1', 1);
    expect(container.textContent).toContain('The discovery review was dismissed');
  });

  it('does not admit disabled actions or a mismatched route response', async () => {
    const value = props({disabled: true, onCheck: vi.fn(async () => destinationB)});
    await render(value); await click(checkLabel); expect(value.onCheck).not.toHaveBeenCalled();
    await render({...value, disabled: false}); await click(checkLabel);
    expect(container.textContent).toContain('This route could not be checked.');
    expect(snapshot()).toEqual({destination: null, saved: false, saveAvailable: false});
    expect(value.onSaveDestination).not.toHaveBeenCalled();
  });

  it.each(['resolve', 'reject'] as const)('ignores an old check %s while a different route is checking', async outcome => {
    const old = deferred<ApplicationRouteDiscoveryResult>(); const current = deferred<ApplicationRouteDiscoveryResult>();
    const onCheck = vi.fn<Props['onCheck']>(id => id === destinationA.source_route_id ? old.promise : current.promise);
    const value = props({onCheck}); await render(value); await click(checkLabel);
    await render({...value, routeId: destinationB.source_route_id, routeLabel: 'Synthetic board B'});
    expect(button(checkLabel).disabled).toBe(false);
    expect(snapshot().destination).toBeNull();
    await click(checkLabel);
    await act(async () => {
      if (outcome === 'resolve') old.resolve(destinationA); else old.reject(new Error('PRIVATE_OLD_CHECK'));
    });
    expect(button('Checking employer route…').disabled).toBe(true);
    expect(snapshot().destination).toBeNull();
    expect(container.textContent).not.toContain('could not be checked');
    await act(async () => current.resolve(destinationB));
    expect(snapshot()).toEqual({destination: destinationB.candidate_url, saved: false, saveAvailable: true});
    expect(onCheck.mock.calls.map(call => call[0])).toEqual([destinationA.source_route_id, destinationB.source_route_id]);
  });

  it.each(['resolve', 'reject'] as const)('ignores an old save %s while a different route is saving', async outcome => {
    const old = deferred<null>(); const current = deferred<null>();
    const onCheck = vi.fn<Props['onCheck']>(async id => id === destinationA.source_route_id ? destinationA : destinationB);
    const onSaveDestination = vi.fn<NonNullable<Props['onSaveDestination']>>(id => id === destinationA.source_route_id ? old.promise : current.promise);
    const value = props({onCheck, onSaveDestination});
    await render(value); await click(checkLabel); await click(saveLabel);
    await render({...value, routeId: destinationB.source_route_id, routeLabel: 'Synthetic board B'});
    expect(snapshot().destination).toBeNull();
    await click(checkLabel); await click(saveLabel);
    await act(async () => {
      if (outcome === 'resolve') old.resolve(null); else old.reject(new Error('PRIVATE_OLD_SAVE'));
    });
    expect(button('Saving verified destination…').disabled).toBe(true);
    expect(button(checkLabel).disabled).toBe(true);
    expect(queryByRole(container, 'alert')).toBeNull();
    expect(snapshot()).toEqual({destination: destinationB.candidate_url, saved: false, saveAvailable: false});
    await act(async () => current.resolve(null));
    expect(snapshot()).toEqual({destination: destinationB.candidate_url, saved: true, saveAvailable: false});
  });

  it('does not reuse a pending save after leaving and returning to the same route', async () => {
    const old = deferred<null>(); const current = deferred<null>();
    const onSaveDestination = vi.fn<NonNullable<Props['onSaveDestination']>>()
      .mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise);
    const value = props({onSaveDestination});
    await render(value); await click(checkLabel); await click(saveLabel);
    await render({...value, routeId: destinationB.source_route_id, routeLabel: 'Synthetic board B'});
    await render(value); await click(checkLabel); await click(saveLabel);
    await act(async () => old.resolve(null));
    expect(snapshot().saved).toBe(false);
    expect(button('Saving verified destination…').disabled).toBe(true);
    await act(async () => current.resolve(null));
    expect(snapshot().saved).toBe(true);
    expect(onSaveDestination).toHaveBeenCalledTimes(2);
  });

  it('keeps pending feedback across same-route parent renders with new callback identities', async () => {
    const pending = deferred<null>(); const value = props({onSaveDestination: vi.fn(() => pending.promise)});
    await render(value); await click(checkLabel); await click(saveLabel);
    await render({...value, onCheck: vi.fn(async () => destinationA), onSaveDestination: vi.fn(async () => null)});
    expect(button(checkLabel).disabled).toBe(true);
    expect(snapshot().destination).toBe(destinationA.candidate_url);
    await act(async () => pending.resolve(null));
    expect(snapshot().saved).toBe(true);
  });

  it('keeps a remounted profile view unsaved when the old profile save finishes', async () => {
    const pending = deferred<null>();
    await render(props({onSaveDestination: vi.fn(() => pending.promise)}), 'profile-a');
    await click(checkLabel); await click(saveLabel);
    await render(props(), 'profile-b');
    await click(checkLabel);
    await act(async () => pending.resolve(null));
    expect(snapshot()).toEqual({destination: destinationA.candidate_url, saved: false, saveAvailable: true});
  });

  it('keeps employer destinations subject to the same save interlock', async () => {
    const pending = deferred<null>();
    await render(props({onCheck: vi.fn(async () => ({...destinationA, status: 'RESOLVED_EMPLOYER_ROUTE' as const})),
      onSaveDestination: vi.fn(() => pending.promise)}));
    await click(checkLabel); await click(saveLabel);
    expect(getByRole(container, 'link', {name: 'Review detected employer destination ↗'})).toBeTruthy();
    expect(button(checkLabel).disabled).toBe(true);
    await act(async () => pending.resolve(null));
    expect(snapshot().saved).toBe(true);
  });

  it('offers blocked-ATS discovery only after a blocked check and validates typed receipts', async () => {
    const blockedResult: ApplicationRouteDiscoveryResult = {
      source_route_id: destinationA.source_route_id,
      status: 'BLOCKED',
    };
    const pending = deferred<BlockedAtsDiscoveryReceipt>();
    const onDiscoverBlockedAts = vi.fn(() => pending.promise);
    const discoverLabel = 'Request ATS discovery review';

    // Without onDiscoverBlockedAts (e.g., stale/missing profile version), no button is offered.
    await render(props({onCheck: vi.fn(async () => blockedResult)}));
    await click(checkLabel);
    expect(queryByRole(container, 'button', {name: discoverLabel})).toBeNull();

    // With onDiscoverBlockedAts, button appears only on BLOCKED and prevents duplicate clicks.
    await render(props({
      profileId: 'prof-1',
      jobId: 'job-1',
      onCheck: vi.fn(async () => blockedResult),
      onDiscoverBlockedAts,
    }));
    await click(checkLabel);
    const discoverBtn = button(discoverLabel);
    await act(async () => { fireEvent.click(discoverBtn); fireEvent.click(discoverBtn); });
    expect(onDiscoverBlockedAts).toHaveBeenCalledTimes(1);
    expect(button('Requesting ATS discovery review…').disabled).toBe(true);

    await act(async () => pending.resolve({
      profile_id: 'prof-1',
      job_id: 'job-1',
      route_id: destinationA.source_route_id,
      status: 'BLOCKED',
      ats_hint: {
        provider: 'greenhouse',
        tenant: 'newco',
        verified: false,
      },
      discovery_request: {
        id: 'req-1',
        state: 'NEEDS_ORIGIN_REVIEW',
        status: 'NEEDS_ORIGIN_REVIEW',
        revision: 1,
        reasons: ['NEW_ATS_TENANT'],
      },
    }));
    expect(container.textContent).toContain('ATS discovery review requested');
    expect(container.textContent).toContain('still requires origin review');
    expect(container.textContent).toContain('newco');
    expect(container.textContent).not.toContain('NEEDS_ORIGIN_REVIEW');
    expect(queryByRole(container, 'link')).toBeNull();
  });

  it('rejects foreign or incoherent blocked-ATS receipts and handles unavailable/existing statuses', async () => {
    const blockedResult: ApplicationRouteDiscoveryResult = {
      source_route_id: destinationA.source_route_id,
      status: 'BLOCKED',
    };
    const discoverLabel = 'Request ATS discovery review';
    const onDiscoverBlockedAts = vi.fn<NonNullable<Props['onDiscoverBlockedAts']>>()
      .mockResolvedValueOnce({
        profile_id: 'foreign-profile',
        job_id: 'job-1',
        route_id: destinationA.source_route_id,
        status: 'BLOCKED',
        discovery_request: null,
      })
      .mockResolvedValueOnce({
        profile_id: 'prof-1',
        job_id: 'job-1',
        route_id: destinationA.source_route_id,
        status: 'BLOCKED',
        discovery_request: {
          id: 'req-1',
          state: 'NEEDS_ORIGIN_REVIEW',
          status: 'NEEDS_ORIGIN_REVIEW',
          revision: 1,
          reasons: ['NEW_ATS_TENANT'],
        },
      })
      .mockResolvedValueOnce({
        profile_id: 'prof-1',
        job_id: 'job-1',
        route_id: destinationA.source_route_id,
        status: 'BLOCKED',
        discovery_request: {
          id: 'req-1',
          state: 'DISMISSED',
          status: 'DISMISSED',
          revision: 2,
          reasons: ['USER_SAVED_COMPANY'],
        },
      })
      .mockResolvedValueOnce({
        profile_id: 'prof-1',
        job_id: 'job-1',
        route_id: destinationA.source_route_id,
        status: 'BLOCKED',
        discovery_request: null,
      });

    await render(props({
      profileId: 'prof-1',
      jobId: 'job-1',
      onCheck: vi.fn(async () => blockedResult),
      onDiscoverBlockedAts,
    }));
    await click(checkLabel);
    await click(discoverLabel);
    expect(getByRole(container, 'alert').textContent).toContain('ATS discovery review could not be requested.');

    // NEEDS_ORIGIN_REVIEW without validated ats_hint is incoherent and rejected.
    await click(discoverLabel);
    expect(getByRole(container, 'alert').textContent).toContain('ATS discovery review could not be requested.');

    await click(discoverLabel);
    expect(container.textContent).toContain('An existing discovery review is already recorded.');
    expect(container.textContent).not.toContain('DISMISSED');

    await click(discoverLabel);
    expect(container.textContent).toContain('ATS discovery review is unavailable for this route.');
  });

  it('renders every durable route-intent outcome from the API response, never static queued copy', async () => {
    const base = {...pendingRouteIntent, state: 'QUEUED' as const, revision: 2,
      operation_id: 'operation-outcome-1', can_approve: false};
    const outcome = (status: string, reason: string | null, operation_state: string) =>
      ({status, reason, operation_state, updated_at: null});
    const cases: Array<[string, unknown, string, string?]> = [
      ['queued', outcome('queued', null, 'QUEUED'), 'was approved and queued'],
      ['running', outcome('running', null, 'RUNNING'), 'Employer discovery is running'],
      ['succeeded', outcome('succeeded', null, 'COMPLETED'), 'Employer discovery completed'],
      ['refused', outcome('refused', 'DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED', 'BLOCKED'),
        'refused by the worker. Reason: DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED.'],
      ['failed', outcome('failed', 'NETWORK_ERROR', 'FAILED'),
        'Employer discovery failed. Reason: NETWORK_ERROR.'],
      ['failed-unsafe', outcome('failed', 'https://private.example/x', 'FAILED'),
        'Employer discovery failed. No application', 'private.example'],
      ['stale', outcome('stale', null, 'RUNNING'), 'status is stale'],
      ['unknown', outcome('unknown', null, 'RECOVERING'), 'status is unknown'],
      ['missing', null, 'Discovery status is unavailable'],
    ];
    for (const [key, value, expected, forbidden] of cases) {
      const receipt = {...base, outcome: value} as unknown as VerifiedRouteDiscoveryIntentReceipt;
      const current = props({profileId: 'profile-a', jobId: 'job-1',
        onReadVerifiedRouteIntents: vi.fn(async () => [receipt])});
      await render(current, `outcome-${key}`);
      expect(container.textContent, key).toContain(expected);
      if (key !== 'queued') expect(container.textContent, key).not.toContain('was approved and queued');
      if (forbidden) expect(container.textContent, key).not.toContain(forbidden);
    }
  });

  it('rejects a route-intent outcome that is not a known typed shape', async () => {
    const malformed = {...pendingRouteIntent, state: 'QUEUED' as const, revision: 2,
      operation_id: 'operation-bad-1', can_approve: false,
      outcome: {status: 'succeeded-ish', reason: null, operation_state: 'COMPLETED', updated_at: null}};
    const value = props({profileId: 'profile-a', jobId: 'job-1',
      onReadVerifiedRouteIntents: vi.fn(async () => [malformed as unknown as VerifiedRouteDiscoveryIntentReceipt])});
    await render(value, 'malformed-outcome');
    expect(container.textContent).not.toContain('Employer discovery completed');
    expect(container.textContent).toContain('Discovery status could not be read');
  });

  it('does not report a stale initial-read rejection after a successful save', async () => {
    const read = deferred<VerifiedRouteDiscoveryIntentReceipt[]>();
    const save = deferred<VerifiedRouteDiscoveryIntentReceipt | null>();
    const onReadVerifiedRouteIntents = vi.fn<NonNullable<Props['onReadVerifiedRouteIntents']>>()
      .mockReturnValue(read.promise);
    const onSaveDestination = vi.fn<NonNullable<Props['onSaveDestination']>>()
      .mockReturnValue(save.promise);
    const value = props({profileId: pendingRouteIntent.profile_id, jobId: pendingRouteIntent.job_id,
      onReadVerifiedRouteIntents, onSaveDestination});
    await render(value);
    await click(checkLabel);
    await click(saveLabel);
    await act(async () => save.resolve(pendingRouteIntent));
    expect(container.textContent).toContain('is saved for this profile and job');
    await act(async () => read.reject(new Error('STALE_READ')));
    expect(container.textContent).toContain('is saved for this profile and job');
    expect(container.textContent).not.toContain('could not be updated');
    expect(container.textContent).not.toContain('Discovery status could not be read');
  });

  it('clears an initial-read failure that settled before a successful save', async () => {
    const save = deferred<VerifiedRouteDiscoveryIntentReceipt | null>();
    const read = deferred<VerifiedRouteDiscoveryIntentReceipt[]>();
    const onReadVerifiedRouteIntents = vi.fn<NonNullable<Props['onReadVerifiedRouteIntents']>>()
      .mockReturnValue(read.promise);
    const onSaveDestination = vi.fn<NonNullable<Props['onSaveDestination']>>()
      .mockReturnValue(save.promise);
    const value = props({profileId: pendingRouteIntent.profile_id, jobId: pendingRouteIntent.job_id,
      onReadVerifiedRouteIntents, onSaveDestination});
    await render(value);
    await click(checkLabel);
    await act(async () => read.reject(new Error('READ_FAILED')));
    await click(saveLabel);
    await act(async () => save.resolve(pendingRouteIntent));
    expect(container.textContent).toContain('is saved for this profile and job');
    expect(container.textContent).not.toContain('could not be updated');
    expect(container.textContent).not.toContain('Discovery status could not be read');
  });

  it('states that discovery is unavailable for a saved provider without creating a review', async () => {
    const onSaveDestination = vi.fn<NonNullable<Props['onSaveDestination']>>()
      .mockResolvedValue({discovery: 'UNAVAILABLE_PROVIDER'} as never);
    const value = props({profileId: 'profile-a', jobId: 'job-1', onSaveDestination});
    await render(value);
    await click(checkLabel);
    await click(saveLabel);
    expect(container.textContent).toContain('Discovery is not available for this provider');
    expect(container.textContent).not.toContain('is saved for this profile and job');
    expect(container.textContent).not.toContain('could not be saved');
  });

  it('validates reviewed blocked-ATS hints for every structurally qualified provider', async () => {
    const base = {
      profile_id: 'prof-1',
      job_id: 'job-1',
      route_id: destinationA.source_route_id,
      status: 'BLOCKED',
      discovery_request: {
        id: 'req-1', state: 'NEEDS_ORIGIN_REVIEW', status: 'NEEDS_ORIGIN_REVIEW',
        revision: 1, reasons: ['NEW_ATS_TENANT'],
      },
    };
    for (const [provider, tenant] of [
      ['greenhouse', 'newco'], ['lever', 'global:newco'], ['ashby', 'newco'],
      ['workable', 'newco'], ['recruitee', 'newco'], ['recruitee', 'a'],
      ['smartrecruiters', 'newco'], ['jobvite', 'newco'],
      ['workday', 'newco'],
    ] as const) {
      const validated = validateBlockedAtsDiscoveryReceipt(
        {...base, ats_hint: { provider, tenant, verified: false }},
        destinationA.source_route_id, 'prof-1', 'job-1',
      );
      expect(validated, provider).not.toBeNull();
      expect(validated!.ats_hint).toEqual({provider, tenant, verified: false});
    }
    for (const hint of [
      {provider: 'icims', tenant: 'newco', verified: false},
      {provider: 'lever', tenant: 'newco', verified: false},
      {provider: 'greenhouse', tenant: 'embed', verified: false},
      {provider: 'ashby', tenant: 'new/co', verified: false},
      {provider: 'workday', tenant: 'new_co', verified: false},
      {provider: 'recruitee', tenant: 'www', verified: false},
      {provider: 'recruitee', tenant: 'api', verified: false},
      {provider: 'recruitee', tenant: 'new_co', verified: false},
      {provider: 'recruitee', tenant: '-newco', verified: false},
      {provider: 'recruitee', tenant: 'newco-', verified: false},
      {provider: 'recruitee', tenant: 'a'.repeat(64), verified: false},
    ]) {
      expect(validateBlockedAtsDiscoveryReceipt(
        {...base, ats_hint: hint}, destinationA.source_route_id, 'prof-1', 'job-1',
      )).toBeNull();
    }
  });

  it('labels a Recruitee blocked hint from the validated receipt', async () => {
    const blockedResult: ApplicationRouteDiscoveryResult = {
      source_route_id: destinationA.source_route_id,
      status: 'BLOCKED',
    };
    const onDiscoverBlockedAts = vi.fn<NonNullable<Props['onDiscoverBlockedAts']>>()
      .mockResolvedValue({
        profile_id: 'prof-1',
        job_id: 'job-1',
        route_id: destinationA.source_route_id,
        status: 'BLOCKED',
        ats_hint: {provider: 'recruitee', tenant: 'newco', verified: false},
        discovery_request: {
          id: 'req-1', state: 'NEEDS_ORIGIN_REVIEW', status: 'NEEDS_ORIGIN_REVIEW',
          revision: 1, reasons: ['NEW_ATS_TENANT'],
        },
      });
    await render(props({
      profileId: 'prof-1',
      jobId: 'job-1',
      onCheck: vi.fn(async () => blockedResult),
      onDiscoverBlockedAts,
    }));
    await click(checkLabel);
    await click('Request ATS discovery review');
    expect(container.textContent).toContain('unverified Recruitee tenant “newco”');
    expect(container.textContent).toContain('still requires origin review');
  });

  it('labels a non-Greenhouse blocked hint from the validated receipt', async () => {
    const blockedResult: ApplicationRouteDiscoveryResult = {
      source_route_id: destinationA.source_route_id,
      status: 'BLOCKED',
    };
    const onDiscoverBlockedAts = vi.fn<NonNullable<Props['onDiscoverBlockedAts']>>()
      .mockResolvedValue({
        profile_id: 'prof-1',
        job_id: 'job-1',
        route_id: destinationA.source_route_id,
        status: 'BLOCKED',
        ats_hint: {provider: 'lever', tenant: 'global:newco', verified: false},
        discovery_request: {
          id: 'req-1', state: 'NEEDS_ORIGIN_REVIEW', status: 'NEEDS_ORIGIN_REVIEW',
          revision: 1, reasons: ['NEW_ATS_TENANT'],
        },
      });
    await render(props({
      profileId: 'prof-1',
      jobId: 'job-1',
      onCheck: vi.fn(async () => blockedResult),
      onDiscoverBlockedAts,
    }));
    await click(checkLabel);
    await click('Request ATS discovery review');
    expect(container.textContent).toContain('unverified Lever tenant “global:newco”');
    expect(container.textContent).toContain('still requires origin review');
  });
});
