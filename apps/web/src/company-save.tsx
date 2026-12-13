import React, { useEffect, useRef, useState } from 'react';
import { api } from './api';

export type CompanySaveReadback = {
  profile_id: string;
  company_id: string;
  saved: boolean;
  profile_version: string | null;
  job_id: string | null;
  posting_id: string | null;
  candidate_id: string | null;
  updated_at: string | null;
  discovery: { request_id: string | null; status: string; reason: string | null };
};

export type CompanySaveRequest = {
  profile_version: string;
  job_id: string;
  posting_id: string;
  candidate_id: string;
  request_id: string;
  saved: boolean;
};

export type CompanySaveClient = {
  get(profileId: string, companyId: string): Promise<CompanySaveReadback>;
  set(profileId: string, companyId: string, request: CompanySaveRequest): Promise<CompanySaveReadback & { replayed: boolean }>;
};

const SAFE_ERROR = 'Company save could not be confirmed. The last confirmed state remains shown.';
const VERSION = /^[0-9a-f]{64}$/;

export function createCompanySaveClient(): CompanySaveClient {
  const pending = new Map<string, string>();
  return {
    get: (profileId, companyId) => api<CompanySaveReadback>(
      `/profiles/${encodeURIComponent(profileId)}/companies/${encodeURIComponent(companyId)}/saved`,
    ),
    set: async (profileId, companyId, request) => {
      const key = [profileId, companyId, request.profile_version, request.job_id,
        request.posting_id, request.candidate_id, request.saved].join('\u0000');
      const requestId = pending.get(key) || request.request_id;
      pending.set(key, requestId);
      const result = await api<CompanySaveReadback & { replayed: boolean }>(
        `/profiles/${encodeURIComponent(profileId)}/companies/${encodeURIComponent(companyId)}/saved`,
        { method: 'PUT', body: JSON.stringify({ ...request, request_id: requestId }) },
      );
      return result;
    },
  };
}

type Binding = { profileId: string; companyId: string; jobId: string; postingId: string; candidateId: string; profileVersion: string };
function validBinding(binding: Binding): boolean {
  return Boolean(binding.profileId && binding.companyId && binding.jobId && binding.postingId &&
    binding.candidateId && VERSION.test(binding.profileVersion));
}

function validateReadback(value: CompanySaveReadback, binding: Binding): CompanySaveReadback {
  if (!value || Object.keys(value).sort().join(',') !==
      'candidate_id,company_id,discovery,job_id,posting_id,profile_id,profile_version,saved,updated_at' ||
      value.profile_id !== binding.profileId || value.company_id !== binding.companyId ||
      typeof value.saved !== 'boolean' ||
      (value.profile_version !== null && typeof value.profile_version !== 'string') ||
      (value.job_id !== null && typeof value.job_id !== 'string') ||
      (value.posting_id !== null && typeof value.posting_id !== 'string') ||
      (value.candidate_id !== null && typeof value.candidate_id !== 'string') ||
      (value.updated_at !== null && (typeof value.updated_at !== 'string' || Number.isNaN(Date.parse(value.updated_at)))) ||
      !value.discovery || Object.keys(value.discovery).sort().join(',') !== 'reason,request_id,status' ||
      typeof value.discovery.status !== 'string' ||
      (value.discovery.request_id !== null && typeof value.discovery.request_id !== 'string') ||
      (value.discovery.reason !== null && typeof value.discovery.reason !== 'string')) {
    throw new Error(SAFE_ERROR);
  }
  const hasContext = value.profile_version !== null || value.job_id !== null ||
    value.posting_id !== null || value.candidate_id !== null;
  if ((value.saved || hasContext) && (value.profile_version !== binding.profileVersion || value.job_id !== binding.jobId ||
      value.posting_id !== binding.postingId || value.candidate_id !== binding.candidateId)) throw new Error(SAFE_ERROR);
  if (value.saved && !value.updated_at) throw new Error(SAFE_ERROR);
  return value;
}

function validateWriteReceipt(value: CompanySaveReadback & { replayed: boolean }, binding: Binding,
  requestedSaved: boolean): void {
  if (!value || typeOfReplay(value) === false) throw new Error(SAFE_ERROR);
  const { replayed: _replayed, ...readback } = value;
  if (validateReadback(readback, binding).saved !== requestedSaved) throw new Error(SAFE_ERROR);
}

function typeOfReplay(value: CompanySaveReadback & { replayed: boolean }): boolean {
  return Object.keys(value).sort().join(',') ===
    'candidate_id,company_id,discovery,job_id,posting_id,profile_id,profile_version,replayed,saved,updated_at' &&
    typeof value.replayed === 'boolean';
}

