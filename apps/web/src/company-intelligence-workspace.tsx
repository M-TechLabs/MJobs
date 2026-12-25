import { useEffect, useRef, useState } from 'react';
import { api } from './api';
import {
  Button,
  EmptyState,
  ErrorState,
  SkeletonRows,
  StatusChip,
} from './ui/components';
import { formatMatchScore } from './match-category';
import { matchScoreReason } from './match-score-reason';

type VerifiedDomain = {
  id: string;
  domain: string;
  verification_method: string;
  confidence: number | null;
  first_seen_at: string | null;
  last_verified_at: string | null;
};

type CandidateDomain = VerifiedDomain & {
  verified: false;
  selected: boolean;
};

type WorkspaceSource = {
  id: string;
  provider: string;
  tenant: string;
  career_url: string | null;
  collection_strategy: string;
  priority: string;
  enabled: boolean;
  origin: string;
  confidence: number | null;
  status: string;
  last_checked: string | null;
  last_success: string | null;
  next_check: string | null;
  monitoring_supported?: boolean;
  monitoring?: Record<string, unknown> | null;
  quality?: Record<string, unknown> | null;
};

type SourceHealthEntry = {
  source_id: string;
  status: string;
  last_success: string | null;
  last_checked: string | null;
  monitoring_status: string | null;
  last_attempt: string | null;
  next_check: string | null;
  error_code: string | null;
  quality?: Record<string, unknown> | null;
};

type WorkspaceJob = {
  id: string;
  title: string;
  location: string | null;
  remote_type: string | null;
  profile_version: string;
  match: {
    score: number | null;
    missing: string[];
    components: Record<string, unknown>;
  };
  source_ids: string[];
};

type ApplicationMilestone = {
  status: string;
  attribution: string | null;
  timestamp: string | null;
  sequence: number | null;
};

type WorkspaceApplication = {
  id: string;
  job_id: string;
  profile_version: string;
  state: string;
  target: string;
  created_at: string | null;
  submitted_at: string | null;
  milestones: ApplicationMilestone[];
};

type WorkspaceNote = {
  id: string;
  text: string;
  sequence: number | null;
  timestamp: string | null;
};

type DiscoveryEvidenceEntry = {
  id: string;
  kind: string;
  timestamp: string | null;
  source_id: string | null;
  state: string | null;
  revision: number | null;
  reason_codes: string[];
  error_code: string | null;
  operation_id: string | null;
  page_sha256: string | null;
  origin: string | null;
  posting_id: string | null;
  hiring_organization_name: string | null;
  hiring_organization_url: string | null;
  date_posted: string | null;
};

type WorkspaceSnapshot = {
  sha256: string;
  as_of: string;
  source_ids: string[];
  domain_ids: string[];
  job_ids: string[];
  application_ids: string[];
};

type SourceListing = {
  limit: number;
  offset: number;
  total_count: number;
  has_more: boolean;
  next_cursor: string | null;
  truncated: boolean;
};

export type CompanyWorkspacePayload = {
  profile_id: string;
  profile_version: string;
  company: { id: string; name: string };
  domains: VerifiedDomain[];
  candidate_domains: CandidateDomain[];
  sources: WorkspaceSource[];
  source_listing: SourceListing;
  source_health: SourceHealthEntry[];
  jobs: WorkspaceJob[];
  applications: WorkspaceApplication[];
  notes: WorkspaceNote[];
  discovery_evidence: DiscoveryEvidenceEntry[];
  source_snapshot: WorkspaceSnapshot;
};

const HEX64 = /^[0-9a-f]{64}$/;

function isRecord(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value);
}

function asString(value: unknown): string | null {
  return typeof value === 'string' && value.length > 0 ? value : null;
}

function asFiniteNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function safeDisplayUrl(value: string | null): string | null {
  if (!value || /[\u0000-\u0020\u007f]/.test(value)) return null;
  try {
    const parsed = new URL(value);
    if (!['http:', 'https:'].includes(parsed.protocol)
        || parsed.username || parsed.password) return null;
    return parsed.href;
  } catch {
    return null;
  }
}

function formatTimestamp(value: string | null): string {
  if (!value) return 'Not recorded';
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? 'Unknown' : parsed.toLocaleString();
}

function formatConfidence(value: number | null): string {
  if (value === null || !Number.isFinite(value)) return 'Unknown';
  const pct = value <= 1 ? value * 100 : value;
  return `${Math.round(pct)}%`;
}

function formatDigest(sha256: string): string {
  return `${sha256.slice(0, 12)}…${sha256.slice(-8)}`;
}

function pluralize(count: number, singular: string, plural = `${singular}s`): string {
  return `${count} ${count === 1 ? singular : plural}`;
}

