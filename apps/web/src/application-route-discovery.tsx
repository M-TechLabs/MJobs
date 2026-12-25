import React, { useEffect, useRef, useState } from 'react';

export type ApplicationRouteDiscoveryResult = {
  source_route_id: string;
  status: 'RESOLVED_ATS_ROUTE' | 'RESOLVED_EMPLOYER_ROUTE' | 'UNRESOLVED' | 'BLOCKED';
  candidate_url?: string;
  provider?: string;
  tenant?: string;
};

export const BLOCKED_ATS_HINT_PROVIDERS = [
  'greenhouse', 'lever', 'ashby', 'workable', 'recruitee', 'smartrecruiters', 'jobvite', 'workday',
] as const;

export type BlockedAtsHintProvider = typeof BLOCKED_ATS_HINT_PROVIDERS[number];

export type BlockedAtsHint = {
  provider: BlockedAtsHintProvider;
  tenant: string;
  verified: false;
};

const BLOCKED_ATS_PROVIDER_LABELS: Record<BlockedAtsHintProvider, string> = {
  greenhouse: 'Greenhouse',
  lever: 'Lever',
  ashby: 'Ashby',
  workable: 'Workable',
  recruitee: 'Recruitee',
  smartrecruiters: 'SmartRecruiters',
  jobvite: 'Jobvite',
  workday: 'Workday',
};

const BLOCKED_ATS_TENANT_PATTERNS: Record<BlockedAtsHintProvider, RegExp> = {
  greenhouse: /^[a-z0-9][a-z0-9_-]{0,79}$/,
  lever: /^(global|eu):[a-z0-9][a-z0-9_-]{0,79}$/,
  ashby: /^[a-z0-9][a-z0-9_-]{0,127}$/,
  workable: /^[a-z0-9][a-z0-9_-]{0,127}$/,
  recruitee: /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/,
  smartrecruiters: /^[a-z0-9][a-z0-9_-]{0,127}$/,
  jobvite: /^[a-z0-9][a-z0-9_-]{0,127}$/,
  workday: /^[a-z0-9][a-z0-9-]{0,79}$/,
};

const RECRUITEE_RESERVED_TENANTS = new Set([
  'www', 'api', 'app', 'docs', 'help', 'status', 'blog', 'legal', 'trust',
]);

export type DiscoveryRequestState = 'NEEDS_ORIGIN_REVIEW' | 'QUEUED' | 'DISMISSED';

export type BlockedAtsDiscoveryReceipt = {
  profile_id: string;
  job_id: string;
  route_id: string;
  status: 'RESOLVED_ATS_ROUTE' | 'RESOLVED_EMPLOYER_ROUTE' | 'UNRESOLVED' | 'BLOCKED';
  ats_hint?: BlockedAtsHint;
  discovery_request: {
    id: string;
    state: DiscoveryRequestState;
    status: string;
    revision: number;
    reasons: string[];
  } | null;
};

export type VerifiedRouteIntentOutcome = {
  status: 'queued' | 'running' | 'succeeded' | 'refused' | 'failed' | 'stale' | 'unknown';
  reason: string | null;
  operation_state: string | null;
  updated_at: string | null;
};

export type VerifiedRouteDiscoveryIntentReceipt = {
  id: string;
  request_id: string;
  profile_id: string;
  profile_version: string;
  job_id: string;
  company_id: string;
  source_route_id: string;
  destination_route_id: string;
  provider: string;
  tenant: string;
  state: 'NEEDS_ORIGIN_REVIEW' | 'QUEUED' | 'DISMISSED' | 'COALESCED';
  revision: number;
  operation_id: string | null;
  can_approve: boolean;
  outcome?: VerifiedRouteIntentOutcome | null;
};

type Props = {
  routeId: string;
  routeLabel: string;
  profileId?: string;
  jobId?: string;
  disabled?: boolean;
  onCheck: (routeId: string) => Promise<ApplicationRouteDiscoveryResult>;
  onReadVerifiedRouteIntents?: (routeId: string) => Promise<VerifiedRouteDiscoveryIntentReceipt[]>;
  onSaveDestination?: (routeId: string, requestId: string) => Promise<VerifiedRouteDiscoveryIntentReceipt | RouteSaveDiscoveryUnavailable | null>;
  onDiscoverBlockedAts?: (routeId: string) => Promise<BlockedAtsDiscoveryReceipt>;
  onApproveVerifiedRouteIntent?: (requestId: string, revision: number) => Promise<VerifiedRouteDiscoveryIntentReceipt>;
  onDismissVerifiedRouteIntent?: (requestId: string, revision: number) => Promise<VerifiedRouteDiscoveryIntentReceipt>;
};

