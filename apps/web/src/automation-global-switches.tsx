import React, { useEffect, useId, useRef, useState } from 'react';
import { api } from './api';
import { Icon } from './icons';
import {
  Button,
  EmptyState,
  ErrorState,
  LedgerSection,
  SkeletonRows,
  StatusChip,
} from './ui/components';

export type AutomationSwitchValues = {
  discovery_enabled: boolean;
  company_discovery_enabled: boolean;
  ai_processing_enabled: boolean;
  document_generation_enabled: boolean;
  application_prep_enabled: boolean;
  auto_submit_enabled: boolean;
};

type SwitchName = keyof AutomationSwitchValues;
type SwitchState = AutomationSwitchValues & {paused?: boolean};
type Request = (path: string, init?: RequestInit) => Promise<unknown>;
type SwitchResponse = {
  profile_id: string;
  version: string;
  switches: SwitchState;
};
type State = {
  scope: string;
  generation: number;
  version: string | null;
  saved: SwitchState | null;
  draft: SwitchState | null;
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
const SWITCHES: Array<{key: SwitchName; label: string; description: string}> = [
  {
    key: 'discovery_enabled',
    label: 'Discovery',
    description: 'Queues bounded local discovery runs for enabled job sources.',
  },
  {
    key: 'company_discovery_enabled',
    label: 'Company Discovery',
    description: 'Checks authorized company sources on their configured cadence.',
  },
  {
    key: 'ai_processing_enabled',
    label: 'AI Processing',
    description: 'Allows optional AI-assisted analysis for this profile.',
  },
  {
    key: 'document_generation_enabled',
    label: 'Document Generation',
    description: 'Prepares tailored resume and cover letter drafts from approved facts.',
  },
  {
    key: 'application_prep_enabled',
    label: 'Application Prep',
    description: 'Builds reviewable application packages without submitting externally.',
  },
  {
    key: 'auto_submit_enabled',
    label: 'Auto Submit',
    description: 'This switch only saves a preference. It cannot send an application.',
  },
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
  if (Object.keys(incoming).some(name => name !== 'paused' && !names.includes(name)) ||
      ('paused' in incoming && typeof incoming.paused !== 'boolean') ||
      names.some(name => typeof incoming[name] !== 'boolean')) {
    throw new Error('Invalid automation switch values.');
  }
  return {
    profile_id: profileId,
    version: result.version,
    switches: incoming as SwitchState,
  };
}

function sameSwitches(left: SwitchState, right: SwitchState): boolean {
  return Boolean(left.paused) === Boolean(right.paused) &&
    SWITCHES.every(({key}) => left[key] === right[key]);
}

export type AutomationGlobalSwitchesProps = {
  profileId: string;
  /** Human-readable profile name displayed instead of the raw internal profile ID. */
  profileName?: string;
  disabled?: boolean;
  /** Optional request seam for deterministic UI tests; production uses the shared API client. */
  request?: Request;
};

export function AutomationGlobalSwitches({
  profileId, profileName, disabled = false, request = api,
}: AutomationGlobalSwitchesProps) {
  const instanceId = useId();
  const profile = profileId ? profileSegment(profileId) : '';
  const scope = profile ? JSON.stringify([profileId]) : '';
  const displayProfile = profileName?.trim() || 'Selected profile';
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
    return <LedgerSection
      title="Automation global switches"
      description="Changes apply only after you save."
    >
      <div className="automation-empty">
        <EmptyState
          title="No profile selected"
          reason="Select a profile to manage its automation switches."
        />
      </div>
    </LedgerSection>;
  }
  if (!shown || !shown.saved || !draft) {
    return <LedgerSection
      title="Automation global switches"
      description={`${displayProfile} — changes apply only after you save.`}
    >
      {shown?.error
        ? <ErrorState
            title="Could not load automation switches"
            problem={shown.error}
            recovery="Check local API connectivity and reload saved switches."
            action={
              <Button variant="secondary" size="small" disabled={disabled} onClick={refresh}>
                Reload saved switches
              </Button>
            }
          />
        : <div className="automation-loading-box">
            <SkeletonRows count={6} />
            <p className="automation-loading-copy" role="status">
              Loading profile automation switches.
            </p>
          </div>}
    </LedgerSection>;
  }

  return <LedgerSection
    title="Automation global switches"
    description={`${displayProfile} — changes apply only after you save.`}
  >
    <div className="automation-switch-row">
      <div className="automation-switch-meta">
        <label className="automation-switch-title" htmlFor={`${instanceId}-pause`}>
          Pause all automation
        </label>
        <p className="automation-switch-desc" id={`${instanceId}-pause-description`}>
          In-app due-date reminders will still appear. You can still review work manually.
          Uncheck and save to resume with your individual settings.
        </p>
      </div>
      <div className="automation-switch-status">
        {shown.saved.paused && !shown.error && <StatusChip variant="stale" icon="clock">Paused</StatusChip>}
      </div>
      <label className="automation-switch-toggle">
        <input
          id={`${instanceId}-pause`}
          type="checkbox"
          aria-describedby={`${instanceId}-pause-description`}
          checked={Boolean(draft.paused)}
          disabled={disabled || shown.loading || shown.saving}
          onChange={event => setState({...shown,
            draft: {...draft, paused: event.currentTarget.checked}, error: null, notice: null,
          })}
        />
      </label>
    </div>
    <div className="automation-switch-list" role="list" aria-label="Profile automation switch controls">
      {SWITCHES.map(({key, label, description}) => {
        const isOn = draft[key];
        const isAutoSubmit = key === 'auto_submit_enabled';
        const inputId = `${instanceId}-${key}`;
        return <div
          className={`automation-switch-row${isAutoSubmit ? ' is-safety-gated' : ''}`}
          role="listitem"
          key={key}
        >
          <div className="automation-switch-meta">
            <label className="automation-switch-title" htmlFor={inputId}>
              {label}
            </label>
            <p id={`${inputId}-description`} className="automation-switch-desc">{description}</p>
          </div>
          <div className="automation-switch-status">
            <StatusChip
              variant={isOn ? (isAutoSubmit ? 'stale' : 'current') : 'attribute'}
              icon={isOn ? (isAutoSubmit ? 'warning' : 'check') : undefined}
            >
              {isAutoSubmit ? 'Unavailable' : `${label}: ${isOn ? 'ON' : 'OFF'}`}
            </StatusChip>
          </div>
          <label className="automation-switch-toggle">
            <input
              id={inputId}
              type="checkbox"
              aria-label={`${label} switch`}
              aria-describedby={`${inputId}-description`}
              checked={isOn}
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
          </label>
        </div>;
      })}
    </div>

    <div className="automation-switch-footer">
      {(changed || shown.notice || shown.error) && (
        <div className="automation-switch-feedback">
          {changed && (
            <p className="automation-switch-status-note is-dirty" role="status">
              <Icon name="warning" size={14} />
              <span>Unsaved switch changes.</span>
            </p>
          )}
          {shown.notice && (
            <p className="automation-switch-status-note is-saved" role="status">
              <Icon name="check" size={14} />
              <span>{shown.notice}</span>
            </p>
          )}
          {shown.error && (
            <ErrorState
              title="Switch update not confirmed"
              problem={shown.error}
              recovery="Reload saved switches before retrying your change."
            />
          )}
        </div>
      )}

      <p className="automation-switch-safety-note">
        External submission remains OFF. Saving preferences cannot enable auto-submit in MJobs 1.0.
      </p>

      <div className="automation-switch-actions">
        <Button
          variant="primary"
          loading={shown.saving}
          disabled={disabled || shown.saving || !changed}
          onClick={() => void save()}
        >
          {shown.saving ? 'Saving automation switches…' : 'Save automation switches'}
        </Button>
        <Button
          variant="secondary"
          disabled={disabled || shown.saving}
          onClick={refresh}
        >
          Reload saved switches
        </Button>
      </div>
    </div>
  </LedgerSection>;
}
