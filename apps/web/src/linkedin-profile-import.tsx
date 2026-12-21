import React, { useEffect, useId, useRef, useState } from 'react';
import { api } from './api';
import { Button, EmptyState, ErrorState, Field, StatusChip } from './ui/components';

type ImportRow = {
  id: string;
  profile_id: string;
  filename: string;
  size_bytes: number;
  sha256: string;
  created_at: string;
};
type Claim = {
  id: string;
  section: string;
  source_file: string;
  source_field: string;
  source_row: number;
  kind: string;
  original_text: string;
  reviewed_text: string | null;
  state: 'PENDING' | 'APPROVING' | 'APPROVED' | 'REJECTED';
  text_sha256: string;
  fact_id: string | null;
  decision_token?: string | null;
  expected_profile_version?: string | null;
};
type ImportDetail = ImportRow & { claims: Claim[] };

const profilePath = (profileId: string) => `/profiles/${encodeURIComponent(profileId)}/linkedin-exports`;

export function LinkedInProfileImport({ profileId, saved, busy = false }: {
  profileId: string;
  saved: boolean;
  busy?: boolean;
}) {
  const [file, setFile] = useState<File | null>(null);
  const [fileProfileId, setFileProfileId] = useState<string | null>(null);
  const [imports, setImports] = useState<ImportRow[]>([]);
  const [detail, setDetail] = useState<ImportDetail | null>(null);
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [retryVersions, setRetryVersions] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(false);
  const [working, setWorking] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const sequence = useRef(0);
  const input = useRef<HTMLInputElement>(null);
  const activeProfile = useRef(profileId);
  const fieldPrefix = useId();

  // Profile ownership changes at render time, before any old async callback can
  // publish data or reuse a selected file during the next effect pass.
  if (activeProfile.current !== profileId) {
    activeProfile.current = profileId;
    sequence.current += 1;
  }

  useEffect(() => {
    const request = ++sequence.current;
    setFile(null);
    setFileProfileId(null);
    if (input.current) input.current.value = '';
    setDetail(null);
    setDrafts({});
    setRetryVersions({});
    setError('');
    setNotice('');
    if (!saved) {
      setImports([]);
      setLoading(false);
      return () => { sequence.current += 1; };
    }
    setLoading(true);
    void api<{ profile_id: string; imports: ImportRow[] }>(profilePath(profileId))
      .then(result => {
        if (request !== sequence.current || activeProfile.current !== profileId) return;
        if (result.profile_id !== profileId) throw new Error('Import list belongs to a different profile.');
        setImports(result.imports || []);
      })
      .catch(failure => {
        if (request === sequence.current) setError(failure instanceof Error ? failure.message : String(failure));
      })
      .finally(() => { if (request === sequence.current) setLoading(false); });
    return () => { if (sequence.current === request) sequence.current += 1; };
  }, [profileId, saved]);

  async function reload() {
    const result = await api<{ profile_id: string; imports: ImportRow[] }>(profilePath(profileId));
    if (result.profile_id !== profileId || activeProfile.current !== profileId) {
      throw new Error('Import list belongs to a different profile.');
    }
    setImports(result.imports || []);
  }

  async function openImport(importId: string) {
    const request = ++sequence.current;
    setLoading(true);
    setDetail(null);
    setDrafts({});
    setRetryVersions({});
    setError('');
    try {
      const result = await api<ImportDetail>(`${profilePath(profileId)}/${encodeURIComponent(importId)}`);
      if (request !== sequence.current || activeProfile.current !== profileId) return;
      if (result.profile_id !== profileId || result.id !== importId) {
        throw new Error('Import review belongs to a different profile or source file.');
      }
      setDetail(result);
      setDrafts(Object.fromEntries(result.claims.map(claim => [claim.id, claim.reviewed_text ?? claim.original_text])));
    } catch (failure) {
      if (request === sequence.current) setError(failure instanceof Error ? failure.message : String(failure));
    } finally {
      if (request === sequence.current) setLoading(false);
    }
  }

  async function upload() {
    const selectedFile = fileProfileId === profileId ? file : null;
    if (!selectedFile || selectedFile.size < 1 || selectedFile.size > 10 * 1024 * 1024 || !selectedFile.name.toLowerCase().endsWith('.zip')) {
      setError('Choose a nonempty ZIP export no larger than 10 MiB.');
      return;
    }
    const request = ++sequence.current;
    setWorking(true);
    setError('');
    setNotice('');
    try {
      const uploaded = await api<{ import: ImportRow; claims: Claim[] }>(profilePath(profileId), {
        method: 'POST', body: selectedFile,
        headers: { 'Content-Type': 'application/zip', 'X-Filename': encodeURIComponent(selectedFile.name) },
      });
      if (request !== sequence.current || activeProfile.current !== profileId) return;
      const result = await api<ImportDetail>(`${profilePath(profileId)}/${encodeURIComponent(uploaded.import.id)}`);
      if (request !== sequence.current || activeProfile.current !== profileId) return;
      if (result.profile_id !== profileId || result.sha256 !== uploaded.import.sha256) {
        throw new Error('Saved import readback did not match this profile and file.');
      }
      setDetail(result);
      setDrafts(Object.fromEntries(result.claims.map(claim => [claim.id, claim.reviewed_text ?? claim.original_text])));
      setFile(null);
      setFileProfileId(null);
      if (input.current) input.current.value = '';
      await reload();
      if (request !== sequence.current || activeProfile.current !== profileId) return;
      setNotice('Export saved locally. Every extracted claim is pending until you review it.');
    } catch (failure) {
      if (request === sequence.current) setError(failure instanceof Error ? failure.message : String(failure));
    } finally {
      if (request === sequence.current) setWorking(false);
    }
  }

  async function prepareApprovalRetry(claim: Claim) {
    if (!detail || detail.profile_id !== profileId || claim.state !== 'APPROVING'
        || !claim.decision_token) return;
    const request = ++sequence.current;
    setWorking(true);
    setError('');
    setNotice('');
    try {
      const current = await api<{ id: string; version: string }>(
        `/profiles/${encodeURIComponent(profileId)}`,
      );
      if (request !== sequence.current || activeProfile.current !== profileId) return;
      if (current.id !== profileId || !current.version) {
        throw new Error('Current profile readback did not match this profile.');
      }
      setRetryVersions(values => ({ ...values, [claim.id]: current.version }));
      setNotice(`Current profile version ${current.version} loaded. Confirm below to retry this unchanged claim.`);
    } catch (failure) {
      if (request === sequence.current) setError(failure instanceof Error ? failure.message : String(failure));
    } finally {
      if (request === sequence.current) setWorking(false);
    }
  }

  async function review(claim: Claim, decision: 'EDIT' | 'APPROVE' | 'REJECT',
                        retryCurrentProfileVersion?: string) {
    if (!detail || detail.profile_id !== profileId ||
        (claim.state !== 'PENDING' && claim.state !== 'APPROVING') ||
        (claim.state === 'APPROVING' && decision !== 'APPROVE')) return;
    const text = drafts[claim.id] ?? claim.reviewed_text ?? claim.original_text;
    if (decision !== 'REJECT' && !text.trim()) {
      setError('A claim cannot be empty. Restore or edit its text before saving.');
      return;
    }
    if (retryCurrentProfileVersion && !claim.decision_token) {
      setError('The saved approval token is missing. Reload the claim before retrying.');
      return;
    }
    const request = ++sequence.current;
    setWorking(true);
    setError('');
    setNotice('');
    try {
      await api(`${profilePath(profileId)}/${encodeURIComponent(detail.id)}/claims/${encodeURIComponent(claim.id)}/review`, {
        method: 'POST', body: JSON.stringify({
          decision,
          expected_text_sha256: claim.text_sha256,
          ...(decision === 'REJECT' ? {} : { edited_text: text }),
          ...(retryCurrentProfileVersion ? {
            confirm_retry: true,
            decision_token: claim.decision_token,
            expected_current_profile_version: retryCurrentProfileVersion,
          } : {}),
        }),
      });
      if (request !== sequence.current || activeProfile.current !== profileId) return;
      const result = await api<ImportDetail>(`${profilePath(profileId)}/${encodeURIComponent(detail.id)}`);
      if (request !== sequence.current || activeProfile.current !== profileId) return;
      if (result.profile_id !== profileId || result.id !== detail.id) {
        throw new Error('Review readback belongs to a different profile or source file.');
      }
      setDetail(result);
      setDrafts(Object.fromEntries(result.claims.map(row => [row.id, row.reviewed_text ?? row.original_text])));
      setRetryVersions({});
      setNotice(decision === 'EDIT' ? 'Edit saved. This claim is still pending approval.' :
        decision === 'APPROVE' ? 'Claim approved and saved to the career profile.' : 'Claim rejected and retained in import history.');
    } catch (failure) {
      if (request === sequence.current) setError(failure instanceof Error ? failure.message : String(failure));
    } finally {
      if (request === sequence.current) setWorking(false);
    }
  }

  if (!saved) return <section className="ledger-section documents-tool-section">
    <div className="ledger-section-heading">
      <div><h2>LinkedIn profile export</h2></div>
    </div>
    <EmptyState
      title="Save your profile first"
      reason="Save this career profile before importing a user supplied ZIP export."
    />
  </section>;

  return <section className="ledger-section documents-tool-section" aria-label="LinkedIn profile export review">
    <div className="ledger-section-heading">
      <div>
        <h2>LinkedIn profile export</h2>
        <p>Import a ZIP export you saved from LinkedIn. Files stay local; extracted claims remain unverified until you review them.</p>
      </div>
    </div>
    <div className="documents-upload-submit">
      <Field id={`${fieldPrefix}-zip`} label="Profile export ZIP (up to 10 MiB)">
        <input key={profileId} ref={input} type="file" accept=".zip,application/zip" disabled={working || busy}
          onChange={event => { setFile(event.target.files?.[0] || null); setFileProfileId(profileId); setError(''); }} />
      </Field>
      <div className="documents-upload-actions">
        <Button type="button" variant="secondary" disabled={fileProfileId !== profileId || !file || working || busy} onClick={() => void upload()}>Import export</Button>
      </div>
    </div>
    {loading && <p role="status" className="muted">Loading saved imports…</p>}
    {error && <div className="documents-error-slot">
      <ErrorState
        title="Profile export error"
        problem={error}
        recovery="Check that the file is a valid ZIP export under 10 MiB and try again."
      />
    </div>}
    {notice && <p role="status" className="documents-notice">{notice}</p>}
    <div className="documents-subhead"><h3>Saved exports</h3></div>
    <div className="documents-rows">
      {imports.filter(item => item.profile_id === profileId).map(item => <div className="document documents-row" key={item.id} data-import-profile={item.profile_id}>
        <div className="documents-row-main">
          <div className="documents-row-copy">
            <strong>{item.filename}</strong>
            <p className="documents-row-meta">{item.size_bytes} bytes · saved <time dateTime={item.created_at}>{new Date(item.created_at).toLocaleString()}</time></p>
          </div>
          <div className="documents-row-actions">
            <Button type="button" variant="secondary" size="small" disabled={working || busy} onClick={() => void openImport(item.id)}>Review claims</Button>
          </div>
        </div>
      </div>)}
    </div>
    {!loading && imports.every(item => item.profile_id !== profileId) && <p className="muted">No saved profile exports.</p>}
    {detail && detail.profile_id === profileId && <div className="documents-claim-review" role="region" aria-label="Imported claim review">
      <h3>Review {detail.filename}</h3>
      <p>Original SHA-256: <code className="documents-hash">{detail.sha256}</code></p>
      {detail.claims.map(claim => <article className="documents-claim-row" key={claim.id} data-claim-state={claim.state}>
        <div className="documents-claim-head">
          <p><strong>{claim.kind}</strong> · {claim.source_file}, row {claim.source_row}, field {claim.source_field}</p>
          <StatusChip
            variant={claim.state === 'APPROVED' ? 'current' : claim.state === 'REJECTED' ? 'attribute' : 'stale'}
            icon={claim.state === 'APPROVED' ? 'check' : claim.state === 'REJECTED' ? undefined : 'clock'}>
            {claim.state}
          </StatusChip>
        </div>
        {claim.state === 'PENDING' || claim.state === 'APPROVING' ? <>
          <Field id={`${fieldPrefix}-claim-${claim.id}`} label={`${claim.source_field} claim`}
            hint={claim.state === 'APPROVING'
              ? 'Approval is saved as an intent. Finish it normally if the saved profile version is current, or check the current version and explicitly confirm a retry.'
              : 'Unverified claim. Saving an edit keeps it pending; approval is a separate action.'}>
            <textarea maxLength={4000} value={drafts[claim.id] ?? claim.original_text}
              disabled={working || busy || claim.state === 'APPROVING'}
              onChange={event => setDrafts(current => ({ ...current, [claim.id]: event.target.value }))} />
          </Field>
          <div className="documents-claim-actions">
            {claim.state === 'PENDING' && <Button type="button" variant="secondary" disabled={working || busy} onClick={() => void review(claim, 'EDIT')}>Save edit</Button>}
            <Button type="button" variant="primary" disabled={working || busy}
              onClick={() => void review(claim, 'APPROVE')}>{claim.state === 'APPROVING' ? 'Finish approval' : 'Approve claim'}</Button>
            {claim.state === 'APPROVING' && <Button type="button" variant="secondary" disabled={working || busy || !claim.decision_token}
              onClick={() => void prepareApprovalRetry(claim)}>Check current profile version</Button>}
            {claim.state === 'PENDING' && <Button type="button" variant="quiet" disabled={working || busy} onClick={() => void review(claim, 'REJECT')}>Reject claim</Button>}
          </div>
          {claim.state === 'APPROVING' && retryVersions[claim.id] && <div className="documents-claim-retry" aria-label="Confirm approval retry">
            <p>This retry preserves the reviewed claim and its saved approval. Current profile version: <code className="documents-hash">{retryVersions[claim.id]}</code>.</p>
            <div className="documents-claim-actions">
              <Button type="button" variant="primary" disabled={working || busy}
                onClick={() => void review(claim, 'APPROVE', retryVersions[claim.id])}>Confirm retry on this version</Button>
              <Button type="button" variant="quiet" disabled={working || busy}
                onClick={() => setRetryVersions(values => { const next = { ...values }; delete next[claim.id]; return next; })}>Cancel retry</Button>
            </div>
          </div>}
        </> : <p role="status">{claim.state === 'APPROVED' ? 'Approved and linked to a career fact.' : 'Rejected; original claim retained.'}</p>}
      </article>)}
      {detail.claims.length === 0 && <p>No supported claims were extracted.</p>}
    </div>}
  </section>;
}