// The route was saved, but this provider has no discovery collector.
export type RouteSaveDiscoveryUnavailable = { discovery: 'UNAVAILABLE_PROVIDER' };

export function safeCandidateUrl(value?: string) {
  if (!value) return null;
  try {
    const url = new URL(value);
    if (url.protocol !== 'https:' || url.username || url.password || url.search || url.hash) return null;
    return url.toString();
  } catch {
    return null;
  }
}

const VALID_STATUSES = new Set([
  'RESOLVED_ATS_ROUTE',
  'RESOLVED_EMPLOYER_ROUTE',
  'UNRESOLVED',
  'BLOCKED',
]);

const VALID_REQUEST_STATES = new Set<DiscoveryRequestState>([
  'NEEDS_ORIGIN_REVIEW',
  'QUEUED',
  'DISMISSED',
]);

const VALID_OPERATION_STATUSES = new Set([
  'NEEDS_ORIGIN_REVIEW',
  'QUEUED',
  'DISMISSED',
  'RUNNING',
  'SUCCEEDED',
  'FAILED',
  'BLOCKED',
  'CANCELLED',
]);

const VALID_ROUTE_INTENT_STATES = new Set([
  'NEEDS_ORIGIN_REVIEW', 'QUEUED', 'DISMISSED', 'COALESCED',
]);
const VALID_ROUTE_INTENT_OUTCOMES = new Set([
  'queued', 'running', 'succeeded', 'refused', 'failed', 'stale', 'unknown',
]);
const SAFE_TYPED_REASON = /^[A-Z][A-Z0-9_]{0,63}$/;

function isRouteIntentOutcome(value: unknown): value is VerifiedRouteIntentOutcome {
  if (!value || typeof value !== 'object') return false;
  const raw = value as Record<string, unknown>;
  return typeof raw.status === 'string' && VALID_ROUTE_INTENT_OUTCOMES.has(raw.status)
    && (raw.reason === null || typeof raw.reason === 'string')
    && (raw.operation_state === null || typeof raw.operation_state === 'string')
    && (raw.updated_at === null || typeof raw.updated_at === 'string');
}

function RouteIntentOutcome({ outcome }: { outcome: VerifiedRouteIntentOutcome | null | undefined }) {
  if (!outcome) {
    return <p role="alert">Discovery status is unavailable. Reload the selected job to read its durable state. Nothing was resent.</p>;
  }
  const reason = outcome.reason && SAFE_TYPED_REASON.test(outcome.reason)
    ? ` Reason: ${outcome.reason}.` : '';
  switch (outcome.status) {
    case 'queued':
      return <p>Employer discovery was approved and queued from verified employer-origin evidence. No application was submitted.</p>;
    case 'running':
      return <p>Employer discovery is running. No application was submitted.</p>;
    case 'succeeded':
      return <p>Employer discovery completed. No application was submitted.</p>;
    case 'refused':
      return <p>Employer discovery was refused by the worker.{reason} No application was submitted.</p>;
    case 'failed':
      return <p>Employer discovery failed.{reason} No application was submitted. It is not retried automatically.</p>;
    case 'stale':
      return <p role="alert">Employer discovery status is stale: its worker lease expired. Reload the selected job to refresh. Nothing was resent.</p>;
    default:
      return <p role="alert">Employer discovery status is unknown. Reload the selected job to refresh. Nothing was resent.</p>;
  }
}

