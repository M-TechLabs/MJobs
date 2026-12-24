import React, { useEffect, useState } from 'react';
import { api } from './api';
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

export type ContactProposal = {
  id: string;
  profile_id: string;
  request_id: string;
  expires_at: string;
  reviewed_at: string | null;
  dismissed_at?: string | null;
  crm_contact_id: string | null;
  disposition: string;
  review_reasons: string[];
  attributed_name: string | null;
  role_excerpt: string | null;
  source_reference: string | null;
  observed_at: string | null;
  scope: {
    profile_id: string;
    company_id: string;
    company_purpose: string;
    job_id: string;
    job_role: string;
  };
};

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

function renderDispositionChip(disposition: string, dismissed: boolean) {
  if (dismissed) {
    return <StatusChip variant="attribute">Dismissed</StatusChip>;
  }
  if (disposition === 'AWAITING_USER_REVIEW') {
    return <StatusChip variant="stale" icon="clock">Awaiting review</StatusChip>;
  }
  if (disposition === 'SAVED' || disposition === 'APPROVED' || disposition === 'USER_REVIEWED') {
    return <StatusChip variant="current" icon="check">{disposition.replaceAll('_', ' ').toLowerCase()}</StatusChip>;
  }
  return <StatusChip variant="attribute">{disposition.replaceAll('_', ' ').toLowerCase()}</StatusChip>;
}

