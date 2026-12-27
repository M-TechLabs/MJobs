import { useEffect, useRef, useState } from 'react';
import { api } from './api';
import { Button, ErrorState, StatusChip } from './ui/components';

type EmployerStatementProvenance = {
  statement_kind: 'ORGANIZATION_DESCRIPTION';
  statement: string;
  organization_name: string;
  attribution: 'EMPLOYER_STRUCTURED_PAGE_STATEMENT';
  canonical_url: string;
  response_sha256: string;
  statement_sha256: string;
};

type GeneratedSnapshot = {
  schema_version: number;
  source_url: string;
  final_url: string;
  status_code: number;
  content_type: string;
  response_sha256: string;
  fetched_at: string;
  text_length: number;
  text_excerpt: string;
  employer_statement?: EmployerStatementProvenance;
};

export type GeneratedCompanyContextRevision = {
  id: string;
  company_id: string;
  company_source_id: string;
  profile_id: string;
  profile_version: string;
  revision: number;
  request_id: string;
  content: string;
  content_origin: 'GENERATED';
  content_status: 'SOURCE_GROUNDED';
  content_sha256: string;
  source_url: string;
  source_host: string;
  verified_domain: string;
  source_identity_method: string;
  identity_status: 'VERIFIED' | 'UNVERIFIED';
  identity_status_recorded?: 'VERIFIED' | 'UNVERIFIED';
  content_integrity?: 'VALID' | 'MISMATCH';
  source_snapshot_integrity?: 'VALID' | 'MISMATCH';
  source_snapshot: GeneratedSnapshot;
  source_snapshot_sha256: string;
  approved_fact_ids: string[];
  approved_facts_sha256: string;
  review_state: 'PENDING' | 'APPROVED' | 'REJECTED';
  reviewed_at: string | null;
  created_at: string;
  profile_current?: boolean;
  source_support?: 'SUPPORTED' | 'UNSUPPORTED';
  company_name_bound?: boolean;
  user_approved?: boolean;
  replayed?: boolean;
};

type GeneratedContextSource = {
  id: string;
  company_name: string;
  career_url: string | null;
  enabled?: boolean;
};

const REVIEW_STATES = new Set(['PENDING', 'APPROVED', 'REJECTED']);
const IDENTITY_STATES = new Set(['VERIFIED', 'UNVERIFIED']);
const HEX64 = /^[0-9a-f]{64}$/;

function isRecord(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value);
}

function safeSourceUrl(value: string | null): string | null {
  if (typeof value !== 'string' || !value
      || /[\u0000-\u0020\u007f]/.test(value)) return null;
  try {
    const parsed = new URL(value);
    if (parsed.protocol !== 'https:' || !parsed.hostname
        || parsed.username || parsed.password
        || (parsed.port && parsed.port !== '443') || parsed.hash) return null;
    return parsed.href;
  } catch {
    return null;
  }
}

function parseEmployerStatement(
  value: unknown,
  expectedResponseSha256: string,
): EmployerStatementProvenance {
  if (!isRecord(value)
      || value.statement_kind !== 'ORGANIZATION_DESCRIPTION'
      || value.attribution !== 'EMPLOYER_STRUCTURED_PAGE_STATEMENT'
      || typeof value.statement !== 'string' || !value.statement.trim()
      || typeof value.organization_name !== 'string' || !value.organization_name.trim()
      || typeof value.canonical_url !== 'string' || !safeSourceUrl(value.canonical_url)
      || typeof value.response_sha256 !== 'string' || !HEX64.test(value.response_sha256)
      || value.response_sha256 !== expectedResponseSha256
      || typeof value.statement_sha256 !== 'string' || !HEX64.test(value.statement_sha256)) {
    throw new Error('Generated company context source evidence was invalid.');
  }
  return {
    statement_kind: 'ORGANIZATION_DESCRIPTION',
    statement: value.statement,
    organization_name: value.organization_name,
    attribution: 'EMPLOYER_STRUCTURED_PAGE_STATEMENT',
    canonical_url: value.canonical_url,
    response_sha256: value.response_sha256,
    statement_sha256: value.statement_sha256,
  };
}

