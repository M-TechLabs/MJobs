import React, { useState } from 'react';
import { formatMatchScore } from './match-category';

export type DiscoveryRequest = {
  id: string;
  revision: number;
  company_name: string;
  job_title: string | null;
  reasons: string[];
  highest_match_score: number | null;
  status: string;
  reason: string | null;
  selected_website: string | null;
  authorization: string | null;
  operation_id: string | null;
  last_seen_at: string;
};

export type IdentityConfirmationDraft = {
  requestId: string;
  revision: number;
  sourceWebsite: string;
  website: string;
  companyName: string;
  confirmed: boolean;
};

type Props = {
  rows: DiscoveryRequest[];
  busy: boolean;
  loading?: boolean;
  onReview: (row: DiscoveryRequest, website: string, confirmCompanyIdentity: boolean,
    confirmedCompanyName: string | undefined) => Promise<void>;
  onDismiss: (row: DiscoveryRequest) => Promise<void>;
};

export function identityConfirmationMatches(
  row: DiscoveryRequest, website: string, draft: IdentityConfirmationDraft | undefined,
): boolean {
  return !!draft && draft.requestId === row.id && draft.revision === row.revision
    && draft.sourceWebsite === (row.selected_website || '') && draft.website === website
    && draft.companyName === row.company_name && draft.confirmed;
}

function draftMatchesRequest(row: DiscoveryRequest, draft: IdentityConfirmationDraft | undefined): draft is IdentityConfirmationDraft {
  return !!draft && draft.requestId === row.id && draft.revision === row.revision
    && draft.sourceWebsite === (row.selected_website || '') && draft.companyName === row.company_name;
}

const statusLabels: Record<string, string> = {
  NEEDS_ORIGIN_REVIEW: 'Needs website review', QUEUED: 'Queued', RUNNING: 'In progress',
  COMPLETED: 'Completed', FAILED: 'Failed — review needed', BLOCKED: 'Blocked — review needed',
  CANCELLED: 'Cancelled', DISMISSED: 'Dismissed',
};
const reasonLabels: Record<string, string> = {
  PREVIOUSLY_UNSEEN_COMPANY: 'Company not seen before', HIGH_MATCH_JOB: 'Strong job match',
  USER_SAVED_COMPANY: 'Saved company', USER_PREFERRED_COMPANY: 'Preferred company',
  NEW_ATS_TENANT: 'New job feed', REPEATED_AGGREGATOR_APPEARANCE: 'Repeated public listing',
  KNOWN_SOURCE_BROKEN: 'Existing source needs repair',
};

function plainLabel(value: string): string {
  return value.split('_').filter(Boolean).map(word => word[0] + word.slice(1).toLowerCase()).join(' ') || 'Unspecified';
}
function reasonLabel(value: string): string { return reasonLabels[value] || plainLabel(value); }
function statusLabel(value: string): string { return statusLabels[value] || 'Status unavailable'; }
function reviewable(status: string): boolean { return status === 'NEEDS_ORIGIN_REVIEW' || ['FAILED', 'BLOCKED', 'CANCELLED'].includes(status); }
function terminal(status: string): boolean { return ['COMPLETED', 'DISMISSED'].includes(status); }
function highPriority(row: DiscoveryRequest): boolean { return row.reasons.includes('HIGH_MATCH_JOB'); }
export function discoveryRequestReadbackIsCurrent(
  requestedProfileId: string | null, selectedProfileId: string | null,
  requestSequence: number, currentSequence: number,
): boolean {
  return !!requestedProfileId && requestedProfileId === selectedProfileId
    && requestSequence === currentSequence;
}

