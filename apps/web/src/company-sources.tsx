import React, { useEffect, useRef, useState } from 'react';
import { api } from './api';
import { discoveryActivity, type DiscoveryOriginLabel } from './company-activity';
import { SourceLinkEvidence, type LinkVerification } from './source-link-evidence';
import { CompanySourceMonitoring, type Monitoring } from './company-source-monitoring';
import { SourceQuality, type SourceQualityValue } from './source-quality';
import { CompanySourceVerify } from './company-source-verify';
import { GeneratedCompanyContextPanel } from './company-generated-context';
import { CompanyIntelligenceWorkspace } from './company-intelligence-workspace';
import { CompanyAdvisorReport } from './company-advisor-report';
import {
  Button,
  EmptyState,
  ErrorState,
  LedgerSection,
  SafetyCallout,
  SkeletonRows,
  StatusChip,
} from './ui/components';
import './company-sources.css';

export type CompanySourceView = {
  id: string;
  company_id: string;
  profile_id?: string | null;
  profile_company_associated?: boolean;
  company_name: string;
  official_domain: string | null;
  career_url: string | null;
  provider: string;
  ats_provider?: string | null;
  tenant: string;
  collection_strategy: string;
  capabilities?: {
    strategy: string; capabilities: string[];
    discovery: boolean; job_detail: boolean; salary: boolean; remote_metadata: boolean;
    application_redirect: boolean; direct_application: boolean; application_status: boolean;
  };
  confidence: number | null;
  priority: string;
  enabled: boolean;
  origin: string;
  discovered_automatically: boolean;
  status: string;
  jobs_found: number;
  relevant_jobs: number;
  applications: number;
  last_checked: string | null;
  last_success?: string | null;
  next_check: string | null;
  source_version?: string;
  monitoring_supported?: boolean;
  monitoring?: (Monitoring & {
    duration_ms?: number | null;
    new_postings?: number | null;
    duplicates?: number | null;
  }) | null;
  collector?: {status: 'ACTIVE' | 'PAUSED' | 'REVIEW_REQUIRED' | 'NO_SCHEDULED_SEARCH'; poll_interval: number;
    identity_basis?: 'USER_CONFIRMED_DOMAIN' | 'VERIFIED_DOMAIN'} | null;
  quality?: SourceQualityValue & {link_verification?: LinkVerification | null};
  provenance: {
    domain_method?: string | null;
    domain_candidates_ambiguous?: boolean;
    tenant_evidence: string[];
    events: CompanySourceEvidenceEvent[];
    source_linked_history_available: boolean;
  };
  company_contexts?: CompanyContext[];
};
export type CompanySourceEvidenceEvent = {
  id: string;
  action: string;
  timestamp: string;
  details: Record<string, unknown> & {
    discovered_from?: {origin_label: DiscoveryOriginLabel; job_id: string};
  };
};
type CompanyContext = {
  id: string; version: number; content: string; content_origin: 'USER_PROVIDED';
  content_status: 'UNVERIFIED';
  source_url: string; identity_status: 'VERIFIED' | 'UNVERIFIED';
  content_sha256: string; user_reviewed: boolean; user_approved: boolean;
};
type CompanyNote = {id: string; text: string; sequence: number; timestamp: string};
type CompanyTracking = {notes: CompanyNote[]; history: {type: 'note'; id: string; text: string; sequence: number; timestamp: string}[]};
export type SourceControl = 'pin' | 'enabled' | 'watch';
type Props = {
  rows: CompanySourceView[];
  busy: boolean;
  loading?: boolean;
  profileSelected: boolean;
  selectedProfileId?: string | null;
  totalCount?: number | null;
  pageNumber?: number;
  hasMore?: boolean;
  pageError?: string;
  canRetryPage?: boolean;
  retryPageLabel?: string;
  onPreviousPage?: () => void;
  onNextPage?: () => void;
  onRetryPage?: () => void;
  onSet: (row: CompanySourceView, control: SourceControl, value: boolean) => Promise<void>;
  onMonitor?: (row: CompanySourceView, interval: number) => Promise<void>;
  onRun?: (row: CompanySourceView) => Promise<void>;
  onRediscover?: (row: CompanySourceView, requestId: string) => Promise<boolean>;
};

