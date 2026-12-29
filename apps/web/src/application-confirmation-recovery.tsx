import { withRequestDeadline } from './api';
import {useEffect, useRef, useState} from 'react';

export type ConfirmationCheck = {
  profile_id: string; application_id: string; check_id: string;
  status: 'CONFIRMED' | 'NO_VERIFIED_RECEIPT' | 'CHECK_UNAVAILABLE'; application_state: string;
  checked_at: string; provider_receipt_verified: boolean; lookup_failure_code?: string | null;
  confirmation_source: 'RECEIPT_LOOKUP' | 'PREVIOUS_CONFIRMATION' | 'NONE';
  confirmation: {reference_number: string; timestamp: string} | null;
  replayed: boolean; browser_started: false; submission_attempted: false;
};

const confirmationStatuses = ['CONFIRMED','NO_VERIFIED_RECEIPT','CHECK_UNAVAILABLE'];
const invalidSavedEvidence = () => new Error('Saved receipt evidence could not be loaded. Submission remains uncertain; do not resubmit.');

export function shouldLoadConfirmationRecovery(state: string): boolean {
  return ['SUBMITTING', 'SUBMISSION_UNCONFIRMED', 'CONFIRMED'].includes(state);
}

export function shouldLoadUserReportedConfirmation(state: string): boolean {
  return ['SUBMITTING', 'SUBMISSION_UNCONFIRMED', 'CONFIRMED', 'EXTERNALLY_APPLIED'].includes(state);
}

function isConfirmationCheck(value: unknown, profileId: string, applicationId: string): value is ConfirmationCheck {
  if (typeof value !== 'object' || value === null) return false;
  const check = value as Record<string, unknown>;
  return check.profile_id === profileId && check.application_id === applicationId &&
    confirmationStatuses.includes(String(check.status)) && check.browser_started === false &&
    check.submission_attempted === false &&
    (check.status === 'CONFIRMED' ? check.application_state === 'CONFIRMED'
      : check.application_state === 'SUBMISSION_UNCONFIRMED');
}

export async function loadLatestApplicationConfirmation(profileId: string, applicationId: string,
  fetcher: typeof fetch = fetch, signal?: AbortSignal): Promise<ConfirmationCheck | null> {
  return withRequestDeadline(async fetcher => {
    try {
      const response = await fetcher(`/profiles/${encodeURIComponent(profileId)}/applications/${encodeURIComponent(applicationId)}/confirmation-check/latest`, {
        method: 'GET', signal, cache: 'no-store', credentials: 'same-origin',
      });
      if (!response.ok) throw invalidSavedEvidence();
      const body: unknown = await response.json();
      if (typeof body !== 'object' || body === null || !('result' in body)) throw invalidSavedEvidence();
      const result = (body as {result: unknown}).result;
      if (result === null) return null;
      if (!isConfirmationCheck(result, profileId, applicationId)) throw invalidSavedEvidence();
      return result;
    } catch {
      throw invalidSavedEvidence();
    }
  }, fetcher, { signal, timeoutMessage: 'Saved receipt evidence could not be loaded in time. Submission remains uncertain; do not resubmit.' });
}

export async function checkApplicationConfirmation(profileId: string, applicationId: string, requestId: string,
  fetcher: typeof fetch = fetch, signal?: AbortSignal): Promise<ConfirmationCheck> {
  return withRequestDeadline(async fetcher => {
    let response: Response;
    try {
      response = await fetcher(`/profiles/${encodeURIComponent(profileId)}/applications/${encodeURIComponent(applicationId)}/confirmation-check`, {
        method: 'POST', signal, cache: 'no-store', credentials: 'same-origin',
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify({request_id: requestId}),
      });
    } catch {
      throw new Error('The receipt check could not complete. Submission remains uncertain; do not resubmit.');
    }
    let value: unknown = null;
    try { value = await response.json(); } catch { /* use the fixed error below */ }
    if (!response.ok) {
      const code = typeof value === 'object' && value !== null
        ? (value as {detail?: {code?: unknown}}).detail?.code : undefined;
      if (code === 'CONFIRMATION_EXECUTION_STILL_RESERVED') {
        throw new Error('A worker or unfinished browser attempt still owns this run. Its reservation was not changed.');
      }
      throw new Error('The receipt check could not complete. Submission remains uncertain; do not resubmit.');
    }
    if (typeof value !== 'object' || value === null) {
      throw new Error('The receipt check returned an unexpected result. Reload the application before proceeding.');
    }
    const check = value as Record<string, unknown>;
    if (!isConfirmationCheck(check, profileId, applicationId)) {
      throw new Error('The receipt check returned an unexpected result. Reload the application before proceeding.');
    }
    return check as unknown as ConfirmationCheck;
  }, fetcher, { signal, timeoutMessage: 'The receipt check timed out. Submission remains uncertain; do not resubmit.' });
}