function parseSnapshot(value: unknown): GeneratedSnapshot {
  if (!isRecord(value)
      || value.schema_version !== 1
      || typeof value.source_url !== 'string'
      || typeof value.final_url !== 'string'
      || typeof value.status_code !== 'number'
      || typeof value.content_type !== 'string'
      || typeof value.response_sha256 !== 'string'
      || typeof value.fetched_at !== 'string'
      || typeof value.text_length !== 'number'
      || typeof value.text_excerpt !== 'string') {
    throw new Error('Generated company context source evidence was invalid.');
  }
  const employerStatement = value.employer_statement !== undefined
    ? parseEmployerStatement(value.employer_statement, value.response_sha256)
    : undefined;
  return {
    schema_version: value.schema_version,
    source_url: value.source_url,
    final_url: value.final_url,
    status_code: value.status_code,
    content_type: value.content_type,
    response_sha256: value.response_sha256,
    fetched_at: value.fetched_at,
    text_length: value.text_length,
    text_excerpt: value.text_excerpt,
    ...(employerStatement ? { employer_statement: employerStatement } : {}),
  };
}

function parseRevision(
  value: unknown,
  expectedProfileId?: string,
  expectedSourceId?: string,
): GeneratedCompanyContextRevision {
  if (!isRecord(value)
      || typeof value.id !== 'string' || !value.id
      || typeof value.company_id !== 'string' || !value.company_id
      || typeof value.company_source_id !== 'string' || !value.company_source_id
      || typeof value.profile_id !== 'string' || !value.profile_id
      || typeof value.profile_version !== 'string' || !value.profile_version
      || !Number.isSafeInteger(value.revision) || (value.revision as number) < 1
      || typeof value.content !== 'string'
      || value.content_origin !== 'GENERATED'
      || value.content_status !== 'SOURCE_GROUNDED'
      || typeof value.content_sha256 !== 'string' || !HEX64.test(value.content_sha256)
      || typeof value.source_url !== 'string' || !value.source_url
      || typeof value.source_host !== 'string' || !value.source_host
      || typeof value.verified_domain !== 'string' || !value.verified_domain
      || typeof value.source_identity_method !== 'string' || !value.source_identity_method
      || typeof value.identity_status !== 'string'
      || !IDENTITY_STATES.has(value.identity_status)
      || !isRecord(value.source_snapshot)
      || typeof value.source_snapshot_sha256 !== 'string'
      || !HEX64.test(value.source_snapshot_sha256)
      || !Array.isArray(value.approved_fact_ids)
      || value.approved_fact_ids.some(item => typeof item !== 'string')
      || typeof value.approved_facts_sha256 !== 'string'
      || !HEX64.test(value.approved_facts_sha256)
      || typeof value.review_state !== 'string'
      || !REVIEW_STATES.has(value.review_state)
      || !(value.reviewed_at === null || typeof value.reviewed_at === 'string')
      || typeof value.created_at !== 'string'
      || (expectedProfileId !== undefined && value.profile_id !== expectedProfileId)
      || (expectedSourceId !== undefined && value.company_source_id !== expectedSourceId)) {
    throw new Error('Generated company context readback was invalid.');
  }
  return {
    id: value.id,
    company_id: value.company_id,
    company_source_id: value.company_source_id,
    profile_id: value.profile_id,
    profile_version: value.profile_version,
    revision: value.revision as number,
    request_id: typeof value.request_id === 'string' ? value.request_id : '',
    content: value.content,
    content_origin: 'GENERATED',
    content_status: 'SOURCE_GROUNDED',
    content_sha256: value.content_sha256,
    source_url: value.source_url,
    source_host: value.source_host,
    verified_domain: value.verified_domain,
    source_identity_method: value.source_identity_method,
    identity_status: value.identity_status as 'VERIFIED' | 'UNVERIFIED',
    ...(typeof value.identity_status_recorded === 'string' && IDENTITY_STATES.has(value.identity_status_recorded)
      ? { identity_status_recorded: value.identity_status_recorded as 'VERIFIED' | 'UNVERIFIED' } : {}),
    ...(value.content_integrity === 'VALID' || value.content_integrity === 'MISMATCH'
      ? { content_integrity: value.content_integrity } : {}),
    ...(value.source_snapshot_integrity === 'VALID' || value.source_snapshot_integrity === 'MISMATCH'
      ? { source_snapshot_integrity: value.source_snapshot_integrity } : {}),
    source_snapshot: parseSnapshot(value.source_snapshot),
    source_snapshot_sha256: value.source_snapshot_sha256,
    approved_fact_ids: [...value.approved_fact_ids],
    approved_facts_sha256: value.approved_facts_sha256,
    review_state: value.review_state as 'PENDING' | 'APPROVED' | 'REJECTED',
    reviewed_at: value.reviewed_at as string | null,
    created_at: value.created_at,
    ...(typeof value.profile_current === 'boolean'
      ? {profile_current: value.profile_current} : {}),
    ...(value.source_support === 'SUPPORTED' || value.source_support === 'UNSUPPORTED'
      ? {source_support: value.source_support} : {}),
    ...(typeof value.company_name_bound === 'boolean'
      ? {company_name_bound: value.company_name_bound} : {}),
    ...(typeof value.user_approved === 'boolean'
      ? {user_approved: value.user_approved} : {}),
    ...(typeof value.replayed === 'boolean'
      ? {replayed: value.replayed} : {}),
  };
}