const sourceCapabilityLabels = {
  discovery: 'Job discovery', job_detail: 'Job details', salary: 'Salary extraction',
  remote_metadata: 'Remote-work metadata', application_redirect: 'Application links',
  direct_application: 'Direct application', application_status: 'Application status updates',
} as const;

const editableMonitoringStatuses = new Set(['IDLE', 'HEALTHY', 'FAILED', 'BLOCKED', 'REDISCOVERY_REQUIRED']);

function sourceStatusChip(row: CompanySourceView): {
  variant: 'current' | 'stale' | 'degraded' | 'attribute';
  icon?: 'check' | 'clock' | 'warning';
  label: string;
} {
  if (!row.enabled) return { variant: 'attribute', label: 'Disabled' };
  const normalized = (row.status || '').toUpperCase();
  if (normalized.includes('FAIL') || normalized.includes('BLOCK') || normalized.includes('ERROR')) {
    return { variant: 'degraded', icon: 'warning', label: 'Needs attention' };
  }
  if (normalized.includes('REVIEW') || normalized.includes('REDISCOVERY') || normalized.includes('DEGRADED')) {
    return { variant: 'stale', icon: 'clock', label: 'Review required' };
  }
  if (normalized === 'ACTIVE' || normalized === 'HEALTHY' || normalized === 'ENABLED') {
    return { variant: 'current', icon: 'check', label: 'Active' };
  }
  return { variant: 'attribute', label: row.status ? row.status.replaceAll('_', ' ').toLowerCase().replace(/^./, ch => ch.toUpperCase()) : 'Unknown' };
}

function focusMonitoringInterval(sourceId: string) {
  const field = document.getElementById(`company-source-monitoring-interval-${sourceId}`);
  if (!field || field.tagName !== 'INPUT' || (field as HTMLInputElement).disabled) return;
  let ancestor: HTMLElement | null = field.parentElement;
  while (ancestor) {
    if (ancestor.tagName === 'DETAILS' && !(ancestor as HTMLDetailsElement).open) {
      (ancestor as HTMLDetailsElement).open = true;
    }
    ancestor = ancestor.parentElement;
  }
  field.scrollIntoView?.({block: 'center'});
  field.focus();
}

function SourceCapabilities({row}: {row: CompanySourceView}) {
  const declaration = row.capabilities;
  const labels = (supported: boolean) => Object.entries(sourceCapabilityLabels)
    .filter(([key]) => declaration?.[key as keyof typeof sourceCapabilityLabels] === supported)
    .map(([, label]) => label).join(', ') || 'None declared';
  return <section aria-label={`Source capabilities for ${row.company_name}`}>
    <h4>Source capabilities</h4>
    {row.provider === 'mock-ats' && row.collection_strategy === 'FIXTURE' && <p>Local fixture source.</p>}
    {declaration ? <>
      <p>Collection method: {declaration.strategy}</p>
      <p>Supported: {labels(true)}</p>
      <p>Unsupported: {labels(false)}</p>
    </> : <p>Capabilities have not been declared for this source.</p>}
  </section>;
}

function safeLink(value: string | null): string | null {
  if (!value) return null;
  try {
    const parsed = new URL(value);
    if (!['http:', 'https:'].includes(parsed.protocol) || parsed.username || parsed.password) return null;
    return parsed.href;
  } catch { return null; }
}
function timestamp(value: string | null): string {
  if (!value) return 'Not yet';
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? 'Unknown' : parsed.toLocaleString();
}

