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
  confirm?(profileId: string, companyId: string, request: CompanySaveRequest): void;
};

const SAFE_ERROR = 'Company save could not be confirmed. The last confirmed state remains shown.';
const VERSION = /^[0-9a-f]{64}$/;
const DISCOVERY_STATUSES = new Set([
  'NOT_QUEUED', 'NEEDS_ORIGIN_REVIEW', 'QUEUED', 'RUNNING', 'COMPLETED', 'FAILED',
  'DEAD_LETTERED', 'DISCARDED', 'BLOCKED', 'CANCELLED', 'DISMISSED',
]);
const DISCOVERY_REASONS = new Set([
  'EMPLOYER_ORIGIN_UNVERIFIED', 'POLICY_OR_SOURCE_NOT_ELIGIBLE', 'DISCOVERY_REQUEST_UNAVAILABLE',
]);

function routableId(value: string): boolean {
  if (!value.trim() || Array.from(value).length > 128 || value === '.' || value === '..' || /[\\/]/.test(value)) {
    return false;
  }
  try {
    encodeURIComponent(value);
    return true;
  } catch {
    return false;
  }
}

function companySavePath(profileId: string, companyId: string): string {
  if (!routableId(profileId) || !routableId(companyId)) throw new Error(SAFE_ERROR);
  return `/profiles/${encodeURIComponent(profileId)}/companies/${encodeURIComponent(companyId)}/saved`;
}

export function createCompanySaveClient(): CompanySaveClient {
  const pending = new Map<string, string>();
  const keyFor = (profileId: string, companyId: string, request: CompanySaveRequest) => JSON.stringify([
    profileId, companyId, request.profile_version, request.job_id, request.posting_id,
    request.candidate_id, request.saved,
  ]);
  return {
    get: async (profileId, companyId) => api<CompanySaveReadback>(
      companySavePath(profileId, companyId),
    ),
    set: async (profileId, companyId, request) => {
      const path = companySavePath(profileId, companyId);
      const key = keyFor(profileId, companyId, request);
      const requestId = pending.get(key) || request.request_id;
      pending.set(key, requestId);
      const result = await api<CompanySaveReadback & { replayed: boolean }>(
        path,
        { method: 'PUT', body: JSON.stringify({ ...request, request_id: requestId }) },
      );
      return result;
    },
    confirm: (profileId, companyId, request) => { pending.delete(keyFor(profileId, companyId, request)); },
  };
}

type Binding = { profileId: string; companyId: string; jobId: string; postingId: string; candidateId: string; profileVersion: string };
function validBinding(binding: Binding): boolean {
  return Boolean(routableId(binding.profileId) && routableId(binding.companyId) && binding.jobId.trim() &&
    binding.postingId.trim() && binding.candidateId.trim() && VERSION.test(binding.profileVersion));
}

function validateReadback(value: CompanySaveReadback, profileId: string, companyId: string): CompanySaveReadback {
  if (!value || Object.keys(value).sort().join(',') !==
      'candidate_id,company_id,discovery,job_id,posting_id,profile_id,profile_version,saved,updated_at' ||
      value.profile_id !== profileId || value.company_id !== companyId ||
      typeof value.saved !== 'boolean' ||
      (value.profile_version !== null && typeof value.profile_version !== 'string') ||
      (value.job_id !== null && typeof value.job_id !== 'string') ||
      (value.posting_id !== null && typeof value.posting_id !== 'string') ||
      (value.candidate_id !== null && typeof value.candidate_id !== 'string') ||
      (value.updated_at !== null && (typeof value.updated_at !== 'string' || Number.isNaN(Date.parse(value.updated_at)))) ||
      !value.discovery || Object.keys(value.discovery).sort().join(',') !== 'reason,request_id,status' ||
      typeof value.discovery.status !== 'string' || !DISCOVERY_STATUSES.has(value.discovery.status) ||
      (value.discovery.request_id !== null && (typeof value.discovery.request_id !== 'string' ||
        !value.discovery.request_id.trim() || value.discovery.request_id.length > 128)) ||
      (value.discovery.reason !== null && (typeof value.discovery.reason !== 'string' ||
        !DISCOVERY_REASONS.has(value.discovery.reason))) ||
      (value.discovery.status === 'NOT_QUEUED' && value.discovery.request_id !== null) ||
      (value.discovery.status !== 'NOT_QUEUED' && !value.discovery.request_id) ||
      (value.discovery.status === 'NEEDS_ORIGIN_REVIEW' &&
        value.discovery.reason !== 'EMPLOYER_ORIGIN_UNVERIFIED') ||
      (value.discovery.status !== 'NOT_QUEUED' && value.discovery.status !== 'NEEDS_ORIGIN_REVIEW' &&
        value.discovery.reason !== null)) {
    throw new Error(SAFE_ERROR);
  }
  const context = [value.profile_version, value.job_id, value.posting_id, value.candidate_id];
  const hasCompleteContext = context.every(item => typeof item === 'string' && !!item.trim() && item.length <= 128);
  const hasEmptyContext = context.every(item => item === null);
  if (value.updated_at === null) {
    if (value.saved || !hasEmptyContext) throw new Error(SAFE_ERROR);
  } else if (!hasCompleteContext) throw new Error(SAFE_ERROR);
  return value;
}

