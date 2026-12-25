import React, { useEffect, useId, useRef, useState } from 'react';
import { api } from './api';
import { Icon } from './icons';
import {
  Button,
  EmptyState,
  ErrorState,
  LedgerSection,
  RecordCell,
  RecordHeader,
  RecordRow,
  RecordTable,
  SkeletonRows,
  StatusChip,
} from './ui/components';
import './source-submission-policy.css';

export type SourceSubmissionRuleValue = {
  autofill: boolean;
  autosubmit: boolean;
};

export type SourceSubmissionPolicyValue = {
  sources: Record<string, SourceSubmissionRuleValue>;
  unknown: SourceSubmissionRuleValue;
};

type Request = (path: string, init?: RequestInit) => Promise<unknown>;

type PolicyResponse = {
  profile_id: string;
  version: string;
  policy: SourceSubmissionPolicyValue;
  external_submission_enabled: boolean;
};

type State = {
  scope: string;
  generation: number;
  version: string | null;
  saved: SourceSubmissionPolicyValue | null;
  draft: SourceSubmissionPolicyValue | null;
  externalEnabled: boolean | null;
  loading: boolean;
  saving: boolean;
  error: string | null;
  notice: string | null;
};

const PROVIDER_KEY = /^[a-z][a-z0-9_-]{0,63}$/;
const MAX_SOURCES = 64;
const VERSION_PATTERN = /^[0-9a-f]{64}$/;

function plainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function parseRule(value: unknown): SourceSubmissionRuleValue | null {
  if (!plainObject(value)) return null;
  const keys = Object.keys(value);
  if (keys.length !== 2 || !keys.includes('autofill') ||
      !keys.includes('autosubmit') ||
      typeof value.autofill !== 'boolean' ||
      typeof value.autosubmit !== 'boolean') {
    return null;
  }
  return { autofill: value.autofill, autosubmit: value.autosubmit };
}

function parsePolicy(value: unknown): SourceSubmissionPolicyValue | null {
  if (!plainObject(value)) return null;
  const keys = Object.keys(value);
  if (keys.length !== 2 || !keys.includes('sources') ||
      !keys.includes('unknown') || !plainObject(value.sources)) {
    return null;
  }
  const entries = Object.entries(value.sources);
  if (entries.length > MAX_SOURCES) return null;
  const sources: Record<string, SourceSubmissionRuleValue> = {};
  for (const [provider, rawRule] of entries) {
    if (!PROVIDER_KEY.test(provider) || provider === 'unknown' ||
        Object.prototype.hasOwnProperty.call(sources, provider)) {
      return null;
    }
    const rule = parseRule(rawRule);
    if (!rule) return null;
    sources[provider] = rule;
  }
  const unknown = parseRule(value.unknown);
  if (!unknown) return null;
  return { sources, unknown };
}

function clonePolicy(policy: SourceSubmissionPolicyValue): SourceSubmissionPolicyValue {
  return {
    sources: Object.fromEntries(
      Object.entries(policy.sources).map(([provider, rule]) => [provider, {...rule}]),
    ) as Record<string, SourceSubmissionRuleValue>,
    unknown: {...policy.unknown},
  };
}

function sameRule(left: SourceSubmissionRuleValue, right: SourceSubmissionRuleValue): boolean {
  return left.autofill === right.autofill && left.autosubmit === right.autosubmit;
}

function samePolicy(
  left: SourceSubmissionPolicyValue,
  right: SourceSubmissionPolicyValue,
): boolean {
  const leftKeys = Object.keys(left.sources).sort();
  const rightKeys = Object.keys(right.sources).sort();
  if (leftKeys.length !== rightKeys.length ||
      leftKeys.some((key, index) => key !== rightKeys[index]) ||
      !sameRule(left.unknown, right.unknown)) {
    return false;
  }
  return leftKeys.every(key => sameRule(left.sources[key], right.sources[key]));
}