function generatedBasePath(profileId: string, sourceId: string): string {
  return `/profiles/${encodeURIComponent(profileId)}/company-sources/`
    + `${encodeURIComponent(sourceId)}/generated-contexts`;
}

async function readActiveProfileVersion(profileId: string): Promise<string> {
  const value = await api<unknown>(`/profiles/${encodeURIComponent(profileId)}`);
  if (!isRecord(value) || value.id !== profileId
      || typeof value.version !== 'string' || !value.version
      || value.version !== value.version.trim()
      || value.version.length > 64) {
    throw new Error('The active profile version could not be read back for the selected profile.');
  }
  return value.version;
}

async function readGeneratedContextList(
  profileId: string,
  sourceId: string,
  profileVersion: string,
): Promise<GeneratedCompanyContextRevision[]> {
  const value = await api<unknown>(
    `${generatedBasePath(profileId, sourceId)}?profile_version=`
    + encodeURIComponent(profileVersion),
  );
  if (!isRecord(value)
      || value.profile_id !== profileId
      || value.company_source_id !== sourceId
      || value.profile_version !== profileVersion
      || !Array.isArray(value.revisions)) {
    throw new Error('Generated company context readback did not match the selected profile and source.');
  }
  const revisions = value.revisions.map(item =>
    parseRevision(item, profileId, sourceId));
  if (new Set(revisions.map(item => item.id)).size !== revisions.length) {
    throw new Error('Generated company context readback contained duplicate revisions.');
  }
  return revisions.sort((left, right) => right.revision - left.revision);
}