function formatLabel(value: string): string {
  return value.replaceAll('_', ' ').toLowerCase()
    .replace(/^./, char => char.toUpperCase());
}

function formatComponentValue(value: unknown): string {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return Number.isInteger(value) ? String(value) : value.toFixed(2);
  }
  if (typeof value === 'boolean') return value ? 'Yes' : 'No';
  if (typeof value === 'string') return value;
  if (value === null || value === undefined) return '—';
  try {
    return JSON.stringify(value);
  } catch {
    return 'Unavailable';
  }
}

function parseMissingItems(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value
    .map(item => {
      if (typeof item === 'string') return item;
      if (isRecord(item)) {
        const label = asString(item.skill) || asString(item.requirement)
          || asString(item.label) || asString(item.text) || asString(item.reason);
        if (label) return label;
      }
      return null;
    })
    .filter((item): item is string => !!item && item.trim().length > 0);
}

function parseDomain(value: unknown): VerifiedDomain {
  if (!isRecord(value)
      || typeof value.id !== 'string' || !value.id
      || typeof value.domain !== 'string' || !value.domain
      || typeof value.verification_method !== 'string') {
    throw new Error('Company workspace domain readback was invalid.');
  }
  return {
    id: value.id,
    domain: value.domain,
    verification_method: value.verification_method,
    confidence: asFiniteNumber(value.confidence),
    first_seen_at: asString(value.first_seen_at),
    last_verified_at: asString(value.last_verified_at),
  };
}

function parseCandidateDomain(value: unknown): CandidateDomain {
  const base = parseDomain(value);
  if (!isRecord(value) || value.verified !== false) {
    throw new Error('Company workspace candidate domain readback was invalid.');
  }
  return {
    ...base,
    verified: false,
    selected: value.selected === true,
  };
}

function parseSource(value: unknown): WorkspaceSource {
  if (!isRecord(value)
      || typeof value.id !== 'string' || !value.id
      || typeof value.provider !== 'string'
      || typeof value.tenant !== 'string') {
    throw new Error('Company workspace source readback was invalid.');
  }
  return {
    id: value.id,
    provider: value.provider,
    tenant: value.tenant,
    career_url: asString(value.career_url),
    collection_strategy: asString(value.collection_strategy) || 'UNKNOWN',
    priority: asString(value.priority) || 'NORMAL',
    enabled: value.enabled === true,
    origin: asString(value.origin) || 'UNKNOWN',
    confidence: asFiniteNumber(value.confidence),
    status: asString(value.status) || 'UNKNOWN',
    last_checked: asString(value.last_checked),
    last_success: asString(value.last_success),
    next_check: asString(value.next_check),
    monitoring_supported: value.monitoring_supported === true,
    monitoring: isRecord(value.monitoring) ? value.monitoring : null,
    quality: isRecord(value.quality) ? value.quality : null,
  };
}

function parseSourceHealth(value: unknown): SourceHealthEntry {
  if (!isRecord(value)
      || typeof value.source_id !== 'string' || !value.source_id
      || typeof value.status !== 'string') {
    throw new Error('Company workspace source health readback was invalid.');
  }
  return {
    source_id: value.source_id,
    status: value.status,
    last_success: asString(value.last_success),
    last_checked: asString(value.last_checked),
    monitoring_status: asString(value.monitoring_status),
    last_attempt: asString(value.last_attempt),
    next_check: asString(value.next_check),
    error_code: asString(value.error_code),
    quality: isRecord(value.quality) ? value.quality : null,
  };
}

function parseSourceListing(value: unknown, listedCount: number): SourceListing {
  if (!isRecord(value)
      || typeof value.limit !== 'number' || !Number.isInteger(value.limit) || value.limit < 1
      || value.limit > 100
      || typeof value.offset !== 'number' || !Number.isInteger(value.offset) || value.offset < 0
      || typeof value.total_count !== 'number' || !Number.isInteger(value.total_count)
      || value.total_count < 0
      || typeof value.has_more !== 'boolean'
      || typeof value.truncated !== 'boolean'
      || !(value.next_cursor === null
        || (typeof value.next_cursor === 'string'
          && value.next_cursor.length > 0
          && value.next_cursor.length <= 512
          && !/[\u0000-\u0020\u007f]/.test(value.next_cursor)))
      || listedCount > value.limit
      || value.total_count < listedCount
      || value.offset + listedCount > value.total_count
      || value.has_more !== (value.offset + listedCount < value.total_count)
      || value.has_more !== (value.next_cursor !== null)
      || value.truncated !== (value.total_count > listedCount)) {
    throw new Error('Company workspace source listing readback was invalid.');
  }
  return {
    limit: value.limit,
    offset: value.offset,
    total_count: value.total_count,
    has_more: value.has_more,
    next_cursor: value.next_cursor,
    truncated: value.truncated,
  };
}