function profileSegment(value: string): string {
  if (!value || value.trim() !== value || value.length > 128 ||
      value === '.' || value === '..' || /[\\/\u0000-\u001f\u007f]/.test(value)) {
    throw new Error('Invalid profile scope.');
  }
  return encodeURIComponent(value);
}

function validateResponse(value: unknown, profileId: string): PolicyResponse {
  if (!plainObject(value)) {
    throw new Error('Invalid source submission policy response.');
  }
  if (value.profile_id !== profileId) {
    throw new Error('Source submission policy profile scope mismatch.');
  }
  if (typeof value.version !== 'string' || !VERSION_PATTERN.test(value.version)) {
    throw new Error('Invalid source submission policy version.');
  }
  if (typeof value.external_submission_enabled !== 'boolean') {
    throw new Error('Invalid external submission state.');
  }
  const policy = parsePolicy(value.policy);
  if (!policy) {
    throw new Error('Invalid source submission policy values.');
  }
  return {
    profile_id: profileId,
    version: value.version,
    policy,
    external_submission_enabled: value.external_submission_enabled,
  };
}

export type SourceSubmissionPolicyEditorProps = {
  profileId: string;
  /** Human-readable active profile name displayed instead of the raw profile ID. */
  profileName?: string;
  disabled?: boolean;
  /** Optional request seam for deterministic UI tests; production uses the shared API client. */
  request?: Request;
};

