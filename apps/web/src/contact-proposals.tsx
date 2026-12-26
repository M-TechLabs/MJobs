import React, { useEffect, useRef, useState } from 'react';
import {
  createContactProposalsClient,
  type ContactProposal,
  type ContactProposalEvidenceInput,
  type ContactProposalPublicSourceResult,
  type ContactProposalPublicSourcesResult,
  type ContactProposalsClient,
} from './contact-proposals-client';
import { Icon } from './icons';
import {
  Button,
  Dialog,
  EmptyState,
  ErrorState,
  Field,
  LedgerSection,
  RecordCell,
  RecordHeader,
  RecordRow,
  RecordTable,
  SkeletonRows,
  StatusChip,
} from './ui/components';
import './professional-contacts.css';

export type { ContactProposal } from './contact-proposals-client';

const MAX_PUBLIC_SOURCES = 5;

type PublicSourceRow = {
  key: string;
  source_id: string;
  source_type: 'EMPLOYER_TEAM_PAGE' | 'EMPLOYER_PUBLIC_PAGE';
  url: string;
  enabled: boolean;
};

let nextPublicSourceKey = 0;

function newPublicSourceRow(): PublicSourceRow {
  nextPublicSourceKey += 1;
  return {
    key: `public-source-row-${nextPublicSourceKey}`,
    source_id: '',
    source_type: 'EMPLOYER_TEAM_PAGE',
    url: '',
    enabled: false,
  };
}

function isSafeReferenceUrl(value: string): boolean {
  try {
    const parsed = new URL(value);
    return (parsed.protocol === 'https:' || parsed.protocol === 'http:')
      && !parsed.username && !parsed.password;
  } catch { return false; }
}

function formatObservedTime(value: string): string {
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return parsed.toLocaleString(undefined, {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  });
}

function sourceTypeLabel(value: string | undefined): string {
  if (value === 'EMPLOYER_TEAM_PAGE') return 'Employer team page';
  if (value === 'EMPLOYER_PUBLIC_PAGE') return 'Employer public page';
  return value ? value.replaceAll('_', ' ').toLowerCase() : 'Unknown source type';
}

function humanizeCode(value: string): string {
  return value.replaceAll('_', ' ').toLowerCase();
}

function describeReviewReason(reason: string): string {
  if (reason === 'FOREIGN_SCOPE') return 'Evidence scope does not match this company and job.';
  if (reason === 'MISSING_PROVENANCE') {
    return 'Missing provenance: a source URL and observation time are required before CRM handoff.';
  }
  if (reason === 'MISSING_ATTRIBUTED_NAME') return 'Attributed name is missing; no name was invented.';
  if (reason === 'MISSING_ROLE_EXCERPT') return 'Role evidence is missing.';
  if (reason === 'CONFLICTING_IDENTITIES') {
    return 'Conflicting identities: dismiss the competing proposal for this job before this one can be reviewed.';
  }
  return humanizeCode(reason);
}

function describeUncertaintyReason(reason: string): string {
  if (reason === 'ROLE_EVIDENCE_INDIRECT') return 'role evidence is indirect';
  if (reason === 'IDENTITY_MISSING') return 'attributed identity is missing';
  if (reason === 'ROLE_EVIDENCE_MISSING') return 'role evidence is missing';
  if (reason === 'IDENTITY_CONFLICT') return 'conflicting identities require review';
  if (reason === 'PROVENANCE_INCOMPLETE') return 'provenance is incomplete';
  if (reason === 'FOREIGN_SCOPE') return 'evidence scope does not match';
  if (reason.startsWith('IDENTITY_EXCERPT_')) return `identity excerpt ${humanizeCode(reason.slice('IDENTITY_EXCERPT_'.length))}`;
  if (reason.startsWith('ROLE_EXCERPT_')) return `role excerpt ${humanizeCode(reason.slice('ROLE_EXCERPT_'.length))}`;
  return humanizeCode(reason);
}