function CompanyNotes({row}: {row: CompanySourceView}) {
  const [notes, setNotes] = useState<CompanyNote[]>([]);
  const [draft, setDraft] = useState('');
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const requestId = useRef<string | null>(null);
  const path = `/profiles/${encodeURIComponent(row.profile_id || '')}/companies/${encodeURIComponent(row.company_id)}/tracking`;

  useEffect(() => {
    let current = true;
    setNotes([]);
    setDraft('');
    setError('');
    setLoading(true);
    requestId.current = null;
    void api<CompanyTracking>(path).then(value => {
      if (current) setNotes(value.notes);
    }).catch(reason => {
      if (current) setError(reason instanceof Error ? reason.message : 'Company notes could not be loaded.');
    }).finally(() => { if (current) setLoading(false); });
    return () => { current = false; };
  }, [path]);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    const text = draft.trim();
    if (!row.profile_id || !text || text.length > 4000 || saving) return;
    requestId.current ||= crypto.randomUUID();
    setSaving(true);
    setError('');
    try {
      const value = await api<CompanyTracking>(path + '/notes', {method: 'POST', body: JSON.stringify({
        text, request_id: requestId.current,
      })});
      setNotes(value.notes);
      setDraft('');
      requestId.current = null;
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Company note could not be saved.');
    } finally { setSaving(false); }
  }

  return <section className="company-notes" aria-label={`Notes for ${row.company_name}`}>
    <h4>Company notes</h4>
    {loading ? <p role="status">Loading company notes…</p> : notes.length === 0
      ? <p className="muted">No notes saved for this profile and company.</p>
      : <ol>{notes.map(note => <li key={note.id}><p>{note.text}</p>
          <small>Note {note.sequence} · {timestamp(note.timestamp)}</small></li>)}</ol>}
    <form onSubmit={event => void submit(event)}>
      <label>Add a private note<textarea aria-label={`Add a note for ${row.company_name}`} maxLength={4000}
        value={draft} onChange={event => setDraft(event.target.value)} disabled={saving || loading}/></label>
      <Button type="submit" variant="secondary" size="small" disabled={saving || loading || !draft.trim()}>Save note</Button>
    </form>
    {error && <p className="error-text" role="alert">{error}</p>}
  </section>;
}