function formatSourceCount(listing: SourceListing, shownCount: number): string {
  if (listing.total_count === 0) return pluralize(0, 'source');
  if (shownCount === 0) return `0 of ${pluralize(listing.total_count, 'source')}`;
  if (listing.offset === 0 && shownCount === listing.total_count) {
    return pluralize(shownCount, 'source');
  }
  return `Showing ${listing.offset + 1}–${listing.offset + shownCount} of ${pluralize(listing.total_count, 'source')}`;
}

function parseJob(value: unknown): WorkspaceJob {
  if (!isRecord(value)
      || typeof value.id !== 'string' || !value.id
      || typeof value.title !== 'string') {
    throw new Error('Company workspace job readback was invalid.');
  }
  const match = isRecord(value.match) ? value.match : {};
  const components = isRecord(match.components) ? match.components : {};
  return {
    id: value.id,
    title: value.title,
    location: asString(value.location),
    remote_type: asString(value.remote_type),
    profile_version: asString(value.profile_version) || '',
    match: {
      score: asFiniteNumber(match.score),
      missing: parseMissingItems(match.missing),
      components,
    },
    source_ids: Array.isArray(value.source_ids)
      ? value.source_ids.filter((item): item is string => typeof item === 'string')
      : [],
  };
}

function parseApplication(value: unknown): WorkspaceApplication {
  if (!isRecord(value)
      || typeof value.id !== 'string' || !value.id
      || typeof value.job_id !== 'string'
      || typeof value.state !== 'string') {
    throw new Error('Company workspace application readback was invalid.');
  }
  const rawMilestones = Array.isArray(value.milestones) ? value.milestones : [];
  const milestones: ApplicationMilestone[] = rawMilestones
    .filter(isRecord)
    .map(item => ({
      status: asString(item.status) || 'UNKNOWN',
      attribution: asString(item.attribution),
      timestamp: asString(item.timestamp),
      sequence: asFiniteNumber(item.sequence),
    }));
  return {
    id: value.id,
    job_id: value.job_id,
    profile_version: asString(value.profile_version) || '',
    state: value.state,
    target: asString(value.target) || 'UNKNOWN',
    created_at: asString(value.created_at),
    submitted_at: asString(value.submitted_at),
    milestones,
  };
}

function parseNote(value: unknown): WorkspaceNote {
  if (!isRecord(value)
      || typeof value.id !== 'string' || !value.id
      || typeof value.text !== 'string') {
    throw new Error('Company workspace note readback was invalid.');
  }
  return {
    id: value.id,
    text: value.text,
    sequence: asFiniteNumber(value.sequence),
    timestamp: asString(value.timestamp),
  };
}

function parseEvidence(value: unknown): DiscoveryEvidenceEntry {
  if (!isRecord(value)
      || typeof value.id !== 'string' || !value.id
      || typeof value.kind !== 'string') {
    throw new Error('Company workspace discovery evidence readback was invalid.');
  }
  return {
    id: value.id,
    kind: value.kind,
    timestamp: asString(value.timestamp),
    source_id: asString(value.source_id),
    state: asString(value.state),
    revision: asFiniteNumber(value.revision),
    reason_codes: Array.isArray(value.reason_codes)
      ? value.reason_codes.filter((item): item is string => typeof item === 'string')
      : [],
    error_code: asString(value.error_code),
    operation_id: asString(value.operation_id),
    page_sha256: asString(value.page_sha256),
    origin: asString(value.origin),
    posting_id: asString(value.posting_id),
    hiring_organization_name: asString(value.hiring_organization_name),
    hiring_organization_url: asString(value.hiring_organization_url),
    date_posted: asString(value.date_posted),
  };
}