function describeSourceReason(reason: string | null): string {
  if (!reason) return '';
  if (reason === 'SOURCE_NOT_ENABLED') return 'Source was not enabled; no request was made.';
  if (reason === 'SOURCE_HOST_BLOCKED') return 'Host is blocked by policy; no request was made.';
  if (reason === 'SOURCE_TYPE_BLOCKED') return 'Source type is not allowed; no request was made.';
  if (reason === 'SOURCE_URL_NOT_HTTPS') return 'Only HTTPS public source URLs are allowed; no request was made.';
  if (reason === 'SOURCE_URL_INVALID') {
    return 'URL is invalid or contained credentials; nothing was fetched and the URL was not stored.';
  }
  if (reason === 'SOURCE_REDIRECT_BLOCKED') return 'A redirect left the approved host; it was not followed.';
  if (reason === 'PUBLIC_SOURCE_REQUEST_LIMIT') return 'The fetch limit for one request was reached; this source was not requested.';
  if (reason === 'NO_PUBLIC_PERSON_EVIDENCE') return 'No schema.org Person evidence was found on the page.';
  if (reason === 'ROBOTS_DENIED') return 'The site robots policy disallowed this read.';
  if (reason === 'ROBOTS_UNAVAILABLE') return 'The robots policy could not be confirmed, so the read was skipped.';
  if (reason === 'HTTP_STATUS_BLOCKED') return 'The site refused or rate-limited the request; it was not retried.';
  if (reason === 'SOURCE_CLIENT_UNSAFE') return 'The bounded client rejected the source as unsafe.';
  if (reason === 'PUBLIC_SOURCE_PAGE_TOO_LARGE') return 'The page exceeded the bounded size limit.';
  if (reason === 'PUBLIC_SOURCE_EVIDENCE_LIMIT' || reason === 'PUBLIC_SOURCE_OBSERVATION_LIMIT') {
    return 'The page exceeded the bounded evidence limit.';
  }
  return `${humanizeCode(reason)}.`;
}

function sourceStatusLabel(status: string): string {
  if (status === 'FETCHED') return 'Fetched';
  if (status === 'DISABLED') return 'Disabled';
  if (status === 'BLOCKED') return 'Blocked';
  if (status === 'FETCH_FAILED') return 'Fetch failed';
  if (status === 'REJECTED') return 'Rejected';
  if (status === 'REQUEST_LIMIT') return 'Request limit';
  return humanizeCode(status);
}

function sourceStatusVariant(status: string): 'current' | 'stale' | 'degraded' | 'attribute' {
  if (status === 'FETCHED') return 'current';
  if (status === 'DISABLED') return 'attribute';
  if (status === 'BLOCKED' || status === 'REJECTED') return 'degraded';
  return 'stale';
}

function uncertaintyVariant(level: string | undefined): 'current' | 'stale' | 'degraded' | 'attribute' {
  if (level === 'HIGH' || level === 'high') return 'degraded';
  if (level === 'MEDIUM' || level === 'medium') return 'stale';
  if (level === 'LOW' || level === 'low') return 'current';
  return 'attribute';
}

function renderDispositionChip(disposition: string, dismissed: boolean) {
  if (dismissed) {
    return <StatusChip variant="attribute">Dismissed</StatusChip>;
  }
  if (disposition === 'AWAITING_USER_REVIEW') {
    return <StatusChip variant="stale" icon="clock">Awaiting review</StatusChip>;
  }
  if (disposition === 'REVIEW_REQUIRED') {
    return <StatusChip variant="degraded" icon="warning">Review required</StatusChip>;
  }
  if (disposition === 'SAVED' || disposition === 'APPROVED' || disposition === 'USER_REVIEWED') {
    return <StatusChip variant="current" icon="check">{disposition.replaceAll('_', ' ').toLowerCase()}</StatusChip>;
  }
  return <StatusChip variant="attribute">{humanizeCode(disposition)}</StatusChip>;
}

function reviewErrorCopy(message: string): {title: string; recovery: string} {
  if (message.includes('CONTACT_PROPOSAL_CONFLICTING_IDENTITIES')) {
    return {
      title: 'Identity conflict blocks CRM review',
      recovery: 'Dismiss the competing proposal for this job, reload the remaining proposals, then retry the review.',
    };
  }
  if (message.includes('CONTACT_PROPOSAL_EXPIRED')) {
    return {
      title: 'Proposal expired',
      recovery: 'Dismiss the expired proposal so it no longer blocks other proposals for this job.',
    };
  }
  if (message.includes('already in the CRM and cannot be dismissed')) {
    return {
      title: 'Reviewed proposal cannot be dismissed',
      recovery: 'This candidate is already saved in the CRM; its evidence and handoff remain unchanged.',
    };
  }
  return {
    title: 'Proposal could not be updated',
    recovery: 'Check local service availability and try the action again.',
  };
}

function validateProposalList(
  profileId: string,
  result: {profile_id?: string; proposals?: readonly ContactProposal[]},
): readonly ContactProposal[] {
  if (!result || result.profile_id !== profileId || !Array.isArray(result.proposals)
      || result.proposals.some(proposal => proposal.profile_id !== profileId
        || !proposal.id || !proposal.scope || proposal.scope.profile_id !== profileId)) {
    throw new Error('The proposal readback did not match this profile.');
  }
  return result.proposals;
}

