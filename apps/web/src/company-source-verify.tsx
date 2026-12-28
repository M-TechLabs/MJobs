import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api } from './api';

type Source = {
  id: string;
  profile_id?: string | null;
  profile_company_associated?: boolean;
  enabled?: boolean;
  company_name: string;
  career_url?: string | null;
  source_version?: string;
  monitoring_supported?: boolean;
  monitoring?: {enabled?: boolean; revision?: number} | null;
};

type QueueReceipt = {profile_id: string; source_id: string; request_id: string; operation_id: string; status: 'QUEUED'};
type Readback = {
  profile_id: string; source_id: string; request_id: string; operation_id: string;
  operation_status: 'QUEUED' | 'RUNNING' | 'COMPLETED' | 'CANCELLED' | 'FAILED' | 'BLOCKED' | 'DEAD_LETTERED';
  verification_status: 'ENDPOINT_AVAILABLE' | 'ENDPOINT_CHANGED' | 'ENDPOINT_UNAVAILABLE' | null;
  error_category: 'SOURCE_CHANGED' | 'MONITOR_FEED_CHANGED' | 'ENDPOINT_UNAVAILABLE' | null;
};

const generatedRequestId = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
function routeSegment(value: string): boolean {
  return value.length > 0 && value !== '.' && value !== '..' && !value.includes('/') && !value.includes('\\');
}

function safeEmployerOrigin(value: string | null | undefined): string | null {
  if (typeof value !== 'string' || !value || /[\u0000-\u0020\u007f]/.test(value)) return null;
  try {
    const url = new URL(value);
    if (url.protocol !== 'https:' || !url.hostname || url.username || url.password
        || (url.port && url.port !== '443') || url.hash) return null;
    return url.origin;
  } catch {
    return null;
  }
}

const resultLabels: Record<NonNullable<Readback['verification_status']>, string> = {
  ENDPOINT_AVAILABLE: 'The saved endpoint is available.',
  ENDPOINT_CHANGED: 'The saved endpoint has changed. Review the source before relying on it.',
  ENDPOINT_UNAVAILABLE: 'The saved endpoint is currently unavailable.',
};
const operationStates = new Set(['QUEUED', 'RUNNING', 'COMPLETED', 'CANCELLED', 'FAILED', 'BLOCKED', 'DEAD_LETTERED']);
const verifyResults = new Set(['ENDPOINT_AVAILABLE', 'ENDPOINT_CHANGED', 'ENDPOINT_UNAVAILABLE']);
const verifyErrors = new Set(['SOURCE_CHANGED', 'MONITOR_FEED_CHANGED', 'ENDPOINT_UNAVAILABLE']);

function validQueue(value: unknown, profileId: string, sourceId: string, requestId: string): value is QueueReceipt {
  if (!value || typeof value !== 'object') return false;
  const receipt = value as Record<string, unknown>;
  return receipt.profile_id === profileId && receipt.source_id === sourceId && receipt.request_id === requestId
    && typeof receipt.operation_id === 'string' && receipt.operation_id.length > 0 && receipt.status === 'QUEUED';
}

function validReadback(value: unknown, profileId: string, sourceId: string, requestId: string): value is Readback {
  if (!value || typeof value !== 'object') return false;
  const result = value as Record<string, unknown>;
  const outcomeMatchesError = result.verification_status === null
    ? result.error_category === null
    : result.verification_status === 'ENDPOINT_AVAILABLE' ? result.error_category === null
      : result.verification_status === 'ENDPOINT_CHANGED'
        ? result.error_category === 'SOURCE_CHANGED' || result.error_category === 'MONITOR_FEED_CHANGED'
        : result.verification_status === 'ENDPOINT_UNAVAILABLE' && result.error_category === 'ENDPOINT_UNAVAILABLE';
  return result.profile_id === profileId && result.source_id === sourceId && result.request_id === requestId
    && typeof result.operation_id === 'string' && result.operation_id.length > 0
    && typeof result.operation_status === 'string' && operationStates.has(result.operation_status)
    && (result.verification_status === null || (typeof result.verification_status === 'string' && verifyResults.has(result.verification_status)))
    && (result.error_category === null || (typeof result.error_category === 'string' && verifyErrors.has(result.error_category)))
    && outcomeMatchesError;
}