export function ContactProposals({profileId}: {profileId: string}) {
  const [proposals, setProposals] = useState<readonly ContactProposal[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [loading, setLoading] = useState(Boolean(profileId));
  const [saving, setSaving] = useState(false);
  const [dialogOpen, setDialogOpen] = useState(false);
  const [companyId, setCompanyId] = useState('');
  const [companyPurpose, setCompanyPurpose] = useState('');
  const [jobId, setJobId] = useState('');
  const [jobRole, setJobRole] = useState('');
  const [name, setName] = useState('');
  const [roleExcerpt, setRoleExcerpt] = useState('');
  const [sourceReference, setSourceReference] = useState('');
  const [observedAt, setObservedAt] = useState('');
  const [message, setMessage] = useState('');
  const [loadError, setLoadError] = useState('');
  const [saveError, setSaveError] = useState('');
  const [reviewError, setReviewError] = useState('');

  async function reload(isCurrent: () => boolean = () => true) {
    if (!profileId) return;
    setLoading(true);
    setLoadError('');
    try {
      const result = await api<{profile_id: string; proposals: readonly ContactProposal[]}>(
        `/profiles/${encodeURIComponent(profileId)}/contact-proposals`);
      if (result.profile_id !== profileId) throw new Error('The proposal readback did not match this profile.');
      if (isCurrent()) {
        setProposals(result.proposals);
        setLoaded(true);
      }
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
    setReviewError('');
    setMessage('');
    setDialogOpen(false);
    if (profileId) {
      void reload(isCurrent).catch(() => undefined);
    } else {
      setLoading(false);
    }
    return () => { active = false; };
  }, [profileId]);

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

  async function submitEvidence(event: React.FormEvent) {
    event.preventDefault();
    setSaving(true);
    setSaveError('');
    setReviewError('');
    setMessage('');
    try {
      const evidence = [{
        profile_id: profileId,
        company_id: companyId,
        company_purpose: companyPurpose,
        job_id: jobId,
        job_role: jobRole,
        source_reference: sourceReference || null,
        observed_at: observedAt ? new Date(observedAt).toISOString() : null,
        attributed_name: name || null,
        role_excerpt: roleExcerpt || null,
      }];
      await api(`/profiles/${encodeURIComponent(profileId)}/contact-proposals`, {
        method: 'POST',
        body: JSON.stringify({
          company_id: companyId,
          company_purpose: companyPurpose,
          job_id: jobId,
          job_role: jobRole,
          evidence,
          request_id: crypto.randomUUID(),
        }),
      });
    } catch (reason) {
      setSaveError(reason instanceof Error ? reason.message : 'The evidence proposal could not be saved.');
      setSaving(false);
      return;
    }
    resetForm();
    setSaveError('');
    setDialogOpen(false);
    try {
      await reload();
      setMessage('Evidence proposals saved. No contact or outreach action was performed.');
    } catch {
      setMessage('');
    } finally {
      setSaving(false);
    }
  }

  async function dismiss(proposal: ContactProposal) {
    setSaving(true);
    setReviewError('');
    setMessage('');
    try {
      await api(`/profiles/${encodeURIComponent(profileId)}/contact-proposals/${encodeURIComponent(proposal.id)}/dismiss`, {
        method: 'POST',
        body: JSON.stringify({user_reviewed: true, dismissed_at: new Date().toISOString()}),
      });
    } catch (reason) {
      setReviewError(reason instanceof Error ? reason.message : 'The proposal could not be dismissed.');
      setSaving(false);
      return;
    }
    try {
      await reload();
      setMessage('Proposal dismissed. Its evidence is retained and no outreach was performed.');
    } catch {
      setMessage('');
    } finally {
      setSaving(false);
    }
  }

  async function review(proposal: ContactProposal) {
    setSaving(true);
    setReviewError('');
    setMessage('');
    try {
      await api(`/profiles/${encodeURIComponent(profileId)}/contact-proposals/${encodeURIComponent(proposal.id)}/review`, {
        method: 'POST',
        body: JSON.stringify({
          user_reviewed: true,
          reviewed_at: new Date().toISOString(),
          request_id: crypto.randomUUID(),
        }),
      });
    } catch (reason) {
      setReviewError(reason instanceof Error ? reason.message : 'The proposal could not be reviewed.');
      setSaving(false);
      return;
    }
    try {
      await reload();
      setMessage('User-reviewed candidate saved to the CRM without outreach.');
    } catch {
      setMessage('');
    } finally {
      setSaving(false);
    }
  }

  const canAddProposal = Boolean(profileId) && !loading && !saving && !loadError;

  return (
    <section className="contact-proposals-section" aria-label="Recruiter and hiring-manager proposals">
      <LedgerSection
        title="Evidence-bound contact proposals"
        description="Only explicit user evidence is accepted. Missing or conflicting evidence requires review; saving never sends outreach."
        action={
          <Button type="button" variant="secondary" disabled={!canAddProposal} onClick={openDialog}>
            <Icon name="plus" size={16}/>
            <span>Add evidence proposal</span>
          </Button>
        }
      >
        {!dialogOpen && !loadError && reviewError && (
          <ErrorState
            title="Proposal could not be updated"
            problem={reviewError}
            recovery="Check local service availability and try the action again."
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
        {!dialogOpen && !loadError && message && (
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
        ) : loaded && proposals.length === 0 ? (
          <EmptyState
            title="No evidence proposals yet"
            reason="Add explicit user evidence for a recruiter or hiring manager before saving a CRM candidate."
            action={
              <Button type="button" variant="secondary" disabled={!canAddProposal} onClick={openDialog}>
                <Icon name="plus" size={16}/>
                <span>Add evidence proposal</span>
              </Button>
            }
          />
        ) : (
          <RecordTable label="Evidence-bound contact proposals">
            <div className="proposal-table">
              <RecordHeader columns={['Attributed contact', 'Role evidence', 'Disposition', 'Action']}/>
              {proposals.map(proposal => (
                <RecordRow key={proposal.id}>
                  <RecordCell className="proposal-cell-primary">
                    <div className="proposal-cell-stack">
                      <strong>{proposal.attributed_name || 'Name unavailable'}</strong>
                      {proposal.source_reference && (
                        isSafeReferenceUrl(proposal.source_reference)
                          ? <a href={proposal.source_reference} rel="noreferrer">{proposal.source_reference}</a>
                          : <span>Invalid source reference</span>
                      )}
                      {proposal.observed_at && (
                        <time dateTime={proposal.observed_at}>{formatObservedTime(proposal.observed_at)}</time>
                      )}
                    </div>
                  </RecordCell>
                  <RecordCell className="proposal-cell-evidence">
                    <div className="proposal-cell-stack">
                      <span>{proposal.role_excerpt || 'Role evidence unavailable'}</span>
                      {proposal.review_reasons?.length > 0 && (
                        <span>Review reasons: {proposal.review_reasons.join(', ')}</span>
                      )}
                    </div>
                  </RecordCell>
                  <RecordCell className="proposal-cell-disposition">
                    {renderDispositionChip(proposal.disposition, Boolean(proposal.dismissed_at))}
                  </RecordCell>
                  <RecordCell className="proposal-cell-action">
                    {proposal.dismissed_at ? (
                      <span className="contacts-muted-inline">Dismissed</span>
                    ) : proposal.disposition === 'USER_REVIEWED' ? (
                      <span className="contacts-muted-inline">Reviewed</span>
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
              <input value={companyId} onChange={event => setCompanyId(event.target.value)} required disabled={saving}/>
            </Field>
            <Field id="proposal-company-purpose" label="Company purpose">
              <input value={companyPurpose} onChange={event => setCompanyPurpose(event.target.value)} required disabled={saving}/>
            </Field>
            <Field id="proposal-job-id" label="Job ID">
              <input value={jobId} onChange={event => setJobId(event.target.value)} required disabled={saving}/>
            </Field>
            <Field id="proposal-job-role" label="Job role">
              <input value={jobRole} onChange={event => setJobRole(event.target.value)} required disabled={saving}/>
            </Field>
            <Field id="proposal-attributed-name" label="Attributed name">
              <input value={name} onChange={event => setName(event.target.value)} disabled={saving}/>
            </Field>
            <Field id="proposal-role-evidence" label="Role evidence">
              <input value={roleExcerpt} onChange={event => setRoleExcerpt(event.target.value)} disabled={saving}/>
            </Field>
            <Field id="proposal-source-url" label="Source URL">
              <input type="url" value={sourceReference} onChange={event => setSourceReference(event.target.value)} disabled={saving}/>
            </Field>
            <Field id="proposal-observed-at" label="Observed time">
              <input type="datetime-local" value={observedAt} onChange={event => setObservedAt(event.target.value)} disabled={saving}/>
            </Field>
          </div>
          <p className="contacts-dialog-note">
            Evidence proposals are stored locally for manual review. Saving never drafts or sends outreach.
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
    </section>
  );
}