export function ConfirmationCheckResult({result}: {result: ConfirmationCheck}) {
  return <div role="status">
    {result.status === 'CONFIRMED' ? <>
      <p>{result.provider_receipt_verified ? 'Fixture receipt verified.' : 'The earlier fixture confirmation is preserved; this lookup did not verify a new receipt.'}</p>
      {result.confirmation && <p>Receipt: <code>{result.confirmation.reference_number}</code></p>}
      <p>The original attempt history is preserved; this is a later confirmation check.</p>
    </> : result.status === 'NO_VERIFIED_RECEIPT' ? <p>No verified receipt is available. This does not mean the application was not submitted. Do not blindly resubmit.</p>
      : <p>Receipt lookup is unavailable. This check did not submit an application. The earlier submission remains uncertain; do not resubmit.</p>}
    {result.checked_at && <p>Checked <time>{result.checked_at}</time>{result.replayed ? ' (saved result replayed)' : ''}. No browser was launched and no application was submitted by this check.</p>}
  </div>;
}

export function ApplicationConfirmationRecovery({profileId, applicationId, state, onReconciled}: {
  profileId: string; applicationId: string; state: string; onReconciled?: () => void;
}) {
  const [result, setResult] = useState<ConfirmationCheck | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const pending = useRef<AbortController | null>(null);
  const request = useRef<{profile: string; application: string; id: string} | null>(null);
  const loadedScope = useRef<string | null>(null);
  const shouldLoad = shouldLoadConfirmationRecovery(state);
  const readbackScope = JSON.stringify([profileId, applicationId, state]);
  useEffect(() => {
    if (!shouldLoad) {
      pending.current?.abort(); pending.current = null;
      loadedScope.current = null;
      setResult(null); setError(''); setBusy(false); setLoading(false); request.current = null;
      return;
    }
    const controller = new AbortController();
    pending.current?.abort(); pending.current = controller;
    loadedScope.current = null;
    setResult(null); setError(''); setBusy(false); setLoading(true); request.current = null;
    void loadLatestApplicationConfirmation(profileId, applicationId, fetch, controller.signal)
      .then(value => {if (!controller.signal.aborted) setResult(value);})
      .catch(problem => {if (!controller.signal.aborted) setError(state === 'CONFIRMED'
        ? 'Saved receipt evidence could not be loaded. The application remains confirmed; no new receipt lookup was performed.'
        : problem instanceof Error ? problem.message : invalidSavedEvidence().message);})
      .finally(() => {if (!controller.signal.aborted) {loadedScope.current = readbackScope; setLoading(false);}});
    return () => {controller.abort(); pending.current?.abort();};
  }, [profileId, applicationId, state, shouldLoad, readbackScope]);
  const eligible = ['SUBMITTING', 'SUBMISSION_UNCONFIRMED'].includes(state);
  const waitingForReadback = shouldLoad && (loading || loadedScope.current !== readbackScope);
  const resultMatchesState = result?.status === 'CONFIRMED' ? state === 'CONFIRMED'
    : result?.application_state === 'SUBMISSION_UNCONFIRMED' && state === 'SUBMISSION_UNCONFIRMED';
  const visible = shouldLoad && resultMatchesState && result?.profile_id === profileId && result.application_id === applicationId ? result : null;
  if (!shouldLoad) return null;
  const showReceiptSection = eligible || !!visible || waitingForReadback || !!error;
  async function checkReceipt() {
    if (busy || waitingForReadback || !eligible) return;
    const controller = new AbortController(); pending.current = controller;
    setBusy(true); setError('');
    if (request.current?.profile !== profileId || request.current.application !== applicationId) {
      request.current = {profile: profileId, application: applicationId, id: crypto.randomUUID()};
    }
    try {
      const value = await checkApplicationConfirmation(profileId, applicationId, request.current.id, fetch, controller.signal);
      if (!controller.signal.aborted) {
        setResult(value); request.current = null;
        onReconciled?.();
      }
    } catch (problem) {
      if (!controller.signal.aborted) setError(problem instanceof Error ? problem.message : 'Receipt check unavailable.');
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }
  return <>
    {showReceiptSection && <section className="panel" aria-label="Verify uncertain mock submission">
      <h3>Verify an uncertain mock submission</h3>
      <p>Ask only the configured fictional provider for its receipt. This cannot submit, retry an application, or open a browser.</p>
      <button type="button" disabled={busy || waitingForReadback || !eligible} onClick={() => void checkReceipt()}>Check receipt only</button>
      {waitingForReadback && <p role="status">Loading saved receipt check…</p>}
      {busy && <p role="status">Checking the local provider receipt?</p>}
      {error && <p role="alert">{error}</p>}
      {visible && <ConfirmationCheckResult result={visible}/>}
    </section>}
    <UserReportedConfirmation profileId={profileId} applicationId={applicationId}/>
  </>;
}

export type UserConfirmationRecord = {
  confirmation_id: string;
  profile_id: string;
  application_id: string;
  request_id: string;
  attribution: 'USER_REPORTED';
  source: 'USER_REPORTED';
  detected: false;
  provider_receipt_verified: false;
  confirmed_at: string;
  confirmation_url: string;
  confirmation_text: string;
  reference_number: string;
  recorded_at: string;
  replayed: boolean;
};

export type UserConfirmationInput = {
  request_id: string;
  replaces_confirmation_id?: string;
  confirmed_at: string;
  confirmation_url: string;
  confirmation_text: string;
  reference_number: string;
};

function isUserConfirmationRecord(value: unknown, profileId: string, applicationId: string): value is UserConfirmationRecord {
  if (typeof value !== 'object' || value === null) return false;
  const record = value as Record<string, unknown>;
  return record.profile_id === profileId &&
    record.application_id === applicationId &&
    record.attribution === 'USER_REPORTED' &&
    record.source === 'USER_REPORTED' &&
    record.detected === false &&
    record.provider_receipt_verified === false &&
    typeof record.confirmation_id === 'string' &&
    typeof record.confirmed_at === 'string' &&
    typeof record.confirmation_url === 'string' &&
    typeof record.confirmation_text === 'string' &&
    typeof record.reference_number === 'string' &&
    typeof record.recorded_at === 'string';
}

export async function loadLatestUserConfirmation(
  profileId: string,
  applicationId: string,
  fetcher: typeof fetch = fetch,
  signal?: AbortSignal,
): Promise<UserConfirmationRecord | null> {
  return withRequestDeadline(async fetcher => {
    const response = await fetcher(
      `/profiles/${encodeURIComponent(profileId)}/applications/${encodeURIComponent(applicationId)}/user-confirmation/latest`,
      { method: 'GET', signal, cache: 'no-store', credentials: 'same-origin' },
    );
    if (!response.ok) throw new Error('Saved user-reported confirmation could not be loaded.');
    const body: unknown = await response.json();
    if (typeof body !== 'object' || body === null || !('result' in body)) {
      throw new Error('Saved user-reported confirmation could not be loaded.');
    }
    const result = (body as {result: unknown}).result;
    if (result === null) return null;
    if (!isUserConfirmationRecord(result, profileId, applicationId)) {
      throw new Error('Saved user-reported confirmation was invalid.');
    }
    return result;
  }, fetcher, { signal, timeoutMessage: 'Saved user-reported confirmation could not be loaded in time.' });
}

export async function recordUserConfirmation(
  profileId: string,
  applicationId: string,
  input: UserConfirmationInput,
  fetcher: typeof fetch = fetch,
  signal?: AbortSignal,
): Promise<UserConfirmationRecord> {
  const body = await writeReport(profileId, applicationId, input, fetcher, signal);
  if (!isUserConfirmationRecord(body, profileId, applicationId) || body.request_id !== input.request_id) {
    throw new Error('The saved user-reported confirmation response was invalid.');
  }
  return body;
}

type UndoInput = {request_id: string; undo_confirmation_id: string};

async function writeReport(
  profileId: string, applicationId: string, input: UserConfirmationInput | UndoInput,
  fetcher: typeof fetch, signal?: AbortSignal,
): Promise<unknown> {
  return withRequestDeadline(async fetcher => {
    let response: Response;
    try {
      response = await fetcher(
        `/profiles/${encodeURIComponent(profileId)}/applications/${encodeURIComponent(applicationId)}/user-confirmation`,
        {
          method: 'POST',
          signal,
          cache: 'no-store',
          credentials: 'same-origin',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify(input),
        },
      );
    } catch {
      if ('undo_confirmation_id' in input) throw new Error('Could not confirm the undo. Retry or reload to check the report.');
      throw new Error('Could not save user-reported confirmation. The save may not have completed; retry to check.');
    }
    let body: unknown = null;
    try { body = await response.json(); } catch { /* handled below */ }
    if (response.status === 409) throw new Error('This report changed. Reload the application before trying again.');
    if (!response.ok) {
      if ('undo_confirmation_id' in input) throw new Error('Could not undo the report. Reload the application to check it.');
      throw new Error('Could not save user-reported confirmation. Check the time, web address, message, and reference number.');
    }
    if ('undo_confirmation_id' in input && (
      !body || typeof body !== 'object' || !('undone' in body) || body.undone !== true ||
      !('undo_confirmation_id' in body) || body.undo_confirmation_id !== input.undo_confirmation_id ||
      !('request_id' in body) || body.request_id !== input.request_id
    )) {
      throw new Error('Could not confirm the undo. Reload the application to check it.');
    }
    return body;
  }, fetcher, { signal, timeoutMessage: 'undo_confirmation_id' in input
    ? 'Undo timed out. Retry or reload to check the report.'
    : 'Saving the user-reported confirmation timed out.' });
}

export function UserConfirmationSummary({record}: {record: UserConfirmationRecord}) {
  return <div role="status" aria-label="User-reported confirmation">
    <p><strong>Confirmation reported by you</strong> (not automatically detected and not provider-verified).</p>
    <dl>
      <dt>Confirmed time</dt><dd><time>{record.confirmed_at}</time></dd>
      <dt>Confirmation web address</dt><dd><code>{record.confirmation_url}</code></dd>
      <dt>Confirmation message</dt><dd>{record.confirmation_text}</dd>
      <dt>Reference number</dt><dd><code>{record.reference_number}</code></dd>
    </dl>
    <p>Recorded <time>{record.recorded_at}</time>{record.replayed ? ' (saved record replayed)' : ''}.</p>
  </div>;
}

export function UserReportedConfirmation({profileId, applicationId, onRecorded}: {
  profileId: string; applicationId: string; onRecorded?: (record: UserConfirmationRecord) => void;
}) {
  const [record, setRecord] = useState<UserConfirmationRecord | null>(null);
  const [editing, setEditing] = useState(false);
  const [undone, setUndone] = useState(false);
  const [confirmedAt, setConfirmedAt] = useState('');
  const [confirmationUrl, setConfirmationUrl] = useState('');
  const [confirmationText, setConfirmationText] = useState('');
  const [referenceNumber, setReferenceNumber] = useState('');
  const [busy, setBusy] = useState(false);
  const [loadError, setLoadError] = useState('');
  const [error, setError] = useState('');
  const requestRef = useRef<{profile: string; application: string; payloadKey: string; id: string} | null>(null);
  const loadControllerRef = useRef<AbortController | null>(null);
  const saveControllerRef = useRef<AbortController | null>(null);
  const scope = JSON.stringify([profileId, applicationId]);
  const scopeRef = useRef(scope);
  scopeRef.current = scope;

  function fillForm(value: UserConfirmationRecord | null) {
    setConfirmedAt(value?.confirmed_at ?? '');
    setConfirmationUrl(value?.confirmation_url ?? '');
    setConfirmationText(value?.confirmation_text ?? '');
    setReferenceNumber(value?.reference_number ?? '');
  }

  useEffect(() => {
    const controller = new AbortController();
    loadControllerRef.current = controller;
    saveControllerRef.current?.abort();
    saveControllerRef.current = null;
    fillForm(null); setEditing(false); setUndone(false);
    setRecord(null); setLoadError(''); setError(''); setBusy(false); requestRef.current = null;
    void loadLatestUserConfirmation(profileId, applicationId, fetch, controller.signal)
      .then(value => { if (!controller.signal.aborted && scopeRef.current === scope) setRecord(value); })
      .catch(problem => {
        if (!controller.signal.aborted && scopeRef.current === scope) {
          setLoadError(problem instanceof Error ? problem.message : 'Saved user-reported confirmation could not be loaded.');
        }
      });
    return () => {
      controller.abort();
      loadControllerRef.current = null;
      saveControllerRef.current?.abort();
      saveControllerRef.current = null;
    };
  }, [profileId, applicationId, scope]);

  async function save(undo = false) {
    if (busy || saveControllerRef.current || (undo && !record)) return;
    const activeScope = scope;
    const payload = undo && record ? {undo_confirmation_id: record.confirmation_id} : {
      ...(record ? {replaces_confirmation_id: record.confirmation_id} : {}),
      confirmed_at: confirmedAt.trim(),
      confirmation_url: confirmationUrl.trim(),
      confirmation_text: confirmationText.trim(),
      reference_number: referenceNumber.trim(),
    };
    const payloadKey = JSON.stringify(payload);
    if (
      !requestRef.current ||
      requestRef.current.profile !== profileId ||
      requestRef.current.application !== applicationId ||
      requestRef.current.payloadKey !== payloadKey
    ) {
      requestRef.current = {
        profile: profileId,
        application: applicationId,
        payloadKey,
        id: crypto.randomUUID(),
      };
    }
    const controller = new AbortController();
    saveControllerRef.current = controller;
    setBusy(true); setError(''); setUndone(false);
    try {
      const requestId = requestRef.current.id;
      let saved: UserConfirmationRecord | null = null;
      if (payload.undo_confirmation_id !== undefined) {
        await writeReport(profileId, applicationId, {
          request_id: requestId, undo_confirmation_id: payload.undo_confirmation_id,
        }, fetch, controller.signal);
      } else {
        saved = await recordUserConfirmation(profileId, applicationId, {
          request_id: requestId, ...payload,
        }, fetch, controller.signal);
      }
      if (!controller.signal.aborted && scopeRef.current === activeScope) {
        // The initial read may still return an older receipt or no receipt.
        loadControllerRef.current?.abort();
        setLoadError('');
        setRecord(saved);
        fillForm(null); setEditing(false); setUndone(!saved);
        requestRef.current = null;
        if (saved) onRecorded?.(saved);
      }
    } catch (problem) {
      if (!controller.signal.aborted && scopeRef.current === activeScope) {
        setError(problem instanceof Error ? problem.message : 'Could not save user-reported confirmation.');
      }
    } finally {
      if (!controller.signal.aborted && scopeRef.current === activeScope) {
        saveControllerRef.current = null;
        setBusy(false);
      }
    }
  }

  return <section className="panel" aria-label="Record user-reported confirmation">
    <h3>Record user-reported confirmation</h3>
    <p>Entries are marked as reported by you. Recording, correcting or undoing a report never submits or resends an application.</p>
    {loadError && <p role="status">{loadError}</p>}
    {record && <UserConfirmationSummary record={record}/>}
    {undone && <p role="status">Report undone. The history stays in your local audit log.</p>}
    {record && !editing && <div className="app-status-row">
      <button type="button" disabled={busy} onClick={() => {
        fillForm(record); setEditing(true); setError('');
      }}>Correct report</button>
      <button type="button" disabled={busy} onClick={() => void save(true)}>Undo report</button>
    </div>}
    {(!record || editing) && <form onSubmit={event => { event.preventDefault(); void save(); }}>
      <label>Confirmation time (ISO-8601 with timezone)
        <input type="text" value={confirmedAt} onChange={e => setConfirmedAt(e.target.value)} placeholder="2026-12-25T12:00:00Z" required/>
      </label>
      <label>Confirmation web address
        <input type="url" value={confirmationUrl} onChange={e => setConfirmationUrl(e.target.value)} placeholder="https://example.com/applied/confirm" required/>
      </label>
      <label>Confirmation message
        <textarea value={confirmationText} onChange={e => setConfirmationText(e.target.value)} required/>
      </label>
      <label>Reference number
        <input type="text" value={referenceNumber} onChange={e => setReferenceNumber(e.target.value)} required/>
      </label>
      <button type="submit" disabled={busy}>{editing ? 'Save correction' : 'Record user-reported confirmation'}</button>
      {editing && <button type="button" disabled={busy} onClick={() => {
        setEditing(false); fillForm(null); setError('');
      }}>Cancel correction</button>}
    </form>}
    {error && <p role="alert">{error}</p>}
  </section>;
}
