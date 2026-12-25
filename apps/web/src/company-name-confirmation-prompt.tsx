import React, { useEffect, useRef, useState } from 'react';

export type CompanyNameConfirmationApi = (path: string, init: RequestInit) => Promise<unknown>;

type Props = {
  profileId: string;
  jobId: string;
  company: string;
  api: CompanyNameConfirmationApi;
  disabled?: boolean;
  onConfirmed?: () => void;
};

const record = (value: unknown): value is Record<string, unknown> =>
  !!value && typeof value === 'object' && !Array.isArray(value);

function safeIdentifier(value: string): boolean {
  return typeof value === 'string' && !!value && value.length <= 128
    && !/[\\/?#\u0000-\u001f\u007f]/.test(value);
}

function apiCode(failure: unknown): string {
  return record(failure) && typeof failure.code === 'string' ? failure.code : '';
}

/** Small review prompt that records an explicit exact-current-name confirmation. */
export function CompanyNameConfirmationPrompt({
  profileId, jobId, company, api, disabled = false, onConfirmed,
}: Props) {
  const scope = `${profileId}\u0000${jobId}\u0000${company}`;
  const scopeRef = useRef(scope); scopeRef.current = scope;
  const sequence = useRef(0);
  const [acknowledged, setAcknowledged] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [confirmed, setConfirmed] = useState(false);
  const usable = !!company.trim() && safeIdentifier(profileId) && safeIdentifier(jobId);
  useEffect(() => {
    sequence.current += 1;
    setAcknowledged(false); setBusy(false); setError(''); setConfirmed(false);
    return () => { sequence.current += 1; };
  }, [scope]);

  async function confirm() {
    if (busy || disabled || confirmed || !acknowledged || !usable) return;
    const call = ++sequence.current, requestedScope = scope;
    setBusy(true); setError('');
    try {
      const result = await api(
        `/profiles/${encodeURIComponent(profileId)}/jobs/${encodeURIComponent(jobId)}/company-name-confirmation`,
        {
          method: 'POST',
          headers: { accept: 'application/json', 'Content-Type': 'application/json' },
          body: JSON.stringify({ confirmed_company_name: company }),
        },
      );
      if (sequence.current !== call || scopeRef.current !== requestedScope) return;
      if (!record(result) || result.verified !== true || result.company_name !== company
          || result.confirmed_company_name !== company) {
        throw new Error('Company name confirmation was not confirmed by the server.');
      }
      setAcknowledged(false); setConfirmed(true);
      onConfirmed?.();
    } catch (failure) {
      if (sequence.current !== call || scopeRef.current !== requestedScope) return;
      const code = apiCode(failure);
      if (code === 'COMPANY_NAME_CONFIRMATION_DOMAIN_UNVERIFIED') {
        setError('This company does not have verified domain evidence yet, so its name cannot be confirmed here.');
      } else if (code === 'COMPANY_NAME_CONFIRMATION_REQUIRED' || code === 'COMPANY_NAME_CONFIRMATION_INVALID') {
        setError('Confirm the exact current company name shown before continuing.');
      } else if (record(failure) && failure.status === 404) {
        setError('The selected profile or job is unavailable. Reload the selection before confirming its company name.');
      } else {
        setError('Company name confirmation could not be saved. Check the saved status before retrying.');
      }
    } finally {
      if (sequence.current === call) setBusy(false);
    }
  }

  return <div className="company-name-confirmation" role="group" aria-label="Confirm current company name">
    <h4>Confirm the current company name</h4>
    <p>Cover letters are blocked until you confirm this company&apos;s exact name. Confirm only if the current company name is <strong>{company}</strong>.</p>
    <label className="consent"><input type="checkbox" checked={acknowledged}
      disabled={disabled || busy || confirmed || !usable}
      onChange={event => setAcknowledged(event.target.checked)} /> I confirm the current company name is {company}</label>
    <p className="muted">This confirms only the exact company name shown for cover-letter preparation. It does not verify website ownership, merge company identities, approve company context, or submit anything.</p>
    <button type="button" disabled={disabled || busy || confirmed || !acknowledged || !usable}
      onClick={() => void confirm()}>{busy ? 'Confirming company name…' : 'Confirm company name'}</button>
    {error && <p role="alert">{error}</p>}
    {confirmed && <p role="status">Company name confirmed for {company}.</p>}
  </div>;
}