function parseWorkspace(
  value: unknown,
  expectedProfileId: string,
  expectedCompanyId: string,
): CompanyWorkspacePayload {
  if (!isRecord(value)
      || value.profile_id !== expectedProfileId
      || typeof value.profile_version !== 'string' || !value.profile_version
      || !isRecord(value.company)
      || value.company.id !== expectedCompanyId
      || typeof value.company.name !== 'string'
      || !Array.isArray(value.domains)
      || !Array.isArray(value.candidate_domains)
      || !Array.isArray(value.sources)
      || !Array.isArray(value.source_health)
      || !Array.isArray(value.jobs)
      || !Array.isArray(value.applications)
      || !Array.isArray(value.notes)
      || !Array.isArray(value.discovery_evidence)
      || !isRecord(value.source_snapshot)
      || typeof value.source_snapshot.sha256 !== 'string'
      || !HEX64.test(value.source_snapshot.sha256)
      || typeof value.source_snapshot.as_of !== 'string') {
    throw new Error('Company workspace readback did not match the selected profile and company.');
  }
  const snapshot = value.source_snapshot;
  const companyId = value.company.id as string;
  const companyName = value.company.name as string;
  const sources = value.sources.map(parseSource);
  return {
    profile_id: value.profile_id,
    profile_version: value.profile_version,
    company: { id: companyId, name: companyName },
    domains: value.domains.map(parseDomain),
    candidate_domains: value.candidate_domains.map(parseCandidateDomain),
    sources,
    source_listing: parseSourceListing(value.source_listing, sources.length),
    source_health: value.source_health.map(parseSourceHealth),
    jobs: value.jobs.map(parseJob),
    applications: value.applications.map(parseApplication),
    notes: value.notes.map(parseNote),
    discovery_evidence: value.discovery_evidence.map(parseEvidence),
    source_snapshot: {
      sha256: snapshot.sha256 as string,
      as_of: snapshot.as_of as string,
      source_ids: Array.isArray(snapshot.source_ids)
        ? snapshot.source_ids.filter((item): item is string => typeof item === 'string') : [],
      domain_ids: Array.isArray(snapshot.domain_ids)
        ? snapshot.domain_ids.filter((item): item is string => typeof item === 'string') : [],
      job_ids: Array.isArray(snapshot.job_ids)
        ? snapshot.job_ids.filter((item): item is string => typeof item === 'string') : [],
      application_ids: Array.isArray(snapshot.application_ids)
        ? snapshot.application_ids.filter((item): item is string => typeof item === 'string') : [],
    },
  };
}

function healthChip(entry: SourceHealthEntry): {
  variant: 'current' | 'stale' | 'degraded' | 'attribute';
  icon?: 'check' | 'clock' | 'warning';
  label: string;
} {
  const status = entry.status.toUpperCase();
  if (status === 'DISABLED') return { variant: 'attribute', label: 'Disabled' };
  if (status.includes('FAIL') || status.includes('BLOCK') || status.includes('ERROR') || entry.error_code) {
    return { variant: 'degraded', icon: 'warning', label: formatLabel(status) };
  }
  if (status.includes('REVIEW') || status.includes('REDISCOVERY') || status.includes('DEGRADED')) {
    return { variant: 'stale', icon: 'clock', label: formatLabel(status) };
  }
  if (status === 'HEALTHY' || status === 'ACTIVE' || status === 'IDLE') {
    return { variant: 'current', icon: 'check', label: formatLabel(status) };
  }
  return { variant: 'attribute', label: formatLabel(status) };
}

function workspaceErrorMessage(reason: unknown): string {
  const code = isRecord(reason) && typeof reason.code === 'string' ? reason.code : '';
  if (code === 'COMPANY_WORKSPACE_NOT_FOUND') {
    return 'This company workspace is not associated with the active profile.';
  }
  if (code === 'COMPANY_WORKSPACE_COMPANY_ID_INVALID') {
    return 'The requested company identifier is invalid.';
  }
  if (code === 'COMPANY_WORKSPACE_SOURCE_CURSOR_INVALID') {
    return 'The requested source page cursor is invalid. Reload the workspace.';
  }
  if (code === 'COMPANY_WORKSPACE_SOURCE_CURSOR_OUT_OF_RANGE') {
    return 'The requested source page is no longer available. Reload the workspace.';
  }
  if (reason instanceof Error && reason.message.trim()) return reason.message;
  return 'Company intelligence workspace could not be loaded.';
}