const ERROR_MESSAGES: Record<string, string> = {
  AI_PROVIDER_DISABLED:
    'Company summarization is disabled for this profile. No source fetch or generated revision was performed.',
  AI_STRUCTURED_OUTPUT_UNSUPPORTED:
    'The selected company summarization provider does not support structured company summaries. No source fetch or generated revision was performed.',
  AI_PROVIDER_UNAVAILABLE:
    'The selected company summarization provider is unavailable. No source fetch or generated revision was performed.',
  AI_PROVIDER_CONFIGURATION_INVALID:
    'The selected company summarization provider configuration is invalid. No source fetch or generated revision was performed.',
  COMPANY_CONTEXT_SOURCE_CAPABILITY_DISABLED:
    'This source provider is capability-disabled for first-party context refresh. Existing revisions were left unchanged and no fetch was performed.',
  COMPANY_CONTEXT_SOURCE_ORIGIN_NOT_FIRST_PARTY:
    'This source origin is a shared ATS or aggregator origin, not a first-party employer source. Existing revisions were left unchanged and no fetch was performed.',
  COMPANY_CONTEXT_SOURCE_DISABLED:
    'This source is disabled. Existing revisions were left unchanged and no fetch was performed.',
  COMPANY_CONTEXT_SOURCE_UNVERIFIED:
    'The source identity is not verified for first-party refresh. Existing revisions were left unchanged.',
  COMPANY_CONTEXT_FETCH_FAILED:
    'The first-party source fetch failed. Existing approved generated context remains visible and unchanged.',
  COMPANY_CONTEXT_FETCH_INVALID:
    'The first-party source returned invalid evidence. Existing approved generated context remains visible and unchanged.',
  COMPANY_CONTEXT_STATEMENT_INVALID:
    'The structured employer statement in the source response was invalid. Existing approved generated context remains visible and unchanged.',
  COMPANY_CONTEXT_SUMMARY_INVALID:
    'The summarizer returned an invalid typed company summary. Existing approved generated context remains visible and unchanged.',
  COMPANY_CONTEXT_SUMMARY_UNSUPPORTED:
    'The summary used wording that is not in the source page, so it was not accepted. Existing approved generated context remains visible and unchanged.',
  COMPANY_CONTEXT_SOURCE_STALE:
    'The source identity changed during refresh. Reload the current revisions before trying again.',
  COMPANY_CONTEXT_PROFILE_INVALID:
    'Approved profile facts could not be validated for this refresh. Existing revisions remain unchanged.',
  COMPANY_CONTEXT_REFRESH_CONFLICT:
    'The refresh conflicted with another update. Reload the current revisions before trying again.',
  COMPANY_CONTEXT_REVISION_STALE:
    'The generated revision changed. Reload the current profile and revisions before trying again.',
  COMPANY_CONTEXT_PROFILE_STALE:
    'The profile changed. Reload the current profile and revisions before trying again.',
  COMPANY_CONTEXT_PROFILE_VERSION_STALE:
    'The profile version changed. Reload the current profile and revisions before trying again.',
  COMPANY_CONTEXT_REQUEST_CONFLICT:
    'This retry request conflicts with an earlier request. Reload the current revisions before trying again.',
  COMPANY_CONTEXT_SOURCE_NOT_FOUND:
    'The selected source is not available in the authorized profile scope.',
  COMPANY_CONTEXT_PROFILE_NOT_FOUND:
    'The selected profile is not available in the authorized scope.',
  COMPANY_CONTEXT_REVISION_NOT_FOUND:
    'The selected generated revision is not available in the authorized profile and source scope.',
  COMPANY_CONTEXT_CONTENT_CHANGED:
    'The revision content changed. Reload before reviewing again.',
  COMPANY_CONTEXT_REVIEW_CONFLICT:
    'The revision review state changed. Reload before reviewing again.',
};

function errorMessage(reason: unknown, operation?: 'restore'): string {
  const code = isRecord(reason) && typeof reason.code === 'string'
    ? reason.code : '';
  if (operation === 'restore' && code === 'COMPANY_CONTEXT_SUMMARY_INVALID') {
    return 'The saved summary no longer matches the verified company name or a verified alias.';
  }
  if (code && ERROR_MESSAGES[code]) return ERROR_MESSAGES[code];
  if (reason instanceof Error && reason.message.trim()) return reason.message;
  return 'Generated company context could not be updated.';
}

function formatTimestamp(value: string | null): string {
  if (!value) return 'Not recorded';
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? 'Unknown' : parsed.toLocaleString();
}

function summaryContent(content: string): {
  company_name: string; industry: string; summary: string; key_signals: string[];
} | null {
  try {
    const parsed: unknown = JSON.parse(content);
    if (!isRecord(parsed)
        || typeof parsed.company_name !== 'string'
        || typeof parsed.industry !== 'string'
        || typeof parsed.summary !== 'string'
        || !Array.isArray(parsed.key_signals)
        || parsed.key_signals.some(item => typeof item !== 'string')) return null;
    return {
      company_name: parsed.company_name,
      industry: parsed.industry,
      summary: parsed.summary,
      key_signals: [...parsed.key_signals] as string[],
    };
  } catch {
    return null;
  }
}

