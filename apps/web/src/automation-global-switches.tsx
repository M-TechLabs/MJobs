import React, { useEffect, useRef, useState } from 'react';
import { api } from './api';

export type AutomationSwitchValues = {
  discovery_enabled: boolean;
  company_discovery_enabled: boolean;
  ai_processing_enabled: boolean;
  document_generation_enabled: boolean;
  application_prep_enabled: boolean;
  auto_submit_enabled: boolean;
};

type SwitchName = keyof AutomationSwitchValues;
type Request = (path: string, init?: RequestInit) => Promise<unknown>;
type SwitchResponse = {
  profile_id: string;
  version: string;
  switches: AutomationSwitchValues;
};
type State = {
  scope: string;
  generation: number;
  version: string | null;
  saved: AutomationSwitchValues | null;
  draft: AutomationSwitchValues | null;
  loading: boolean;
  saving: boolean;
  error: string | null;
  notice: string | null;
};

const DEFAULT_SWITCHES: AutomationSwitchValues = {
  discovery_enabled: true,
  company_discovery_enabled: true,
  ai_processing_enabled: false,
  document_generation_enabled: true,
  application_prep_enabled: true,
  auto_submit_enabled: false,
};
const SWITCHES: Array<{key: SwitchName; label: string}> = [
  {key: 'discovery_enabled', label: 'Discovery'},
  {key: 'company_discovery_enabled', label: 'Company Discovery'},
  {key: 'ai_processing_enabled', label: 'AI Processing'},
  {key: 'document_generation_enabled', label: 'Document Generation'},
  {key: 'application_prep_enabled', label: 'Application Prep'},
  {key: 'auto_submit_enabled', label: 'Auto Submit'},
];

function profileSegment(value: string): string {
  if (!value || value.trim() !== value || value.length > 128 ||
      value === '.' || value === '..' || /[\\/\u0000-\u001f\u007f]/.test(value)) {
    throw new Error('Invalid profile scope.');
  }
  return encodeURIComponent(value);
}

function validateResponse(value: unknown, profileId: string): SwitchResponse {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error('Invalid automation switch response.');
  }
  const result = value as Record<string, unknown>;
  if (result.profile_id !== profileId ||
      typeof result.version !== 'string' || !/^[0-9a-f]{64}$/.test(result.version) ||
      !result.switches || typeof result.switches !== 'object' || Array.isArray(result.switches)) {
    throw new Error('Automation switch profile scope or response shape mismatch.');
  }
  const incoming = result.switches as Record<string, unknown>;
  const names = Object.keys(DEFAULT_SWITCHES);
  if (Object.keys(incoming).length !== names.length ||
      names.some(name => typeof incoming[name] !== 'boolean')) {
    throw new Error('Invalid automation switch values.');
  }
  return {
    profile_id: profileId,
    version: result.version,
    switches: incoming as AutomationSwitchValues,
  };
}

function sameSwitches(left: AutomationSwitchValues, right: AutomationSwitchValues): boolean {
  return SWITCHES.every(({key}) => left[key] === right[key]);
}

export type AutomationGlobalSwitchesProps = {
  profileId: string;
  disabled?: boolean;
  /** Optional request seam for deterministic UI tests; production uses the shared API client. */
  request?: Request;
};