export function ContactProposals({profileId, client}: {profileId: string; client?: ContactProposalsClient}) {
  const clientRef = useRef<ContactProposalsClient | null>(null);
  if (!clientRef.current) clientRef.current = createContactProposalsClient();
  const proposalsClient = client ?? clientRef.current;

  const [proposals, setProposals] = useState<readonly ContactProposal[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [loading, setLoading] = useState(Boolean(profileId));
  const [saving, setSaving] = useState(false);
  const [dialogOpen, setDialogOpen] = useState(false);
  const [publicDialogOpen, setPublicDialogOpen] = useState(false);
  const [companyId, setCompanyId] = useState('');
  const [companyPurpose, setCompanyPurpose] = useState('');
  const [jobId, setJobId] = useState('');
  const [jobRole, setJobRole] = useState('');
  const [name, setName] = useState('');
  const [roleExcerpt, setRoleExcerpt] = useState('');
  const [sourceReference, setSourceReference] = useState('');
  const [observedAt, setObservedAt] = useState('');
  const [publicCompanyId, setPublicCompanyId] = useState('');
  const [publicCompanyPurpose, setPublicCompanyPurpose] = useState('');
  const [publicJobId, setPublicJobId] = useState('');
  const [publicJobRole, setPublicJobRole] = useState('');
  const [sourceRows, setSourceRows] = useState<readonly PublicSourceRow[]>(() => [newPublicSourceRow()]);
  const [sourceResults, setSourceResults] = useState<readonly ContactProposalPublicSourceResult[]>([]);
  const [message, setMessage] = useState('');
  const [loadError, setLoadError] = useState('');
  const [saveError, setSaveError] = useState('');
  const [publicError, setPublicError] = useState('');
  const [reviewError, setReviewError] = useState('');

  async function reload(isCurrent: () => boolean = () => true): Promise<readonly ContactProposal[]> {
    if (!profileId) return [];
    setLoading(true);
    setLoadError('');
    try {
      const result = await proposalsClient.list(profileId);
      const rows = validateProposalList(profileId, result);
      if (isCurrent()) {
        setProposals(rows);
        setLoaded(true);
      }
      return rows;
    } catch (reason) {
      if (isCurrent()) {
        setLoadError(reason instanceof Error ? reason.message : 'Proposals could not be loaded.');
      }
      throw reason;
    } finally {
      if (isCurrent()) {
        setLoading(false);
      }
    }
  }

  useEffect(() => {
    let active = true;
    const isCurrent = () => active;
    setProposals([]);
    setLoaded(false);
    setLoadError('');
    setSaveError('');
    setPublicError('');
    setReviewError('');
    setMessage('');
    setDialogOpen(false);
    setPublicDialogOpen(false);
    setSourceResults([]);
    setSourceRows([newPublicSourceRow()]);
    if (profileId) {
      void reload(isCurrent).catch(() => undefined);
    } else {
      setLoading(false);
    }
    return () => { active = false; };
  }, [profileId, proposalsClient]);

  function openDialog() {
    setSaveError('');
    setReviewError('');
    setMessage('');
    setDialogOpen(true);
  }

  function closeDialog() {
    if (saving) return;
    setSaveError('');
    setDialogOpen(false);
  }

  function resetForm() {
    setCompanyId('');
    setCompanyPurpose('');
    setJobId('');
    setJobRole('');
    setName('');
    setRoleExcerpt('');
    setSourceReference('');
    setObservedAt('');
  }

  function openPublicDialog() {
    setPublicError('');
    setReviewError('');
    setMessage('');
    setPublicCompanyId('');
    setPublicCompanyPurpose('');
    setPublicJobId('');
    setPublicJobRole('');
    setSourceRows([newPublicSourceRow()]);
    setPublicDialogOpen(true);
  }

  function closePublicDialog() {
    if (saving) return;
    setPublicError('');
    setPublicDialogOpen(false);
  }

  function updateSourceRow(key: string, change: Partial<PublicSourceRow>) {
    setSourceRows(previous => previous.map(row => row.key === key ? {...row, ...change} : row));
  }

  function addSourceRow() {
    setSourceRows(previous => previous.length >= MAX_PUBLIC_SOURCES
      ? previous
      : [...previous, newPublicSourceRow()]);
  }

  function removeSourceRow(key: string) {
    setSourceRows(previous => previous.length <= 1
      ? previous
      : previous.filter(row => row.key !== key));
  }

  function readScope(
    values: {companyId: string; companyPurpose: string; jobId: string; jobRole: string},
  ): {company_id: string; company_purpose: string; job_id: string; job_role: string} | null {
    const scope = {
      company_id: values.companyId.trim(),
      company_purpose: values.companyPurpose.trim(),
      job_id: values.jobId.trim(),
      job_role: values.jobRole.trim(),
    };
    return scope.company_id && scope.company_purpose && scope.job_id && scope.job_role ? scope : null;
  }

  async function submitEvidence(event: React.FormEvent) {
    event.preventDefault();
    setSaving(true);
    setSaveError('');
    setReviewError('');
    setMessage('');
    const scope = readScope({companyId, companyPurpose, jobId, jobRole});
    if (!scope) {
      setSaveError('Company ID, company purpose, job ID, and job role are required.');
      setSaving(false);
      return;
    }
    let observedIso: string | null = null;
    if (observedAt) {
      const parsed = new Date(observedAt);
      if (Number.isNaN(parsed.getTime())) {
        setSaveError('Enter a valid observation time.');
        setSaving(false);
        return;
      }
      observedIso = parsed.toISOString();
    }
    const evidence: readonly ContactProposalEvidenceInput[] = [{
      source_reference: sourceReference.trim() || null,
      observed_at: observedIso,
      attributed_name: name.trim() || null,
      role_excerpt: roleExcerpt.trim() || null,
    }];
    let result;
    try {
      result = await proposalsClient.createEvidence(profileId, scope, evidence);
    } catch (reason) {
      setSaveError(reason instanceof Error ? reason.message : 'The evidence proposal could not be saved.');
      setSaving(false);
      return;
    }
    if (!result || result.profile_id !== profileId || !Array.isArray(result.proposals)
        || result.proposals.length === 0
        || result.proposals.some(proposal => proposal.profile_id !== profileId || !proposal.request_id)) {
      setSaveError('The proposal response did not match this profile.');
      setSaving(false);
      return;
    }
    resetForm();
    setSaveError('');
    setDialogOpen(false);
    let readback: readonly ContactProposal[];
    try {
      readback = await reload();
    } catch {
      setMessage('');
      setSaving(false);
      return;
    }
    const requestId = result.proposals[0].request_id;
    const saved = readback.filter(proposal => proposal.request_id === requestId);
    if (saved.length < result.proposals.length
        || result.proposals.some(proposal => !saved.some(row => row.id === proposal.id))) {
      setReviewError('The saved evidence proposals were not confirmed by the durable readback.');
      setMessage('');
    } else {
      setReviewError('');
      setMessage('Evidence proposals saved for review. No contact or outreach action was performed.');
    }
    setSaving(false);
  }

  async function submitPublicSources(event: React.FormEvent) {
    event.preventDefault();
    setSaving(true);
    setPublicError('');
    setReviewError('');
    setMessage('');
    const scope = readScope({
      companyId: publicCompanyId,
      companyPurpose: publicCompanyPurpose,
      jobId: publicJobId,
      jobRole: publicJobRole,
    });
    if (!scope) {
      setPublicError('Company ID, company purpose, job ID, and job role are required.');
      setSaving(false);
      return;
    }
    if (sourceRows.length === 0 || sourceRows.length > MAX_PUBLIC_SOURCES) {
      setPublicError(`Add between 1 and ${MAX_PUBLIC_SOURCES} public sources.`);
      setSaving(false);
      return;
    }
    const sources = sourceRows.map(row => ({
      source_id: row.source_id.trim(),
      source_type: row.source_type,
      url: row.url.trim(),
      enabled: row.enabled,
    }));
    if (sources.some(source => !source.source_id || !source.url)) {
      setPublicError('Every public source needs a source ID and URL.');
      setSaving(false);
      return;
    }
    if (new Set(sources.map(source => source.source_id)).size !== sources.length
        || new Set(sources.map(source => source.url)).size !== sources.length) {
      setPublicError('Public source IDs and URLs must be unique within one request.');
      setSaving(false);
      return;
    }
    if (!sources.some(source => source.enabled)) {
      setPublicError('Enable at least one public source before fetching. Disabled sources are never requested.');
      setSaving(false);
      return;
    }
    let result: ContactProposalPublicSourcesResult;
    try {
      result = await proposalsClient.createPublicSources(profileId, scope, sources);
    } catch (reason) {
      setPublicError(reason instanceof Error ? reason.message : 'The public sources could not be proposed.');
      setSaving(false);
      return;
    }
    if (!result || result.profile_id !== profileId || result.outbound_action !== 'NONE'
        || !result.request_id || !Array.isArray(result.sources) || !Array.isArray(result.proposals)
        || result.proposals.some(proposal => proposal.profile_id !== profileId
          || proposal.request_id !== result.request_id)) {
      setPublicError('The public-source response did not match this profile.');
      setSaving(false);
      return;
    }
    setPublicDialogOpen(false);
    setPublicError('');
    setSourceResults(result.sources);
    let readback: readonly ContactProposal[];
    try {
      readback = await reload();
    } catch {
      setMessage('');
      setSaving(false);
      return;
    }
    const persisted = readback.filter(proposal => proposal.request_id === result.request_id);
    if (persisted.length < result.proposals.length
        || result.proposals.some(proposal => !persisted.some(row => row.id === proposal.id))) {
      setReviewError('The public-source proposals were not confirmed by the durable readback.');
      setMessage('');
    } else {
      setReviewError('');
      const fetched = result.sources.filter(source => source.status === 'FETCHED').length;
      const skipped = result.sources.length - fetched;
      setMessage(
        `Public-source proposals saved for review: ${result.proposals.length} proposal(s) from ${fetched} fetched source(s); ${skipped} source(s) were not fetched. No contact or outreach action was performed.`,
      );
    }
    setSaving(false);
  }

  async function dismiss(proposal: ContactProposal) {
    setSaving(true);
    setReviewError('');
    setMessage('');
    try {
      await proposalsClient.dismiss(profileId, proposal.id, new Date().toISOString());
    } catch (reason) {
      setReviewError(reason instanceof Error ? reason.message : 'The proposal could not be dismissed.');
      setSaving(false);
      return;
    }
    let readback: readonly ContactProposal[];
    try {
      readback = await reload();
    } catch {
      setMessage('');
      setSaving(false);
      return;
    }
    const persisted = readback.find(row => row.id === proposal.id);
    if (!persisted || persisted.profile_id !== profileId || !persisted.dismissed_at) {
      setReviewError('The dismissed proposal was not confirmed by the durable readback.');
      setMessage('');
    } else {
      setMessage(
        'Proposal dismissed. Its evidence is retained; any remaining non-conflicting proposal for this job may now be reviewed. No outreach was performed.',
      );
    }
    setSaving(false);
  }

  async function review(proposal: ContactProposal) {
    setSaving(true);
    setReviewError('');
    setMessage('');
    let response: ContactProposal | undefined;
    try {
      response = await proposalsClient.review(profileId, proposal.id, new Date().toISOString());
    } catch (reason) {
      setReviewError(reason instanceof Error ? reason.message : 'The proposal could not be reviewed.');
      setSaving(false);
      return;
    }
    let readback: readonly ContactProposal[];
    try {
      readback = await reload();
    } catch {
      setMessage('');
      setSaving(false);
      return;
    }
    const persisted = readback.find(row => row.id === proposal.id);
    if (!persisted || persisted.profile_id !== profileId || persisted.disposition !== 'USER_REVIEWED'
        || !persisted.crm_contact_id || (response && response.id && response.id !== persisted.id)) {
      setReviewError('The reviewed proposal was not confirmed by the durable CRM readback.');
      setMessage('');
      setSaving(false);
      return;
    }
    setMessage(
      `User-reviewed candidate saved to CRM contact ${persisted.crm_contact_id}. No outreach was performed.`,
    );
    setSaving(false);
  }

  const canAddProposal = Boolean(profileId) && !loading && !saving && !loadError;
  const canSubmitPublicSources = Boolean(profileId) && !saving && !loading && !loadError
    && sourceRows.length > 0 && sourceRows.length <= MAX_PUBLIC_SOURCES
    && sourceRows.every(row => row.source_id.trim() && row.url.trim())
    && sourceRows.some(row => row.enabled);
  const errorCopy = reviewError ? reviewErrorCopy(reviewError) : null;

  return (
    <section className="contact-proposals-section" aria-label="Recruiter and hiring-manager proposals">
      <LedgerSection
        title="Evidence-bound contact proposals"
        description="Only explicit user evidence or explicitly enabled employer public pages are accepted. Missing or conflicting evidence requires review; saving never sends outreach."
        action={
          <div className="contacts-header-actions">
            <Button type="button" variant="secondary" disabled={!canAddProposal} onClick={openPublicDialog}>
              <Icon name="search" size={16}/>
              <span>Propose from public sources</span>
            </Button>
            <Button type="button" variant="secondary" disabled={!canAddProposal} onClick={openDialog}>
              <Icon name="plus" size={16}/>
              <span>Add evidence proposal</span>
            </Button>
          </div>
        }
      >
        {!dialogOpen && !publicDialogOpen && !loadError && reviewError && errorCopy && (
          <ErrorState
            title={errorCopy.title}
            problem={reviewError}
            recovery={errorCopy.recovery}
            action={
              <Button
                type="button"
                variant="secondary"
                size="small"
                disabled={saving}
                onClick={() => setReviewError('')}
              >
                Dismiss
              </Button>
            }
          />
        )}
        {!dialogOpen && !publicDialogOpen && !loadError && message && (
          <div className="contacts-status-banner" role="status">
            <Icon name="check" size={16}/>
            <span>{message}</span>
          </div>
        )}

        {!profileId ? null : loadError ? (
          <ErrorState
            title="Proposals could not be loaded"
            problem={loadError}
            recovery="Check local service availability and retry."
            action={
              <Button
                type="button"
                variant="secondary"
                size="small"
                disabled={saving || loading}
                onClick={() => void reload().catch(() => undefined)}
              >
                Retry
              </Button>
            }
          />
        ) : loading ? (
          <SkeletonRows count={2}/>
        ) : loaded && proposals.length === 0 && sourceResults.length === 0 ? (
          <EmptyState
            title="No evidence proposals yet"
            reason="Add explicit user evidence for a recruiter or hiring manager, or propose from explicitly enabled public sources, before saving a CRM candidate."
            action={
              <Button type="button" variant="secondary" disabled={!canAddProposal} onClick={openDialog}>
                <Icon name="plus" size={16}/>
                <span>Add evidence proposal</span>
              </Button>
            }
          />
        ) : (
          <>
            {proposals.length > 0 && (
              <RecordTable label="Evidence-bound contact proposals">
                <div className="proposal-table">
                  <RecordHeader columns={['Attributed contact', 'Role evidence', 'Disposition', 'Action']}/>
                  {proposals.map(proposal => (
                    <RecordRow key={proposal.id}>
                      <RecordCell className="proposal-cell-primary">
                        <div className="proposal-cell-stack">
                          <strong>{proposal.attributed_name || 'Name unavailable'}</strong>
                          {proposal.source_reference ? (
                            isSafeReferenceUrl(proposal.source_reference)
                              ? <a href={proposal.source_reference} rel="noreferrer">{proposal.source_reference}</a>
                              : <span>Invalid source reference</span>
                          ) : (
                            <span>Missing source URL</span>
                          )}
                          {proposal.observed_at ? (
                            <time dateTime={proposal.observed_at}>{formatObservedTime(proposal.observed_at)}</time>
                          ) : (
                            <span>Missing observation time</span>
                          )}
                          {proposal.origin?.kind === 'PUBLIC_SOURCE' ? (
                            <span>
                              Public source: {proposal.origin.source_id || 'unknown'}
                              {' · '}
                              {sourceTypeLabel(proposal.origin.source_type)}
                            </span>
                          ) : (
                            <span>User-provided evidence</span>
                          )}
                          <span>
                            Scope: company {proposal.scope.company_id} · job {proposal.scope.job_id}
                          </span>
                        </div>
                      </RecordCell>
                      <RecordCell className="proposal-cell-evidence">
                        <div className="proposal-cell-stack">
                          <span>{proposal.role_excerpt || 'Role evidence unavailable'}</span>
                          {proposal.uncertainty && (
                            <span className="proposal-uncertainty">
                              <StatusChip variant={uncertaintyVariant(proposal.uncertainty.level)}>
                                Uncertainty: {proposal.uncertainty.level}
                              </StatusChip>
                              {proposal.uncertainty.reasons.length > 0 && (
                                <span>
                                  {' '}
                                  {proposal.uncertainty.reasons.map(describeUncertaintyReason).join('; ')}
                                </span>
                              )}
                            </span>
                          )}
                          {proposal.review_reasons?.length > 0 && (
                            <div className="proposal-review-reasons">
                              <span>Why review is required:</span>
                              <ul>
                                {proposal.review_reasons.map(reason => (
                                  <li key={reason}>{describeReviewReason(reason)}</li>
                                ))}
                              </ul>
                            </div>
                          )}
                        </div>
                      </RecordCell>
                      <RecordCell className="proposal-cell-disposition">
                        {renderDispositionChip(proposal.disposition, Boolean(proposal.dismissed_at))}
                      </RecordCell>
                      <RecordCell className="proposal-cell-action">
                        {proposal.dismissed_at ? (
                          <div className="proposal-cell-stack">
                            <strong>Dismissed</strong>
                            <time dateTime={proposal.dismissed_at}>Dismissed {formatObservedTime(proposal.dismissed_at)}</time>
                            <span>Evidence retained; no outreach was performed.</span>
                          </div>
                        ) : proposal.disposition === 'USER_REVIEWED' ? (
                          <div className="proposal-cell-stack proposal-crm-handoff">
                            <strong>Reviewed</strong>
                            {proposal.crm_contact_id && (
                              <span>
                                CRM contact <code>{proposal.crm_contact_id}</code>
                              </span>
                            )}
                            {proposal.reviewed_at && (
                              <time dateTime={proposal.reviewed_at}>
                                Reviewed {formatObservedTime(proposal.reviewed_at)}
                              </time>
                            )}
                            <span>No outreach was performed.</span>
                          </div>
                        ) : (
                          <div className="proposal-cell-stack">
                            {proposal.disposition === 'AWAITING_USER_REVIEW' && (
                              <Button
                                type="button"
                                variant="secondary"
                                size="small"
                                disabled={saving}
                                onClick={() => void review(proposal)}
                              >
                                Review and save CRM candidate
                              </Button>
                            )}
                            <Button
                              type="button"
                              variant="secondary"
                              size="small"
                              disabled={saving}
                              onClick={() => void dismiss(proposal)}
                            >
                              Dismiss proposal
                            </Button>
                          </div>
                        )}
                      </RecordCell>
                    </RecordRow>
                  ))}
                </div>
              </RecordTable>
            )}
            {sourceResults.length > 0 && (
              <details
                className="contact-disclosure proposal-source-results-disclosure"
                data-contact-disclosure="public-source-results"
              >
                <summary className="contact-disclosure-summary">
                  <span>Public source results</span>
                  <span className="contact-disclosure-meta">
                    <span className="contact-subsection-count">{sourceResults.length}</span>
                    <Icon name="chevron" size={16} className="contact-disclosure-chevron" />
                  </span>
                </summary>
                <div className="contact-disclosure-body">
                  <section className="proposal-source-results" aria-label="Public source results">
                    <p className="contacts-dialog-note">
                      Disabled, blocked, and failed sources were never retried and no outbound action was taken.
                    </p>
                    <ul>
                      {sourceResults.map(source => (
                        <li key={source.source_id}>
                          <div className="proposal-source-result-main">
                            <strong>{source.source_id}</strong>
                            <span>{sourceTypeLabel(source.source_type)}</span>
                          </div>
                          <StatusChip variant={sourceStatusVariant(source.status)}>
                            {sourceStatusLabel(source.status)}
                          </StatusChip>
                          <div className="proposal-source-result-detail">
                            {source.url && isSafeReferenceUrl(source.url)
                              ? <a href={source.url} rel="noreferrer">{source.url}</a>
                              : <span>{source.url ? 'Source URL was not stored for safety.' : 'Source URL was not stored.'}</span>}
                            {source.status === 'FETCHED' && (
                              <span>{source.observations} observation(s)</span>
                            )}
                            {source.reason && (
                              <span>{describeSourceReason(source.reason)} ({source.reason})</span>
                            )}
                          </div>
                        </li>
                      ))}
                    </ul>
                  </section>
                </div>
              </details>
            )}
          </>
        )}
      </LedgerSection>

      <Dialog open={dialogOpen} title="Add evidence proposal" onClose={closeDialog}>
        <form className="contacts-dialog-form" onSubmit={event => void submitEvidence(event)}>
          {dialogOpen && saveError && (
            <ErrorState
              title="Proposal could not be saved"
              problem={saveError}
              recovery="Check the required scope fields and try again."
            />
          )}
          <div className="contacts-dialog-grid">
            <Field id="proposal-company-id" label="Company ID">
              <input value={companyId} maxLength={128} onChange={event => setCompanyId(event.target.value)} required disabled={saving}/>
            </Field>
            <Field id="proposal-company-purpose" label="Company purpose">
              <input value={companyPurpose} maxLength={200} onChange={event => setCompanyPurpose(event.target.value)} required disabled={saving}/>
            </Field>
            <Field id="proposal-job-id" label="Job ID">
              <input value={jobId} maxLength={128} onChange={event => setJobId(event.target.value)} required disabled={saving}/>
            </Field>
            <Field id="proposal-job-role" label="Job role">
              <input value={jobRole} maxLength={200} onChange={event => setJobRole(event.target.value)} required disabled={saving}/>
            </Field>
            <Field id="proposal-attributed-name" label="Attributed name">
              <input value={name} maxLength={200} onChange={event => setName(event.target.value)} disabled={saving}/>
            </Field>
            <Field id="proposal-role-evidence" label="Role evidence">
              <input value={roleExcerpt} maxLength={200} onChange={event => setRoleExcerpt(event.target.value)} disabled={saving}/>
            </Field>
            <Field id="proposal-source-url" label="Source URL" hint="Required with the observation time for CRM handoff.">
              <input type="url" value={sourceReference} maxLength={2000} onChange={event => setSourceReference(event.target.value)} disabled={saving}/>
            </Field>
            <Field id="proposal-observed-at" label="Observed time" hint="Missing provenance requires review and cannot enter the CRM.">
              <input type="datetime-local" value={observedAt} onChange={event => setObservedAt(event.target.value)} disabled={saving}/>
            </Field>
          </div>
          <p className="contacts-dialog-note">
            Evidence proposals are stored locally for manual review. Omitting the source URL or observation time saves a proposal that requires review and cannot be handed to the CRM. Saving never drafts or sends outreach, and no name or contact detail is invented.
          </p>
          <div className="contacts-dialog-actions">
            <Button type="submit" variant="primary" loading={saving} disabled={saving}>
              {saving ? 'Saving…' : 'Add evidence proposal'}
            </Button>
            <Button type="button" variant="secondary" disabled={saving} onClick={closeDialog}>
              Cancel
            </Button>
          </div>
        </form>
      </Dialog>

      <Dialog open={publicDialogOpen} title="Propose from public sources" onClose={closePublicDialog}>
        <form className="contacts-dialog-form" onSubmit={event => void submitPublicSources(event)}>
          {publicDialogOpen && publicError && (
            <ErrorState
              title="Public sources could not be proposed"
              problem={publicError}
              recovery="Check the scope, source IDs, URLs, and enabled source selection, then try again."
            />
          )}
          <div className="contacts-dialog-grid">
            <Field id="proposal-public-company-id" label="Company ID">
              <input value={publicCompanyId} maxLength={128} onChange={event => setPublicCompanyId(event.target.value)} required disabled={saving}/>
            </Field>
            <Field id="proposal-public-company-purpose" label="Company purpose">
              <input value={publicCompanyPurpose} maxLength={200} onChange={event => setPublicCompanyPurpose(event.target.value)} required disabled={saving}/>
            </Field>
            <Field id="proposal-public-job-id" label="Job ID">
              <input value={publicJobId} maxLength={128} onChange={event => setPublicJobId(event.target.value)} required disabled={saving}/>
            </Field>
            <Field id="proposal-public-job-role" label="Job role">
              <input value={publicJobRole} maxLength={200} onChange={event => setPublicJobRole(event.target.value)} required disabled={saving}/>
            </Field>
          </div>
          <fieldset className="proposal-sources-fieldset">
            <legend>Explicitly enabled public sources ({sourceRows.length}/{MAX_PUBLIC_SOURCES})</legend>
            <p className="contacts-dialog-note">
              Each source is disabled until you check Enable this source. Disabled, blocked, and non-employer sources are never requested. Up to five sources, with at most three bounded fetches per request.
            </p>
            {sourceRows.map((row, index) => (
              <div className="proposal-source-row" key={row.key} role="group" aria-label={`Public source ${index + 1}`}>
                <Field id={`public-source-id-${row.key}`} label="Source ID">
                  <input value={row.source_id} maxLength={128} onChange={event => updateSourceRow(row.key, {source_id: event.target.value})} disabled={saving}/>
                </Field>
                <Field id={`public-source-type-${row.key}`} label="Source type">
                  <select value={row.source_type} onChange={event => updateSourceRow(row.key, {source_type: event.target.value as PublicSourceRow['source_type']})} disabled={saving}>
                    <option value="EMPLOYER_TEAM_PAGE">Employer team page</option>
                    <option value="EMPLOYER_PUBLIC_PAGE">Employer public page</option>
                  </select>
                </Field>
                <Field id={`public-source-url-${row.key}`} label="Source URL">
                  <input type="url" value={row.url} maxLength={2000} placeholder="https://" onChange={event => updateSourceRow(row.key, {url: event.target.value})} disabled={saving}/>
                </Field>
                <label className="proposal-source-enabled">
                  <input
                    type="checkbox"
                    checked={row.enabled}
                    disabled={saving}
                    onChange={event => updateSourceRow(row.key, {enabled: event.target.checked})}
                  />
                  <span>Enable this source</span>
                </label>
                {sourceRows.length > 1 && (
                  <Button type="button" variant="quiet" size="small" disabled={saving} onClick={() => removeSourceRow(row.key)}>
                    Remove source
                  </Button>
                )}
              </div>
            ))}
            <Button
              type="button"
              variant="secondary"
              size="small"
              disabled={saving || sourceRows.length >= MAX_PUBLIC_SOURCES}
              onClick={addSourceRow}
            >
              Add another source
            </Button>
          </fieldset>
          <p className="contacts-dialog-note">
            Proposing reads only explicitly enabled employer public pages through the bounded policy. It records the source URL, observation time, role evidence, and uncertainty. It never invents contact details, sends messages, or writes to the CRM before your review.
          </p>
          <div className="contacts-dialog-actions">
            <Button type="submit" variant="primary" loading={saving} disabled={saving || !canSubmitPublicSources}>
              {saving ? 'Checking sources…' : 'Propose from enabled sources'}
            </Button>
            <Button type="button" variant="secondary" disabled={saving} onClick={closePublicDialog}>
              Cancel
            </Button>
          </div>
        </form>
      </Dialog>
    </section>
  );
}
