import React, { useEffect, useRef, useState } from 'react';
import { withRequestDeadline } from './api';

export type RetentionPolicyRule = {
  id: string;
  category: string;
  max_age_days: number;
};

export type RetentionPolicy = {
  revision: number;
  config_fingerprint: string;
  enabled: boolean;
  pruning_allowed: boolean;
  rules: RetentionPolicyRule[];
  requires_review: boolean;
};

export type RetentionPolicyUpdate = {
  expected_revision: number;
  expected_config_fingerprint: string;
  enabled: boolean;
  max_age_days_by_rule: Record<string, number>;
  confirmed: true;
};

export type RetentionPolicyErrorCode =
  | 'RETENTION_POLICY_INVALID_CONFIG'
  | 'RETENTION_POLICY_REVISION_CONFLICT'
  | 'RETENTION_POLICY_CONFIG_CHANGED'
  | 'RETENTION_POLICY_INVALID_SETTINGS'
  | 'RETENTION_POLICY_ADMIN_DISABLED'
  | 'RETENTION_POLICY_STORE_UNAVAILABLE'
  | 'RETENTION_POLICY_INVALID_RESULT'
  | 'RETENTION_POLICY_READ_FAILED';

type Fetcher = (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>;

const CATEGORY_LABELS: Record<string, string> = {
  DEBUG_SCREENSHOT: 'Debug screenshots',
  TEMP_HTML: 'Temporary HTML files',
  RAW_PAYLOAD: 'Temporary raw payloads',
  BROWSER_ARTIFACT: 'Temporary browser artifacts',
  GENERATED_TEMPORARY: 'Temporary generated files',
  ROTATED_LOG: 'Rotated logs',
};

const CLEANUP_CONFIRMATION_LABEL = 'I understand cleanup applies only to operator-configured transient rules. File eligibility depends on the server-configured root and path guards.';

type RetentionDataFlow = {
  schema_version: 1;
  hosting_scope: 'CONFIGURED_WORKSPACE_AND_DATABASE';
  session_scope: 'APPLICATION_ISOLATED';
  secret_scope: 'SERVER_SIDE_ONLY';
  cleanup_scope: 'MANAGED_TRANSIENT_CATEGORIES_ONLY';
  provider_retention: 'UNKNOWN';
  transfers: [
    { action: 'SOURCE_VERIFY'; trigger: 'EXPLICIT_USER_ACTION'; destination: 'SELECTED_VERIFIED_EMPLOYER_ORIGIN'; payload_codes: ['PUBLIC_SOURCE_REQUEST'] },
    { action: 'AI_EVALUATION'; trigger: 'OPTIONAL_CONFIGURED_USER_ACTION'; destination: 'SELECTED_CONFIGURED_PROVIDER'; payload_codes: ['job_title', 'company', 'job_description', 'deterministic_match_score']; credential_route: 'SAVED_KEY_TO_OPENAI_PUBLIC_HOST_OR_PROVIDER_RUNTIME_UNKNOWN' },
    { action: 'GMAIL_SCAN'; trigger: 'EXPLICIT_USER_ACTION'; destination: 'GOOGLE_GMAIL'; payload_codes: ['GMAIL_METADATA', 'POSSIBLY_MATCHING_MESSAGE_BODIES'] },
  ];
};

function isClosedDataFlow(value: unknown): value is RetentionDataFlow {
  if (!isRecord(value) || Object.keys(value).sort().join(',') !==
      'cleanup_scope,hosting_scope,provider_retention,schema_version,secret_scope,session_scope,transfers') return false;
  if (value.schema_version !== 1
      || value.hosting_scope !== 'CONFIGURED_WORKSPACE_AND_DATABASE'
      || value.session_scope !== 'APPLICATION_ISOLATED'
      || value.secret_scope !== 'SERVER_SIDE_ONLY'
      || value.cleanup_scope !== 'MANAGED_TRANSIENT_CATEGORIES_ONLY'
      || value.provider_retention !== 'UNKNOWN'
      || !Array.isArray(value.transfers) || value.transfers.length !== 3) return false;
  const [source, ai, gmail] = value.transfers;
  return isRecord(source)
      && Object.keys(source).sort().join(',') === 'action,destination,payload_codes,trigger'
      && source.action === 'SOURCE_VERIFY'
      && source.trigger === 'EXPLICIT_USER_ACTION'
      && source.destination === 'SELECTED_VERIFIED_EMPLOYER_ORIGIN'
      && Array.isArray(source.payload_codes) && source.payload_codes.length === 1
      && source.payload_codes[0] === 'PUBLIC_SOURCE_REQUEST'
    && isRecord(ai)
      && Object.keys(ai).sort().join(',') === 'action,credential_route,destination,payload_codes,trigger'
      && ai.action === 'AI_EVALUATION'
      && ai.trigger === 'OPTIONAL_CONFIGURED_USER_ACTION'
      && ai.destination === 'SELECTED_CONFIGURED_PROVIDER'
      && Array.isArray(ai.payload_codes) && ai.payload_codes.length === 4
      && ai.payload_codes[0] === 'job_title' && ai.payload_codes[1] === 'company'
      && ai.payload_codes[2] === 'job_description' && ai.payload_codes[3] === 'deterministic_match_score'
      && ai.credential_route === 'SAVED_KEY_TO_OPENAI_PUBLIC_HOST_OR_PROVIDER_RUNTIME_UNKNOWN'
    && isRecord(gmail)
      && Object.keys(gmail).sort().join(',') === 'action,destination,payload_codes,trigger'
      && gmail.action === 'GMAIL_SCAN'
      && gmail.trigger === 'EXPLICIT_USER_ACTION'
      && gmail.destination === 'GOOGLE_GMAIL'
      && Array.isArray(gmail.payload_codes) && gmail.payload_codes.length === 2
      && gmail.payload_codes[0] === 'GMAIL_METADATA'
      && gmail.payload_codes[1] === 'POSSIBLY_MATCHING_MESSAGE_BODIES';
}

export async function loadRetentionDataFlow(fetcher: Fetcher = globalThis.fetch): Promise<RetentionDataFlow> {
  try {
    return await withRequestDeadline(async request => {
      const response = await request('/retention/data-flow', {
        method: 'GET',
        headers: { Accept: 'application/json' },
      });
      if (!response.ok) throw new Error('RETENTION_DATA_FLOW_UNAVAILABLE');
      let body: unknown;
      try { body = await response.json(); } catch { throw new Error('RETENTION_DATA_FLOW_UNAVAILABLE'); }
      if (!isClosedDataFlow(body)) throw new Error('RETENTION_DATA_FLOW_UNAVAILABLE');
      return body;
    }, fetcher);
  } catch {
    throw new Error('RETENTION_DATA_FLOW_UNAVAILABLE');
  }
}

function RetentionDataFlowDisclosure({fetcher}: {fetcher: Fetcher}) {
  const [dataFlow, setDataFlow] = useState<RetentionDataFlow | null>(null);
  const [loading, setLoading] = useState(false);
  const [unavailable, setUnavailable] = useState(false);

  async function load() {
    if (loading) return;
    setLoading(true);
    setUnavailable(false);
    try { setDataFlow(await loadRetentionDataFlow(fetcher)); }
    catch { setDataFlow(null); setUnavailable(true); }
    finally { setLoading(false); }
  }

  return <section aria-label="Configured data flow">
    <button type="button" onClick={() => { void load(); }} disabled={loading}>
      {loading ? 'Loading configured data flow…' : dataFlow ? 'Refresh configured data flow' : 'Show configured data flow'}
    </button>
    {unavailable && <p role="alert">Configured data-flow details are unavailable or could not be verified.</p>}
    {dataFlow && <div role="status" aria-label="Verified configured data flow">
      <p>Storage uses the configured workspace and database. Application browser sessions are isolated. Saved secrets remain server-side. This retention setting covers managed transient categories only. Provider retention is unknown.</p>
      <ul>
        <li>Source verification is an explicit action. Review the saved origin on the source’s Verify card. The request is a public source request.</li>
        <li>AI evaluation is an optional configured action. Review the selected provider in the AI plan. It can receive job title, company, job description, and deterministic match score. Saved OpenAI credentials route to the OpenAI public host; runtime provider destination may be unknown.</li>
        <li>Gmail scanning is an explicit action to Google Gmail. It can read Gmail metadata and possibly matching message bodies.</li>
      </ul>
    </div>}
  </section>;
}

const SAFE_ERROR_CODES = new Set<RetentionPolicyErrorCode>([
  'RETENTION_POLICY_INVALID_CONFIG',
  'RETENTION_POLICY_REVISION_CONFLICT',
  'RETENTION_POLICY_CONFIG_CHANGED',
  'RETENTION_POLICY_INVALID_SETTINGS',
  'RETENTION_POLICY_ADMIN_DISABLED',
  'RETENTION_POLICY_STORE_UNAVAILABLE',
  'RETENTION_POLICY_INVALID_RESULT',
  'RETENTION_POLICY_READ_FAILED',
]);

const ERROR_MESSAGES: Record<RetentionPolicyErrorCode, string> = {
  RETENTION_POLICY_INVALID_CONFIG: 'Retention settings are unavailable because server configuration is invalid.',
  RETENTION_POLICY_REVISION_CONFLICT: 'Settings changed on the server. Review them by reloading before saving again.',
  RETENTION_POLICY_CONFIG_CHANGED: 'Server retention configuration changed. Reload and review the new settings before saving again.',
  RETENTION_POLICY_INVALID_SETTINGS: 'Retention settings were not accepted. Review the bounded age values and try again.',
  RETENTION_POLICY_ADMIN_DISABLED: 'Scheduled cleanup is unavailable because server configuration does not permit pruning.',
  RETENTION_POLICY_STORE_UNAVAILABLE: 'Retention settings are unavailable because the local settings store is not ready.',
  RETENTION_POLICY_INVALID_RESULT: 'The server returned settings that could not be safely displayed.',
  RETENTION_POLICY_READ_FAILED: 'Retention settings could not be loaded. Try reloading them.',
};

export class RetentionPolicyRequestError extends Error {
  readonly code: RetentionPolicyErrorCode;
  readonly status: number;

  constructor(code: RetentionPolicyErrorCode, status: number) {
    super(ERROR_MESSAGES[code]);
    this.name = 'RetentionPolicyRequestError';
    this.code = code;
    this.status = status;
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isRetentionPolicyErrorCode(value: unknown): value is RetentionPolicyErrorCode {
  return typeof value === 'string' && SAFE_ERROR_CODES.has(value as RetentionPolicyErrorCode);
}

function errorCodeFrom(body: unknown): RetentionPolicyErrorCode | null {
  if (!isRecord(body)) return null;
  const detail = body.detail;
  const nested = isRecord(detail) ? detail.code : null;
  const candidate = isRetentionPolicyErrorCode(nested) ? nested : body.code;
  return isRetentionPolicyErrorCode(candidate) ? candidate : null;
}

function isPolicyRule(value: unknown): value is RetentionPolicyRule {
  if (!isRecord(value)) return false;
  return Object.keys(value).sort().join(',') === 'category,id,max_age_days'
    && typeof value.id === 'string'
    && /^[A-Za-z0-9_-]{1,40}$/.test(value.id)
    && typeof value.category === 'string'
    && Object.hasOwn(CATEGORY_LABELS, value.category)
    && Number.isInteger(value.max_age_days)
    && Number(value.max_age_days) >= 1
    && Number(value.max_age_days) <= 365;
}

function isRetentionPolicy(value: unknown): value is RetentionPolicy {
  if (!isRecord(value) || Object.keys(value).sort().join(',') !== 'config_fingerprint,enabled,pruning_allowed,requires_review,revision,rules') return false;
  return Number.isInteger(value.revision)
    && Number(value.revision) >= 0
    && typeof value.config_fingerprint === 'string'
    && /^[a-f0-9]{64}$/.test(value.config_fingerprint)
    && typeof value.pruning_allowed === 'boolean'
    && typeof value.enabled === 'boolean'
    && (!value.enabled || value.pruning_allowed)
    && typeof value.requires_review === 'boolean'
    && Array.isArray(value.rules)
    && value.rules.every(isPolicyRule)
    && new Set(value.rules.map(rule => rule.id)).size === value.rules.length;
}

async function readResponse(response: Response): Promise<unknown> {
  let body: unknown;
  try {
    body = await response.json();
  } catch {
    body = null;
  }
  if (!response.ok) {
    const code = errorCodeFrom(body) ?? (response.status === 409
      ? 'RETENTION_POLICY_REVISION_CONFLICT'
      : response.status === 403
        ? 'RETENTION_POLICY_ADMIN_DISABLED'
        : 'RETENTION_POLICY_READ_FAILED');
    throw new RetentionPolicyRequestError(code, response.status);
  }
  if (!isRetentionPolicy(body)) throw new RetentionPolicyRequestError('RETENTION_POLICY_INVALID_RESULT', response.status);
  return body;
}

export async function loadRetentionPolicy(fetcher: Fetcher = globalThis.fetch, signal?: AbortSignal): Promise<RetentionPolicy> {
  return withRequestDeadline(async request => {
  const response = await request('/retention/policy', {
    method: 'GET',
    headers: { Accept: 'application/json' },
  });
  return await readResponse(response) as RetentionPolicy;
  }, fetcher, { signal });
}

export async function saveRetentionPolicy(fetcher: Fetcher, update: RetentionPolicyUpdate, signal?: AbortSignal): Promise<RetentionPolicy> {
  return withRequestDeadline(async request => {
  const response = await request('/retention/policy', {
    method: 'PUT',
    headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
    body: JSON.stringify(update),
  });
  return await readResponse(response) as RetentionPolicy;
  }, fetcher, { signal });
}

export type RetentionPolicyEditorProps = {
  fetcher?: Fetcher;
  policy: RetentionPolicy;
  ages: Record<string, number>;
  enabled: boolean;
  confirmed: boolean;
  errorCode: RetentionPolicyErrorCode | null;
  saving: boolean;
  statusMessage?: string | null;
  onAgeChange: (ruleId: string, age: number) => void;
  onEnabledChange: (enabled: boolean) => void;
  onConfirmedChange: (confirmed: boolean) => void;
  onSave: () => void;
  onReload: () => void;
};

function configuredCategorySummary(policy: RetentionPolicy): string {
  const labels = policy.rules.map(rule =>
    Object.hasOwn(CATEGORY_LABELS, rule.category) ? CATEGORY_LABELS[rule.category] : 'Configured transient category');
  if (labels.length === 0) {
    return 'No managed transient categories are currently configured for retention cleanup.';
  }
  const cleanupState = !policy.pruning_allowed
    ? 'Scheduled cleanup is unavailable because server configuration does not permit pruning.'
    : policy.requires_review
      ? 'Scheduled cleanup remains off until these settings are reviewed and saved.'
      : policy.enabled
        ? 'Scheduled cleanup is enabled in saved settings for these rules only. Saving settings does not confirm that a background sweep has run.'
        : 'Scheduled cleanup is off. Retention preview remains a dry run.';
  return `This view lists operator-configured transient rules for ${labels.join(', ')}. These rules apply only within the server-configured root and file patterns. ${cleanupState}`;
}

export function RetentionPolicyEditor({
  fetcher = globalThis.fetch,
  policy,
  ages,
  enabled,
  confirmed,
  errorCode,
  saving,
  statusMessage,
  onAgeChange,
  onEnabledChange,
  onConfirmedChange,
  onSave,
  onReload,
}: RetentionPolicyEditorProps) {
  const validAges = policy.rules.every(rule => Number.isInteger(ages[rule.id]) && ages[rule.id] >= 1 && ages[rule.id] <= 365);
  const saveDisabled = saving || !validAges || !confirmed || (enabled && (!policy.pruning_allowed || policy.rules.length === 0));
  const errorMessage = errorCode ? ERROR_MESSAGES[errorCode] : null;

  return <section className="panel" aria-labelledby="retention-policy-heading">
    <h2 id="retention-policy-heading">Retention settings</h2>
    <p className="muted">Choose how long files covered by operator-configured transient retention rules are kept. Eligibility is limited to the server-configured root, file patterns, and path guards. This panel does not verify which files exist under that root.</p>
    <p role="status" aria-live="polite">
      {policy.enabled && policy.pruning_allowed
        ? 'Scheduled cleanup is enabled for configured transient data only.'
        : 'Cleanup is off. Retention preview remains a dry run.'}
    </p>
    {policy.requires_review && <p role="status">Server configuration changed or has no saved consent. Review these defaults and save again to enable scheduled cleanup.</p>}
    <label>
      <input
        type="checkbox"
        aria-label="Enable scheduled cleanup"
        checked={enabled}
        disabled={!policy.pruning_allowed || policy.rules.length === 0 || saving}
        onChange={event => onEnabledChange(event.currentTarget.checked)}
      />
      Enable scheduled cleanup
    </label>
    {!policy.pruning_allowed && <p className="muted">Scheduled cleanup is unavailable because server configuration does not permit pruning (pruning disabled or dry-run mode active).</p>}
    {policy.rules.length === 0 && <p className="muted">No managed transient categories are configured for cleanup.</p>}
    <div className="two-col">
      {policy.rules.map(rule => <label key={rule.id}>
        Maximum age for {CATEGORY_LABELS[rule.category]}
        <input
          aria-label={`Maximum age for ${CATEGORY_LABELS[rule.category]}`}
          type="number"
          min={1}
          max={365}
          step={1}
          value={ages[rule.id] ?? rule.max_age_days}
          disabled={saving}
          onChange={event => onAgeChange(rule.id, Number(event.currentTarget.value))}
        />
        <span className="muted">Files older than this age may be removed by the configured scheduled cleanup.</span>
      </label>)}
    </div>
    <label>
      <input
        type="checkbox"
        aria-label={CLEANUP_CONFIRMATION_LABEL}
        checked={confirmed}
        disabled={saving}
        onChange={event => onConfirmedChange(event.currentTarget.checked)}
      />
      {CLEANUP_CONFIRMATION_LABEL}
    </label>
    <p className="muted">Only server-configured managed categories are eligible. Their locations and file patterns are controlled by the server.</p>
    <div className="fact" role="group" aria-labelledby="retention-privacy-disclosure-heading">
      <h3 id="retention-privacy-disclosure-heading">Data storage, external transfers, and secret handling</h3>
      <p>
        <strong>Workspace files and application records.</strong> Workspace files such as generated documents and transient artifacts use the configured workspace root. Application records use the configured database, which your deployment can host locally or remotely. {configuredCategorySummary(policy)} Actual retention eligibility depends on the server-configured root, path guards, and rules. This view shows the configured rules. The server determines which files match when it evaluates those rules.
      </p>
      <p>
        <strong>External transfers.</strong> Viewing or saving these settings calls the MJobs settings API. Employer-source Verify cards show the saved HTTPS origin before you choose Verify; collection can contact configured source endpoints when you run it or scheduled monitoring runs. A local fictional-job fixture does not contact an employer. The AI plan shows its selected provider. A saved OpenAI credential sends requests to https://api.openai.com only when an OpenAI evaluation is explicitly requested. A disabled AI provider makes no model calls during preview. Runtime-configured AI plans identify the provider but do not record its destination, so review the configured service before evaluation. Gmail verification uses Google’s Gmail service only after a read-only connection is configured and you choose Scan. A scan checks up to 10 recent message headers and may fetch matching message bodies. Local retention rules cover only the configured transient files. For AI scoring, provider retention and deletion are unknown. MJobs cleanup does not establish deletion of data sent to a provider.
      </p>
      <p>
        <strong>Secrets and sessions.</strong> Saved credentials and tokens use server-side encrypted storage, and credential values are not returned to this page. Chromium session data is kept in an MJobs-managed browser profile isolated by application. Transient cleanup rules reject protected path components such as "tokens" and "sessions", so this cleanup setting does not manage browser sessions or credentials. This panel does not describe operator or system backup settings.
      </p>
      <RetentionDataFlowDisclosure fetcher={fetcher} />
    </div>
    {errorMessage && <div role="alert">
      <p>{errorMessage}</p>
      {(errorCode === 'RETENTION_POLICY_REVISION_CONFLICT' || errorCode === 'RETENTION_POLICY_CONFIG_CHANGED') && <button type="button" onClick={onReload} disabled={saving}>Reload settings</button>}
      {errorCode === 'RETENTION_POLICY_INVALID_CONFIG' && <button type="button" onClick={onReload} disabled={saving}>Reload settings</button>}
    </div>}
    {statusMessage && <p role="status" aria-live="polite">{statusMessage}</p>}
    <button type="button" onClick={onSave} disabled={saveDisabled}>{saving ? 'Saving retention settings…' : 'Save retention settings'}</button>
  </section>;
}

type RetentionPolicyControlsProps = {
  fetcher?: Fetcher;
  onSaveStateChange?: (saving: boolean, savedRevision?: number) => void;
};

export function RetentionPolicyControls({ fetcher = globalThis.fetch, onSaveStateChange }: RetentionPolicyControlsProps = {}) {
  const [policy, setPolicy] = useState<RetentionPolicy | null>(null);
  const [ages, setAges] = useState<Record<string, number>>({});
  const [enabled, setEnabled] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  const [errorCode, setErrorCode] = useState<RetentionPolicyErrorCode | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [reloadSequence, setReloadSequence] = useState(0);
  const scope = useRef<AbortController | null>(null);

  useEffect(() => {
    let current = true;
    const controller = new AbortController();
    scope.current = controller;
    setLoading(true);
    setSaving(false);
    setErrorCode(null);
    setStatusMessage(null);
    void loadRetentionPolicy(fetcher, controller.signal).then(value => {
      if (!current) return;
      setPolicy(value);
      setAges(Object.fromEntries(value.rules.map(rule => [rule.id, rule.max_age_days])));
      setEnabled(value.enabled);
      setConfirmed(false);
      setErrorCode(null);
      setLoading(false);
    }).catch(error => {
      if (!current) return;
      const code = error instanceof RetentionPolicyRequestError ? error.code : 'RETENTION_POLICY_READ_FAILED';
      setErrorCode(code);
      setLoading(false);
    });
    return () => { current = false; controller.abort(); };
  }, [fetcher, reloadSequence]);

  const save = async () => {
    const controller = scope.current;
    if (!policy || saving || !controller || controller.signal.aborted) return;
    if (!confirmed || (enabled && (!policy.pruning_allowed || policy.rules.length === 0))) return;
    if (!policy.rules.every(rule => Number.isInteger(ages[rule.id]) && ages[rule.id] >= 1 && ages[rule.id] <= 365)) return;
    setSaving(true);
    setErrorCode(null);
    setStatusMessage(null);
    onSaveStateChange?.(true);
    let savedRevision: number | undefined;
    try {
      const updated = await saveRetentionPolicy(fetcher, {
        expected_revision: policy.revision,
        expected_config_fingerprint: policy.config_fingerprint,
        enabled,
        max_age_days_by_rule: Object.fromEntries(policy.rules.map(rule => [rule.id, ages[rule.id]])),
        confirmed: true,
      }, controller.signal);
      if (controller.signal.aborted || scope.current !== controller) return;
      savedRevision = updated.revision;
      setPolicy(updated);
      setAges(Object.fromEntries(updated.rules.map(rule => [rule.id, rule.max_age_days])));
      setEnabled(updated.enabled);
      setConfirmed(false);
      setStatusMessage(updated.enabled
        ? 'Retention settings saved. Scheduled cleanup is enabled for configured transient data only.'
        : 'Retention settings saved. Cleanup remains off and preview remains a dry run.');
    } catch (error) {
      if (controller.signal.aborted || scope.current !== controller) return;
      setErrorCode(error instanceof RetentionPolicyRequestError ? error.code : 'RETENTION_POLICY_READ_FAILED');
    } finally {
      if (!controller.signal.aborted && scope.current === controller) {
        setSaving(false);
        onSaveStateChange?.(false, savedRevision);
      }
    }
  };

  if (loading) return <section className="panel" aria-labelledby="retention-policy-heading">
    <h2 id="retention-policy-heading">Retention settings</h2>
    <p role="status" aria-live="polite">Loading retention settings</p>
  </section>;

  if (!policy) return <section className="panel" aria-labelledby="retention-policy-heading">
    <h2 id="retention-policy-heading">Retention settings</h2>
    <div role="alert">{ERROR_MESSAGES[errorCode ?? 'RETENTION_POLICY_READ_FAILED']}</div>
    <button type="button" onClick={() => setReloadSequence(value => value + 1)}>Reload settings</button>
  </section>;

  return <RetentionPolicyEditor
    fetcher={fetcher}
    policy={policy}
    ages={ages}
    enabled={enabled}
    confirmed={confirmed}
    errorCode={errorCode}
    saving={saving}
    statusMessage={statusMessage}
    onAgeChange={(ruleId, age) => setAges(previous => ({ ...previous, [ruleId]: age }))}
    onEnabledChange={setEnabled}
    onConfirmedChange={setConfirmed}
    onSave={() => { void save(); }}
    onReload={() => setReloadSequence(value => value + 1)}
  />;
}
