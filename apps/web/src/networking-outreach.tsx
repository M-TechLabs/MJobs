import React from 'react';

export type NetworkingFactOption = {fact_id: string; text: string; source: string};
export type NetworkingOutreachDraft = {
  schema_version: 1; draft_id: string; draft_version: number; profile_id: string;
  profile_version: string; job_id: string; job_fingerprint: string; created_at: string;
  selected_fact_ids: string[]; source_refs: string[]; contact_role_suggestions: string[];
  subject: string; body: string; draft_only: true; sent: false;
};

export function networkingDraftPath(profileId: string, jobId: string) {
  return `/profiles/${encodeURIComponent(profileId)}/jobs/${encodeURIComponent(jobId)}/networking-outreach-drafts`;
}

function validDraft(value: unknown, profileId: string, jobId: string): value is NetworkingOutreachDraft {
  if (!value || typeof value !== 'object') return false;
  const row = value as NetworkingOutreachDraft;
  return row.schema_version === 1 && row.profile_id === profileId && row.job_id === jobId
    && typeof row.draft_id === 'string' && Number.isSafeInteger(row.draft_version) && row.draft_version >= 1
    && typeof row.subject === 'string' && typeof row.body === 'string'
    && Array.isArray(row.selected_fact_ids) && row.selected_fact_ids.every(id => typeof id === 'string')
    && Array.isArray(row.source_refs) && row.source_refs.every(ref => typeof ref === 'string')
    && Array.isArray(row.contact_role_suggestions) && row.contact_role_suggestions.every(role => typeof role === 'string')
    && row.draft_only === true && row.sent === false;
}

export function NetworkingOutreach({profileId, jobId, jobTitle, companyName, facts, drafts, busy, error, onCreate, onOpen}: {
  profileId: string; jobId: string; jobTitle: string; companyName: string;
  facts: readonly NetworkingFactOption[]; drafts: readonly NetworkingOutreachDraft[];
  busy: boolean; error: string; onCreate: (factIds: string[]) => void; onOpen: (draft: NetworkingOutreachDraft) => void;
}) {
  const [selected, setSelected] = React.useState<string[]>([]);
  React.useEffect(() => setSelected([]), [profileId, jobId]);
  function toggle(id: string, checked: boolean) {
    setSelected(current => checked ? [...new Set([...current, id])] : current.filter(item => item !== id));
  }
  return <section aria-label="Networking outreach drafts">
    <h2>Networking outreach</h2>
    <p>Draft a message for the selected job using facts you choose. Nothing is sent.</p>
    <p><strong>{jobTitle}</strong>{companyName ? ` · ${companyName}` : ''}</p>
    <fieldset disabled={busy}>
      <legend>Verified career facts</legend>
      {facts.length ? facts.map(fact => <label key={fact.fact_id}>
        <input type="checkbox" checked={selected.includes(fact.fact_id)}
          onChange={event => toggle(fact.fact_id, event.target.checked)} />
        {fact.text} <small>Source: {fact.source}</small>
      </label>) : <p>No verified, approved facts are available for drafting.</p>}
    </fieldset>
    <button type="button" disabled={busy || !selected.length} onClick={() => onCreate(selected)}>
      {busy ? 'Saving draft…' : 'Create networking draft'}
    </button>
    {error && <p role="alert">Networking draft could not be loaded or saved: {error}</p>}
    <section aria-label="Saved networking draft versions">
      <h3>Saved versions</h3>
      {drafts.length ? <ul>{drafts.map(draft => <li key={draft.draft_id}>
        <button type="button" onClick={() => onOpen(draft)}>Version {draft.draft_version}</button>
      </li>)}</ul> : <p>No drafts saved for this job.</p>}
    </section>
  </section>;
}

export {validDraft};