export function validateVerifiedRouteIntentReceipt(
  value: unknown,
  expectedRouteId: string,
  expectedProfileId?: string,
  expectedJobId?: string,
): VerifiedRouteDiscoveryIntentReceipt | null {
  if (!value || typeof value !== 'object') return null;
  const raw = value as Record<string, unknown>;
  if (
    typeof raw.id !== 'string' || !raw.id
    || typeof raw.request_id !== 'string' || !raw.request_id
    || typeof raw.profile_id !== 'string' || !raw.profile_id
    || typeof raw.profile_version !== 'string' || !raw.profile_version
    || typeof raw.job_id !== 'string' || !raw.job_id
    || typeof raw.company_id !== 'string' || !raw.company_id
    || typeof raw.source_route_id !== 'string' || raw.source_route_id !== expectedRouteId
    || typeof raw.destination_route_id !== 'string' || !raw.destination_route_id
    || raw.destination_route_id === raw.source_route_id
    || typeof raw.provider !== 'string' || !raw.provider
    || typeof raw.tenant !== 'string' || !raw.tenant
    || typeof raw.state !== 'string' || !VALID_ROUTE_INTENT_STATES.has(raw.state)
    || typeof raw.revision !== 'number' || !Number.isInteger(raw.revision) || raw.revision < 1
    || !(raw.operation_id === null || (typeof raw.operation_id === 'string' && raw.operation_id.length > 0))
    || typeof raw.can_approve !== 'boolean'
    || (raw.outcome !== undefined && raw.outcome !== null && !isRouteIntentOutcome(raw.outcome))
    || (expectedProfileId !== undefined && raw.profile_id !== expectedProfileId)
    || (expectedJobId !== undefined && raw.job_id !== expectedJobId)
    || (raw.state === 'QUEUED' && raw.operation_id === null)
    || (raw.state !== 'NEEDS_ORIGIN_REVIEW' && raw.can_approve)
  ) return null;
  return raw as VerifiedRouteDiscoveryIntentReceipt;
}

export function validateBlockedAtsDiscoveryReceipt(
  value: unknown,
  expectedRouteId: string,
  expectedProfileId?: string,
  expectedJobId?: string,
): BlockedAtsDiscoveryReceipt | null {
  if (!value || typeof value !== 'object') return null;
  const raw = value as Record<string, unknown>;
  if (
    typeof raw.profile_id !== 'string' || !raw.profile_id
    || typeof raw.job_id !== 'string' || !raw.job_id
    || typeof raw.route_id !== 'string' || raw.route_id !== expectedRouteId
    || (expectedProfileId !== undefined && raw.profile_id !== expectedProfileId)
    || (expectedJobId !== undefined && raw.job_id !== expectedJobId)
    || typeof raw.status !== 'string' || !VALID_STATUSES.has(raw.status)
  ) {
    return null;
  }

  let validatedHint: BlockedAtsHint | undefined;
  if (raw.ats_hint !== undefined) {
    if (raw.status !== 'BLOCKED' || !raw.ats_hint || typeof raw.ats_hint !== 'object') return null;
    const hint = raw.ats_hint as Record<string, unknown>;
    const provider = typeof hint.provider === 'string' ? hint.provider : '';
    if (
      !(BLOCKED_ATS_HINT_PROVIDERS as readonly string[]).includes(provider)
      || hint.verified !== false
      || 'host' in hint
      || 'candidate_url' in hint
      || typeof hint.tenant !== 'string'
      || !BLOCKED_ATS_TENANT_PATTERNS[provider as BlockedAtsHintProvider].test(hint.tenant)
      || (provider === 'greenhouse' && hint.tenant === 'embed')
      || (provider === 'recruitee' && RECRUITEE_RESERVED_TENANTS.has(hint.tenant))
    ) {
      return null;
    }
    validatedHint = {
      provider: provider as BlockedAtsHintProvider,
      tenant: hint.tenant,
      verified: false,
    };
  }

  let validatedRequest: BlockedAtsDiscoveryReceipt['discovery_request'] = null;
  if (raw.discovery_request !== null) {
    if (!raw.discovery_request || typeof raw.discovery_request !== 'object') return null;
    const req = raw.discovery_request as Record<string, unknown>;
    if (
      typeof req.id !== 'string' || req.id.length === 0 || req.id.length > 128
      || typeof req.state !== 'string' || !VALID_REQUEST_STATES.has(req.state as DiscoveryRequestState)
      || typeof req.status !== 'string' || !VALID_OPERATION_STATUSES.has(req.status)
      || typeof req.revision !== 'number' || !Number.isInteger(req.revision) || req.revision < 1
      || !Array.isArray(req.reasons) || req.reasons.some(item => typeof item !== 'string' || !/^[A-Z0-9_]{1,64}$/.test(item))
    ) {
      return null;
    }
    if (req.state === 'NEEDS_ORIGIN_REVIEW' && !validatedHint) {
      return null;
    }
    validatedRequest = {
      id: req.id,
      state: req.state as DiscoveryRequestState,
      status: req.status,
      revision: req.revision,
      reasons: [...req.reasons],
    };
  }

  return {
    profile_id: raw.profile_id,
    job_id: raw.job_id,
    route_id: raw.route_id,
    status: raw.status as BlockedAtsDiscoveryReceipt['status'],
    ...(validatedHint ? { ats_hint: validatedHint } : {}),
    discovery_request: validatedRequest,
  };
}

