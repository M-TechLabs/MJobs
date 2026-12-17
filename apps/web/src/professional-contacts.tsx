import React, { useEffect, useLayoutEffect, useRef, useState } from 'react';
import {
  createProfessionalContactsClient,
  ProfessionalContactOutcomeUncertainError,
  type ProfessionalContact,
  type ProfessionalContactDraft,
  type ProfessionalContactsClient,
  type ProfessionalContactLinkDraft,
  type ProfessionalContactInteractionDraft,
} from './professional-contacts-client';

const emptyDraft: ProfessionalContactDraft = {
  name: '', role: '', organization: '', email: '', source_type: 'USER_ENTERED', source_url: '',
  follow_up_at: null, follow_up_state: 'NONE',
};
const emptyLink: ProfessionalContactLinkDraft = {type: 'company', entity_id: '', label: ''};
function localDateTimeInput(value: Date): string {
  return new Date(value.getTime() - value.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
}
function toUtcTimestamp(value: string): string {
  return value ? new Date(value).toISOString() : '';
}
const emptyInteraction: ProfessionalContactInteractionDraft = {
  kind: 'NOTE', occurred_at: new Date().toISOString(), text: '',
};
const defaultClient = createProfessionalContactsClient();

function contactDraft(contact: ProfessionalContact): ProfessionalContactDraft {
  return {
    name: contact.name, role: contact.role, organization: contact.organization,
    email: contact.email, source_type: contact.source_type, source_url: contact.source_url,
    follow_up_at: contact.follow_up_at, follow_up_state: contact.follow_up_state,
  };
}

function isSafeSourceUrl(value: string): boolean {
  try {
    const parsed = new URL(value);
    return (parsed.protocol === 'https:' || parsed.protocol === 'http:')
      && !parsed.username && !parsed.password;
  } catch { return false; }
}

function matchesDraft(contact: ProfessionalContact, draft: ProfessionalContactDraft): boolean {
  return contact.name === draft.name.trim() && contact.role === draft.role.trim()
    && contact.organization === draft.organization.trim() && contact.email === draft.email.trim()
    && contact.source_type === draft.source_type && contact.source_url === draft.source_url.trim()
    && contact.follow_up_at === draft.follow_up_at && contact.follow_up_state === draft.follow_up_state;
}

function validateList(
  profileId: string, result: Awaited<ReturnType<ProfessionalContactsClient['list']>>,
): readonly ProfessionalContact[] {
  if (!result || result.profile_id !== profileId || !Array.isArray(result.contacts)
      || result.contacts.some(contact => contact.profile_id !== profileId)) {
    throw new Error('The contacts readback did not match the selected profile.');
  }
  return result.contacts;
}

function exportContacts(value: unknown, profileId: string) {
  const data = value as {profile_id?: string};
  if (!data || data.profile_id !== profileId) {
    throw new Error('The contact export did not match the selected profile.');
  }
  const blob = new Blob([JSON.stringify(value, null, 2)], {type: 'application/json'});
  const href = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = href;
  link.download = 'professional-contacts.json';
  document.body.append(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(href);
}

export type ProfessionalContactsProps = {
  profileId: string;
  client?: ProfessionalContactsClient;
  onExport?: (value: unknown, profileId: string) => void;
};

function ProfessionalContactsProfile({
  profileId, client = defaultClient, onExport = exportContacts,
}: ProfessionalContactsProps) {
  const requestSequence = useRef(0);
  const exportScope = useRef(0);
  const [contacts, setContacts] = useState<readonly ProfessionalContact[]>([]);
  const [loading, setLoading] = useState(Boolean(profileId));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [uncertainAction, setUncertainAction] = useState<ProfessionalContactOutcomeUncertainError | null>(null);
  const [draft, setDraft] = useState<ProfessionalContactDraft>(emptyDraft);
  const [editingId, setEditingId] = useState('');
  const [linkDrafts, setLinkDrafts] = useState<Record<string, ProfessionalContactLinkDraft>>({});
  const [interactionDrafts, setInteractionDrafts] = useState<Record<string, ProfessionalContactInteractionDraft>>({});

  useLayoutEffect(() => {
    const scope = ++exportScope.current;
    return () => { exportScope.current = scope + 1; };
  }, [client, profileId]);

  async function reload(sequence = ++requestSequence.current) {
    if (!profileId) { setContacts([]); setLoading(false); return []; }
    setLoading(true);
    try {
      const result = validateList(profileId, await client.list(profileId));
      if (sequence === requestSequence.current) { setContacts(result); setLoading(false); }
      return result;
    } catch (reason) {
      if (sequence === requestSequence.current) setLoading(false);
      throw reason;
    }
  }

  useEffect(() => {
    const sequence = ++requestSequence.current;
    setContacts([]);
    setError('');
    setUncertainAction(null);
    if (!profileId) { setLoading(false); return () => { requestSequence.current++; }; }
    const pending = client.pendingAction(profileId);
    if (pending) {
      const uncertain = new ProfessionalContactOutcomeUncertainError(
        pending.operation, pending.scope_id,
        'A prior contact action is still pending durable confirmation; retry will reconcile the same action ID.');
      setUncertainAction(uncertain);
      setError(uncertain.message);
    }
    setLoading(true);
    void client.list(profileId).then(result => {
      const loaded = validateList(profileId, result);
      if (sequence === requestSequence.current) { setContacts(loaded); setLoading(false); }
    }).catch(reason => {
      if (sequence === requestSequence.current) {
        setError(reason instanceof Error ? reason.message : 'Professional contacts could not be loaded.');
        setLoading(false);
      }
    });
    return () => { requestSequence.current++; };
  }, [client, profileId]);

  function startEdit(contact: ProfessionalContact) {
    setEditingId(contact.id);
    setDraft(contactDraft(contact));
    setMessage('');
    setError('');
  }

  async function saveContact(event: React.FormEvent) {
    event.preventDefault();
    if (!profileId || !draft.name.trim()) { setError('Enter a contact name.'); return; }
    const requestedDraft = {...draft};
    const existing = contacts.find(contact => contact.id === editingId);
    setSaving(true); setError(''); setMessage('');
    try {
      const response = existing
        ? await client.update(profileId, existing.id, existing.revision, requestedDraft)
        : await client.create(profileId, requestedDraft);
      if (response.profile_id !== profileId || !response.id || (existing && response.id !== existing.id)) {
        throw new Error('The saved contact response did not match this profile and contact.');
      }
      if (!existing && !matchesDraft(response, requestedDraft)) {
        const recoveredRows = await reload();
        const recovered = recoveredRows.find(contact => contact.id === response.id);
        if (!recovered) throw new Error('The recovered contact was not present in the durable profile readback.');
        await client.confirmCreateReadback(profileId, recovered.id);
        setUncertainAction(null);
        setEditingId(recovered.id); setDraft(contactDraft(recovered));
        setMessage('The earlier create was committed and recovered. Review the saved contact before making another change.');
        return;
      }
      const readback = await reload();
      const persisted = readback.find(contact => contact.id === response.id);
      if (!persisted || !matchesDraft(persisted, requestedDraft)
          || (existing && persisted.revision < response.revision)) {
        throw new Error('The saved contact was not confirmed by the durable readback.');
      }
      if (!existing) {
        await client.confirmCreateReadback(profileId, persisted.id);
        setUncertainAction(null);
      }
      setEditingId(''); setDraft(emptyDraft);
      setMessage(`Contact saved and read back at revision ${persisted.revision}.`);
    } catch (reason) {
      if (reason instanceof ProfessionalContactOutcomeUncertainError) setUncertainAction(reason);
      else if (!existing && client.hasPendingCreateAction(profileId)) {
        setUncertainAction(new ProfessionalContactOutcomeUncertainError(
          'create', '', 'The create is awaiting exact durable readback; its action ID is retained.'));
      }
      setError(reason instanceof Error ? reason.message : 'The contact could not be confirmed.');
    } finally { setSaving(false); }
  }

  async function removeContact(contact: ProfessionalContact) {
    if (!profileId || !window.confirm(`Permanently delete ${contact.name} and its linked contact history?`)) return;
    setSaving(true); setError(''); setMessage('');
    try {
      await client.remove(profileId, contact.id);
      const readback = await reload();
      if (readback.some(row => row.id === contact.id)) {
        throw new Error('The contact still appears in the durable readback.');
      }
      if (editingId === contact.id) { setEditingId(''); setDraft(emptyDraft); }
      setMessage('Contact and linked history deleted and confirmed.');
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'The contact could not be deleted and confirmed.');
    } finally { setSaving(false); }
  }

  async function addLink(contact: ProfessionalContact) {
    const linkDraft = linkDrafts[contact.id] || emptyLink;
    if (!profileId || !linkDraft.entity_id.trim()) { setError('Enter the linked company, job, or application ID.'); return; }
    setSaving(true); setError(''); setMessage('');
    try {
      const response = await client.addLink(profileId, contact.id, {...linkDraft});
      if (response.profile_id !== profileId || response.id !== contact.id) throw new Error('The linked contact response did not match this profile.');
      const readback = await reload();
      const persisted = readback.find(row => row.id === contact.id);
      if (!persisted?.links.some(link => link.type === linkDraft.type && link.entity_id === linkDraft.entity_id.trim())) {
        throw new Error('The contact link was not confirmed by the durable readback.');
      }
      setLinkDrafts(previous => ({...previous, [contact.id]: emptyLink})); setMessage('Contact link saved and read back.');
    } catch (reason) { setError(reason instanceof Error ? reason.message : 'The contact link could not be confirmed.'); }
    finally { setSaving(false); }
  }

  async function removeLink(contact: ProfessionalContact, linkId: string) {
    setSaving(true); setError(''); setMessage('');
    try {
      await client.removeLink(profileId, contact.id, linkId);
      const readback = await reload();
      if (readback.find(row => row.id === contact.id)?.links.some(link => link.id === linkId)) {
        throw new Error('The contact link still appears in the durable readback.');
      }
      setMessage('Contact link removed and confirmed.');
    } catch (reason) { setError(reason instanceof Error ? reason.message : 'The contact link removal could not be confirmed.'); }
    finally { setSaving(false); }
  }

  async function addInteraction(contact: ProfessionalContact) {
    const interactionDraft = interactionDrafts[contact.id] || emptyInteraction;
    if (!profileId || !interactionDraft.text.trim()) { setError('Enter a note or interaction summary.'); return; }
    const requested = {...interactionDraft, text: interactionDraft.text.trim()};
    setSaving(true); setError(''); setMessage('');
    try {
      const response = await client.addInteraction(profileId, contact.id, requested);
      if (response.profile_id !== profileId || response.id !== contact.id) throw new Error('The contact history response did not match this profile.');
      const receiptInteractionId = await client.pendingNoteInteractionId(profileId, contact.id);
      const appended = response.interactions.find(entry => entry.id === receiptInteractionId
        && entry.text === requested.text && entry.kind === requested.kind
        && new Date(entry.occurred_at).getTime() === new Date(requested.occurred_at).getTime());
      const readback = await reload();
      const persisted = readback.find(row => row.id === contact.id);
      if (!appended || !persisted || persisted.profile_id !== profileId || persisted.id !== contact.id
          || !persisted.interactions.some(entry => entry.id === appended.id
            && entry.text === requested.text && entry.kind === requested.kind
            && new Date(entry.occurred_at).getTime() === new Date(requested.occurred_at).getTime())) {
        throw new Error('The exact interaction was not confirmed by the durable readback.');
      }
      await client.confirmNoteReadback(profileId, contact.id, receiptInteractionId);
      setUncertainAction(null);
      setInteractionDrafts(previous => ({...previous, [contact.id]: {
        ...emptyInteraction, occurred_at: new Date().toISOString(),
      }}));
      setMessage('Interaction saved and read back.');
    } catch (reason) {
      if (reason instanceof ProfessionalContactOutcomeUncertainError) setUncertainAction(reason);
      else if (client.hasPendingNoteAction(profileId, contact.id)) {
        setUncertainAction(new ProfessionalContactOutcomeUncertainError(
          'note', contact.id, 'The note is awaiting exact durable readback; its action ID is retained.'));
      }
      setError(reason instanceof Error ? reason.message : 'The interaction could not be confirmed.');
    }
    finally { setSaving(false); }
  }

  async function reviewDuplicate(contact: ProfessionalContact, duplicateId: string, decision: 'SAME_PERSON' | 'DISTINCT') {
    setSaving(true); setError(''); setMessage('');
    try {
      const response = await client.reviewDuplicate(profileId, contact.id, duplicateId, decision);
      if (response.profile_id !== profileId || response.id !== contact.id) throw new Error('The duplicate review response did not match this profile.');
      const readback = await reload();
      const persisted = readback.find(row => row.id === contact.id);
      if (!persisted || persisted.duplicate_candidates.some(candidate => candidate.id === duplicateId)) {
        throw new Error('The duplicate decision was not confirmed by the durable readback.');
      }
      setMessage('Duplicate review saved and read back. No records were merged automatically.');
    } catch (reason) { setError(reason instanceof Error ? reason.message : 'The duplicate review could not be confirmed.'); }
    finally { setSaving(false); }
  }

  async function downloadExport() {
    const scope = exportScope.current;
    setError(''); setMessage('');
    try {
      const result = await client.export(profileId);
      if (scope !== exportScope.current) return;
      if (result.profile_id !== profileId || result.version !== 1 || !Array.isArray(result.contacts)
          || result.contacts.some(contact => contact.profile_id !== profileId)) {
        throw new Error('The export did not match the selected profile.');
      }
      onExport(result, profileId);
      setMessage('Profile-scoped contacts and linked history exported.');
    } catch (reason) { setError(reason instanceof Error ? reason.message : 'The contact export could not be completed.'); }
  }

  return <section className="panel professional-contacts" aria-label="Professional contacts">
    <div className="toolbar"><div><h2>Professional contacts</h2>
      <p>Save contact identities, opportunity links, notes, interaction history, and follow-up state locally.</p></div>
      <button type="button" disabled={!profileId || loading || saving} onClick={() => void downloadExport()}>Export contacts and history</button>
    </div>
    {!profileId && <p role="alert">Select a profile to view professional contacts.</p>}
    {loading && <p role="status">Loading saved professional contacts…</p>}
    {error && <p role="alert">{error} {profileId && !uncertainAction && <button type="button" disabled={saving} onClick={() => { setError(''); void reload().catch(reason => setError(String(reason))); }}>Retry</button>}
      {uncertainAction && <button type="button" disabled={saving} onClick={() => {
        const confirmed = window.confirm('The previous action may have committed but cannot be confirmed. Start a separate new action with a fresh request ID?');
        if (!confirmed) {
          setMessage('No additional save request was sent. The earlier action remains unconfirmed.');
          return;
        }
        if (uncertainAction.operation === 'create') client.confirmNewCreateAction(profileId);
        else client.confirmNewNoteAction(profileId, uncertainAction.scope_id);
        setUncertainAction(null); setError('');
        setMessage('A new action is authorized. Submit again to create it with a fresh request ID.');
      }}>Confirm a separate new action</button>}</p>}
    {message && <p role="status">{message}</p>}
    <form onSubmit={event => void saveContact(event)}>
      <h3>{editingId ? 'Edit contact' : 'Add professional contact'}</h3>
      <label>Name<input required maxLength={200} value={draft.name} disabled={saving || !profileId} onChange={event => setDraft({...draft, name: event.target.value})}/></label>
      <label>Role<input maxLength={200} value={draft.role} disabled={saving || !profileId} onChange={event => setDraft({...draft, role: event.target.value})}/></label>
      <label>Organization<input maxLength={200} value={draft.organization} disabled={saving || !profileId} onChange={event => setDraft({...draft, organization: event.target.value})}/></label>
      <label>Email<input type="email" maxLength={320} value={draft.email} disabled={saving || !profileId} onChange={event => setDraft({...draft, email: event.target.value})}/></label>
      <label>Identity source<select value={draft.source_type} disabled={saving || !profileId} onChange={event => setDraft({...draft, source_type: event.target.value as ProfessionalContactDraft['source_type']})}>
        <option value="USER_ENTERED">Entered by me</option><option value="CITED_SOURCE">Cited source</option>
      </select></label>
      <label>Source URL<input type="url" maxLength={2000} value={draft.source_url} disabled={saving || !profileId} onChange={event => setDraft({...draft, source_url: event.target.value})}/></label>
      <label>Follow-up date and time<input type="datetime-local" value={draft.follow_up_at ? localDateTimeInput(new Date(draft.follow_up_at)) : ''} disabled={saving || !profileId} onChange={event => setDraft({...draft, follow_up_at: event.target.value ? toUtcTimestamp(event.target.value) : null, follow_up_state: event.target.value ? 'PLANNED' : 'NONE'})}/></label>
      <label>Follow-up state<select value={draft.follow_up_state} disabled={saving || !profileId} onChange={event => setDraft({...draft, follow_up_state: event.target.value as ProfessionalContactDraft['follow_up_state']})}>
        <option value="NONE">None</option><option value="PLANNED">Planned</option><option value="DONE">Done</option>
      </select></label>
      <button type="submit" disabled={saving || loading || !profileId || !draft.name.trim()}>{saving ? 'Saving…' : editingId ? 'Save contact changes' : 'Save contact'}</button>
      {editingId && <button type="button" disabled={saving} onClick={() => {setEditingId('');setDraft(emptyDraft);}}>Cancel edit</button>}
      <p className="muted">This saves local records only. It does not draft or send outreach.</p>
    </form>
    {!loading && profileId && !contacts.length && <p>No professional contacts are saved for this profile.</p>}
    <ul aria-label="Saved professional contacts">
      {contacts.map(contact => <li key={contact.id}>
        {(() => {
          const linkDraft = linkDrafts[contact.id] || emptyLink;
          const interactionDraft = interactionDrafts[contact.id] || emptyInteraction;
          const setLinkDraft = (change: Partial<ProfessionalContactLinkDraft>) => setLinkDrafts(previous => ({
            ...previous, [contact.id]: {...(previous[contact.id] || emptyLink), ...change},
          }));
          const setInteractionDraft = (change: Partial<ProfessionalContactInteractionDraft>) => setInteractionDrafts(previous => ({
            ...previous, [contact.id]: {...(previous[contact.id] || emptyInteraction), ...change},
          }));
          return <article aria-label={`Contact ${contact.name}`}>
          <h3>{contact.name}{contact.role ? ` — ${contact.role}` : ''}</h3>
          {contact.organization && <p>{contact.organization}</p>}{contact.email && <p>{contact.email}</p>}
          <p>Revision {contact.revision} · identity source: {contact.source_type === 'USER_ENTERED' ? 'entered by you' : 'cited source'}</p>
          {contact.source_url && (isSafeSourceUrl(contact.source_url)
            ? <p>Source: <a href={contact.source_url} rel="noreferrer">{contact.source_url}</a></p>
            : <p role="alert">The saved identity source URL is invalid and cannot be opened.</p>)}
          {contact.follow_up_at && <p>Follow-up: <time dateTime={contact.follow_up_at}>{contact.follow_up_at}</time> · {contact.follow_up_state}</p>}
          {contact.duplicate_review === 'POSSIBLE_DUPLICATE' && <section aria-label={`Duplicate review for ${contact.name}`}>
            <h4>Possible duplicate — review before deciding</h4>
            {contact.duplicate_candidates.map(candidate => <div key={candidate.id}>
              <p>Possible match: {candidate.name}</p>
              <button type="button" disabled={saving} onClick={() => void reviewDuplicate(contact, candidate.id, 'SAME_PERSON')}>Mark as same person</button>
              <button type="button" disabled={saving} onClick={() => void reviewDuplicate(contact, candidate.id, 'DISTINCT')}>Keep as distinct contacts</button>
            </div>)}
          </section>}
          <h4>Linked companies, jobs, and applications</h4>
          <ul>{contact.links.map(link => <li key={link.id}>{link.type}: {link.label || link.entity_id} <code>{link.entity_id}</code>
            <button type="button" disabled={saving} onClick={() => void removeLink(contact, link.id)}>Remove link</button>
          </li>)}</ul>
          <label>Link type<select value={linkDraft.type} disabled={saving} onChange={event => setLinkDraft({type: event.target.value as ProfessionalContactLinkDraft['type']})}>
            <option value="company">Company</option><option value="job">Job</option><option value="application">Application</option>
          </select></label>
          <label>Linked record ID<input value={linkDraft.entity_id} disabled={saving} onChange={event => setLinkDraft({entity_id: event.target.value})}/></label>
          <label>Link label<input value={linkDraft.label} maxLength={200} disabled={saving} onChange={event => setLinkDraft({label: event.target.value})}/></label>
          <button type="button" disabled={saving || !linkDraft.entity_id.trim()} onClick={() => void addLink(contact)}>Save link</button>
          <h4>Interaction history</h4>
          <ol aria-label={`Interaction history for ${contact.name}`}>
            {contact.interactions.map(entry => <li key={entry.id}><time dateTime={entry.occurred_at}>{entry.occurred_at}</time> · {entry.kind}: {entry.text}</li>)}
          </ol>
          <label>Interaction type<select value={interactionDraft.kind} disabled={saving} onChange={event => setInteractionDraft({kind: event.target.value as ProfessionalContactInteractionDraft['kind']})}>
            <option value="NOTE">Note</option><option value="MEETING">Meeting</option><option value="CALL">Call</option><option value="EMAIL">Email</option><option value="OTHER">Other</option>
          </select></label>
          <label>When<input type="datetime-local" value={interactionDraft.occurred_at ? localDateTimeInput(new Date(interactionDraft.occurred_at)) : ''} disabled={saving} onChange={event => setInteractionDraft({occurred_at: toUtcTimestamp(event.target.value)})}/></label>
          <label>Note or interaction summary<textarea maxLength={4000} value={interactionDraft.text} disabled={saving} onChange={event => setInteractionDraft({text: event.target.value})}/></label>
          <button type="button" disabled={saving || !interactionDraft.text.trim() || !interactionDraft.occurred_at} onClick={() => void addInteraction(contact)}>Add to history</button>
          <div><button type="button" disabled={saving} onClick={() => startEdit(contact)}>Edit contact</button>
            <button type="button" disabled={saving} onClick={() => void removeContact(contact)}>Delete contact and history</button></div>
          </article>;
        })()}
      </li>)}
    </ul>
    <p className="muted">Contacts and their linked notes/history are stored locally and scoped to the selected profile. Deleting a contact permanently removes its linked contact history. Export before deleting if you need a local copy.</p>
  </section>;
}

export function ProfessionalContacts(props: ProfessionalContactsProps) {
  return <ProfessionalContactsProfile key={props.profileId} {...props} />;
}
