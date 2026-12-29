import { AutoSubmitNotice } from './auto-submit-notice';
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { api } from './api';

export type AutomationMode = 'MANUAL' | 'ASSISTED' | 'REVIEW_BEFORE_SUBMIT';
export type AutomationModeProjection = {
  profile_id: string;
  application_id: string;
  mode: AutomationMode | null;
  revision: number;
  available_modes: Array<{mode: AutomationMode; available: true} | {
    mode: 'AUTO_SUBMIT'; available: false; reason: 'EXTERNAL_SUBMISSION_DISABLED';
  }>;
  external_submission_enabled: false;
};
type Request = (path: string, init?: RequestInit) => Promise<unknown>;
type State = {
  scope: string; generation: number; projection: AutomationModeProjection | null;
  draft: AutomationMode | null; loading: boolean; saving: boolean; error: string | null; notice: string | null;
};

const MODES: AutomationMode[] = ['MANUAL', 'ASSISTED', 'REVIEW_BEFORE_SUBMIT'];

function segment(value: string): string {
  if (!value || value.trim() !== value || value.length > 128 || value === '.' || value === '..' ||
      /[\\/\u0000-\u001f\u007f]/.test(value)) throw new Error('Invalid application preference scope.');
  return encodeURIComponent(value);
}

function validateProjection(value: unknown, profileId: string, applicationId: string): AutomationModeProjection {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Invalid automation preference response.');
  const result = value as Record<string, unknown>;
  if (result.profile_id !== profileId || result.application_id !== applicationId ||
      !(result.mode === null || MODES.includes(result.mode as AutomationMode)) ||
      !Number.isSafeInteger(result.revision) || Number(result.revision) < 0 ||
      result.external_submission_enabled !== false || !Array.isArray(result.available_modes) ||
      result.available_modes.length !== 4) throw new Error('Automation preference scope or shape mismatch.');
  const available = new Map<string, unknown>();
  for (const entry of result.available_modes) {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) throw new Error('Invalid available mode.');
    const row = entry as Record<string, unknown>;
    if (typeof row.mode !== 'string' || available.has(row.mode)) throw new Error('Invalid available mode.');
    available.set(row.mode, row);
  }
  for (const mode of MODES) {
    const row = available.get(mode) as Record<string, unknown> | undefined;
    if (!row || row.available !== true) throw new Error('Required automation mode is unavailable.');
  }
  const automatic = available.get('AUTO_SUBMIT') as Record<string, unknown> | undefined;
  if (!automatic || automatic.available !== false || automatic.reason !== 'EXTERNAL_SUBMISSION_DISABLED') {
    throw new Error('Automatic submission must remain explicitly unavailable.');
  }
  return result as unknown as AutomationModeProjection;
}

export type ApplicationAutomationModePreferenceProps = {
  profileId: string;
  applicationId: string;
  /** Optional request seam for deterministic UI tests; production uses the shared API client. */
  request?: Request;
};

