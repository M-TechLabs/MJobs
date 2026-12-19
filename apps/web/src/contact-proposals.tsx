import React, { useEffect, useState } from 'react';
import { api } from './api';

export type ContactProposal = {
  id: string;
  profile_id: string;
  request_id: string;
  expires_at: string;
  reviewed_at: string | null;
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

export function ContactProposals({profileId}: {profileId: string}) {
  const [proposals, setProposals] = useState<readonly ContactProposal[]>([]);
  const [companyId, setCompanyId] = useState('');
  const [companyPurpose, setCompanyPurpose] = useState('');
  const [jobId, setJobId] = useState('');
  const [jobRole, setJobRole] = useState('');
  const [name, setName] = useState('');
  const [roleExcerpt, setRoleExcerpt] = useState('');
  const [sourceReference, setSourceReference] = useState('');
  const [observedAt, setObservedAt] = useState('');
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');

  async function reload() {
    if (!profileId) return;
    const result = await api<{profile_id: string; proposals: readonly ContactProposal[]}>(
      `/profiles/${encodeURIComponent(profileId)}/contact-proposals`);
    if (result.profile_id !== profileId) throw new Error('The proposal readback did not match this profile.');
    setProposals(result.proposals);
  }

  useEffect(() => {
    setProposals([]);
    setError('');
    if (profileId) void reload().catch(reason => setError(reason instanceof Error ? reason.message : 'Proposals could not be loaded.'));
  }, [profileId]);

  async function submitEvidence(event: React.FormEvent) {
    event.preventDefault();
    setError('');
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
      await reload();
      setMessage('Evidence proposals saved. No contact or outreach action was performed.');
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'The evidence proposal could not be saved.');
    }
  }

  async function review(proposal: ContactProposal) {
    setError('');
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
      await reload();
      setMessage('User-reviewed candidate saved to the CRM without outreach.');
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'The proposal could not be reviewed.');
    }
  }

  return <section className="panel" aria-label="Recruiter and hiring-manager proposals">
    <h2>Evidence-bound contact proposals</h2>
    <p className="muted">Only explicit user evidence is accepted. Missing or conflicting evidence requires review; saving never sends outreach.</p>
    {error && <p className="error-text" role="alert">{error}</p>}
    {message && <p role="status">{message}</p>}
    <form onSubmit={submitEvidence}>
      <label>Company ID<input value={companyId} onChange={event => setCompanyId(event.target.value)} required /></label>
      <label>Company purpose<input value={companyPurpose} onChange={event => setCompanyPurpose(event.target.value)} required /></label>
      <label>Job ID<input value={jobId} onChange={event => setJobId(event.target.value)} required /></label>
      <label>Job role<input value={jobRole} onChange={event => setJobRole(event.target.value)} required /></label>
      <label>Attributed name<input value={name} onChange={event => setName(event.target.value)} /></label>
      <label>Role evidence<input value={roleExcerpt} onChange={event => setRoleExcerpt(event.target.value)} /></label>
      <label>Source URL<input type="url" value={sourceReference} onChange={event => setSourceReference(event.target.value)} /></label>
      <label>Observed time<input type="datetime-local" value={observedAt} onChange={event => setObservedAt(event.target.value)} /></label>
      <button type="submit">Add evidence proposal</button>
    </form>
    {proposals.map(proposal => <article className="operation" key={proposal.id}>
      <strong>{proposal.attributed_name || 'Name unavailable'}</strong>
      <p>{proposal.role_excerpt || 'Role evidence unavailable'}</p>
      <p>Disposition: {proposal.disposition}</p>
      {proposal.source_reference && <p>Source: {proposal.source_reference}</p>}
      {proposal.observed_at && <p>Observed: {proposal.observed_at}</p>}
      {proposal.review_reasons?.length > 0 && <p>Review reasons: {proposal.review_reasons.join(', ')}</p>}
      {proposal.disposition === 'AWAITING_USER_REVIEW' &&
        <button type="button" onClick={() => void review(proposal)}>Review and save CRM candidate</button>}
    </article>)}
  </section>;
}