function validateWriteReceipt(value: CompanySaveReadback & { replayed: boolean }, binding: Binding,
  request: CompanySaveRequest): void {
  if (!value || typeOfReplay(value) === false) throw new Error(SAFE_ERROR);
  const { replayed: _replayed, ...readback } = value;
  const receipt = validateReadback(readback, binding.profileId, binding.companyId);
  if (receipt.saved !== request.saved || receipt.profile_version !== request.profile_version ||
      receipt.job_id !== request.job_id || receipt.posting_id !== request.posting_id ||
      receipt.candidate_id !== request.candidate_id) throw new Error(SAFE_ERROR);
}

function typeOfReplay(value: CompanySaveReadback & { replayed: boolean }): boolean {
  return Object.keys(value).sort().join(',') ===
    'candidate_id,company_id,discovery,job_id,posting_id,profile_id,profile_version,replayed,saved,updated_at' &&
    typeof value.replayed === 'boolean';
}

function confirmsRequest(value: CompanySaveReadback, request: CompanySaveRequest): boolean {
  return value.saved === request.saved && value.updated_at !== null &&
    value.profile_version === request.profile_version && value.job_id === request.job_id &&
    value.posting_id === request.posting_id && value.candidate_id === request.candidate_id;
}

type Props = Binding & { companyName: string; client: CompanySaveClient };
type State = { scope: string; saved: CompanySaveReadback | null; loading: boolean; writing: boolean; error: boolean };
const scopeOf = (binding: Binding) => JSON.stringify([
  binding.profileId, binding.companyId, binding.jobId, binding.postingId, binding.candidateId, binding.profileVersion,
]);

export function CompanySave({ profileId, companyId, jobId, postingId, candidateId, profileVersion,
  companyName, client }: Props) {
  const binding: Binding = { profileId, companyId, jobId, postingId, candidateId, profileVersion };
  const scope = scopeOf(binding);
  const sequence = useRef(0);
  const [state, setState] = useState<State>({ scope, saved: null, loading: validBinding(binding), writing: false, error: false });
  const [retryTarget, setRetryTarget] = useState<{ scope: string; request: CompanySaveRequest } | null>(null);
  const current = state.scope === scope ? state : null;
  const saved = current?.saved || null;
  const ready = validBinding(binding) && !!saved && !current?.loading && !current?.writing;

  async function load(targetScope = scope, targetBinding = binding) {
    const request = ++sequence.current;
    setState(previous => ({ scope: targetScope, saved: previous.scope === targetScope ? previous.saved : null,
      loading: true, writing: false, error: false }));
    try {
      const result = validateReadback(await client.get(targetBinding.profileId, targetBinding.companyId),
        targetBinding.profileId, targetBinding.companyId);
      if (sequence.current === request) {
        setState({ scope: targetScope, saved: result, loading: false, writing: false, error: false });
        if (retryTarget?.scope === targetScope && confirmsRequest(result, retryTarget.request)) {
          client.confirm?.(targetBinding.profileId, targetBinding.companyId, retryTarget.request);
          setRetryTarget(null);
        }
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
      validateWriteReceipt(receipt, binding, request); // A PUT receipt, including replay, never establishes current state.
      const currentState = validateReadback(await client.get(profileId, companyId), profileId, companyId);
      if (operation === sequence.current) {
        setState({ scope, saved: currentState, loading: false, writing: false,
          error: !confirmsRequest(currentState, request) });
        if (confirmsRequest(currentState, request)) {
          client.confirm?.(profileId, companyId, request);
          setRetryTarget(null);
        }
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