type Props = Binding & { companyName: string; client: CompanySaveClient };
type State = { scope: string; saved: CompanySaveReadback | null; loading: boolean; writing: boolean; error: boolean };
const scopeOf = (binding: Binding) => [binding.profileId, binding.companyId, binding.jobId, binding.postingId,
  binding.candidateId, binding.profileVersion].join('\u0000');

export function CompanySave({ profileId, companyId, jobId, postingId, candidateId, profileVersion,
  companyName, client }: Props) {
  const binding: Binding = { profileId, companyId, jobId, postingId, candidateId, profileVersion };
  const scope = scopeOf(binding);
  const sequence = useRef(0);
  const [state, setState] = useState<State>({ scope, saved: null, loading: validBinding(binding), writing: false, error: false });
  const [retryTarget, setRetryTarget] = useState<{ scope: string; request: CompanySaveRequest } | null>(null);
  const current = state.scope === scope ? state : null;
  const saved = current?.saved || null;
  const ready = validBinding(binding) && !!saved && !current?.loading && !current?.writing &&
    ((saved.profile_version === null && saved.job_id === null && saved.posting_id === null && saved.candidate_id === null) ||
      (saved.profile_version === profileVersion && saved.job_id === jobId &&
      saved.posting_id === postingId && saved.candidate_id === candidateId));

  async function load(targetScope = scope, targetBinding = binding) {
    const request = ++sequence.current;
    setState(previous => ({ scope: targetScope, saved: previous.scope === targetScope ? previous.saved : null,
      loading: true, writing: false, error: false }));
    try {
      const result = validateReadback(await client.get(targetBinding.profileId, targetBinding.companyId), targetBinding);
      if (sequence.current === request) {
        setState({ scope: targetScope, saved: result, loading: false, writing: false, error: false });
        if (retryTarget?.scope === targetScope && result.saved === retryTarget.request.saved) setRetryTarget(null);
      }
    } catch {
      if (sequence.current === request) setState(previous => ({ scope: targetScope,
        saved: previous.scope === targetScope ? previous.saved : null, loading: false, writing: false, error: true }));
    }
  }

  useEffect(() => {
    if (validBinding(binding)) void load();
    else setState({ scope, saved: null, loading: false, writing: false, error: false });
    return () => { sequence.current += 1; };
  }, [scope, client]);

  async function change() {
    if (!ready || !saved) return;
    const target = retryTarget?.scope === scope ? retryTarget.request.saved : !saved.saved;
    const request: CompanySaveRequest = retryTarget?.scope === scope ? retryTarget.request : {
      profile_version: profileVersion, job_id: jobId, posting_id: postingId, candidate_id: candidateId,
      request_id: crypto.randomUUID(), saved: target,
    };
    setRetryTarget({ scope, request });
    const operation = ++sequence.current;
    setState(previous => ({ scope, saved: previous.scope === scope ? previous.saved : null,
      loading: false, writing: true, error: false }));
    try {
      const receipt = await client.set(profileId, companyId, request);
      validateWriteReceipt(receipt, binding, request.saved); // A PUT receipt, including replay, never establishes current state.
      const currentState = validateReadback(await client.get(profileId, companyId), binding);
      if (operation === sequence.current) {
        setState({ scope, saved: currentState, loading: false, writing: false,
          error: currentState.saved !== request.saved });
        if (currentState.saved === request.saved) setRetryTarget(null);
      }
    } catch {
      if (operation === sequence.current) setState(previous => ({ scope,
        saved: previous.scope === scope ? previous.saved : null, loading: false, writing: false, error: true }));
    }
  }

  return <section className="panel" aria-label="Company save">
    <h3>Company save</h3>
    <p>{companyName}</p>
    {!validBinding(binding) && <p role="status">A current profile version and selected source are required before saving this company.</p>}
    {current?.loading && <p role="status">Loading company save state…</p>}
    {saved && <p role="status">Company is {saved.saved ? 'saved' : 'not saved'} for this profile.</p>}
    {current?.error && <p role="alert">{SAFE_ERROR}</p>}
    {current?.error && saved && <p>Last confirmed state: {saved.saved ? 'saved' : 'not saved'}.</p>}
    <button type="button" disabled={!ready} onClick={() => void change()}>
      {current?.writing ? 'Confirming company save…' : retryTarget?.scope === scope ?
        `Retry ${retryTarget.request.saved ? 'save' : 'unsave'} company` : saved?.saved ? 'Unsave company' : 'Save company'}
    </button>
  </section>;
}