export function GeneratedCompanyContextPanel({
  profileId, source, busy = false,
}: {
  profileId: string;
  source: GeneratedContextSource;
  busy?: boolean;
}) {
  const [profileVersion, setProfileVersion] = useState('');
  const [revisions, setRevisions] = useState<GeneratedCompanyContextRevision[]>([]);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [reviewing, setReviewing] = useState('');
  const [restoring, setRestoring] = useState('');
  const [error, setError] = useState('');
  const [acknowledged, setAcknowledged] = useState<Record<string, boolean>>({});
  const sequence = useRef(0);
  const refreshRequest = useRef<{key: string; id: string} | null>(null);
  const restoreRequestIds = useRef(new Map<string, string>());
  const sourceUrl = safeSourceUrl(source.career_url);
  const basePath = generatedBasePath(profileId, source.id);

  useEffect(() => {
    const expected = ++sequence.current;
    setProfileVersion('');
    setRevisions([]);
    setLoading(true);
    setRefreshing(false);
    setReviewing('');
    setRestoring('');
    setError('');
    setAcknowledged({});
    refreshRequest.current = null;
    restoreRequestIds.current.clear();
    void (async () => {
      try {
        const version = await readActiveProfileVersion(profileId);
        if (sequence.current !== expected) return;
        const list = await readGeneratedContextList(profileId, source.id, version);
        if (sequence.current !== expected) return;
        setProfileVersion(version);
        setRevisions(list);
      } catch (reason) {
        if (sequence.current === expected) setError(errorMessage(reason));
      } finally {
        if (sequence.current === expected) setLoading(false);
      }
    })();
    return () => { sequence.current += 1; };
  }, [profileId, source.id]);

  async function reloadContext() {
    if (busy || loading || refreshing || reviewing || restoring) return;
    const expected = ++sequence.current;
    setLoading(true);
    setError('');
    try {
      const version = await readActiveProfileVersion(profileId);
      if (sequence.current !== expected) return;
      const list = await readGeneratedContextList(profileId, source.id, version);
      if (sequence.current !== expected) return;
      setProfileVersion(version);
      setRevisions(list);
    } catch (reason) {
      if (sequence.current === expected) setError(errorMessage(reason));
    } finally {
      if (sequence.current === expected) setLoading(false);
    }
  }

  async function refreshContext() {
    if (busy || loading || refreshing || reviewing || restoring || !sourceUrl) return;
    const expected = ++sequence.current;
    setRefreshing(true);
    setError('');
    try {
      const version = await readActiveProfileVersion(profileId);
      if (sequence.current !== expected) return;
      const current = await readGeneratedContextList(profileId, source.id, version);
      if (sequence.current !== expected) return;
      setProfileVersion(version);
      setRevisions(current);
      const latest = current.reduce(
        (maximum, item) => Math.max(maximum, item.revision), 0,
      );
      const requestKey = [profileId, source.id, version, sourceUrl].join('\u0000');
      if (!refreshRequest.current || refreshRequest.current.key !== requestKey) {
        refreshRequest.current = {key: requestKey, id: crypto.randomUUID()};
      }
      const created = parseRevision(await api<unknown>(`${basePath}/refresh`, {
        method: 'POST',
        body: JSON.stringify({
          expected_profile_version: version,
          expected_revision: latest,
          request_id: refreshRequest.current.id,
          source_url: sourceUrl,
        }),
      }), profileId, source.id);
      if (sequence.current !== expected) return;
      refreshRequest.current = null;
      setRevisions(items => [created, ...items.filter(item => item.id !== created.id)]
        .sort((left, right) => right.revision - left.revision));
      try {
        const readback = await readGeneratedContextList(profileId, source.id, version);
        if (sequence.current === expected) setRevisions(readback);
      } catch {
        if (sequence.current === expected) {
          setError('The generated revision was saved, but its readback could not be confirmed. Reload before reviewing.');
        }
      }
    } catch (reason) {
      if (sequence.current === expected) setError(errorMessage(reason));
    } finally {
      if (sequence.current === expected) setRefreshing(false);
    }
  }

  async function reviewRevision(
    revision: GeneratedCompanyContextRevision, approved: boolean,
  ) {
    if (busy || loading || refreshing || reviewing || restoring) return;
    if (approved && !acknowledged[revision.id]) return;
    if (!profileVersion) {
      setError('The active profile version has not been read back. Reload generated context first.');
      return;
    }
    const expected = ++sequence.current;
    setReviewing(revision.id);
    setError('');
    try {
      const value = await api<unknown>(
        `${basePath}/${encodeURIComponent(revision.id)}/review`,
        {
          method: 'POST',
          body: JSON.stringify({
            profile_version: profileVersion,
            approved,
            content_sha256: revision.content_sha256,
          }),
        },
      );
      const updated = parseRevision(value, profileId, source.id);
      if (updated.id !== revision.id
          || updated.review_state !== (approved ? 'APPROVED' : 'REJECTED')) {
        throw new Error('The generated context review response did not match the requested revision.');
      }
      if (sequence.current !== expected) return;
      setRevisions(items => items.map(item =>
        item.id === updated.id ? updated : item));
      setAcknowledged(items => ({...items, [revision.id]: false}));
    } catch (reason) {
      if (sequence.current === expected) setError(errorMessage(reason));
    } finally {
      if (sequence.current === expected) setReviewing('');
    }
  }

  async function restoreRevision(revision: GeneratedCompanyContextRevision) {
    if (busy || loading || refreshing || reviewing || restoring) return;
    if (!profileVersion) {
      setError('The active profile version has not been read back. Reload generated context first.');
      return;
    }
    let restoreRequestId = restoreRequestIds.current.get(revision.id);
    if (!restoreRequestId) {
      restoreRequestId = crypto.randomUUID();
      restoreRequestIds.current.set(revision.id, restoreRequestId);
    }
    const expected = ++sequence.current;
    setRestoring(revision.id);
    setError('');
    try {
      const created = parseRevision(await api<unknown>(
        `${basePath}/${encodeURIComponent(revision.id)}/restore`,
        {
          method: 'POST',
          body: JSON.stringify({
            expected_profile_version: profileVersion,
            request_id: restoreRequestId,
          }),
        },
      ), profileId, source.id);
      if (sequence.current !== expected) return;
      if (created.review_state !== 'PENDING'
          || created.revision <= revision.revision) {
        throw new Error('The restored generated context did not return a new pending proposal.');
      }
      setRevisions(items => [created, ...items.filter(item => item.id !== created.id)]
        .sort((left, right) => right.revision - left.revision));
      try {
        const readback = await readGeneratedContextList(profileId, source.id, profileVersion);
        if (sequence.current === expected) {
          setRevisions(readback);
          restoreRequestIds.current.delete(revision.id);
        }
      } catch {
        if (sequence.current === expected) {
          setError('The restored revision was saved, but its readback could not be confirmed. Reload before reviewing.');
        }
      }
    } catch (reason) {
      if (sequence.current === expected) setError(errorMessage(reason, 'restore'));
    } finally {
      if (sequence.current === expected) setRestoring('');
    }
  }

  const latestRevision = revisions.reduce(
    (maximum, item) => Math.max(maximum, item.revision), 0,
  );

  return <section className="generated-company-context"
    aria-label={`Generated company context for ${source.company_name}`}>
    <h4>Generated company context</h4>
    <p className="muted">
      Generated proposals are source-grounded and stored separately from user-provided
      context. They stay unapproved until you explicitly review them. Failed refreshes
      leave existing approved revisions visible and unchanged. Restoring an earlier
      revision creates a new pending proposal from its saved source snapshot without
      fetching the source, and it must be reviewed again. Refreshing runs only when you
      choose it.
    </p>
    {loading ? <p role="status">Loading generated company context…</p> : <>
      {profileVersion && <p className="muted">
        Active profile version: <code>{profileVersion}</code> · Profile: {profileId} · Source: {source.id}
      </p>}
      {!sourceUrl && <p role="status">
        A saved verified HTTPS source URL is required before refreshing generated context.
      </p>}
      {source.enabled === false && <p role="status">
        This source is disabled. Refresh requests are rejected without fetching, and existing
        generated revisions remain unchanged.
      </p>}
      <div className="company-generated-toolbar">
        <Button type="button" variant="secondary" size="small"
          disabled={busy || loading || refreshing || reviewing !== '' || restoring !== '' || !sourceUrl}
          loading={refreshing}
          onClick={() => void refreshContext()}>
          {refreshing ? 'Refreshing generated context…' : 'Refresh generated context'}
        </Button>
        <Button type="button" variant="secondary" size="small"
          disabled={busy || loading || refreshing || reviewing !== '' || restoring !== ''}
          onClick={() => void reloadContext()}>
          Reload generated context
        </Button>
      </div>
      {error && (
        <ErrorState
          title="Generated context update refused"
          problem={error}
          recovery="Existing approved revisions remain visible and unchanged. Reload or adjust the source before retrying."
        />
      )}
      {revisions.length === 0
        ? <p className="muted">No generated company context revisions for this profile and source.</p>
        : <ol className="company-generated-revisions">{revisions.map(revision => {
          const summary = summaryContent(revision.content);
          const integrityMismatch = revision.content_integrity === 'MISMATCH'
            || revision.source_snapshot_integrity === 'MISMATCH';
          const employerStatement = revision.source_snapshot.employer_statement;
          const companyNameUnbound = revision.company_name_bound === false;
          const approvalActive = revision.review_state === 'APPROVED'
            && revision.user_approved === true
            && revision.profile_current === true
            && revision.profile_version === profileVersion
            && revision.identity_status === 'VERIFIED'
            && revision.content_integrity === 'VALID'
            && revision.source_snapshot_integrity === 'VALID'
            && revision.source_support === 'SUPPORTED'
            && revision.company_name_bound === true;
          const pending = revision.review_state === 'PENDING';
          const label = approvalActive ? 'APPROVED' : {
            APPROVED: 'Prior approval inactive',
            REJECTED: 'REJECTED',
            PENDING: 'PENDING REVIEW',
          }[revision.review_state];
          const chipVariant = approvalActive ? 'current' : pending ? 'stale' : 'degraded';
          const chipIcon = approvalActive ? 'check' : pending ? 'clock' : 'warning';
          const canRestore = revision.revision < latestRevision
            && revision.profile_current !== false
            && revision.identity_status === 'VERIFIED'
            && !integrityMismatch
            && revision.source_support !== 'UNSUPPORTED'
            && !companyNameUnbound;
          return <li key={revision.id} data-generated-revision={revision.revision} className="company-generated-revision">
            <div className="company-generated-revision-head">
              <strong>Generated revision {revision.revision}</strong>
              <div className="company-workspace-chips">
                <StatusChip variant={chipVariant} icon={chipIcon}>{label}</StatusChip>
                {revision.profile_current === false && (
                  <StatusChip variant="stale" icon="clock">Profile version not current</StatusChip>
                )}
                {revision.identity_status !== 'VERIFIED' && (
                  <StatusChip variant="degraded" icon="warning">Source identity unverified</StatusChip>
                )}
                {integrityMismatch && (
                  <StatusChip variant="degraded" icon="warning">Integrity mismatch</StatusChip>
                )}
                {companyNameUnbound && (
                  <StatusChip variant="degraded" icon="warning">Company name not current</StatusChip>
                )}
                {revision.replayed && (
                  <StatusChip variant="attribute">Replayed</StatusChip>
                )}
              </div>
            </div>
            {summary ? <div>
              <p><strong>{summary.company_name}</strong> · {summary.industry}</p>
              <p>{summary.summary}</p>
              {summary.key_signals.length > 0 && <p><strong>Key signals:</strong> {summary.key_signals.join('; ')}</p>}
            </div> : <p>{revision.content}</p>}
            {employerStatement && (
              <div className="company-employer-statement" aria-label="Employer-attributed statement">
                <p className="company-employer-statement-heading">
                  <strong>Employer-attributed statement</strong> (not independently verified)
                </p>
                <blockquote>{employerStatement.statement}</blockquote>
                <p className="company-workspace-meta">
                  Organization: {employerStatement.organization_name}
                  {' '}· Attribution: <code>{employerStatement.attribution}</code>
                  {' '}· Statement SHA256: <code>{employerStatement.statement_sha256}</code>
                </p>
              </div>
            )}
            <p><small>
              {revision.content_origin} · CONTENT {revision.content_status} · SOURCE IDENTITY {revision.identity_status}
              {revision.profile_current === false ? ' · PROFILE VERSION NOT CURRENT' : ''}
              {' '}· Revision {revision.revision} · Profile version {revision.profile_version}
            </small></p>
            <p><small>
              Source: {revision.source_url} · Verified domain: {revision.verified_domain}
              {' '}· Method: {revision.source_identity_method}
            </small></p>
            <p><small>
              Source snapshot SHA256: {revision.source_snapshot_sha256}
              {' '}· Response SHA256: {revision.source_snapshot.response_sha256}
              {' '}· Content SHA256: {revision.content_sha256}
            </small></p>
            <p><small>
              Approved profile facts: {revision.approved_fact_ids.length > 0
                ? revision.approved_fact_ids.join(', ') : 'None'}
              {' '}· Approved facts SHA256: {revision.approved_facts_sha256}
            </small></p>
            <details className="company-source-evidence">
              <summary>View generated source snapshot evidence</summary>
              <p>Final URL: {revision.source_snapshot.final_url}</p>
              <p>Fetched: {formatTimestamp(revision.source_snapshot.fetched_at)}
                {' '}· Status: {revision.source_snapshot.status_code}
                {' '}· Content type: {revision.source_snapshot.content_type || 'Unknown'}
                {' '}· Text length: {revision.source_snapshot.text_length}</p>
              {employerStatement && (
                <p>
                  Employer statement canonical URL: {employerStatement.canonical_url}
                  {' '}· Statement SHA256: <code>{employerStatement.statement_sha256}</code>
                </p>
              )}
              <pre>{revision.source_snapshot.text_excerpt}</pre>
            </details>
            {integrityMismatch && <p role="status">
              Integrity check mismatch detected (content: {revision.content_integrity || 'UNKNOWN'},
              {' '}snapshot: {revision.source_snapshot_integrity || 'UNKNOWN'}); this revision cannot be approved.
            </p>}
            {revision.identity_status !== 'VERIFIED' && <p role="status">
              Source identity is not verified; this generated proposal cannot be approved.
            </p>}
            {revision.profile_current === false && <p role="status">
              This revision was generated for profile version {revision.profile_version},
              which is not the current profile version.
            </p>}
            {revision.source_support === 'UNSUPPORTED' && <p role="status">
              This summary did not pass the source check, so it cannot be approved and is
              left out of cover letters. Refresh generated context to create a new proposal.
            </p>}
            {companyNameUnbound && <p role="status">
              This generated summary names an employer identity that is not the current verified
              company name or a verified alias, so it cannot be approved and is left out of cover
              letters. Refresh generated context to create a new proposal.
            </p>}
            {approvalActive && <p role="status">
              Reviewed and approved. {revision.reviewed_at
                ? `Reviewed ${formatTimestamp(revision.reviewed_at)}.` : ''}
              Approval is recorded for this generated revision only and does not change the
              cover-letter approval fence for user-provided context.
            </p>}
            {revision.review_state === 'REJECTED' && <p role="status">
              Rejected; retained in history but not approved.
            </p>}
            {revision.revision < latestRevision && (
              <div className="company-context-actions">
                <Button type="button" variant="secondary" size="small"
                  disabled={busy || loading || refreshing || reviewing !== ''
                    || restoring !== '' || !canRestore}
                  loading={restoring === revision.id}
                  onClick={() => void restoreRevision(revision)}>
                  Restore revision {revision.revision} as new proposal
                </Button>
              </div>
            )}
            {revision.review_state === 'PENDING' && <div className="company-generated-review">
              <label className="company-source-checkbox-label">
                <input type="checkbox" checked={!!acknowledged[revision.id]}
                  disabled={busy || reviewing !== '' || restoring !== '' || integrityMismatch}
                  onChange={event => setAcknowledged(current => ({
                    ...current, [revision.id]: event.target.checked,
                  }))}/>
                <span>I reviewed this GENERATED context and its source evidence.</span>
              </label>
              <div className="company-context-actions">
                <Button type="button" variant="secondary" size="small"
                  disabled={busy || reviewing !== '' || restoring !== '' || !acknowledged[revision.id]
                    || revision.identity_status !== 'VERIFIED' || integrityMismatch
                    || revision.source_support === 'UNSUPPORTED' || companyNameUnbound}
                  onClick={() => void reviewRevision(revision, true)}>
                  Approve generated context
                </Button>
                <Button type="button" variant="secondary" size="small"
                  disabled={busy || reviewing !== '' || restoring !== ''}
                  onClick={() => void reviewRevision(revision, false)}>
                  Reject proposal
                </Button>
              </div>
            </div>}
          </li>;
        })}</ol>}
    </>}
  </section>;
}
