import { useEffect, useRef, useState } from 'react';
import { api } from './api';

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
  source_snapshot: GeneratedSnapshot;
  source_snapshot_sha256: string;
  approved_fact_ids: string[];
  approved_facts_sha256: string;
  review_state: 'PENDING' | 'APPROVED' | 'REJECTED';
  reviewed_at: string | null;
  created_at: string;
  profile_current?: boolean;
  source_support?: 'SUPPORTED' | 'UNSUPPORTED';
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
  COMPANY_CONTEXT_SUMMARY_INVALID:
    'The summarizer returned an invalid typed company summary. Existing approved generated context remains visible and unchanged.',
  COMPANY_CONTEXT_SUMMARY_UNSUPPORTED:
    'The summary used wording that is not in the source page, so it was not accepted. Existing approved generated context remains visible and unchanged.',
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

function errorMessage(reason: unknown): string {
  const code = isRecord(reason) && typeof reason.code === 'string'
    ? reason.code : '';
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
  const [error, setError] = useState('');
  const [acknowledged, setAcknowledged] = useState<Record<string, boolean>>({});
  const sequence = useRef(0);
  const refreshRequest = useRef<{key: string; id: string} | null>(null);
  const sourceUrl = safeSourceUrl(source.career_url);
  const basePath = generatedBasePath(profileId, source.id);

  useEffect(() => {
    const expected = ++sequence.current;
    setProfileVersion('');
    setRevisions([]);
    setLoading(true);
    setRefreshing(false);
    setReviewing('');
    setError('');
    setAcknowledged({});
    refreshRequest.current = null;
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
    if (busy || loading || refreshing || reviewing) return;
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
    if (busy || loading || refreshing || reviewing || !sourceUrl) return;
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
    if (busy || loading || refreshing || reviewing) return;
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

  return <section className="generated-company-context"
    aria-label={`Generated company context for ${source.company_name}`}>
    <h4>Generated company context</h4>
    <p className="muted">
      Generated proposals are source-grounded and stored separately from user-provided
      context. They stay unapproved until you explicitly review them. Failed refreshes
      leave existing approved revisions visible and unchanged. Refreshing runs only when
      you choose it.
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
      <div className="toolbar">
        <button type="button"
          disabled={busy || loading || refreshing || reviewing !== '' || !sourceUrl}
          onClick={() => void refreshContext()}>
          {refreshing ? 'Refreshing generated context…' : 'Refresh generated context'}
        </button>
        <button type="button"
          disabled={busy || loading || refreshing || reviewing !== ''}
          onClick={() => void reloadContext()}>
          Reload generated context
        </button>
      </div>
      {error && <p role="alert">{error}</p>}
      {revisions.length === 0
        ? <p className="muted">No generated company context revisions for this profile and source.</p>
        : <ol>{revisions.map(revision => {
          const summary = summaryContent(revision.content);
          const label = revision.review_state === 'APPROVED'
            ? 'APPROVED' : revision.review_state === 'REJECTED'
              ? 'REJECTED' : 'PENDING REVIEW';
          return <li key={revision.id} data-generated-revision={revision.revision}>
            <p><strong>Generated revision {revision.revision}</strong>
              {' · '}<span className="tag">{label}</span></p>
            {summary ? <div>
              <p><strong>{summary.company_name}</strong> · {summary.industry}</p>
              <p>{summary.summary}</p>
              {summary.key_signals.length > 0 && <p><strong>Key signals:</strong> {summary.key_signals.join('; ')}</p>}
            </div> : <p>{revision.content}</p>}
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
              <pre>{revision.source_snapshot.text_excerpt}</pre>
            </details>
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
            {revision.review_state === 'APPROVED'
              && revision.source_support !== 'UNSUPPORTED' && <p role="status">
              Reviewed and approved. {revision.reviewed_at
                ? `Reviewed ${formatTimestamp(revision.reviewed_at)}.` : ''}
              Approval is recorded for this generated revision only and does not change the
              cover-letter approval fence for user-provided context.
            </p>}
            {revision.review_state === 'REJECTED' && <p role="status">
              Rejected; retained in history but not approved.
            </p>}
            {revision.review_state === 'PENDING' && <div>
              <label>
                <input type="checkbox" checked={!!acknowledged[revision.id]}
                  disabled={busy || reviewing !== ''}
                  onChange={event => setAcknowledged(current => ({
                    ...current, [revision.id]: event.target.checked,
                  }))}/>
                I reviewed this GENERATED context and its source evidence.
              </label>
              <button type="button"
                disabled={busy || reviewing !== '' || !acknowledged[revision.id]
                  || revision.identity_status !== 'VERIFIED'
                  || revision.source_support === 'UNSUPPORTED'}
                onClick={() => void reviewRevision(revision, true)}>
                Approve generated context
              </button>
              <button type="button"
                disabled={busy || reviewing !== ''}
                onClick={() => void reviewRevision(revision, false)}>
                Reject proposal
              </button>
            </div>}
          </li>;
        })}</ol>}
    </>}
  </section>;
}