function CompanyContextPanel({row}: {row: CompanySourceView}) {
  const [contexts, setContexts] = useState<CompanyContext[]>(row.company_contexts || []);
  const [text, setText] = useState('');
  const [sourceUrl, setSourceUrl] = useState('');
  const [acknowledged, setAcknowledged] = useState<Record<string, boolean>>({});
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const requestId = useRef<string | null>(null);
  const restoreRequestIds = useRef(new Map<string, string>());

  useEffect(() => { setContexts(row.company_contexts || []); }, [row.company_contexts]);

  async function save(event: React.FormEvent) {
    event.preventDefault();
    if (saving || !text.trim() || !sourceUrl.trim()) return;
    requestId.current ||= crypto.randomUUID();
    setSaving(true); setError('');
    try {
      const value = await api<CompanyContext>(`/company-sources/${encodeURIComponent(row.id)}/contexts`, {
        method: 'POST', body: JSON.stringify({text: text.trim(), source_url: sourceUrl.trim(), request_id: requestId.current}),
      });
      setContexts(current => [value, ...current.filter(item => item.id !== value.id)]);
      setText(''); setSourceUrl(''); requestId.current = null;
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Company context could not be saved.');
    } finally { setSaving(false); }
  }

  async function review(context: CompanyContext, approved: boolean) {
    setSaving(true); setError('');
    try {
      const value = await api<CompanyContext>(
        `/company-sources/${encodeURIComponent(row.id)}/contexts/${encodeURIComponent(context.id)}/review`,
        {method: 'POST', body: JSON.stringify({approved, content_sha256: context.content_sha256})});
      setContexts(current => current.map(item => item.id === value.id ? value : item));
      setAcknowledged(current => ({...current, [context.id]: false}));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Company context review could not be saved.');
    } finally { setSaving(false); }
  }

  async function restore(context: CompanyContext) {
    if (saving) return;
    let restoreRequestId = restoreRequestIds.current.get(context.id);
    if (!restoreRequestId) {
      restoreRequestId = crypto.randomUUID();
      restoreRequestIds.current.set(context.id, restoreRequestId);
    }
    setSaving(true); setError('');
    try {
      const value = await api<CompanyContext>(`/company-sources/${encodeURIComponent(row.id)}/contexts`, {
        method: 'POST', body: JSON.stringify({
          text: context.content, source_url: context.source_url, request_id: restoreRequestId,
        }),
      });
      setContexts(current => [value, ...current.filter(item => item.id !== value.id)]
        .sort((left, right) => right.version - left.version));
      restoreRequestIds.current.delete(context.id);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Company context could not be restored.');
    } finally { setSaving(false); }
  }

  const latestVersion = Math.max(0, ...contexts.map(context => context.version));

  return <section className="company-context" aria-label={`Company context for ${row.company_name}`}>
    <h4>Company context</h4>
    <p className="muted">Context is user-provided and unverified until its source identity is verified and you review and approve it.</p>
    <p className="muted">Restore creates a new version from a saved snapshot; it does not erase history and must be reviewed again.</p>
    {contexts.length === 0 ? <p className="muted">No company context saved.</p> :
      <ol>{contexts.map(context => <li key={context.id}>
        <p>{context.content}</p>
        <p><small>{context.content_origin} · CONTENT {context.content_status} · SOURCE IDENTITY {context.identity_status} · Version {context.version} · Source: {context.source_url}</small></p>
        {context.version < latestVersion && <Button type="button" variant="secondary" size="small" disabled={saving}
          onClick={() => void restore(context)}>Restore version {context.version} as new version</Button>}
        {context.identity_status !== 'VERIFIED' && <p role="status">Unverified source identity; this context will not be used in letters.</p>}
        {context.user_approved
          ? <p role="status">Reviewed and approved for job-specific letters.</p>
          : <>
            <label className="company-source-checkbox-label"><input type="checkbox" checked={!!acknowledged[context.id]}
              onChange={event => setAcknowledged(current => ({...current, [context.id]: event.target.checked}))}
              disabled={saving || context.identity_status !== 'VERIFIED'}/>
              <span>I reviewed this USER_PROVIDED context and approve its use in job-specific letters.</span>
            </label>
            <div className="company-context-actions">
              <Button type="button" variant="secondary" size="small" disabled={saving || context.identity_status !== 'VERIFIED' || !acknowledged[context.id]}
                onClick={() => void review(context, true)}>Approve context</Button>
            </div>
          </>}
      </li>)}</ol>}
    <form onSubmit={event => void save(event)}>
      <label>Context text from the source<textarea aria-label={`Company context for ${row.company_name}`}
        maxLength={4000} value={text} onChange={event => setText(event.target.value)} disabled={saving}/></label>
      <label>Source URL<input aria-label={`Company context source URL for ${row.company_name}`} type="url"
        maxLength={2000} value={sourceUrl} onChange={event => setSourceUrl(event.target.value)} disabled={saving}/></label>
      <Button type="submit" variant="secondary" size="small" disabled={saving || !text.trim() || !sourceUrl.trim()}>Save user-provided context</Button>
    </form>
    {error && <p className="error-text" role="alert">{error}</p>}
  </section>;
}