export function ApplicationRouteDiscovery(props: Props) {
  // A new route, profile, or job owns new results and pending work; old completions keep their old state.
  return <RouteDiscoveryState key={JSON.stringify([props.routeId, props.profileId ?? null, props.jobId ?? null])} {...props}/>;
}

function RouteDiscoveryState({ routeId, routeLabel, profileId, jobId, disabled = false,
  onCheck, onReadVerifiedRouteIntents, onSaveDestination, onDiscoverBlockedAts,
  onApproveVerifiedRouteIntent, onDismissVerifiedRouteIntent }: Props) {
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [discovering, setDiscovering] = useState(false);
  const [result, setResult] = useState<ApplicationRouteDiscoveryResult | null>(null);
  const [failed, setFailed] = useState(false);
  const [saved, setSaved] = useState(false);
  const [saveFailed, setSaveFailed] = useState(false);
  const [routeIntents, setRouteIntents] = useState<VerifiedRouteDiscoveryIntentReceipt[]>([]);
  const routeIntent = routeIntents[0] ?? null;
  const [routeIntentAction, setRouteIntentAction] = useState<'approve' | 'dismiss' | null>(null);
  const [routeIntentFailed, setRouteIntentFailed] = useState(false);
  const [discoveryUnavailable, setDiscoveryUnavailable] = useState(false);
  const [discoveryReceipt, setDiscoveryReceipt] = useState<BlockedAtsDiscoveryReceipt | null>(null);
  const [discoveryFailed, setDiscoveryFailed] = useState(false);
  const inFlight = useRef<'check' | 'save' | 'discover' | null>(null);
  const saveRequestId = useRef<string | null>(null);
  const mounted = useRef(true);
  const routeIntentEpoch = useRef(0);
  const readCallback = useRef(onReadVerifiedRouteIntents);
  readCallback.current = onReadVerifiedRouteIntents;

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  useEffect(() => {
    let current = true;
    const readEpoch = routeIntentEpoch.current;
    const callback = readCallback.current;
    if (callback && profileId && jobId) {
      void callback(routeId).then((receipts) => {
        if (!current || !mounted.current || readEpoch !== routeIntentEpoch.current) return;
        const validated = receipts.map(receipt => validateVerifiedRouteIntentReceipt(
          receipt, routeId, profileId, jobId,
        ));
        if (validated.some(receipt => receipt === null)) throw new Error('STALE_OR_FOREIGN_ROUTE_INTENT');
        setRouteIntents(validated as VerifiedRouteDiscoveryIntentReceipt[]);
      }).catch(() => {
        // A read that predates a later save or review change must not report failure over it.
        if (current && mounted.current && readEpoch === routeIntentEpoch.current) setRouteIntentFailed(true);
      });
    }
    return () => { current = false; };
  }, [routeId, profileId, jobId]);

  async function check() {
    if (disabled || inFlight.current !== null) return;
    inFlight.current = 'check';
    setLoading(true);
    setFailed(false);
    setResult(null);
    setSaved(false);
    setSaveFailed(false);
    setRouteIntentFailed(false);
    saveRequestId.current = null;
    setDiscoveryReceipt(null);
    setDiscoveryFailed(false);
    try {
      const response = await onCheck(routeId);
      if (!mounted.current) return;
      if (response.source_route_id !== routeId) {
        setFailed(true);
        return;
      }
      setResult(response);
    } catch {
      if (mounted.current) setFailed(true);
    } finally {
      inFlight.current = null;
      if (mounted.current) setLoading(false);
    }
  }

  async function saveDestination() {
    if (!onSaveDestination || disabled || inFlight.current !== null) return;
    inFlight.current = 'save';
    setSaving(true);
    setSaveFailed(false);
    try {
      const requestId = saveRequestId.current ?? crypto.randomUUID();
      saveRequestId.current = requestId;
      const outcome = await onSaveDestination(routeId, requestId);
      if (outcome !== null && 'discovery' in outcome) {
        if (mounted.current) {
          routeIntentEpoch.current += 1;
          setRouteIntents([]);
          setRouteIntentFailed(false);
          setDiscoveryUnavailable(true);
          setSaved(true);
        }
        return;
      }
      const receipt = outcome;
      const validated = receipt === null ? null : validateVerifiedRouteIntentReceipt(
        receipt, routeId, profileId, jobId,
      );
      if (receipt !== null && !validated) throw new Error('STALE_OR_FOREIGN_ROUTE_INTENT');
      if (mounted.current) {
        routeIntentEpoch.current += 1;
        setRouteIntents(validated ? [validated] : []);
        setRouteIntentFailed(false);
        setDiscoveryUnavailable(false);
        setSaved(true);
      }
    } catch {
      if (mounted.current) setSaveFailed(true);
    } finally {
      inFlight.current = null;
      if (mounted.current) setSaving(false);
    }
  }

  async function reviewVerifiedRouteIntent(action: 'approve' | 'dismiss', target = routeIntent) {
    if (!target || disabled || inFlight.current !== null) return;
    const callback = action === 'approve' ? onApproveVerifiedRouteIntent : onDismissVerifiedRouteIntent;
    if (!callback) return;
    inFlight.current = 'save';
    setRouteIntentAction(action);
    setRouteIntentFailed(false);
    try {
      const updated = await callback(target.request_id, target.revision);
      const validated = validateVerifiedRouteIntentReceipt(updated, routeId, profileId, jobId);
      if (!validated) throw new Error('STALE_OR_FOREIGN_ROUTE_INTENT');
      if (mounted.current) {
        routeIntentEpoch.current += 1;
        setRouteIntents(current => current.map(item =>
          item.request_id === validated.request_id ? validated : item,
        ));
      }
    } catch {
      if (mounted.current) setRouteIntentFailed(true);
    } finally {
      inFlight.current = null;
      if (mounted.current) setRouteIntentAction(null);
    }
  }

  async function discoverBlockedAts() {
    if (!onDiscoverBlockedAts || disabled || inFlight.current !== null) return;
    inFlight.current = 'discover';
    setDiscovering(true);
    setDiscoveryFailed(false);
    setDiscoveryReceipt(null);
    try {
      const raw = await onDiscoverBlockedAts(routeId);
      if (!mounted.current) return;
      const validated = validateBlockedAtsDiscoveryReceipt(raw, routeId, profileId, jobId);
      if (!validated) {
        setDiscoveryFailed(true);
        return;
      }
      setDiscoveryReceipt(validated);
    } catch {
      if (mounted.current) setDiscoveryFailed(true);
    } finally {
      inFlight.current = null;
      if (mounted.current) setDiscovering(false);
    }
  }

  const candidate = safeCandidateUrl(result?.candidate_url);
  const busy = disabled || loading || saving || discovering;
  return <section className="fact" aria-label={`Employer route check for ${routeLabel}`}>
    <div className="toolbar"><div><strong>{routeLabel}</strong><p className="muted">Check only when requested. MJobs follows a short, public HTTPS redirect chain and never changes the selected route or submits.</p></div>
      <button type="button" disabled={busy} onClick={() => void check()}>{loading ? 'Checking employer route…' : 'Check employer route'}</button>
    </div>
    {failed && <p role="status">This route could not be checked. Your saved route and selection are unchanged.</p>}
    {result?.status === 'RESOLVED_ATS_ROUTE' && candidate && <div role="status">
      <p>Redirect reached the employer’s verified {result.provider || 'ATS'} tenant{result.tenant ? ` “${result.tenant}”` : ''}. Review the destination before using it. Your saved route and selection are unchanged.</p>
      <a href={candidate} target="_blank" rel="noreferrer">Review detected ATS destination ↗</a>
      {onSaveDestination && !saved && <button type="button" disabled={busy}
        onClick={() => void saveDestination()}>{saving ? 'Saving verified destination…' : 'Save detected destination as selectable route'}</button>}
      {saved && <p>Saved as a selectable route. Your current route selection is unchanged. Review the option above; preparation still follows your saved route preference. Nothing is submitted.</p>}
      {saveFailed && <p role="alert">The destination could not be saved. Your saved route and selection are unchanged; check it again before retrying.</p>}
    </div>}
    {routeIntents.map((intent, index) => <div className="fact" key={intent.request_id} aria-label={`Verified ATS discovery review ${index + 1}`}>
      {intent.state === 'NEEDS_ORIGIN_REVIEW' && <>
        <p>Verified {intent.provider} tenant “{intent.tenant}” is saved for this profile and job. Discovery remains pending until you review it and the employer has independently verified origin evidence.</p>
        {!intent.can_approve && <p className="muted">No independent employer origin is available yet. The shared ATS host cannot establish employer ownership.</p>}
        {onApproveVerifiedRouteIntent && <button type="button" disabled={busy || !intent.can_approve}
          onClick={() => void reviewVerifiedRouteIntent('approve', intent)}>{routeIntentAction === 'approve' && routeIntent?.request_id === intent.request_id ? 'Approving discovery…' : 'Approve employer discovery'}</button>}
        {onDismissVerifiedRouteIntent && <button type="button" className="quiet" disabled={busy}
          onClick={() => void reviewVerifiedRouteIntent('dismiss', intent)}>{routeIntentAction === 'dismiss' && routeIntent?.request_id === intent.request_id ? 'Dismissing review…' : 'Dismiss discovery review'}</button>}
        {routeIntentFailed && <p role="alert">The discovery review could not be updated. It remains unchanged; reload the selected job before retrying.</p>}
      </>}
      {intent.state === 'QUEUED' && <RouteIntentOutcome outcome={intent.outcome} />}
      {intent.state === 'COALESCED' && <p>This exact ATS tenant is already monitored; no duplicate discovery operation was queued.</p>}
      {intent.state === 'DISMISSED' && <p>The discovery review was dismissed. The saved route and route selection are unchanged.</p>}
    </div>)}
    {saved && discoveryUnavailable && <p role="status">Discovery is not available for this provider. No discovery review was created. Your saved route and selection are unchanged. Nothing is submitted.</p>}
    {routeIntentFailed && routeIntents.length === 0 && <p role="alert">Discovery status could not be read. Reload the selected job to read its durable state. Nothing was resent.</p>}
    {result?.status === 'RESOLVED_EMPLOYER_ROUTE' && candidate && <div role="status">
      <p>Redirect reached a verified employer domain. Review the destination before using it. Your saved route and selection are unchanged.</p>
      <a href={candidate} target="_blank" rel="noreferrer">Review detected employer destination ↗</a>
      {onSaveDestination && !saved && <button type="button" disabled={busy}
        onClick={() => void saveDestination()}>{saving ? 'Saving verified destination…' : 'Save detected destination as selectable route'}</button>}
      {saved && <p>Saved as a selectable route. Your current route selection is unchanged. Review the option above; preparation still follows your saved route preference. Nothing is submitted.</p>}
      {saveFailed && <p role="alert">The destination could not be saved. Your saved route and selection are unchanged; check it again before retrying.</p>}
    </div>}
    {result && (result.status === 'UNRESOLVED' || result.status === 'BLOCKED' ||
      ((result.status === 'RESOLVED_ATS_ROUTE' || result.status === 'RESOLVED_EMPLOYER_ROUTE') && !candidate)) &&
      <div role="status">
        <p>No verified destination was returned. Your saved route and selection are unchanged.</p>
        {result.status === 'BLOCKED' && onDiscoverBlockedAts && (
          <button type="button" disabled={busy} onClick={() => void discoverBlockedAts()}>
            {discovering ? 'Requesting ATS discovery review…' : 'Request ATS discovery review'}
          </button>
        )}
        {discoveryFailed && (
          <p role="alert">ATS discovery review could not be requested. Your saved route and selection are unchanged; verify your current profile version and try again.</p>
        )}
        {discoveryReceipt && discoveryReceipt.discovery_request?.state === 'NEEDS_ORIGIN_REVIEW' && (
          <p>ATS discovery review requested{discoveryReceipt.ats_hint ? ` for unverified ${BLOCKED_ATS_PROVIDER_LABELS[discoveryReceipt.ats_hint.provider]} tenant “${discoveryReceipt.ats_hint.tenant}”` : ''}. This still requires origin review before any route or authorization changes.</p>
        )}
        {discoveryReceipt && discoveryReceipt.discovery_request && discoveryReceipt.discovery_request.state !== 'NEEDS_ORIGIN_REVIEW' && (
          <p>An existing discovery review is already recorded. Your saved route and authorization are unchanged; origin review remains separate.</p>
        )}
        {discoveryReceipt && discoveryReceipt.discovery_request === null && (
          <p>ATS discovery review is unavailable for this route. Your saved route and selection are unchanged.</p>
        )}
      </div>}
  </section>;
}