export function AutomationGlobalSwitches({
  profileId, disabled = false, request = api,
}: AutomationGlobalSwitchesProps) {
  const profile = profileId ? profileSegment(profileId) : '';
  const scope = profile ? JSON.stringify([profileId]) : '';
  const generation = useRef(0);
  const controllers = useRef(new Map<string, Set<AbortController>>());
  const [refreshValue, setRefreshCounter] = useState(0);
  const [state, setState] = useState<State>({
    scope: '', generation: 0, version: null, saved: null, draft: null,
    loading: false, saving: false, error: null, notice: null,
  });

  useEffect(() => {
    const currentGeneration = ++generation.current;
    if (!scope || !profile) {
      setState({
        scope: '', generation: currentGeneration, version: null,
        saved: null, draft: null, loading: false, saving: false,
        error: null, notice: null,
      });
      return;
    }

    const controller = new AbortController();
    const owned = controllers.current.get(scope) ?? new Set<AbortController>();
    owned.add(controller);
    controllers.current.set(scope, owned);
    setState({
      scope, generation: currentGeneration, version: null,
      saved: null, draft: null, loading: true, saving: false,
      error: null, notice: null,
    });
    void request(`/profiles/${profile}/automation-switches`, {
      signal: controller.signal,
    }).then(value => validateResponse(value, profileId)).then(result => {
      if (!controller.signal.aborted && generation.current === currentGeneration) {
        setState({
          scope, generation: currentGeneration, version: result.version,
          saved: result.switches, draft: result.switches, loading: false,
          saving: false, error: null, notice: null,
        });
      }
    }).catch(() => {
      if (!controller.signal.aborted && generation.current === currentGeneration) {
        setState({
          scope, generation: currentGeneration, version: null,
          saved: null, draft: null, loading: false, saving: false,
          error: 'Automation switches could not be loaded. Reload to check the saved state.',
          notice: null,
        });
      }
    });

    return () => {
      for (const item of controllers.current.get(scope) ?? []) item.abort();
      controllers.current.delete(scope);
    };
  }, [profile, profileId, refreshValue, request, scope]);

  const visible = state.scope === scope && state.generation === generation.current
    ? state : null;
  const changed = Boolean(visible?.saved && visible.draft &&
    !sameSwitches(visible.saved, visible.draft));

  async function save() {
    const current = visible;
    if (!profile || !current || !current.version || !current.saved || !current.draft ||
        !changed || current.saving || disabled) return;
    const currentGeneration = generation.current;
    const controller = new AbortController();
    const owned = controllers.current.get(scope) ?? new Set<AbortController>();
    owned.add(controller);
    controllers.current.set(scope, owned);
    setState({...current, saving: true, error: null, notice: null});
    try {
      const saved = validateResponse(await request(
        `/profiles/${profile}/automation-switches`,
        {
          method: 'PUT',
          signal: controller.signal,
          body: JSON.stringify({
            expected_version: current.version,
            switches: current.draft,
          }),
        },
      ), profileId);
      if (controller.signal.aborted || generation.current !== currentGeneration) return;
      if (!sameSwitches(saved.switches, current.draft) || saved.version === current.version) {
        throw new Error('Save receipt mismatch.');
      }
      const readback = validateResponse(await request(
        `/profiles/${profile}/automation-switches`,
        {signal: controller.signal},
      ), profileId);
      if (controller.signal.aborted || generation.current !== currentGeneration) return;
      if (readback.version !== saved.version ||
          !sameSwitches(readback.switches, saved.switches)) {
        throw new Error('Saved automation switches were not confirmed by readback.');
      }
      setState({
        scope, generation: currentGeneration, version: readback.version,
        saved: readback.switches, draft: readback.switches, loading: false,
        saving: false, error: null, notice: 'Automation switches saved and reloaded.',
      });
    } catch {
      if (!controller.signal.aborted && generation.current === currentGeneration) {
        setState({
          ...current, saving: false,
          error: 'Automation switches could not be confirmed. Reload saved state before retrying.',
          notice: null,
        });
      }
    } finally {
      owned.delete(controller);
    }
  }

  const refresh = () => setRefreshCounter(value => value + 1);
  const shown = visible;
  const draft = shown?.draft;
  if (!profileId) {
    return <section aria-label="Automation global switches">
      <h3>Automation global switches</h3>
      <p>Select a profile to manage its automation switches.</p>
    </section>;
  }
  if (!shown || !shown.saved || !draft) {
    return <section aria-label="Automation global switches">
      <h3>Automation global switches</h3>
      {shown?.error
        ? <><p role="alert">{shown.error}</p>
          <button type="button" disabled={disabled} onClick={refresh}>Reload saved switches</button></>
        : <p role="status">Loading profile automation switches.</p>}
    </section>;
  }

  return <section aria-label="Automation global switches">
    <h3>Automation global switches</h3>
    <p>Profile {profileId} · changes apply only after you save.</p>
    <div className="ai-task-settings">
      {SWITCHES.map(({key, label}) => <fieldset className="fact" key={key}>
        <legend>{label}</legend>
        <label>
          <input
            type="checkbox"
            aria-label={`${label} switch`}
            checked={draft[key]}
            disabled={disabled || shown.loading || shown.saving}
            onChange={event => {
              const checked = event.currentTarget.checked;
              setState(current =>
                current.scope === scope && current.generation === generation.current &&
                current.draft
                  ? {
                    ...current,
                    draft: {...current.draft, [key]: checked},
                    error: null, notice: null,
                  }
                  : current);
            }}
          />
          {label}: {draft[key] ? 'ON' : 'OFF'}
        </label>
      </fieldset>)}
    </div>
    {changed && <p role="status">Unsaved switch changes.</p>}
    {shown.error && <p role="alert">{shown.error}</p>}
    {shown.notice && <p role="status">{shown.notice}</p>}
    <p className="muted">Auto Submit cannot enable external submission; external submission remains OFF under the existing safety gate.</p>
    <button type="button" className="primary" disabled={
      disabled || shown.saving || !changed
    } onClick={() => void save()}>
      {shown.saving ? 'Saving automation switches…' : 'Save automation switches'}
    </button>{' '}
    <button type="button" disabled={disabled || shown.saving} onClick={refresh}>
      Reload saved switches
    </button>
  </section>;
}