export function CompanySources({
  rows, busy, loading = false, profileSelected, selectedProfileId,
  totalCount = null, pageNumber = 1, hasMore = false, pageError = '',
  canRetryPage = false, retryPageLabel, onPreviousPage, onNextPage, onRetryPage,
  onSet, onMonitor, onRun, onRediscover,
}: Props) {
  const rediscoveryRequests = useRef(new Map<string, string>());
  const [openWorkspaces, setOpenWorkspaces] = useState<Record<string, boolean>>({});
  const controlsDisabled = busy || loading;
  const enrolledCount = typeof totalCount === 'number' ? totalCount : rows.length;
  const sourceStatusCounts = rows.reduce((counts, row) => {
    const chip = sourceStatusChip(row);
    if (chip.variant === 'degraded') counts.attention += 1;
    else if (chip.variant === 'stale') counts.review += 1;
    return counts;
  }, { attention: 0, review: 0 });
  return <section className="company-sources" aria-labelledby="company-sources-heading">
    <header className="company-sources-header">
      <div>
        <h2 id="company-sources-heading">Companies / Sources</h2>
        <p>Inspect learned employer sources and control your saved source preferences.</p>
      </div>
      <div className="company-sources-header-status">
        {sourceStatusCounts.attention > 0 && <StatusChip variant="degraded" icon="warning">
          {sourceStatusCounts.attention} need attention
        </StatusChip>}
        {sourceStatusCounts.review > 0 && <StatusChip variant="stale" icon="clock">
          {sourceStatusCounts.review} need review
        </StatusChip>}
        <StatusChip variant="attribute">{enrolledCount} enrolled</StatusChip>
      </div>
    </header>
    <p className="company-sources-scope-note">
      Jobs Found counts distinct jobs with postings linked to this exact source.
      Relevant Jobs counts match records for the selected profile's current version, not confirmed eligibility.
      {!profileSelected && ' Select a profile to see its match counts.'}
    </p>
    <SafetyCallout>
      Reviewed public feeds can be monitored below. Automatic checks require an enabled search profile covering all sources.
      Other source types and actions marked unavailable remain unsupported. External application submission remains OFF.
    </SafetyCallout>
    <LedgerSection
      title="Enrolled company sources"
      description="Rule-based monitoring preferences and provenance records for learned employer sources."
    >
      {loading && rows.length === 0 && <SkeletonRows count={3} />}
      {!loading && rows.length === 0 && (pageNumber > 1
        ? <EmptyState
            title="No company sources on this page"
            reason="No company sources on this page. Return to the previous page to inspect enrolled sources."
          />
        : <EmptyState
            title="No company sources enrolled"
            reason="No company sources enrolled. Configured public boards below remain separate from learned employer sources."
          />)}
      {rows.length > 0 && <div className="company-sources-list">
        {rows.map(row => {
          const pinned = row.priority === 'USER_PINNED';
          const watched = row.origin === 'USER_WATCHED';
          const preference = [pinned ? 'Pinned' : 'Not pinned', row.enabled ? 'Enabled' : 'Disabled',
            watched ? 'Watched' : 'Not watched'].join(' · ');
          const careerLink = safeLink(row.career_url);
          const activity = discoveryActivity(row.provenance.events);
          const confidence = row.confidence !== null && Number.isFinite(row.confidence)
            ? `${Math.round(row.confidence * 100)}%` : 'Unknown';
          const canEditMonitoring = !!row.monitoring_supported && !!onMonitor && !!onRun
            && row.enabled && !!row.monitoring && editableMonitoringStatuses.has(row.monitoring.status) && !controlsDisabled;
          const canRediscover = !!onRediscover && profileSelected && row.profile_company_associated === true
            && row.monitoring_supported === true && row.enabled && !!row.source_version && !!row.monitoring
            && row.monitoring.enabled === true && !!row.monitoring.revision
            && !!row.monitoring.authorization && ['VERIFIED_DOMAIN', 'USER_REVIEWED'].includes(row.monitoring.authorization)
            && row.monitoring.operation_active !== true && row.monitoring.rediscovery_active !== true && !controlsDisabled;
          const chip = sourceStatusChip(row);
          const monitoringOpenByDefault = Boolean(
            row.collector
            || row.monitoring?.rediscovery_active
            || (row.monitoring?.failure_count ?? 0) > 0,
          );
          return <article className="company-source-card" key={`${row.profile_id || ''}:${row.company_id}:${row.id}`} data-source-id={row.id} aria-label={`${row.company_name} source`}>
            <div className="company-source-row-head">
              <div className="company-source-identity">
                <div className="company-source-title-row">
                  <h3>{row.company_name}</h3>
                  <StatusChip variant={chip.variant} icon={chip.icon}>{chip.label}</StatusChip>
                  {pinned && <StatusChip variant="attribute">Pinned</StatusChip>}
                </div>
                <p className="company-source-subtitle">
                  {row.official_domain || 'Domain not verified'}
                  {' · '}{row.provider} / {row.tenant}
                  {careerLink && <> · <a href={careerLink} target="_blank" rel="noreferrer">{row.career_url}</a></>}
                </p>
              </div>
              <div className="company-source-head-actions">
                <Button type="button" variant="secondary" size="small" disabled={controlsDisabled}
                  aria-pressed={pinned}
                  aria-label={`${pinned ? 'Unpin' : 'Pin'} ${row.company_name} source`}
                  onClick={() => void onSet(row, 'pin', !pinned)}>{pinned ? 'Unpin' : 'Pin'}</Button>
                <Button type="button" variant="secondary" size="small" disabled={controlsDisabled}
                  aria-pressed={row.enabled}
                  aria-label={`${row.enabled ? 'Disable' : 'Enable'} ${row.company_name} source`}
                  onClick={() => void onSet(row, 'enabled', !row.enabled)}>{row.enabled ? 'Disable' : 'Enable'}</Button>
                <Button type="button" variant="secondary" size="small"
                  disabled={controlsDisabled || (!row.discovered_automatically && watched)}
                  aria-pressed={watched}
                  aria-label={`${watched ? 'Unwatch' : 'Watch'} ${row.company_name} source`}
                  onClick={() => void onSet(row, 'watch', !watched)}>{watched ? 'Unwatch' : 'Watch'}</Button>
              </div>
            </div>
            <dl className="company-source-summary" aria-label={`Source summary for ${row.company_name}`}>
              <div><dt>Jobs Found</dt><dd className="num">{row.jobs_found}</dd></div>
              <div><dt>Relevant Jobs</dt><dd className="num">{profileSelected ? row.relevant_jobs : 0}</dd></div>
              <div><dt>Applications</dt><dd className="num">{row.applications}</dd></div>
              <div><dt>Last Checked</dt><dd className="num">{timestamp(row.last_checked)}</dd></div>
              <div><dt>Next Check</dt><dd className="num">{row.next_check ? timestamp(row.next_check)
                : row.collector?.status === 'ACTIVE' ? 'Scheduled by saved searches' : 'Not scheduled'}</dd></div>
            </dl>
            <details className="company-disclosure company-source-facts-disclosure">
              <summary>Source details and fields</summary>
              <div className="company-disclosure-body">
                <dl className="company-source-facts">
                  <div><dt>Company</dt><dd>{row.company_name}</dd></div>
                  <div><dt>Domain</dt><dd>{row.official_domain || 'Not verified'}</dd></div>
                  <div><dt>Career Site</dt><dd>{careerLink
                    ? <a href={careerLink} target="_blank" rel="noreferrer">{row.career_url}</a> : 'Unavailable'}</dd></div>
                  <div><dt>ATS</dt><dd>{row.provider} / {row.tenant}</dd></div>
                  <div><dt>Source Type</dt><dd>{row.collection_strategy} &#183; {row.origin}</dd></div>
                  <div><dt>Confidence</dt><dd className="num">{confidence}</dd></div>
                  <div><dt>Source Priority</dt><dd>{row.priority}</dd></div>
                  <div><dt>Status</dt><dd>{row.status}{!row.enabled && row.status !== 'DISABLED' ? ' \u00b7 DISABLED' : ''}</dd></div>
                  <div><dt>Jobs Found</dt><dd className="num">{row.jobs_found}</dd></div>
                  <div><dt>Relevant Jobs</dt><dd className="num">{profileSelected ? row.relevant_jobs : 0}</dd></div>
                  <div><dt>Applications</dt><dd className="num">{row.applications}</dd></div>
                  <div><dt>User Preference</dt><dd>{preference}</dd></div>
                  <div><dt>Last Checked</dt><dd className="num">{timestamp(row.last_checked)}</dd></div>
                  <div><dt>Next Check</dt><dd className="num">{row.next_check ? timestamp(row.next_check)
                    : row.collector?.status === 'ACTIVE' ? 'Scheduled by saved searches' : 'Not scheduled'}</dd></div>
                </dl>
              </div>
            </details>
            {!row.discovered_automatically && <p className="company-source-manual-note">Manually added sources remain watched. Disable the source to turn off its saved enabled preference.</p>}
            <div className="company-disclosure-group">
              {(row.collector || (onMonitor && onRun)) && (
                <details className="company-disclosure" open={monitoringOpenByDefault || undefined}>
                  <summary>Monitoring and automatic collection</summary>
                  <div className="company-disclosure-body">
                    {row.collector && <section aria-label={`Automatic collection for ${row.company_name}`}>
                      <h4>Automatic collection</h4>
                      {row.collector.identity_basis === 'USER_CONFIRMED_DOMAIN' &&
                        <p>User-confirmed employer identity. Not independently verified.</p>}
                      <p>{{ACTIVE:'Active', PAUSED:'Paused', REVIEW_REQUIRED:'Employer verification needs review',
                        NO_SCHEDULED_SEARCH:'No enabled saved search schedules this source'}[row.collector.status]}</p>
                      <p className="num">Minimum collection interval: {row.collector.poll_interval} seconds. Saved searches control recurring discovery.</p>
                    </section>}
                    {!row.collector && onMonitor && onRun && <CompanySourceMonitoring sourceId={row.id} sourceVersion={row.source_version || ''}
                      sourceEnabled={row.enabled} supported={!!row.monitoring_supported} monitoring={row.monitoring || null}
                      busy={controlsDisabled} profileSelected={profileSelected} onMonitor={interval=>onMonitor(row,interval)} onRun={()=>onRun(row)}/>}
                  </div>
                </details>
              )}
              <details className="company-disclosure">
                <summary>Capabilities, link observations, and quality</summary>
                <div className="company-disclosure-body">
                  <SourceCapabilities row={row} />
                  <SourceLinkEvidence evidence={row.quality?.link_verification} />
                  <SourceQuality quality={row.quality} />
                </div>
              </details>
              {profileSelected && selectedProfileId
                && row.profile_id === selectedProfileId
                && row.profile_company_associated === true && (
                <details
                  className="company-disclosure"
                  onToggle={event => {
                    const isOpen = (event.currentTarget as HTMLDetailsElement).open;
                    const workspaceKey = `${selectedProfileId}:${row.company_id}:${row.id}`;
                    setOpenWorkspaces(current => current[workspaceKey] === isOpen
                      ? current : { ...current, [workspaceKey]: isOpen });
                  }}
                >
                  <summary>Company intelligence workspace</summary>
                  <div className="company-disclosure-body">
                    <CompanyIntelligenceWorkspace
                      key={`${selectedProfileId}:${row.company_id}:workspace`}
                      profileId={selectedProfileId}
                      companyId={row.company_id}
                      companyName={row.company_name}
                      active={!!openWorkspaces[`${selectedProfileId}:${row.company_id}:${row.id}`]}
                      busy={controlsDisabled}
                    />
                  </div>
                </details>
              )}
              <details className="company-disclosure">
                <summary>Company context and generated proposals</summary>
                <div className="company-disclosure-body">
                  <CompanyContextPanel key={`${row.id}:company-context`} row={row} />
                  {profileSelected && selectedProfileId
                    && row.profile_id === selectedProfileId
                    && row.profile_company_associated === true
                    && <GeneratedCompanyContextPanel
                      key={`${selectedProfileId}:${row.id}:generated-context`}
                      profileId={selectedProfileId}
                      source={{
                        id: row.id, company_name: row.company_name,
                        career_url: row.career_url, enabled: row.enabled,
                      }}
                      busy={controlsDisabled}
                    />}
                </div>
              </details>
              <details className="company-disclosure">
                <summary>Recent discovery and company notes</summary>
                <div className="company-disclosure-body">
                  <section className="company-source-history" aria-label={`Recent discovery for ${row.company_name}`}>
                    <h4>Recent discovery</h4>
                    {activity.length === 0 ? <p className="muted">No source-linked activity recorded.</p> :
                      <ol className="company-source-activity">{activity.map(event => <li key={event.id}>
                        <p>{event.message}</p>
                        <small>{event.timestamp ? <time dateTime={event.timestamp}>{timestamp(event.timestamp)}</time> : 'Time not recorded'}</small>
                      </li>)}</ol>}
                  </section>
                  {row.profile_id && row.profile_company_associated !== false
                    ? <CompanyNotes key={`${row.profile_id}:${row.company_id}`} row={row} />
                    : row.profile_id && <p className="muted">Company notes are available after this company is associated with the selected profile.</p>}
                </div>
              </details>
              <details className="company-source-evidence">
                <summary>View Evidence</summary>
                {!row.provenance.source_linked_history_available && <p className="muted">No source-linked discovery history is available for this record. Historical evidence has not been inferred.</p>}
                <pre>{JSON.stringify(row.provenance, null, 2)}</pre>
              </details>
            </div>
            <div className="company-source-controls" aria-label="Company source actions">
              {(row.monitoring_supported && onRun ? ['Rediscover', 'Verify', 'Edit'] : ['Run Now', 'Rediscover', 'Verify', 'Edit']).map(label =>
                label === 'Edit' && canEditMonitoring
                  ? <Button key={label} type="button" variant="secondary" size="small" onClick={() => focusMonitoringInterval(row.id)}>Edit</Button>
                  : label === 'Rediscover' && canRediscover
                    ? <Button key={label} type="button" variant="secondary" size="small" disabled={controlsDisabled} onClick={() => {
                        const key = `${row.profile_id}:${row.id}:${row.source_version}:${row.monitoring?.revision}`;
                        const requestId = rediscoveryRequests.current.get(key) || crypto.randomUUID();
                        rediscoveryRequests.current.set(key, requestId);
                        void onRediscover(row, requestId).then(accepted => {
                          if (accepted) rediscoveryRequests.current.delete(key);
                        });
                      }}>Rediscover</Button>
                    : label === 'Rediscover' && row.monitoring?.rediscovery_active === true
                      ? <StatusChip key={label} variant="stale" icon="clock">{row.monitoring.rediscovery_operation_state === 'RUNNING' ? 'Rediscovery running' : 'Rediscovery queued'}</StatusChip>
                  : label === 'Verify'
                    ? <CompanySourceVerify key={`${selectedProfileId || ''}:${row.id}:${row.source_version || ''}:${row.monitoring?.revision || 0}`}
                        source={row} selectedProfileId={selectedProfileId || null} busy={controlsDisabled} />
                    : <Button key={label} type="button" variant="secondary" size="small" disabled title="Not implemented for this company-source view">{label} &#8212; unavailable</Button>)}
            </div>
          </article>;
        })}
      </div>}
      {(pageNumber > 1 || hasMore || loading || pageError || (typeof totalCount === 'number' && totalCount > rows.length)) && (
        <div className="company-sources-pagination" role="region" aria-label="Company sources pagination">
          {pageError && (
            <ErrorState
              title="Could not load company sources page"
              problem={pageError}
              recovery="Check Local services and retry loading this page."
              action={canRetryPage && onRetryPage ? (
                <Button type="button" variant="secondary" size="small" disabled={controlsDisabled} onClick={onRetryPage}>
                  {retryPageLabel || 'Retry page'}
                </Button>
              ) : undefined}
            />
          )}
          <p className="company-sources-pagination-status" role="status" aria-live="polite">
            {loading && 'Loading company sources page… '}
            Page {pageNumber} · showing {rows.length}{typeof totalCount === 'number' ? ` of ${totalCount}` : ''} sources
          </p>
          <div className="company-sources-pagination-actions">
            {pageNumber > 1 && onPreviousPage && (
              <Button type="button" variant="secondary" size="small" disabled={controlsDisabled} onClick={onPreviousPage}>Previous</Button>
            )}
            {canRetryPage && onRetryPage && !pageError && (
              <Button type="button" variant="secondary" size="small" disabled={controlsDisabled} onClick={onRetryPage}>
                {retryPageLabel || 'Retry page'}
              </Button>
            )}
            {hasMore && onNextPage && (
              <Button type="button" variant="secondary" size="small" disabled={controlsDisabled} onClick={onNextPage}>
                {loading ? 'Loading…' : 'Next'}
              </Button>
            )}
          </div>
        </div>
      )}
    </LedgerSection>
    {profileSelected && selectedProfileId && <details className="company-disclosure company-advisor-disclosure">
      <summary>Company advisor report and date filters</summary>
      <div className="company-disclosure-body">
        <CompanyAdvisorReport
          key={`${selectedProfileId}:advisor-report`}
          profileId={selectedProfileId}
          busy={controlsDisabled}
        />
      </div>
    </details>}
  </section>;
}
