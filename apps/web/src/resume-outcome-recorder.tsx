import React, { useEffect, useRef, useState } from 'react';
import { api } from './api';
import type { GeneratedDocument } from './document-history';
import './resume-outcome-recorder.css';

type OutcomeKind = 'RESPONSE' | 'SCREEN' | 'INTERVIEW' | 'OFFER' | 'REJECTED' | 'WITHDRAWN';
type OutcomeRecord = {
  profile_id: string;
  application_id: string;
  binding: {
    document_id: string;
    document_version: number;
    reported_at: string;
    applied_on: string;
  } | null;
  events: Array<{ event_id: string; kind: OutcomeKind; observed_at: string }>;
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
const appliedDay = (binding: { reported_at: string; applied_on?: string }) =>
  binding.applied_on ?? binding.reported_at.slice(0, 10);
const timezoneOffset = () => -new Date().getTimezoneOffset();

function appliedTimestamp(day: string): string | null {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(day)) return null;
  const parsed = new Date(`${day}T00:00:00.000Z`);
  if (Number.isNaN(parsed.getTime()) || parsed.toISOString().slice(0, 10) !== day) return null;
  return parsed.toISOString();
}

function localInput(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return '';
  const pad = (part: number) => String(part).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
    + `T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function failureMessage(reason: unknown): string {
  const code = (reason as { code?: string } | null)?.code;
  if (code === 'RESUME_OUTCOME_CONFLICT') {
    return 'A different report is already saved. Check the saved reports shown here.';
  }
  if (code === 'RESUME_OUTCOME_NOT_FOUND') {
    return 'That report is no longer saved. The current reports are shown here.';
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
  const [appliedDate, setAppliedDate] = useState('');
  const [confirmed, setConfirmed] = useState(false);
  const [kind, setKind] = useState<OutcomeKind | ''>('');
  const [observed, setObserved] = useState('');
  const [editingBinding, setEditingBinding] = useState(false);
  const [confirmRetractBinding, setConfirmRetractBinding] = useState(false);
  const [editingEventId, setEditingEventId] = useState('');
  const [editKind, setEditKind] = useState<OutcomeKind | ''>('');
  const [editObserved, setEditObserved] = useState('');
  const [confirmRetractEventId, setConfirmRetractEventId] = useState('');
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

  function attempt(key: string, reportedAt = '') {
    let value = attempts.current.get(key);
    if (!value) {
      value = { request_id: crypto.randomUUID(), reported_at: reportedAt };
      attempts.current.set(key, value);
    }
    return value;
  }

  async function mutate(method: string, endpoint: string, key: string | null,
    body: object | undefined, onSaved: () => void, message: string) {
    setBusy(true);
    setError('');
    setNotice('');
    try {
      await request(`${path}/${endpoint}`, {
        method,
        ...(body === undefined ? {} : { body: JSON.stringify(body) }),
      });
    } catch (reason) {
      if (!mounted.current) return;
      setError(failureMessage(reason));
      const code = (reason as { code?: string } | null)?.code;
      if (code === 'RESUME_OUTCOME_CONFLICT' || code === 'RESUME_OUTCOME_NOT_FOUND') {
        await read().catch(() => undefined);
      }
      if (mounted.current) setBusy(false);
      return;
    }
    if (key) attempts.current.delete(key);
    if (!mounted.current) return;
    onSaved();
    try {
      await read();
      if (mounted.current) setNotice(message);
    } catch {
      if (mounted.current) {
        setRecord(null);
        setError('The request completed, but saved reports could not be reloaded.');
      }
    } finally {
      if (mounted.current) setBusy(false);
    }
  }

  function saveResume() {
    if (!appliedTimestamp(appliedDate)) {
      setError('Choose the date you applied or used this resume.');
      return;
    }
    const key = `binding:${documentId}:${appliedDate}`;
    const ids = attempt(key, new Date().toISOString());
    void mutate('POST', 'binding', key, {
      document_id: documentId,
      reported_at: ids.reported_at,
      applied_on: appliedDate,
      timezone_offset_minutes: timezoneOffset(),
      request_id: ids.request_id,
    }, () => {
      setConfirmed(false);
      setAppliedDate('');
    }, 'Report saved.');
  }

  function saveOutcome() {
    const time = new Date(observed);
    if (Number.isNaN(time.getTime())) {
      setError('Enter a valid date and time.');
      return;
    }
    const key = `event:${kind}:${observed}`;
    void mutate('POST', 'events', key, {
      kind,
      observed_at: time.toISOString(),
      request_id: attempt(key).request_id,
    }, () => {
      setKind('');
      setObserved('');
    }, 'Report saved.');
  }

  const binding = record?.binding;

  function startBindingCorrection() {
    if (!binding) return;
    setDocumentId(binding.document_id);
    setAppliedDate(appliedDay(binding));
    setEditingBinding(true);
    setConfirmRetractBinding(false);
    setEditingEventId('');
    setConfirmRetractEventId('');
    setError('');
    setNotice('');
  }

  function saveBindingCorrection() {
    if (!appliedTimestamp(appliedDate)) {
      setError('Choose the date you applied or used this resume.');
      return;
    }
    void mutate('PATCH', 'binding', null, {
      document_id: documentId,
      applied_on: appliedDate,
      timezone_offset_minutes: timezoneOffset(),
    }, () => {
      setEditingBinding(false);
      setAppliedDate('');
    }, 'Resume report corrected.');
  }

  function retractBinding() {
    void mutate('DELETE', 'binding', null, undefined, () => {
      setConfirmRetractBinding(false);
      setEditingBinding(false);
      setAppliedDate('');
      setDocumentId('');
      setConfirmed(false);
    }, 'Resume report retracted.');
  }

  async function retractNonRealBinding() {
    setBusy(true);
    setError('');
    setNotice('');
    try {
      await request(`${path}/binding`, { method: 'DELETE' });
      if (mounted.current) {
        setConfirmRetractBinding(false);
        setNotice('Resume report retracted.');
      }
    } catch (reason) {
      if (!mounted.current) return;
      const code = (reason as { code?: string } | null)?.code;
      setError(code === 'RESUME_OUTCOME_NOT_FOUND'
        ? 'No saved resume report was found for this application.'
        : failureMessage(reason));
    } finally {
      if (mounted.current) setBusy(false);
    }
  }

  function startEventCorrection(item: OutcomeRecord['events'][number]) {
    setEditingEventId(item.event_id);
    setEditKind(item.kind);
    setEditObserved(localInput(item.observed_at));
    setConfirmRetractEventId('');
    setEditingBinding(false);
    setConfirmRetractBinding(false);
    setError('');
    setNotice('');
  }

  function saveEventCorrection() {
    if (!editingEventId || !editKind) return;
    const time = new Date(editObserved);
    if (Number.isNaN(time.getTime())) {
      setError('Enter a valid date and time.');
      return;
    }
    void mutate('PATCH', `events/${encodeURIComponent(editingEventId)}`, null, {
      kind: editKind,
      observed_at: time.toISOString(),
    }, () => {
      setEditingEventId('');
      setEditKind('');
      setEditObserved('');
    }, 'Outcome report corrected.');
  }

  function retractEvent() {
    if (!confirmRetractEventId) return;
    void mutate('DELETE', `events/${encodeURIComponent(confirmRetractEventId)}`, null, undefined,
      () => setConfirmRetractEventId(''), 'Outcome report retracted.');
  }

  const locked = disabled || busy;

  // Practice (MOCK) and externally reported applications are refused here and by the service.
  if (target !== 'REAL') {
    return <section className="panel application-tracking" aria-label="Resume used and outcomes">
      <h3>Resume used and outcomes</h3>
      <p>Resume outcomes are recorded only for real applications. This application is not real, so no report can be saved for it.</p>
      <p className="muted">If a report was saved before this application changed, you can still retract it.</p>
      {!confirmRetractBinding && <button type="button" disabled={locked}
        onClick={() => {
          setConfirmRetractBinding(true);
          setError('');
          setNotice('');
        }}>Retract saved report</button>}
      {confirmRetractBinding && <div className="outcome-report-confirmation">
        <p>Retracting a saved resume report also removes its reported outcomes. This cannot be undone.</p>
        <div className="outcome-report-actions">
          <button type="button" disabled={locked}
            onClick={() => void retractNonRealBinding()}>Confirm retract saved report</button>
          <button type="button" disabled={locked}
            onClick={() => setConfirmRetractBinding(false)}>Cancel</button>
        </div>
      </div>}
      {busy && <p role="status">Retracting saved report…</p>}
      {error && <p role="alert">{error}</p>}
      {notice && <p role="status">{notice}</p>}
    </section>;
  }

  return <section className="panel application-tracking" aria-label="Resume used and outcomes">
    <h3>Resume used and outcomes</h3>
    <p>Record which prepared resume you used, the date you applied or used it, and what happened next. These are your reports for outcome analytics. They do not confirm that the employer received anything, and MJobs will not submit anything.</p>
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
        <label>Date you applied or used this resume
          <input type="date" aria-label="Date you applied or used this resume"
            value={appliedDate} disabled={locked}
            onChange={event => { setAppliedDate(event.target.value); setConfirmed(false); }} />
        </label>
        <label>
          <input type="checkbox" checked={confirmed} disabled={locked || !documentId || !appliedDate}
            onChange={event => setConfirmed(event.target.checked)} />
          {' '}I used this revision for this application. I understand I can correct or retract this report later.
        </label>
        <button type="button" disabled={locked || !documentId || !appliedDate || !confirmed} onClick={saveResume}>Save resume report</button>
      </>)}
    {record && binding && <>
      <p>You reported using resume revision {binding.document_version}. Applied on {appliedDay(binding)}.</p>
      {!editingBinding && !confirmRetractBinding && <div className="outcome-report-actions">
        <button type="button" disabled={locked} onClick={startBindingCorrection}>Correct resume report</button>
        <button type="button" disabled={locked} onClick={() => {
          setConfirmRetractBinding(true);
          setEditingBinding(false);
          setError('');
          setNotice('');
        }}>Retract resume report</button>
      </div>}
      {editingBinding && <div className="outcome-report-editor">
        <label>Resume you used
          <select aria-label="Resume you used" value={documentId} disabled={locked}
            onChange={event => setDocumentId(event.target.value)}>
            <option value="">Choose a revision</option>
            {resumes.map(item => <option key={item.id} value={item.id}>
              Revision {item.version}{item.created_at ? ` · created ${when(item.created_at)}` : ''}
            </option>)}
          </select>
        </label>
        <label>Date you applied or used this resume
          <input type="date" aria-label="Date you applied or used this resume" value={appliedDate}
            disabled={locked} onChange={event => setAppliedDate(event.target.value)} />
        </label>
        <div className="outcome-report-actions">
          <button type="button" disabled={locked || !documentId || !appliedDate}
            onClick={saveBindingCorrection}>Save corrected resume report</button>
          <button type="button" disabled={locked} onClick={() => {
            setEditingBinding(false);
            setAppliedDate('');
            setDocumentId('');
          }}>Cancel resume correction</button>
        </div>
      </div>}
      {confirmRetractBinding && <div className="outcome-report-confirmation">
        <p>Retracting the resume report also removes its reported outcomes. This cannot be undone.</p>
        <div className="outcome-report-actions">
          <button type="button" disabled={locked} onClick={retractBinding}>Confirm retract resume report</button>
          <button type="button" disabled={locked}
            onClick={() => setConfirmRetractBinding(false)}>Cancel resume retraction</button>
        </div>
      </div>}
      {record.events.length === 0
        ? <p className="muted">No outcomes reported yet. What happened is unknown, not negative.</p>
        : <ol aria-label="Reported outcomes">
          {record.events.map(item => <li key={item.event_id}>
            {editingEventId === item.event_id
              ? <div className="outcome-report-editor">
                <label>Corrected outcome
                  <select aria-label="Corrected outcome" value={editKind} disabled={locked}
                    onChange={event => setEditKind(event.target.value as OutcomeKind | '')}>
                    <option value="">Choose an outcome</option>
                    {(Object.keys(kindLabels) as OutcomeKind[]).map(option =>
                      <option key={option} value={option}>{kindLabels[option]}</option>)}
                  </select>
                </label>
                <label>Corrected observation time
                  <input type="datetime-local" aria-label="Corrected observation time"
                    value={editObserved} disabled={locked}
                    onChange={event => setEditObserved(event.target.value)} />
                </label>
                <div className="outcome-report-actions">
                  <button type="button" disabled={locked || !editKind || !editObserved}
                    onClick={saveEventCorrection}>Save corrected outcome</button>
                  <button type="button" disabled={locked} onClick={() => {
                    setEditingEventId('');
                    setEditKind('');
                    setEditObserved('');
                  }}>Cancel outcome correction</button>
                </div>
              </div>
              : confirmRetractEventId === item.event_id
                ? <div className="outcome-report-confirmation">
                  <p>Retract this outcome report? This cannot be undone.</p>
                  <div className="outcome-report-actions">
                    <button type="button" disabled={locked} onClick={retractEvent}>Confirm retract outcome</button>
                    <button type="button" disabled={locked}
                      onClick={() => setConfirmRetractEventId('')}>Cancel outcome retraction</button>
                  </div>
                </div>
                : <>
                  <time dateTime={item.observed_at}>{when(item.observed_at)}</time>
                  {' '}· {kindLabels[item.kind] ?? item.kind}
                  <div className="outcome-report-actions">
                    <button type="button" disabled={locked}
                      onClick={() => startEventCorrection(item)}>Correct outcome</button>
                    <button type="button" disabled={locked} onClick={() => {
                      setConfirmRetractEventId(item.event_id);
                      setEditingEventId('');
                      setError('');
                      setNotice('');
                    }}>Retract outcome</button>
                  </div>
                </>}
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
      <p className="muted">Saved outcome reports can be corrected or retracted.</p>
      <button type="button" disabled={locked || !kind || !observed} onClick={saveOutcome}>Save outcome report</button>
    </>}
  </section>;
}
