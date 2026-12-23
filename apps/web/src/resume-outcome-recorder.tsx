import React, { useEffect, useRef, useState } from 'react';
import { api } from './api';
import type { GeneratedDocument } from './document-history';

type OutcomeKind = 'RESPONSE' | 'SCREEN' | 'INTERVIEW' | 'OFFER' | 'REJECTED' | 'WITHDRAWN';
type OutcomeRecord = {
  profile_id: string;
  application_id: string;
  binding: { document_id: string; document_version: number; reported_at: string } | null;
  events: Array<{ kind: OutcomeKind; observed_at: string }>;
};
type ResumeOutcomeRecordRequest = (path: string, init?: RequestInit) => Promise<unknown>;

const kindLabels: Record<OutcomeKind, string> = {
  RESPONSE: 'Employer responded',
  SCREEN: 'Screening',
  INTERVIEW: 'Interview',
  OFFER: 'Offer',
  REJECTED: 'Rejected',
  WITHDRAWN: 'I withdrew',
};

const defaultRequest: ResumeOutcomeRecordRequest = (path, init) => api<unknown>(path, init);

const when = (value: string) => new Date(value).toLocaleString();

function failureMessage(reason: unknown): string {
  const code = (reason as { code?: string } | null)?.code;
  if (code === 'RESUME_OUTCOME_CONFLICT') {
    return 'A different report is already saved. Check the saved reports shown here.';
  }
  if (code === 'RESUME_OUTCOME_NOT_REAL') {
    return 'Resume outcomes are recorded only for real applications.';
  }
  if (code === 'RESUME_OUTCOME_INVALID') {
    return 'The report was not accepted. Check that the date and time are not in the future.';
  }
  return reason instanceof Error ? reason.message : 'The request failed.';
}

