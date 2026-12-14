import React from 'react';
import {withRequestDeadline} from './api';
import {NetworkingOutreach, networkingDraftPath, validDraft, type NetworkingFactOption, type NetworkingOutreachDraft} from './networking-outreach';

type Fetcher = (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>;
type NetworkingOutreachState = {
  scope: string; profileVersion: string; jobFingerprint: string;
  facts: NetworkingFactOption[]; drafts: NetworkingOutreachDraft[];
  active: NetworkingOutreachDraft | null; busy: boolean; error: string;
};
type CreateIntent = {requestId: string; scope: string; profileVersion: string; jobFingerprint: string; factIds: string[]};
function eligibleFacts(value: unknown, profileId: string): NetworkingFactOption[] {
  if (!value || typeof value !== 'object' || (value as {profile_id?: unknown}).profile_id !== profileId
      || !Array.isArray((value as {facts?: unknown}).facts)) throw new Error('Invalid verified fact response.');
  const rows = (value as {facts: unknown[]}).facts;
  const counts = new Map<string, number>();
  for (const row of rows) {
    if (row && typeof row === 'object' && typeof (row as Record<string, unknown>).fact_id === 'string') {
      const id = (row as Record<string, unknown>).fact_id as string;
      counts.set(id, (counts.get(id) || 0) + 1);
    }
  }
  return rows.flatMap(row => {
    if (!row || typeof row !== 'object') return [];
    const fact = row as Record<string, unknown>;
    const id = fact.fact_id;
    if (typeof id !== 'string' || !id.trim() || counts.get(id) !== 1 || typeof fact.text !== 'string' || !fact.text.trim()
        || typeof fact.source !== 'string' || !fact.source.trim()) return [];
    return [{fact_id: id, text: fact.text, source: fact.source}];
  });
}

function sameDraftContent(left: NetworkingOutreachDraft, right: NetworkingOutreachDraft): boolean {
  return left.draft_id === right.draft_id && left.draft_version === right.draft_version
    && left.profile_id === right.profile_id && left.profile_version === right.profile_version
    && left.job_id === right.job_id && left.job_fingerprint === right.job_fingerprint
    && left.created_at === right.created_at && left.subject === right.subject && left.body === right.body
    && left.draft_only === right.draft_only && left.sent === right.sent
    && JSON.stringify(left.selected_fact_ids) === JSON.stringify(right.selected_fact_ids)
    && JSON.stringify(left.source_refs) === JSON.stringify(right.source_refs)
    && JSON.stringify(left.contact_role_suggestions) === JSON.stringify(right.contact_role_suggestions);
}

function newRequestId(): string | null {
  if (typeof crypto === 'undefined') return null;
  if (typeof crypto.randomUUID === 'function') return crypto.randomUUID();
  if (typeof crypto.getRandomValues !== 'function') return null;
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = [...bytes].map(value => value.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

export function NetworkingOutreachConnected({profileId, jobId, jobTitle, companyName, fetcher = fetch}: {
  profileId: string; jobId: string; jobTitle: string; companyName: string; fetcher?: Fetcher;
}) {
  const bindingRef = React.useRef({profileId, jobId, generation: 0});
  if (bindingRef.current.profileId !== profileId || bindingRef.current.jobId !== jobId) {
    bindingRef.current = {profileId, jobId, generation: bindingRef.current.generation + 1};
  }
  const [state, setState] = React.useState<NetworkingOutreachState>({
    scope: '', profileVersion: '', jobFingerprint: '', facts: [], drafts: [], active: null, busy: true, error: '',
  });
  const createIntentRef = React.useRef<CreateIntent | null>(null);
  const operationControllersRef = React.useRef(new Map<AbortController, number>());
  const scopeGeneration = bindingRef.current.generation;
  const scope = `${profileId}\0${jobId}\0${scopeGeneration}`;
  const isCurrentBinding = React.useCallback((generation = scopeGeneration) => bindingRef.current.profileId === profileId
    && bindingRef.current.jobId === jobId && bindingRef.current.generation === generation,
  [jobId, profileId, scopeGeneration]);
  const setBoundState = (generation: number, update: (previous: NetworkingOutreachState) => NetworkingOutreachState) => {
    setState(previous => isCurrentBinding(generation) ? update(previous) : previous);
  };
  const facts = state.scope === scope ? state.facts : [];
  const drafts = state.scope === scope ? state.drafts : [];
  const active = state.scope === scope ? state.active : null;
  const error = state.scope === scope ? state.error : '';
  const busy = state.scope !== scope || state.busy;

  React.useEffect(() => {
    const controller = new AbortController();
    const generation = scopeGeneration;
    operationControllersRef.current.set(controller, generation);
    const isCurrent = () => isCurrentBinding(generation) && !controller.signal.aborted;
    const path = networkingDraftPath(profileId, jobId);
    void withRequestDeadline(async request => {
      const [profileResponse, historyResponse] = await Promise.all([
        request(`/profiles/${encodeURIComponent(profileId)}/networking-outreach-facts`), request(path),
      ]);
      const [profile, history] = await Promise.all([profileResponse.json(), historyResponse.json()]);
      if (!profileResponse.ok || !historyResponse.ok) throw new Error('Networking drafts could not be loaded.');
      if (!profile || profile.profile_id !== profileId || !Array.isArray(profile.facts)
          || profile.profile_version !== history.profile_version) throw new Error('Invalid verified fact response.');
      if (!history || history.profile_id !== profileId || history.job_id !== jobId || !Array.isArray(history.drafts)) throw new Error('Invalid networking draft history.');
      if (typeof history.profile_version !== 'string' || !history.profile_version
          || typeof history.job_fingerprint !== 'string' || !/^[0-9a-f]{64}$/.test(history.job_fingerprint)) {
        throw new Error('Invalid selected profile/job snapshot.');
      }
      const rows = history.drafts.filter((row: unknown) => validDraft(row, profileId, jobId));
      return {profileVersion: history.profile_version, jobFingerprint: history.job_fingerprint,
        facts: eligibleFacts(profile, profileId), drafts: rows};
    }, fetcher, {signal: controller.signal}).then(value => {
      if (isCurrent()) setState({scope, ...value, active: value.drafts.at(-1) || null, busy: false, error: ''});
    }).catch(failure => {
      if (isCurrent()) setState({scope, profileVersion: '', jobFingerprint: '', facts: [], drafts: [], active: null, busy: false, error: failure instanceof Error ? failure.message : 'Request failed.'});
    }).finally(() => {
      operationControllersRef.current.delete(controller);
    });
    return () => { controller.abort(); operationControllersRef.current.delete(controller); };
  }, [fetcher, isCurrentBinding, jobId, profileId, scope, scopeGeneration]);

  React.useEffect(() => {
    const generation = scopeGeneration;
    return () => {
      for (const [controller, ownedGeneration] of operationControllersRef.current) {
        if (ownedGeneration === generation) {
          controller.abort();
          operationControllersRef.current.delete(controller);
        }
      }
    };
  }, [scopeGeneration]);

  async function create(factIds: string[]) {
    const generation = scopeGeneration;
    if (!isCurrentBinding(generation) || state.scope !== scope || !state.profileVersion || !state.jobFingerprint) return;
    const normalizedFactIds = [...factIds];
    const priorIntent = createIntentRef.current;
    let intent = priorIntent;
    if (!intent || intent.scope !== scope || intent.profileVersion !== state.profileVersion
        || intent.jobFingerprint !== state.jobFingerprint
        || intent.factIds.length !== normalizedFactIds.length
        || intent.factIds.some((id, index) => id !== normalizedFactIds[index])) {
      const requestId = newRequestId();
      if (!requestId) {
        setBoundState(generation, previous => ({...previous, scope, busy: false, error: 'Secure request identity is unavailable.'}));
        return;
      }
      intent = {requestId, scope, profileVersion: state.profileVersion,
        jobFingerprint: state.jobFingerprint, factIds: normalizedFactIds};
      createIntentRef.current = intent;
    }
    if (!intent) return;
    const requestIntent = intent;
    const controller = new AbortController();
    operationControllersRef.current.set(controller, generation);
    const isCurrent = () => isCurrentBinding(generation) && !controller.signal.aborted;
    setBoundState(generation, previous => ({...previous, scope, busy: true, error: ''}));
    try {
      await withRequestDeadline(async request => {
        const path = networkingDraftPath(profileId, jobId);
        const response = await request(path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({
          selected_fact_ids: normalizedFactIds, request_id: requestIntent.requestId,
          expected_profile_version: requestIntent.profileVersion,
          expected_job_fingerprint: requestIntent.jobFingerprint,
        })});
        if (!isCurrent()) return;
        const created = await response.json();
        if (!isCurrent()) return;
        if (!response.ok || !validDraft(created, profileId, jobId)) throw new Error('Networking draft creation failed.');
        const exact = await request(`${path}/${encodeURIComponent(created.draft_id)}`);
        if (!isCurrent()) return;
        const saved = await exact.json();
        if (!isCurrent()) return;
        if (!exact.ok || !validDraft(saved, profileId, jobId) || !sameDraftContent(saved, created)) throw new Error('Saved networking draft did not match its readback.');
        const historyResponse = await request(path);
        if (!isCurrent()) return;
        const history = await historyResponse.json();
        if (!isCurrent()) return;
        if (!historyResponse.ok || history.profile_id !== profileId || history.job_id !== jobId || !Array.isArray(history.drafts)
            || history.profile_version !== requestIntent.profileVersion
            || history.job_fingerprint !== requestIntent.jobFingerprint
            || !history.drafts.some((row: unknown) => validDraft(row, profileId, jobId) && row.draft_id === saved.draft_id)) throw new Error('Saved networking draft was missing from version history.');
        if (createIntentRef.current === requestIntent) createIntentRef.current = null;
        setBoundState(generation, previous => ({...previous, scope, profileVersion: history.profile_version,
          jobFingerprint: history.job_fingerprint, drafts: history.drafts.filter((row: unknown) => validDraft(row, profileId, jobId)), active: saved, busy: false, error: ''}));
      }, fetcher, {signal: controller.signal});
    } catch (failure) {
      if (isCurrent()) setBoundState(generation, previous => ({...previous, scope, busy: false, error: failure instanceof Error ? failure.message : 'Request failed.'}));
    } finally {
      operationControllersRef.current.delete(controller);
    }
  }

  async function open(draft: NetworkingOutreachDraft) {
    const generation = scopeGeneration;
    if (!isCurrentBinding(generation)) return;
    const controller = new AbortController();
    operationControllersRef.current.set(controller, generation);
    const isCurrent = () => isCurrentBinding(generation) && !controller.signal.aborted;
    const path = `${networkingDraftPath(profileId, jobId)}/${encodeURIComponent(draft.draft_id)}`;
    try {
      await withRequestDeadline(async request => {
        const response = await request(path);
        if (!isCurrent()) return;
        const saved = await response.json();
        if (!isCurrent()) return;
        if (!response.ok || !validDraft(saved, profileId, jobId) || saved.draft_id !== draft.draft_id) throw new Error('Saved networking draft could not be read.');
        setBoundState(generation, previous => ({...previous, scope, active: saved, error: ''}));
      }, fetcher, {signal: controller.signal});
    } catch (failure) { if (isCurrent()) setBoundState(generation, previous => ({...previous, scope, error: failure instanceof Error ? failure.message : 'Readback failed.'})); }
    finally { operationControllersRef.current.delete(controller); }
  }

  return <>
    <NetworkingOutreach profileId={profileId} jobId={jobId} jobTitle={jobTitle} companyName={companyName}
      facts={facts} drafts={drafts} busy={busy} error={error} onCreate={ids => void create(ids)} onOpen={row => void open(row)} />
    {active && <article aria-label={`Networking draft version ${active.draft_version}`}>
      <h3>Draft only · Version {active.draft_version}</h3>
      <p><strong>{active.subject}</strong></p>
      <pre>{active.body}</pre>
      <p>Suggested generic roles: {active.contact_role_suggestions.join(', ')}</p>
      <p>Grounded sources: {active.source_refs.join(', ')}</p>
      <p>No message was sent.</p>
    </article>}
  </>;
}

export {eligibleFacts};