/** Stores an application-scoped preference; the server only uses it to restrict runs. */
export function ApplicationAutomationModePreference({
  profileId, applicationId, request = api,
}: ApplicationAutomationModePreferenceProps) {
  const profile = profileId ? segment(profileId) : '';
  const application = applicationId ? segment(applicationId) : '';
  const key = profile && application ? JSON.stringify([profileId, applicationId]) : '';
  const ownership = useRef<{key: string | null; epoch: number}>({key: null, epoch: 0});
  const generation = useRef(0);
  const controllers = useRef(new Map<string, Set<AbortController>>());
  const pendingRequestIds = useRef(new Map<string, string>());
  if (ownership.current.key !== key) {
    ownership.current = {key, epoch: ownership.current.epoch + 1};
    generation.current += 1;
    pendingRequestIds.current.clear();
  }
  const scope = key ? JSON.stringify([key, ownership.current.epoch]) : '';
  const [refreshValue, setRefreshCounter] = useState(0);
  const [state, setState] = useState<State>({
    scope: '', generation: 0, projection: null, draft: null, loading: false,
    saving: false, error: null, notice: null,
  });

  const load = useCallback(async (signal: AbortSignal) => {
    const value = await request(`/profiles/${profile}/applications/${application}/automation-mode`, {signal});
    return validateProjection(value, profileId, applicationId);
  }, [application, applicationId, profile, profileId, request]);

  useEffect(() => {
    const currentGeneration = ++generation.current;
    if (!scope || !profile || !application) {
      setState({scope: '', generation: currentGeneration, projection: null, draft: null,
        loading: false, saving: false, error: null, notice: null});
      return;
    }
    const controller = new AbortController();
    const owned = controllers.current.get(scope) ?? new Set<AbortController>();
    owned.add(controller);
    controllers.current.set(scope, owned);
    setState({scope, generation: currentGeneration, projection: null, draft: null,
      loading: true, saving: false, error: null, notice: null});
    void load(controller.signal).then(projection => {
      if (!controller.signal.aborted && generation.current === currentGeneration) {
        setState({scope, generation: currentGeneration, projection, draft: projection.mode,
          loading: false, saving: false, error: null, notice: null});
      }
    }).catch(() => {
      if (!controller.signal.aborted && generation.current === currentGeneration) {
        setState({scope, generation: currentGeneration, projection: null, draft: null,
          loading: false, saving: false, error: 'Automation preference could not be loaded. Retry to check its saved status.', notice: null});
      }
    });
    return () => {
      for (const item of controllers.current.get(scope) ?? []) item.abort();
      controllers.current.delete(scope);
      pendingRequestIds.current.clear();
    };
  }, [application, load, profile, refreshValue, scope]);

  const refresh = useCallback(() => setRefreshCounter(value => value + 1), []);

  async function save() {
    const current = state.scope === scope && state.generation === generation.current ? state : null;
    if (!current?.projection || !current.draft || current.draft === current.projection.mode || current.saving || !profile || !application) return;
    const currentGeneration = generation.current;
    const actionScope = scope;
    const selectedMode = current.draft;
    const idKey = `${scope}\u0000${current.projection.revision}\u0000${selectedMode}`;
    const requestId = pendingRequestIds.current.get(idKey) ?? crypto.randomUUID();
    pendingRequestIds.current.set(idKey, requestId);
    const body = {mode: selectedMode, expected_revision: current.projection.revision, request_id: requestId};
    const controller = new AbortController();
    const owned = controllers.current.get(scope) ?? new Set<AbortController>();
    owned.add(controller);
    controllers.current.set(scope, owned);
    setState({...current, saving: true, error: null, notice: null});
    try {
      const response = await request(`/profiles/${profile}/applications/${application}/automation-mode`, {
        method: 'PUT', signal: controller.signal, body: JSON.stringify(body),
      });
      if (controller.signal.aborted || generation.current !== currentGeneration) return;
      if (!response || typeof response !== 'object' || Array.isArray(response) ||
          typeof (response as Record<string, unknown>).replayed !== 'boolean') throw new Error('Invalid save receipt.');
      const receipt = validateProjection(response, profileId, applicationId);
      if (receipt.mode !== selectedMode || receipt.revision !== current.projection.revision + 1) throw new Error('Save receipt mismatch.');
      if (controller.signal.aborted || generation.current !== currentGeneration) return;
      const latest = await load(controller.signal);
      if (controller.signal.aborted || generation.current !== currentGeneration) return;
      if (latest.mode !== selectedMode || latest.revision !== receipt.revision ||
          latest.profile_id !== profileId || latest.application_id !== applicationId) throw new Error('Saved preference was not confirmed by readback.');
      pendingRequestIds.current.delete(idKey);
      setState({scope: actionScope, generation: currentGeneration, projection: latest, draft: latest.mode,
        loading: false, saving: false, error: null, notice: 'Preference saved.'});
    } catch {
      if (!controller.signal.aborted && generation.current === currentGeneration) {
        setState({...current, saving: false, error: 'Preference could not be confirmed. Retry the same choice or reload its saved status.', notice: null});
      }
    }
  }

  const visible = state.scope === scope && state.generation === generation.current ? state : null;
  if (!profileId || !applicationId) return <section aria-label="Application automation preference"><h3>Application automation preference</h3><p>Select a profile and application.</p></section>;
  if (!visible?.projection) return <section aria-label="Application automation preference"><h3>Application automation preference</h3>
    {visible?.error ? <><p role="alert">{visible.error}</p><button type="button" onClick={refresh}>Reload saved preference</button></> :
      <p role="status">Loading saved preference.</p>}
  </section>;
  const projection = visible.projection;
  return <section aria-label="Application automation preference">
    <h3>Application automation preference</h3>
    <p>Profile {profileId} · application {applicationId}</p>
    <label htmlFor="application-automation-mode">Preferred application mode</label>
    <select id="application-automation-mode" aria-describedby="auto-submit-notice" value={visible.draft ?? ''} disabled={visible.saving}
      onChange={event => setState(current => current.scope === scope && current.generation === generation.current
        ? {...current, draft: event.target.value ? event.target.value as AutomationMode : null, error: null, notice: null} : current)}>
      <option value="" disabled>Select a mode to change the preference</option>
      {MODES.map(mode => <option key={mode} value={mode}>{mode.replaceAll('_', ' ')}</option>)}
      <option value="AUTO_SUBMIT" disabled>Automatic submission unavailable</option>
    </select>
    <p id="auto-submit-notice"><AutoSubmitNotice /></p>
    {projection.mode === null && <p>No automation mode preference is saved.</p>}
    {visible.error && <p role="alert">{visible.error}</p>}
    {visible.notice && <p role="status">{visible.notice}</p>}
    <button type="button" disabled={visible.saving || visible.draft === null || visible.draft === projection.mode}
      onClick={() => void save()}>{visible.saving ? 'Saving preference…' : 'Save preference'}</button>{' '}
    <button type="button" disabled={visible.saving} onClick={refresh}>Reload saved preference</button>
    <p>This setting saves your preference. Manual keeps form automation off. Assisted allows dry runs. Review before submit requires your approval for a run. Application actions still use their own approval controls.</p>
  </section>;
}