export function CompanyDiscoveryRequests({rows, busy, loading=false, onReview, onDismiss}: Props) {
  const [drafts, setDrafts] = useState<Record<string, IdentityConfirmationDraft>>({});
  const orderedRows = [...rows].sort((first, second) =>
    Number(highPriority(second)) - Number(highPriority(first))
      || second.last_seen_at.localeCompare(first.last_seen_at)
      || first.id.localeCompare(second.id));
  return <section className="panel" aria-labelledby="company-discovery-requests-heading" aria-busy={loading}>
    <div className="toolbar"><div><h2 id="company-discovery-requests-heading">Company discovery requests</h2>
      <p>Review the latest 100 company requests raised while finding jobs. Failed or blocked attempts require an explicit review before retrying.</p></div>
      <span className="tag">{rows.length} request{rows.length === 1 ? '' : 's'}</span></div>
    {loading && <p role="status" aria-label="Company requests loading">Refreshing company requests. Review controls become available when the latest requests are loaded.</p>}
    {orderedRows.length === 0 && <p className="empty">No company discovery requests need attention.</p>}
    {orderedRows.map(row => {
      const canReview = reviewable(row.status);
      const canDismiss = row.status === 'NEEDS_ORIGIN_REVIEW';
      const draft = drafts[row.id];
      const currentDraft = draftMatchesRequest(row, draft) ? draft : undefined;
      const website = currentDraft?.website ?? row.selected_website ?? '';
      const confirmCompanyIdentity = identityConfirmationMatches(row, website, currentDraft);
      const matchScore = formatMatchScore(row.highest_match_score);
      const matchLabel = matchScore ?? (
        row.highest_match_score === null || row.highest_match_score === undefined
          ? 'Unscored — no match score recorded for this request.'
          : 'Unscored — recorded match score is invalid.'
      );
      return <article className="company-source-card" key={row.id} aria-label={`${row.company_name} discovery request`}>
        <div className="toolbar"><div><h3>{row.company_name}</h3>{row.job_title && <p>{row.job_title}</p>}</div><span className="tag">{statusLabel(row.status)}</span></div>
        {highPriority(row) && <p className="priority-review">High priority{row.status === 'NEEDS_ORIGIN_REVIEW' ? ' · website review required before discovery can run.' : ''}</p>}
        <p><strong>Why this was raised:</strong> {row.reasons.length ? row.reasons.map(reasonLabel).join('; ') : row.reason ? reasonLabel(row.reason) : 'No reason recorded'}</p>
        <p><strong>Highest observed match:</strong> {matchLabel}</p>
        {!row.selected_website && <p className="alert">A website must be reviewed before discovery can continue.</p>}
        {row.reason && <p className="muted">{reasonLabel(row.reason)}</p>}
        <p className="safety">{row.authorization === 'VERIFIED_DOMAIN' ? 'Automatic discovery uses stored employer-domain evidence. It does not submit applications.' : 'Reviewing a site does not verify employer ownership, merge identities or submit an application.'}</p>
        {canReview && <form onSubmit={event => { event.preventDefault(); void onReview(row, website, confirmCompanyIdentity,
          confirmCompanyIdentity ? row.company_name : undefined); }}><div className="two-col"><label>Website to review (HTTPS)<input type="url" required pattern="https://.*" value={website} disabled={busy} onChange={event => setDrafts(current => ({...current, [row.id]: {
          requestId: row.id, revision: row.revision, sourceWebsite: row.selected_website || '',
          website: event.target.value, companyName: row.company_name, confirmed: false,
        }}))} /></label>
          <div>
            <label className="consent"><input type="checkbox" checked={confirmCompanyIdentity} disabled={busy || !website.trim()} onChange={event => setDrafts(current => ({...current, [row.id]: {
              requestId: row.id, revision: row.revision, sourceWebsite: row.selected_website || '',
              website, companyName: row.company_name, confirmed: event.target.checked,
            }}))} />I confirm this website belongs to {row.company_name}</label>
            <p className="muted">This confirms the exact website above belongs to the exact company name shown, as a user-confirmed identity; it is not independent verification. Discovery can enroll a supported public job board for recurring collection; pause it in Sources. No application will be submitted.</p>
          </div>
          <div className="company-source-controls"><button type="submit" disabled={busy}>Review website and discover</button>
            {canDismiss && <button type="button" className="quiet" disabled={busy} onClick={() => void onDismiss(row)}>Dismiss request</button>}</div></div></form>}
        {!canReview && <p className="muted">{terminal(row.status) ? 'This request is complete and needs no further action.' : 'This request is already being processed.'}</p>}
      </article>;
    })}
  </section>;
}