export function ResumeOutcomeRecorder({
  profileId, applicationId, target, documents, disabled = false, request = defaultRequest,
}: {
  profileId: string;
  applicationId: string;
  target: string;
  documents: GeneratedDocument[];
  disabled?: boolean;
  request?: ResumeOutcomeRecordRequest;
}) {
  const [open, setOpen] = useState(false);
  const [record, setRecord] = useState<OutcomeRecord | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [documentId, setDocumentId] = useState('');
  const [confirmed, setConfirmed] = useState(false);
  const [kind, setKind] = useState<OutcomeKind | ''>('');
  const [observed, setObserved] = useState('');
  // A retry of the same report must reuse its identifiers so it is not saved twice.
  const attempts = useRef(new Map<string, { request_id: string; reported_at: string }>());
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  const path = `/profiles/${encodeURIComponent(profileId)}/applications/${encodeURIComponent(applicationId)}/resume-outcomes`;
  const resumes = documents
    .filter(item => item.kind === 'resume' && item.profile_id === profileId
      && (item.application_id === undefined || item.application_id === applicationId))
    .sort((left, right) => right.version - left.version);

  async function read(): Promise<void> {
    const value = await request(path) as OutcomeRecord;
    if (value.profile_id !== profileId || value.application_id !== applicationId) {
      throw new Error('Saved reports did not match the selected application.');
    }
    if (mounted.current) setRecord(value);
  }

  async function load() {
    setOpen(true);
    setBusy(true);
    setError('');
    try {
      await read();
    } catch (reason) {
      if (mounted.current) setError(failureMessage(reason));
    } finally {
      if (mounted.current) setBusy(false);
    }
  }

  function attempt(key: string) {
    let value = attempts.current.get(key);
    if (!value) {
      value = { request_id: crypto.randomUUID(), reported_at: new Date().toISOString() };
      attempts.current.set(key, value);
    }
    return value;
  }

  async function save(endpoint: string, key: string, body: object, saved: () => void) {
    setBusy(true);
    setError('');
    setNotice('');
    try {
      await request(`${path}/${endpoint}`, { method: 'POST', body: JSON.stringify(body) });
    } catch (reason) {
      if (!mounted.current) return;
      setError(failureMessage(reason));
      if ((reason as { code?: string } | null)?.code === 'RESUME_OUTCOME_CONFLICT') {
        await read().catch(() => undefined);
      }
      if (mounted.current) setBusy(false);
      return;
    }
    attempts.current.delete(key);
    if (!mounted.current) return;
    saved();
    try {
      await read();
      if (mounted.current) setNotice('Report saved.');
    } catch {
      if (mounted.current) {
        setRecord(null);
        setError('The report was saved, but saved reports could not be reloaded.');
      }
    } finally {
      if (mounted.current) setBusy(false);
    }
  }

  function saveResume() {
    const key = `binding:${documentId}`;
    const ids = attempt(key);
    void save('binding', key, { document_id: documentId, ...ids }, () => setConfirmed(false));
  }

  function saveOutcome() {
    const time = new Date(observed);
    if (Number.isNaN(time.getTime())) {
      setError('Enter a valid date and time.');
      return;
    }
    const key = `event:${kind}:${observed}`;
    void save('events', key,
      { kind, observed_at: time.toISOString(), request_id: attempt(key).request_id },
      () => { setKind(''); setObserved(''); });
  }

  const locked = disabled || busy;
  const binding = record?.binding;

  // Practice (MOCK) and externally reported applications are refused here and by the service.
  if (target !== 'REAL') {
    return <section className="panel application-tracking" aria-label="Resume used and outcomes">
      <h3>Resume used and outcomes</h3>
      <p>Resume outcomes are recorded only for real applications. This application is not real, so no report can be saved for it.</p>
    </section>;
  }

  return <section className="panel application-tracking" aria-label="Resume used and outcomes">
    <h3>Resume used and outcomes</h3>
    <p>Record which prepared resume you used and what happened next. These are your reports for outcome analytics. They do not confirm that the employer received anything, and MJobs will not submit anything.</p>
    {!open && <button type="button" disabled={disabled} onClick={() => void load()}>Show resume and outcome reports</button>}
    {busy && <p role="status">{record ? 'Saving report…' : 'Loading saved reports…'}</p>}
    {error && <p role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {open && !record && !busy && <button type="button" disabled={disabled} onClick={() => void load()}>Reload saved reports</button>}
    {record && !binding && (resumes.length === 0
      ? <p className="muted">No prepared resume is saved for this application, so there is no version to record.</p>
      : <>
        <label>Resume you used
          <select aria-label="Resume you used" value={documentId} disabled={locked}
            onChange={event => { setDocumentId(event.target.value); setConfirmed(false); }}>
            <option value="">Choose a revision</option>
            {resumes.map(item => <option key={item.id} value={item.id}>
              Revision {item.version}{item.created_at ? ` · created ${when(item.created_at)}` : ''}
            </option>)}
          </select>
        </label>
        <label>
          <input type="checkbox" checked={confirmed} disabled={locked || !documentId}
            onChange={event => setConfirmed(event.target.checked)} />
          {' '}I used this revision for this application. I understand this report cannot be changed or removed.
        </label>
        <button type="button" disabled={locked || !documentId || !confirmed} onClick={saveResume}>Save resume report</button>
      </>)}
    {record && binding && <>
      <p>You reported using resume revision {binding.document_version}. Recorded {when(binding.reported_at)}.</p>
      {record.events.length === 0
        ? <p className="muted">No outcomes reported yet. What happened is unknown, not negative.</p>
        : <ol aria-label="Reported outcomes">
          {record.events.map((item, index) => <li key={`${item.kind}:${item.observed_at}:${index}`}>
            <time dateTime={item.observed_at}>{when(item.observed_at)}</time> · {kindLabels[item.kind] ?? item.kind}
          </li>)}
        </ol>}
      <label>What happened
        <select aria-label="What happened" value={kind} disabled={locked}
          onChange={event => setKind(event.target.value as OutcomeKind | '')}>
          <option value="">Choose an outcome</option>
          {(Object.keys(kindLabels) as OutcomeKind[]).map(item => <option key={item} value={item}>{kindLabels[item]}</option>)}
        </select>
      </label>
      <label>When it happened
        <input type="datetime-local" aria-label="When it happened" value={observed} disabled={locked}
          onChange={event => setObserved(event.target.value)} />
      </label>
      <p className="muted">Saved outcome reports cannot be edited or removed.</p>
      <button type="button" disabled={locked || !kind || !observed} onClick={saveOutcome}>Save outcome report</button>
    </>}
  </section>;
}