export function SourceSubmissionPolicyEditor({
  profileId,
  profileName,
  disabled = false,
  request = api,
}: SourceSubmissionPolicyEditorProps) {
  const instanceId = useId();
  const profile = profileId ? profileSegment(profileId) : '';
  const scope = profile ? JSON.stringify([profileId]) : '';
  const displayProfile = profileName?.trim() || 'Selected profile';
  const generation = useRef(0);
  const controllers = useRef(new Map<string, Set<AbortController>>());
  const [refreshValue, setRefreshCounter] = useState(0);
  const [newProvider, setNewProvider] = useState('');
  const [addError, setAddError] = useState<string | null>(null);
  const [state, setState] = useState<State>({
    scope: '', generation: 0, version: null, saved: null, draft: null,
    externalEnabled: null, loading: false, saving: false, error: null, notice: null,
  });

  useEffect(() => {
    const currentGeneration = ++generation.current;
    setNewProvider('');
    setAddError(null);
    if (!scope || !profile) {
      setState({
        scope: '', generation: currentGeneration, version: null, saved: null,
        draft: null, externalEnabled: null, loading: false, saving: false,
        error: null, notice: null,
      });
      return;
    }

    const controller = new AbortController();
    const owned = controllers.current.get(scope) ?? new Set<AbortController>();
    owned.add(controller);
    controllers.current.set(scope, owned);
    setState({
      scope, generation: currentGeneration, version: null, saved: null,
      draft: null, externalEnabled: null, loading: true, saving: false,
      error: null, notice: null,
    });
    void request(`/profiles/${profile}/source-submission-policy`, {
      signal: controller.signal,
    }).then(value => validateResponse(value, profileId)).then(result => {
      if (!controller.signal.aborted && generation.current === currentGeneration) {
        setState({
          scope, generation: currentGeneration, version: result.version,
          saved: result.policy, draft: clonePolicy(result.policy),
          externalEnabled: result.external_submission_enabled, loading: false,
          saving: false, error: null, notice: null,
        });
      }
    }).catch(() => {
      if (!controller.signal.aborted && generation.current === currentGeneration) {
        setState({
          scope, generation: currentGeneration, version: null, saved: null,
          draft: null, externalEnabled: null, loading: false, saving: false,
          error: 'Source submission policy could not be loaded. Reload to check the saved state.',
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
    !samePolicy(visible.saved, visible.draft));

  async function save() {
    const current = visible;
    if (!profile || !current || !current.version || !current.saved ||
        !current.draft || !changed || current.saving || disabled) return;
    const draftPolicy = parsePolicy(current.draft);
    if (!draftPolicy) {
      setState({...current, error: 'The draft source policy is invalid. Reload saved values before retrying.'});
      return;
    }
    const currentGeneration = generation.current;
    const controller = new AbortController();
    const owned = controllers.current.get(scope) ?? new Set<AbortController>();
    owned.add(controller);
    controllers.current.set(scope, owned);
    setState({...current, saving: true, error: null, notice: null});
    try {
      const saved = validateResponse(await request(
        `/profiles/${profile}/source-submission-policy`,
        {
          method: 'PUT',
          signal: controller.signal,
          body: JSON.stringify({
            expected_version: current.version,
            policy: draftPolicy,
          }),
        },
      ), profileId);
      if (controller.signal.aborted || generation.current !== currentGeneration) return;
      if (!samePolicy(saved.policy, draftPolicy) || saved.version === current.version) {
        throw new Error('Save receipt mismatch.');
      }
      const readback = validateResponse(await request(
        `/profiles/${profile}/source-submission-policy`,
        {signal: controller.signal},
      ), profileId);
      if (controller.signal.aborted || generation.current !== currentGeneration) return;
      if (readback.version !== saved.version ||
          !samePolicy(readback.policy, saved.policy)) {
        throw new Error('Saved source policy was not confirmed by readback.');
      }
      setState({
        scope, generation: currentGeneration, version: readback.version,
        saved: readback.policy, draft: clonePolicy(readback.policy),
        externalEnabled: readback.external_submission_enabled, loading: false,
        saving: false, error: null,
        notice: 'Source submission policy saved and reloaded.',
      });
    } catch {
      if (!controller.signal.aborted && generation.current === currentGeneration) {
        setState({
          ...current, saving: false,
          error: 'Source submission policy could not be confirmed. Reload saved values before retrying.',
          notice: null,
        });
      }
    } finally {
      owned.delete(controller);
    }
  }

  function updateRule(
    provider: string | 'unknown',
    field: 'autofill' | 'autosubmit',
    checked: boolean,
  ) {
    setState(current => {
      if (current.scope !== scope || current.generation !== generation.current ||
          !current.draft) {
        return current;
      }
      const draft = current.draft;
      const next = provider === 'unknown'
        ? {
          ...draft,
          unknown: {...draft.unknown, [field]: checked},
        }
        : {
          ...draft,
          sources: {
            ...draft.sources,
            [provider]: {...draft.sources[provider], [field]: checked},
          },
        };
      return {...current, draft: next, error: null, notice: null};
    });
    setAddError(null);
  }

  function addProvider() {
    const current = visible;
    if (!current?.draft || disabled || current.saving) return;
    const provider = newProvider.trim().toLowerCase();
    if (!PROVIDER_KEY.test(provider) || provider === 'unknown') {
      setAddError('Use a provider ID of lowercase letters, digits, hyphens, or underscores (up to 64 characters), excluding unknown.');
      return;
    }
    if (Object.prototype.hasOwnProperty.call(current.draft.sources, provider)) {
      setAddError('That source already has a policy row.');
      return;
    }
    if (Object.keys(current.draft.sources).length >= MAX_SOURCES) {
      setAddError('At most 64 source policy rows are allowed.');
      return;
    }
    setNewProvider('');
    setAddError(null);
    setState(stateValue => {
      if (stateValue.scope !== scope ||
          stateValue.generation !== generation.current || !stateValue.draft) {
        return stateValue;
      }
      return {
        ...stateValue,
        draft: {
          ...stateValue.draft,
          sources: {
            ...stateValue.draft.sources,
            [provider]: {autofill: true, autosubmit: false},
          },
        },
        error: null,
        notice: null,
      };
    });
  }

  function removeProvider(provider: string) {
    const current = visible;
    if (!current?.draft || disabled || current.saving) return;
    setAddError(null);
    setState(stateValue => {
      if (stateValue.scope !== scope ||
          stateValue.generation !== generation.current || !stateValue.draft) {
        return stateValue;
      }
      const sources = {...stateValue.draft.sources};
      delete sources[provider];
      return {
        ...stateValue,
        draft: {...stateValue.draft, sources},
        error: null,
        notice: null,
      };
    });
  }

  const refresh = () => setRefreshCounter(value => value + 1);
  const shown = visible;
  const draft = shown?.draft;
  if (!profileId) {
    return <LedgerSection
      title="Source submission policy"
      description="Per-source autofill and autosubmit preferences."
    >
      <div className="source-policy-empty">
        <EmptyState
          title="No profile selected"
          reason="Select a profile to manage its source submission policy."
        />
      </div>
    </LedgerSection>;
  }
  if (!shown || !shown.saved || !draft) {
    return <LedgerSection
      title="Source submission policy"
      description={`${displayProfile} — changes apply only after you save.`}
    >
      {shown?.error
        ? <ErrorState
            title="Could not load source submission policy"
            problem={shown.error}
            recovery="Check local API connectivity and reload the saved policy."
            action={
              <Button variant="secondary" size="small" disabled={disabled} onClick={refresh}>
                Reload saved policy
              </Button>
            }
          />
        : <div className="source-policy-loading">
            <SkeletonRows count={4} />
            <p className="source-policy-loading-copy" role="status">
              Loading profile source submission policy.
            </p>
          </div>}
    </LedgerSection>;
  }

  const providers = Object.keys(draft.sources).sort();
  const externalLabel = shown.externalEnabled === false
    ? 'External submission OFF'
    : shown.externalEnabled === true
      ? 'External submission enabled'
      : 'External submission unavailable';
  const addDisabled = disabled || shown.saving || !newProvider.trim();

  return <LedgerSection
    title="Source submission policy"
    description={`${displayProfile} — changes apply only after you save.`}
  >
    <div className="source-policy-meta">
      <StatusChip
        variant={shown.externalEnabled === true ? 'stale' : 'safety'}
        icon={shown.externalEnabled === true ? 'warning' : 'shield'}
      >
        {externalLabel}
      </StatusChip>
      <span className="source-policy-count num">
        {providers.length} configured source{providers.length === 1 ? '' : 's'}
        {' '}+ unknown fallback
      </span>
    </div>

    <p className="source-policy-safety-note">
      These rows are preferences, not submission consent. Autosubmit still requires the
      profile Auto Submit switch and the deployment external submission gate. Unknown or
      unlisted providers use the fallback row.
    </p>

    <div className="source-policy-table-wrap">
      <RecordTable label="Source submission policy rows">
        <RecordHeader columns={['Source', 'Autofill', 'Autosubmit', 'Row']} />
        {providers.map(provider => <RecordRow key={provider} className="source-policy-row">
          <RecordCell className="is-primary">
            <span className="source-policy-provider">{provider}</span>
          </RecordCell>
          <RecordCell>
            <span className="source-policy-cell-label">Autofill</span>
            <label className="source-policy-toggle">
              <input
                type="checkbox"
                aria-label={`${provider} autofill`}
                checked={draft.sources[provider].autofill}
                disabled={disabled || shown.saving}
                onChange={event => updateRule(
                  provider, 'autofill', event.currentTarget.checked,
                )}
              />
            </label>
          </RecordCell>
          <RecordCell>
            <span className="source-policy-cell-label">Autosubmit</span>
            <label className="source-policy-toggle">
              <input
                type="checkbox"
                aria-label={`${provider} autosubmit`}
                checked={draft.sources[provider].autosubmit}
                disabled={disabled || shown.saving}
                onChange={event => updateRule(
                  provider, 'autosubmit', event.currentTarget.checked,
                )}
              />
            </label>
          </RecordCell>
          <RecordCell className="source-policy-row-action">
            <Button
              variant="quiet"
              size="small"
              aria-label={`Remove ${provider} row`}
              disabled={disabled || shown.saving}
              onClick={() => removeProvider(provider)}
            >
              Remove
            </Button>
          </RecordCell>
        </RecordRow>)}
        <RecordRow className="source-policy-row is-unknown">
          <RecordCell className="is-primary">
            <span className="source-policy-provider">Unknown</span>
            <span className="source-policy-provider-note">
              Fallback for unlisted or unrecognized providers
            </span>
          </RecordCell>
          <RecordCell>
            <span className="source-policy-cell-label">Autofill</span>
            <label className="source-policy-toggle">
              <input
                type="checkbox"
                aria-label="Unknown fallback autofill"
                checked={draft.unknown.autofill}
                disabled={disabled || shown.saving}
                onChange={event => updateRule(
                  'unknown', 'autofill', event.currentTarget.checked,
                )}
              />
            </label>
          </RecordCell>
          <RecordCell>
            <span className="source-policy-cell-label">Autosubmit</span>
            <label className="source-policy-toggle">
              <input
                type="checkbox"
                aria-label="Unknown fallback autosubmit"
                checked={draft.unknown.autosubmit}
                disabled={disabled || shown.saving}
                onChange={event => updateRule(
                  'unknown', 'autosubmit', event.currentTarget.checked,
                )}
              />
            </label>
          </RecordCell>
          <RecordCell className="source-policy-row-action">
            <span className="source-policy-locked">Fallback row</span>
          </RecordCell>
        </RecordRow>
      </RecordTable>
    </div>

    <div className="source-policy-add">
      <label className="source-policy-add-label" htmlFor={`${instanceId}-provider`}>
        Add source provider
      </label>
      <div className="source-policy-add-row">
        <input
          id={`${instanceId}-provider`}
          className="source-policy-input"
          type="text"
          aria-label="New source provider"
          placeholder="e.g. ashby"
          maxLength={64}
          value={newProvider}
          disabled={disabled || shown.saving}
          onChange={event => {
            setNewProvider(event.currentTarget.value);
            setAddError(null);
          }}
          onKeyDown={event => {
            if (event.key === 'Enter') {
              event.preventDefault();
              addProvider();
            }
          }}
        />
        <Button
          variant="secondary"
          size="small"
          disabled={addDisabled}
          onClick={addProvider}
        >
          Add source row
        </Button>
      </div>
      <p className="source-policy-hint">
        Provider IDs use lowercase letters, digits, hyphens, or underscores, up to 64
        characters. New rows start with autosubmit off.
      </p>
      {addError && (
        <p className="source-policy-add-error" role="alert">
          <Icon name="warning" size={14} />
          <span>{addError}</span>
        </p>
      )}
    </div>

    <div className="source-policy-footer">
      {(changed || shown.notice || shown.error) && (
        <div className="source-policy-feedback">
          {changed && (
            <p className="source-policy-status-note is-dirty" role="status">
              <Icon name="warning" size={14} />
              <span>Unsaved source policy changes.</span>
            </p>
          )}
          {shown.notice && (
            <p className="source-policy-status-note is-saved" role="status">
              <Icon name="check" size={14} />
              <span>{shown.notice}</span>
            </p>
          )}
          {shown.error && (
            <ErrorState
              title="Policy update not confirmed"
              problem={shown.error}
              recovery="Reload saved values before retrying your change."
            />
          )}
        </div>
      )}

      <div className="source-policy-actions">
        <Button
          variant="primary"
          loading={shown.saving}
          disabled={disabled || shown.saving || !changed}
          onClick={() => void save()}
        >
          {shown.saving ? 'Saving source policy…' : 'Save source policy'}
        </Button>
        <Button
          variant="secondary"
          disabled={disabled || shown.saving}
          onClick={refresh}
        >
          Reload saved policy
        </Button>
      </div>
    </div>
  </LedgerSection>;
}
