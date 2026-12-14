import React, { useEffect, useRef, useState } from 'react';

export type ApplicationRouteDiscoveryResult = {
  source_route_id: string;
  status: 'RESOLVED_ATS_ROUTE' | 'RESOLVED_EMPLOYER_ROUTE' | 'UNRESOLVED' | 'BLOCKED';
  candidate_url?: string;
  provider?: string;
  tenant?: string;
  reason?: string;
};

export type BlockedAtsHint = {
  provider: 'greenhouse';
  tenant: string;
  host: 'boards.greenhouse.io' | 'job-boards.greenhouse.io';
  candidate_url: string;
  verified: false;
};

export type BlockedAtsDiscoveryReceipt = {
  profile_id: string;
  job_id: string;
  route_id: string;
  status: 'RESOLVED_ATS_ROUTE' | 'RESOLVED_EMPLOYER_ROUTE' | 'UNRESOLVED' | 'BLOCKED';
  reason?: string;
  candidate_url?: string;
  provider?: string;
  tenant?: string;
  ats_hint?: BlockedAtsHint;
  discovery_request: {
    id: string;
    state: string;
    status: string;
    revision: number;
    reasons: string[];
  } | null;
};

type Props = {
  routeId: string;
  routeLabel: string;
  profileId?: string;
  jobId?: string;
  disabled?: boolean;
  onCheck: (routeId: string) => Promise<ApplicationRouteDiscoveryResult>;
  onSaveDestination?: (routeId: string) => Promise<void>;
  onDiscoverBlockedAts?: (routeId: string) => Promise<BlockedAtsDiscoveryReceipt>;
};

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
  if (raw.reason !== undefined && typeof raw.reason !== 'string') return null;

  let validatedHint: BlockedAtsHint | undefined;
  if (raw.ats_hint !== undefined) {
    if (!raw.ats_hint || typeof raw.ats_hint !== 'object') return null;
    const hint = raw.ats_hint as Record<string, unknown>;
    if (
      hint.provider !== 'greenhouse'
      || hint.verified !== false
      || (hint.host !== 'boards.greenhouse.io' && hint.host !== 'job-boards.greenhouse.io')
      || typeof hint.tenant !== 'string' || !/^[a-z0-9][a-z0-9_-]{0,79}$/.test(hint.tenant)
      || hint.tenant === 'embed'
      || typeof hint.candidate_url !== 'string' || safeCandidateUrl(hint.candidate_url) === null
    ) {
      return null;
    }
    validatedHint = {
      provider: 'greenhouse',
      tenant: hint.tenant,
      host: hint.host,
      candidate_url: hint.candidate_url,
      verified: false,
    };
  }

  let validatedRequest: BlockedAtsDiscoveryReceipt['discovery_request'] = null;
  if (raw.discovery_request !== null) {
    if (!raw.discovery_request || typeof raw.discovery_request !== 'object') return null;
    const req = raw.discovery_request as Record<string, unknown>;
    if (
      typeof req.id !== 'string' || req.id.length === 0 || req.id.length > 128
      || typeof req.state !== 'string' || !req.state
      || typeof req.status !== 'string' || !req.status
      || typeof req.revision !== 'number' || !Number.isInteger(req.revision) || req.revision < 1
      || !Array.isArray(req.reasons) || req.reasons.some(item => typeof item !== 'string' || item.length > 64)
    ) {
      return null;
    }
    validatedRequest = {
      id: req.id,
      state: req.state,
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
    ...(typeof raw.reason === 'string' ? { reason: raw.reason } : {}),
    ...(validatedHint ? { ats_hint: validatedHint } : {}),
    discovery_request: validatedRequest,
  };
}

export function ApplicationRouteDiscovery(props: Props) {
  // A new route, profile, or job owns new results and pending work; old completions keep their old state.
  return <RouteDiscoveryState key={`${props.routeId}:${props.profileId || ''}:${props.jobId || ''}`} {...props}/>;
}

function RouteDiscoveryState({ routeId, routeLabel, profileId, jobId, disabled = false,
  onCheck, onSaveDestination, onDiscoverBlockedAts }: Props) {
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [discovering, setDiscovering] = useState(false);
  const [result, setResult] = useState<ApplicationRouteDiscoveryResult | null>(null);
  const [failed, setFailed] = useState(false);
  const [saved, setSaved] = useState(false);
  const [saveFailed, setSaveFailed] = useState(false);
  const [discoveryReceipt, setDiscoveryReceipt] = useState<BlockedAtsDiscoveryReceipt | null>(null);
  const [discoveryFailed, setDiscoveryFailed] = useState(false);
  const inFlight = useRef<'check' | 'save' | 'discover' | null>(null);
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  async function check() {
    if (disabled || inFlight.current !== null) return;
    inFlight.current = 'check';
    setLoading(true);
    setFailed(false);
    setResult(null);
    setSaved(false);
    setSaveFailed(false);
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
      await onSaveDestination(routeId);
      if (mounted.current) setSaved(true);
    } catch {
      if (mounted.current) setSaveFailed(true);
    } finally {
      inFlight.current = null;
      if (mounted.current) setSaving(false);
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
            {discovering ? 'Recording blocked ATS for origin review…' : 'Record blocked ATS for origin review'}
          </button>
        )}
        {discoveryFailed && (
          <p role="alert">Blocked-ATS discovery failed. Your saved route and selection are unchanged; verify your current profile version and try again.</p>
        )}
        {discoveryReceipt && discoveryReceipt.discovery_request?.state === 'NEEDS_ORIGIN_REVIEW' && (
          <p>Recorded for company origin review (NEEDS_ORIGIN_REVIEW){discoveryReceipt.ats_hint ? ` for unverified Greenhouse tenant “${discoveryReceipt.ats_hint.tenant}”` : ''}. This still requires origin review in Company Discovery before any route or authorization changes.</p>
        )}
        {discoveryReceipt && discoveryReceipt.discovery_request && discoveryReceipt.discovery_request.state !== 'NEEDS_ORIGIN_REVIEW' && (
          <p>An existing company discovery request is already recorded ({discoveryReceipt.discovery_request.state}). Your saved route and authorization are unchanged; origin review remains separate.</p>
        )}
        {discoveryReceipt && discoveryReceipt.discovery_request === null && (
          <p>Blocked-ATS discovery is unavailable for this route. Your saved route and selection are unchanged; origin review remains required for unverified ATS boards.</p>
        )}
      </div>}
  </section>;
}