export function CompanySourceVerify({source, selectedProfileId, busy = false}: {
  source: Source; selectedProfileId: string | null; busy?: boolean;
}) {
  const profileId = selectedProfileId || '';
  const sourceId = source.id;
  const employerOrigin = safeEmployerOrigin(source.career_url);
  const sourceVersion = source.source_version || '';
  const revision = source.monitoring?.revision;
  const eligible = !!profileId && routeSegment(profileId) && routeSegment(sourceId)
    && profileId === source.profile_id && source.profile_company_associated === true && source.enabled === true
    && source.monitoring_supported === true
    && source.monitoring?.enabled === true && Number.isSafeInteger(revision) && (revision || 0) > 0
    && /^[0-9a-f]{64}$/.test(sourceVersion);
  const storageKey = useMemo(() => eligible
    ? `mjobs:company-source-verify:v1:${encodeURIComponent(profileId)}:${encodeURIComponent(sourceId)}:${sourceVersion}:${revision}`
    : '', [eligible, profileId, sourceId, sourceVersion, revision]);
  const [requestId, setRequestId] = useState('');
  const [operationId, setOperationId] = useState('');
  const [readback, setReadback] = useState<Readback | null>(null);
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState('');
  const sequence = useRef(0);

  const refresh = useCallback(async (id: string, expectedSequence: number, expectedOperationId = '') => {
    try {
      const value = await api<unknown>(`/profiles/${encodeURIComponent(profileId)}/company-sources/${encodeURIComponent(sourceId)}/verifications/${encodeURIComponent(id)}`);
      if (sequence.current !== expectedSequence) return;
      if (!validReadback(value, profileId, sourceId, id)
          || (expectedOperationId && value.operation_id !== expectedOperationId)) throw new Error('invalid readback');
      setOperationId(value.operation_id);
      setReadback(value);
      setMessage(value.verification_status ? resultLabels[value.verification_status]
        : operationStates.has(value.operation_status) ? `Verification ${value.operation_status.toLowerCase()}.` : '');
    } catch {
      if (sequence.current === expectedSequence) setMessage('Verification status could not be confirmed. Refresh status to try again.');
    }
  }, [profileId, sourceId]);

  useEffect(() => {
    const expectedSequence = ++sequence.current;
    setRequestId(''); setOperationId(''); setReadback(null); setMessage(''); setPending(false);
    if (!eligible || !storageKey) return;
    let saved = '';
    try { saved = localStorage.getItem(storageKey) || ''; } catch { /* Browser storage can be unavailable. */ }
    if (!generatedRequestId.test(saved)) {
      if (saved) { try { localStorage.removeItem(storageKey); } catch { /* Ignore unavailable browser storage. */ } }
      return;
    }
    setRequestId(saved);
    void refresh(saved, expectedSequence);
    return () => { sequence.current++; };
  }, [eligible, storageKey, refresh]);

  async function verify() {
    if (!eligible || !storageKey || busy || pending) return;
    const terminal = !!readback && ['COMPLETED', 'CANCELLED', 'FAILED', 'BLOCKED', 'DEAD_LETTERED'].includes(readback.operation_status);
    const id = requestId && !terminal ? requestId : crypto.randomUUID();
    if (!generatedRequestId.test(id)) {
      setMessage('Verification could not be confirmed. Try again after checking the saved status.');
      return;
    }
    const expectedSequence = ++sequence.current;
    setRequestId(id); setReadback(null); setPending(true); setMessage('');
    try {
      try { localStorage.setItem(storageKey, id); } catch { /* Request still works for this page; reload recovery may not. */ }
      const value = await api<unknown>(`/company-sources/${encodeURIComponent(sourceId)}/verify`, {
        method: 'POST', body: JSON.stringify({profile_id: profileId, source_version: sourceVersion,
          monitoring_revision: revision, request_id: id}),
      });
      if (sequence.current !== expectedSequence) return;
      if (!validQueue(value, profileId, sourceId, id)) throw new Error('invalid queue receipt');
      setOperationId(value.operation_id);
      setMessage('Verification queued.');
      await refresh(id, expectedSequence, value.operation_id);
    } catch {
      if (sequence.current === expectedSequence) setMessage('Verification could not be confirmed. Reuse the same request safely or refresh its status.');
    } finally {
      if (sequence.current === expectedSequence) setPending(false);
    }
  }

  async function refreshStatus() {
    if (!requestId || pending) return;
    const expectedSequence = ++sequence.current;
    setPending(true);
    await refresh(requestId, expectedSequence, operationId);
    if (sequence.current === expectedSequence) setPending(false);
  }

  return <div className="company-source-verify" aria-label={`Verify ${source.company_name} source`}>
    <p>
      When you choose Verify, MJobs may make bounded HTTPS requests to the saved employer site
      {employerOrigin ? ` at ${employerOrigin}` : ' at the saved destination, which is unavailable for display'}.
      Feed-based sources may also be read on that same origin. Employer-site requests do not include your profile,
      résumé, or application answers.
    </p>
    <button type="button" disabled={!eligible || busy || pending} onClick={() => void verify()}>
      {eligible ? 'Verify' : 'Verify — unavailable'}
    </button>
    {requestId && <button type="button" disabled={busy || pending} onClick={() => void refreshStatus()}>Refresh verification status</button>}
    {message && <p role="status">{message}</p>}
    {readback?.operation_status === 'COMPLETED' && !readback.verification_status
      && <p role="status">Verification completed without a result.</p>}
    {readback?.error_category && <p role="status">The result needs review before relying on this source.</p>}
  </div>;
}