export function CompanyIntelligenceWorkspace({
  profileId,
  companyId,
  companyName,
  active = true,
  busy = false,
}: {
  profileId: string;
  companyId: string;
  companyName: string;
  active?: boolean;
  busy?: boolean;
}) {
  const [workspace, setWorkspace] = useState<CompanyWorkspacePayload | null>(null);
  const [loadedScope, setLoadedScope] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [errorScope, setErrorScope] = useState('');
  const [sourceCursors, setSourceCursors] = useState<Array<string | null>>([null]);
  const [sourcePageIndex, setSourcePageIndex] = useState(0);
  const sequence = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const loadedForRef = useRef('');
  const scopeKey = `${profileId}\u0000${companyId}`;
  const scopeRef = useRef(scopeKey);
  scopeRef.current = scopeKey;

  async function loadWorkspace(
    targetProfileId: string,
    targetCompanyId: string,
    cursor: string | null = null,
    page?: { cursors: Array<string | null>; index: number },
  ) {
    const targetScope = `${targetProfileId}\u0000${targetCompanyId}`;
    const expected = ++sequence.current;
    abortRef.current?.abort();
    const controller = typeof AbortController === 'undefined' ? null : new AbortController();
    abortRef.current = controller;
    setLoading(true);
    setError('');
    setErrorScope('');
    try {
      const basePath = `/profiles/${encodeURIComponent(targetProfileId)}/companies/${encodeURIComponent(targetCompanyId)}/workspace`;
      const path = cursor ? `${basePath}?cursor=${encodeURIComponent(cursor)}` : basePath;
      const value = await api<unknown>(
        path,
        controller ? { signal: controller.signal } : undefined,
      );
      if (sequence.current !== expected || scopeRef.current !== targetScope) return;
      const parsed = parseWorkspace(value, targetProfileId, targetCompanyId);
      if (sequence.current !== expected || scopeRef.current !== targetScope) return;
      if (page) {
        setSourceCursors(page.cursors);
        setSourcePageIndex(page.index);
      }
      setWorkspace(parsed);
      setLoadedScope(targetScope);
      loadedForRef.current = targetScope;
    } catch (reason) {
      if (sequence.current !== expected || scopeRef.current !== targetScope) return;
      const code = isRecord(reason) && typeof reason.code === 'string' ? reason.code : '';
      if (code === 'COMPANY_WORKSPACE_SOURCE_CURSOR_INVALID'
          || code === 'COMPANY_WORKSPACE_SOURCE_CURSOR_OUT_OF_RANGE') {
        setSourceCursors([null]);
        setSourcePageIndex(0);
      }
      setWorkspace(null);
      setLoadedScope('');
      loadedForRef.current = '';
      setError(workspaceErrorMessage(reason));
      setErrorScope(targetScope);
    } finally {
      if (sequence.current === expected && scopeRef.current === targetScope) {
        setLoading(false);
      }
    }
  }

  useEffect(() => {
    setWorkspace(null);
    setLoadedScope('');
    setError('');
    setErrorScope('');
    loadedForRef.current = '';
    setSourceCursors([null]);
    setSourcePageIndex(0);
    return () => {
      sequence.current += 1;
      abortRef.current?.abort();
    };
  }, [scopeKey]);

  useEffect(() => {
    if (!active || loadedForRef.current === scopeKey) return;
    loadedForRef.current = scopeKey;
    void loadWorkspace(profileId, companyId);
  }, [active, scopeKey, profileId, companyId]);

  const visibleWorkspace = loadedScope === scopeKey ? workspace : null;
  const visibleError = errorScope === scopeKey ? error : '';
  const currentSourceCursor = sourceCursors[sourcePageIndex] ?? null;
  const sourceById = new Map((visibleWorkspace?.sources || []).map(source => [source.id, source]));
  const jobTitleById = new Map((visibleWorkspace?.jobs || []).map(job => [job.id, job.title]));

  function previousSourcePage() {
    if (!visibleWorkspace || sourcePageIndex <= 0 || busy || loading) return;
    const previousIndex = sourcePageIndex - 1;
    const previousCursor = sourceCursors[previousIndex] ?? null;
    void loadWorkspace(profileId, companyId, previousCursor, {
      cursors: sourceCursors, index: previousIndex,
    });
  }

  function nextSourcePage() {
    if (!visibleWorkspace || busy || loading) return;
    const nextCursor = visibleWorkspace.source_listing.next_cursor;
    if (!visibleWorkspace.source_listing.has_more || !nextCursor) return;
    const nextIndex = sourcePageIndex + 1;
    const nextCursors = sourceCursors.length > nextIndex
      ? sourceCursors.slice(0, nextIndex)
      : [...sourceCursors];
    nextCursors[nextIndex] = nextCursor;
    void loadWorkspace(profileId, companyId, nextCursor, {
      cursors: nextCursors, index: nextIndex,
    });
  }

  return (
    <section
      className="company-workspace"
      aria-label={`Company intelligence workspace for ${companyName}`}
    >
      <div className="company-workspace-header">
        <div>
          <h4>Company intelligence workspace</h4>
          <p className="muted">
            Read-only snapshot combining verified domains, source health, matched roles with fit
            provenance, applications, notes, and discovery evidence for the active profile.
            No external fetches or writes run here.
          </p>
        </div>
        <Button
          type="button"
          variant="secondary"
          size="small"
          disabled={busy || loading}
          loading={loading}
          onClick={() => void loadWorkspace(profileId, companyId, currentSourceCursor)}
        >
          {loading ? 'Loading workspace…' : visibleWorkspace ? 'Reload workspace' : 'Load workspace'}
        </Button>
      </div>

      {!active && !visibleWorkspace && !loading && !visibleError && (
        <p className="muted">Expand this section or select Load workspace to inspect persisted intelligence.</p>
      )}

      {loading && (
        <div className="company-workspace-loading" role="status" aria-live="polite">
          <p>Loading company intelligence workspace…</p>
          <SkeletonRows count={2} />
        </div>
      )}

      {visibleError && (
        <ErrorState
          title="Could not load company intelligence workspace"
          problem={visibleError}
          recovery="Confirm the company is associated with the active profile and retry."
          action={
            <Button
              type="button"
              variant="secondary"
              size="small"
              disabled={busy || loading}
              onClick={() => void loadWorkspace(profileId, companyId, currentSourceCursor)}
            >
              Retry workspace
            </Button>
          }
        />
      )}

      {visibleWorkspace && (
        <div className="company-workspace-body">
          <dl className="company-workspace-summary">
            <div>
              <dt>Snapshot as of</dt>
              <dd className="num">{formatTimestamp(visibleWorkspace.source_snapshot.as_of)}</dd>
            </div>
            <div>
              <dt>Profile version</dt>
              <dd>
                <code title={visibleWorkspace.profile_version}>
                  {formatDigest(visibleWorkspace.profile_version)}
                </code>
              </dd>
            </div>
            <div>
              <dt>Snapshot SHA256</dt>
              <dd>
                <code title={visibleWorkspace.source_snapshot.sha256}>
                  {formatDigest(visibleWorkspace.source_snapshot.sha256)}
                </code>
              </dd>
            </div>
            <div>
              <dt>Evidence counts</dt>
              <dd className="num">
                {pluralize(visibleWorkspace.domains.length, 'verified domain')}
                {' · '}{formatSourceCount(
                  visibleWorkspace.source_listing, visibleWorkspace.sources.length,
                )}
                {' · '}{pluralize(visibleWorkspace.jobs.length, 'job')}
                {' · '}{pluralize(visibleWorkspace.applications.length, 'application')}
              </dd>
            </div>
          </dl>

          <section className="company-workspace-section" aria-label={`Domains for ${companyName}`}>
            <h5>Domains</h5>
            {visibleWorkspace.domains.length === 0 ? (
              <p className="muted">No independently verified domains recorded for this company.</p>
            ) : (
              <ul className="company-workspace-list">
                {visibleWorkspace.domains.map(domain => (
                  <li key={domain.id} className="company-workspace-item">
                    <div className="company-workspace-item-head">
                      <strong>{domain.domain}</strong>
                      <StatusChip variant="current" icon="check">Verified</StatusChip>
                    </div>
                    <p className="company-workspace-meta num">
                      Method: {domain.verification_method} · Confidence: {formatConfidence(domain.confidence)}
                      {' '}· Verified {formatTimestamp(domain.last_verified_at)}
                    </p>
                  </li>
                ))}
              </ul>
            )}
            {visibleWorkspace.candidate_domains.length > 0 && (
              <div className="company-workspace-candidates">
                <h6>Unverified candidate domains</h6>
                <p className="muted">
                  Candidate domains are evidence hints only and do not authorize automatic fetching.
                </p>
                <ul className="company-workspace-list">
                  {visibleWorkspace.candidate_domains.map(candidate => (
                    <li key={candidate.id} className="company-workspace-item">
                      <div className="company-workspace-item-head">
                        <span>{candidate.domain}</span>
                        <StatusChip variant="stale" icon="clock">
                          {candidate.selected ? 'Selected candidate (unverified)' : 'Unverified candidate'}
                        </StatusChip>
                      </div>
                      <p className="company-workspace-meta num">
                        Method: {candidate.verification_method} · Confidence: {formatConfidence(candidate.confidence)}
                      </p>
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </section>

          <section className="company-workspace-section" aria-label={`Source health for ${companyName}`}>
            <h5>Source health</h5>
            {visibleWorkspace.source_health.length === 0 ? (
              <p className="muted">No sources enrolled for this company.</p>
            ) : (
              <ul className="company-workspace-list">
                {visibleWorkspace.source_health.map(entry => {
                  const source = sourceById.get(entry.source_id);
                  const chip = healthChip(entry);
                  const qualityScore = entry.quality ? asFiniteNumber(entry.quality.score) : null;
                  const careerLink = safeDisplayUrl(source?.career_url || null);
                  return (
                    <li key={entry.source_id} className="company-workspace-item">
                      <div className="company-workspace-item-head">
                        <strong>
                          {source ? `${source.provider} / ${source.tenant}` : entry.source_id}
                        </strong>
                        <StatusChip variant={chip.variant} icon={chip.icon}>{chip.label}</StatusChip>
                      </div>
                      <p className="company-workspace-meta num">
                        Last success: {formatTimestamp(entry.last_success)}
                        {' '}· Last checked: {formatTimestamp(entry.last_checked)}
                        {' '}· Next check: {formatTimestamp(entry.next_check)}
                        {qualityScore !== null ? ` · Quality score: ${qualityScore.toFixed(2)}` : ''}
                      </p>
                      {entry.error_code && (
                        <p className="company-workspace-error-code" role="status">
                          Latest recorded error: <code>{entry.error_code}</code>
                        </p>
                      )}
                      {careerLink && (
                        <p className="company-workspace-meta">
                          Career URL: <a href={careerLink} target="_blank" rel="noreferrer">{careerLink}</a>
                        </p>
                      )}
                    </li>
                  );
                })}
              </ul>
            )}
            {(visibleWorkspace.source_listing.has_more
              || sourcePageIndex > 0
              || visibleWorkspace.source_listing.total_count > visibleWorkspace.sources.length) && (
              <div
                className="company-sources-pagination"
                role="region"
                aria-label={`Source listing pagination for ${companyName}`}
              >
                <p className="company-sources-pagination-status" role="status" aria-live="polite">
                  Page {sourcePageIndex + 1} · showing sources{' '}
                  {visibleWorkspace.sources.length === 0
                    ? 0
                    : `${visibleWorkspace.source_listing.offset + 1}–${visibleWorkspace.source_listing.offset + visibleWorkspace.sources.length}`}
                  {' '}of {visibleWorkspace.source_listing.total_count}
                  {' · '}Job and discovery-evidence attribution still includes all company sources.
                </p>
                <div className="company-sources-pagination-actions">
                  <Button
                    type="button"
                    variant="secondary"
                    size="small"
                    disabled={busy || loading || sourcePageIndex <= 0}
                    onClick={previousSourcePage}
                  >
                    Previous sources
                  </Button>
                  <Button
                    type="button"
                    variant="secondary"
                    size="small"
                    disabled={
                      busy || loading
                      || !visibleWorkspace.source_listing.has_more
                      || !visibleWorkspace.source_listing.next_cursor
                    }
                    loading={loading}
                    onClick={nextSourcePage}
                  >
                    {loading ? 'Loading…' : 'Next sources'}
                  </Button>
                </div>
              </div>
            )}
          </section>

          <section className="company-workspace-section" aria-label={`Relevant jobs and fit provenance for ${companyName}`}>
            <h5>Relevant jobs and why this fits</h5>
            {visibleWorkspace.jobs.length === 0 ? (
              <EmptyState
                title="No matched jobs for this profile version"
                reason="Jobs linked to this company appear here once matched against the active profile version."
              />
            ) : (
              <ul className="company-workspace-list">
                {visibleWorkspace.jobs.map(job => {
                  const componentEntries = Object.entries(job.match.components)
                    .sort(([left], [right]) => left.localeCompare(right));
                  const matchScore = formatMatchScore(job.match.score);
                  const unscoredReason = matchScore
                    ? null
                    : matchScoreReason(job.match.score, job.match.components, true);
                  return (
                    <li key={job.id} className="company-workspace-item" data-workspace-job-id={job.id}>
                      <div className="company-workspace-item-head">
                        <strong>{job.title}</strong>
                        <StatusChip variant="attribute">
                          Match score: {matchScore ?? `Unscored (${unscoredReason?.card ?? 'Reason unavailable'})`}
                        </StatusChip>
                      </div>
                      <p className="company-workspace-meta">
                        {job.location || 'Location unspecified'}
                        {job.remote_type ? ` · ${job.remote_type}` : ''}
                        {job.source_ids.length > 0 ? ` · Sources: ${job.source_ids.join(', ')}` : ''}
                      </p>
                      {componentEntries.length > 0 ? (
                        <dl className="company-workspace-fit-grid" aria-label={`Fit breakdown for ${job.title}`}>
                          {componentEntries.map(([name, val]) => (
                            <div key={name}>
                              <dt>{formatLabel(name)}</dt>
                              <dd className="num">{formatComponentValue(val)}</dd>
                            </div>
                          ))}
                        </dl>
                      ) : (
                        <p className="muted">No score breakdown recorded for this match.</p>
                      )}
                      {job.match.missing.length > 0 && (
                        <p className="company-workspace-missing">
                          Missing or unverified requirements: {job.match.missing.join(', ')}
                        </p>
                      )}
                    </li>
                  );
                })}
              </ul>
            )}
          </section>

          <section className="company-workspace-section" aria-label={`Applications and milestones for ${companyName}`}>
            <h5>Applications and milestones</h5>
            {visibleWorkspace.applications.length === 0 ? (
              <p className="muted">No applications recorded for this company under the active profile.</p>
            ) : (
              <ul className="company-workspace-list">
                {visibleWorkspace.applications.map(application => {
                  const staleVersion = application.profile_version
                    && application.profile_version !== visibleWorkspace.profile_version;
                  const jobTitle = jobTitleById.get(application.job_id) || application.job_id;
                  return (
                    <li
                      key={application.id}
                      className="company-workspace-item"
                      data-workspace-application-id={application.id}
                    >
                      <div className="company-workspace-item-head">
                        <strong>{jobTitle}</strong>
                        <div className="company-workspace-chips">
                          <StatusChip variant="attribute">{application.state}</StatusChip>
                          {staleVersion && (
                            <StatusChip variant="stale" icon="clock">Earlier profile version</StatusChip>
                          )}
                        </div>
                      </div>
                      <p className="company-workspace-meta num">
                        Target: {application.target}
                        {' '}· Created: {formatTimestamp(application.created_at)}
                        {application.submitted_at ? ` · Submitted: ${formatTimestamp(application.submitted_at)}` : ''}
                      </p>
                      {application.milestones.length === 0 ? (
                        <p className="muted">No reported pipeline milestones recorded.</p>
                      ) : (
                        <ol className="company-workspace-milestones" aria-label={`Milestones for ${jobTitle}`}>
                          {application.milestones.map((milestone, index) => (
                            <li key={`${application.id}-${milestone.sequence ?? index}-${milestone.status}`}>
                              <strong>{milestone.status}</strong>
                              {milestone.attribution ? ` (${milestone.attribution})` : ''}
                              {' '}· <span className="num">{formatTimestamp(milestone.timestamp)}</span>
                            </li>
                          ))}
                        </ol>
                      )}
                    </li>
                  );
                })}
              </ul>
            )}
          </section>

          <section className="company-workspace-section" aria-label={`Discovery evidence for ${companyName}`}>
            <h5>Discovery evidence</h5>
            {visibleWorkspace.discovery_evidence.length === 0 ? (
              <p className="muted">No discovery evidence events recorded for this company.</p>
            ) : (
              <ol className="company-workspace-list company-workspace-evidence-list">
                {visibleWorkspace.discovery_evidence.slice(0, 20).map(item => {
                  const orgUrl = safeDisplayUrl(item.hiring_organization_url);
                  return (
                    <li key={item.id} className="company-workspace-item">
                      <div className="company-workspace-item-head">
                        <strong>{formatLabel(item.kind)}</strong>
                        {item.state && (
                          <StatusChip variant={item.error_code ? 'degraded' : 'attribute'}>
                            {item.state}
                          </StatusChip>
                        )}
                      </div>
                      <p className="company-workspace-meta num">
                        {formatTimestamp(item.timestamp)}
                        {item.source_id ? ` · Source: ${item.source_id}` : ''}
                        {item.revision !== null ? ` · Revision ${item.revision}` : ''}
                      </p>
                      {item.reason_codes.length > 0 && (
                        <p className="company-workspace-meta">
                          Reasons: {item.reason_codes.join(', ')}
                        </p>
                      )}
                      {item.error_code && (
                        <p className="company-workspace-error-code">
                          Error code: <code>{item.error_code}</code>
                        </p>
                      )}
                      {item.kind === 'COMPANY_STRUCTURED_JOB_OBSERVED' && (
                        <p className="company-workspace-meta">
                          Observed hiring organization: {item.hiring_organization_name || 'Unknown'}
                          {orgUrl ? <> · <a href={orgUrl} target="_blank" rel="noreferrer">{orgUrl}</a></> : ''}
                          {item.posting_id ? ` · Posting ${item.posting_id}` : ''}
                          {item.page_sha256 ? ` · Page SHA256 ${formatDigest(item.page_sha256)}` : ''}
                        </p>
                      )}
                    </li>
                  );
                })}
              </ol>
            )}
            {visibleWorkspace.discovery_evidence.length > 20 && (
              <p className="muted num">
                Showing the 20 most recent of {visibleWorkspace.discovery_evidence.length} recorded events.
              </p>
            )}
          </section>

          <section className="company-workspace-section" aria-label={`Saved notes snapshot for ${companyName}`}>
            <h5>Saved notes snapshot</h5>
            {visibleWorkspace.notes.length === 0 ? (
              <p className="muted">
                No private notes in this snapshot. Add notes under Recent discovery and company notes.
              </p>
            ) : (
              <ol className="company-workspace-list">
                {visibleWorkspace.notes.map(note => (
                  <li key={note.id} className="company-workspace-item">
                    <p>{note.text}</p>
                    <p className="company-workspace-meta num">
                      {note.sequence !== null ? `Note ${note.sequence} · ` : ''}
                      {formatTimestamp(note.timestamp)}
                    </p>
                  </li>
                ))}
              </ol>
            )}
          </section>
        </div>
      )}
    </section>
  );
}
