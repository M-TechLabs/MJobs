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
import { Icon } from './icons';
import {
  Button,
  Dialog,
  EmptyState,
  ErrorState,
  Field,
  LedgerSection,
  PageHeader,
  RecordCell,
  RecordHeader,
  RecordRow,
  RecordTable,
  SkeletonRows,
  SplitView,
  StatusChip,
} from './ui/components';
import './professional-contacts.css';

const emptyDraft: ProfessionalContactDraft = {
  name: '', role: '', organization: '', email: '', source_type: 'USER_ENTERED', source_url: '',
  follow_up_at: null, follow_up_state: 'NONE',
};
const emptyLink: ProfessionalContactLinkDraft = {type: 'company', entity_id: '', label: ''};

function localDateTimeInput(value: Date): string {
  if (Number.isNaN(value.getTime())) return '';
  return new Date(value.getTime() - value.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
}

function toUtcTimestamp(value: string): string {
  if (!value) return '';
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? '' : parsed.toISOString();
}

function formatReadableTimestamp(value: string): string {
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return parsed.toLocaleString(undefined, {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  });
}

function formatShortDate(value: string): string {
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return parsed.toLocaleDateString(undefined, {
    month: 'short',
    day: 'numeric',
    year: 'numeric',
  });
}

function interactionKindLabel(kind: ProfessionalContact['interactions'][number]['kind']): string {
  if (kind === 'NOTE') return 'Note';
  if (kind === 'MEETING') return 'Meeting';
  if (kind === 'CALL') return 'Call';
  if (kind === 'EMAIL') return 'Email';
  if (kind === 'DUPLICATE_REVIEW') return 'Duplicate review';
  return 'Other';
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

function renderFollowUpChip(contact: ProfessionalContact) {
  if (contact.follow_up_state === 'PLANNED') {
    return <StatusChip variant="stale" icon="clock">Planned</StatusChip>;
  }
  if (contact.follow_up_state === 'DONE') {
    return <StatusChip variant="current" icon="check">Done</StatusChip>;
  }
  return <span className="contacts-muted-inline">None</span>;
}

function renderSourceChip(contact: ProfessionalContact) {
  return (
    <StatusChip variant="attribute">
      {contact.source_type === 'USER_ENTERED' ? 'Entered by you' : 'Cited source'}
    </StatusChip>
  );
}

function ProfessionalContactsProfile({
  profileId, client = defaultClient, onExport = exportContacts,
}: ProfessionalContactsProps) {
  const requestSequence = useRef(0);
  const exportScope = useRef(0);
  const rowButtonRefs = useRef<Record<string, HTMLButtonElement | null>>({});
  const [contacts, setContacts] = useState<readonly ProfessionalContact[]>([]);
  const [selectedContactId, setSelectedContactId] = useState('');
  const [dialogOpen, setDialogOpen] = useState(false);
  const [loading, setLoading] = useState(Boolean(profileId));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [nameError, setNameError] = useState('');
  const [message, setMessage] = useState('');
  const [uncertainAction, setUncertainAction] = useState<ProfessionalContactOutcomeUncertainError | null>(null);
  const [draft, setDraft] = useState<ProfessionalContactDraft>(emptyDraft);
  const [editingId, setEditingId] = useState('');
  const [linkDrafts, setLinkDrafts] = useState<Record<string, ProfessionalContactLinkDraft>>({});
  const [interactionDrafts, setInteractionDrafts] = useState<Record<string, ProfessionalContactInteractionDraft>>({});
  const [openDisclosures, setOpenDisclosures] = useState<Record<string, boolean>>({});

  const selectedContact = contacts.find(contact => contact.id === selectedContactId) || contacts[0] || null;
  const plannedFollowUps = contacts.filter(contact => contact.follow_up_state === 'PLANNED').length;
  const possibleDuplicates = contacts.filter(contact => contact.duplicate_review === 'POSSIBLE_DUPLICATE').length;

  useLayoutEffect(() => {
    const scope = ++exportScope.current;
    return () => { exportScope.current = scope + 1; };
  }, [client, profileId]);

  async function reload(sequence = ++requestSequence.current) {
    if (!profileId) { setContacts([]); setLoading(false); return []; }
    setLoading(true);
    try {
      const result = validateList(profileId, await client.list(profileId));
      if (sequence === requestSequence.current) {
        setContacts(result);
        setSelectedContactId(current => (result.some(contact => contact.id === current) ? current : result[0]?.id || ''));
        setLoading(false);
      }
      return result;
    } catch (reason) {
      if (sequence === requestSequence.current) setLoading(false);
      throw reason;
    }
  }

  useEffect(() => {
    const sequence = ++requestSequence.current;
    setContacts([]);
    setSelectedContactId('');
    setDialogOpen(false);
    setError('');
    setNameError('');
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
      if (sequence === requestSequence.current) {
        setContacts(loaded);
        setSelectedContactId(loaded[0]?.id || '');
        setLoading(false);
      }
    }).catch(reason => {
      if (sequence === requestSequence.current) {
        setError(reason instanceof Error ? reason.message : 'Professional contacts could not be loaded.');
        setLoading(false);
      }
    });
    return () => { requestSequence.current++; };
  }, [client, profileId]);

  function openCreateDialog() {
    setEditingId('');
    setDraft(emptyDraft);
    setNameError('');
    setError('');
    setMessage('');
    setDialogOpen(true);
  }

  function startEdit(contact: ProfessionalContact) {
    setSelectedContactId(contact.id);
    setEditingId(contact.id);
    setDraft(contactDraft(contact));
    setNameError('');
    setMessage('');
    setError('');
    setDialogOpen(true);
  }

  function closeDialog() {
    if (saving) return;
    setDialogOpen(false);
    setEditingId('');
    setDraft(emptyDraft);
    setNameError('');
  }

  function handleConfirmNewAction() {
    const confirmed = window.confirm(
      'The previous action may have committed but cannot be confirmed. Start a separate new action with a fresh request ID?',
    );
    if (!confirmed) {
      setMessage('No additional save request was sent. The earlier action remains unconfirmed.');
      return;
    }
    if (!uncertainAction) return;
    if (uncertainAction.operation === 'create') client.confirmNewCreateAction(profileId);
    else client.confirmNewNoteAction(profileId, uncertainAction.scope_id);
    setUncertainAction(null);
    setError('');
    setMessage('A new action is authorized. Submit again to create it with a fresh request ID.');
  }

  function handleRowKeyDown(event: React.KeyboardEvent, index: number) {
    if (!contacts.length) return;
    let nextIndex = -1;
    if (event.key === 'ArrowDown') nextIndex = (index + 1) % contacts.length;
    else if (event.key === 'ArrowUp') nextIndex = (index - 1 + contacts.length) % contacts.length;
    else if (event.key === 'Home') nextIndex = 0;
    else if (event.key === 'End') nextIndex = contacts.length - 1;
    if (nextIndex < 0) return;
    event.preventDefault();
    const next = contacts[nextIndex];
    if (!next) return;
    setSelectedContactId(next.id);
    rowButtonRefs.current[next.id]?.focus();
  }

  async function saveContact(event: React.FormEvent) {
    event.preventDefault();
    if (!profileId || !draft.name.trim()) {
      setNameError('Enter a contact name.');
      setError('Enter a contact name.');
      return;
    }
    const requestedDraft = {...draft};
    const existing = contacts.find(contact => contact.id === editingId);
    setSaving(true); setError(''); setNameError(''); setMessage('');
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
        setSelectedContactId(recovered.id);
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
      setSelectedContactId(persisted.id);
      setEditingId(''); setDraft(emptyDraft);
      setDialogOpen(false);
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
      if (editingId === contact.id) { setEditingId(''); setDraft(emptyDraft); setDialogOpen(false); }
      setSelectedContactId(readback[0]?.id || '');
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
      setLinkDrafts(previous => ({...previous, [contact.id]: emptyLink}));
      setMessage('Contact link saved and read back.');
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

  const renderAlert = () => (
    <ErrorState
      title={uncertainAction ? 'Pending contact action' : 'Contact action could not be confirmed'}
      problem={error}
      recovery={uncertainAction
        ? 'Confirm whether to start a separate new action with a fresh request ID.'
        : 'Verify local service availability, then retry.'}
      action={
        <>
          {profileId && !uncertainAction && (
            <Button
              type="button"
              variant="secondary"
              size="small"
              disabled={saving}
              onClick={() => {
                setError('');
                void reload().catch(reason => setError(reason instanceof Error ? reason.message : String(reason)));
              }}
            >
              Retry
            </Button>
          )}
          {uncertainAction && (
            <Button
              type="button"
              variant="secondary"
              size="small"
              disabled={saving}
              onClick={handleConfirmNewAction}
            >
              Confirm a separate new action
            </Button>
          )}
        </>
      }
    />
  );

  const renderContactDetail = (contact: ProfessionalContact) => {
    const linkDraft = linkDrafts[contact.id] || emptyLink;
    const interactionDraft = interactionDrafts[contact.id] || emptyInteraction;
    const setLinkDraft = (change: Partial<ProfessionalContactLinkDraft>) => setLinkDrafts(previous => ({
      ...previous, [contact.id]: {...(previous[contact.id] || emptyLink), ...change},
    }));
    const setInteractionDraft = (change: Partial<ProfessionalContactInteractionDraft>) => setInteractionDrafts(previous => ({
      ...previous, [contact.id]: {...(previous[contact.id] || emptyInteraction), ...change},
    }));
    const roleLine = [contact.role, contact.organization].filter(Boolean).join(' at ');

    return (
      <article className="contact-detail-article" aria-label={`Contact ${contact.name}`}>
        <div className="contact-detail-head">
          <div className="contact-detail-identity">
            <h3>{contact.name}</h3>
            {roleLine && <p className="contact-detail-role">{roleLine}</p>}
            {contact.email && <p className="contact-detail-email">{contact.email}</p>}
            <div className="contact-detail-chips">
              {renderSourceChip(contact)}
              <StatusChip variant="attribute">
                <span className="num">Revision {contact.revision}</span>
              </StatusChip>
              {contact.follow_up_state !== 'NONE' && renderFollowUpChip(contact)}
            </div>
          </div>
          <div className="contact-detail-actions">
            <Button type="button" variant="secondary" size="small" disabled={saving} onClick={() => startEdit(contact)}>
              Edit contact
            </Button>
            <Button type="button" variant="danger" size="small" disabled={saving} onClick={() => void removeContact(contact)}>
              Delete contact and history
            </Button>
          </div>
        </div>

        {(contact.source_url || contact.follow_up_at) && (
          <dl className="contact-detail-meta-list">
            {contact.source_url && (
              <div>
                <dt>Identity source URL</dt>
                <dd>
                  {isSafeSourceUrl(contact.source_url)
                    ? <a href={contact.source_url} rel="noreferrer">{contact.source_url}</a>
                    : <span role="alert" className="error-text">The saved identity source URL is invalid and cannot be opened.</span>}
                </dd>
              </div>
            )}
            {contact.follow_up_at && (
              <div>
                <dt>Follow-up scheduled</dt>
                <dd>
                  <time dateTime={contact.follow_up_at}>{formatReadableTimestamp(contact.follow_up_at)}</time>
                </dd>
              </div>
            )}
          </dl>
        )}

        {contact.duplicate_review === 'POSSIBLE_DUPLICATE' && (
          <section className="contact-duplicate-review" aria-label={`Duplicate review for ${contact.name}`}>
            <h4>Possible duplicate — review before deciding</h4>
            {contact.duplicate_candidates.map(candidate => (
              <div className="contact-duplicate-candidate" key={candidate.id}>
                <p>Possible match: <strong>{candidate.name}</strong></p>
                <div className="contact-duplicate-actions">
                  <Button
                    type="button"
                    variant="secondary"
                    size="small"
                    disabled={saving}
                    onClick={() => void reviewDuplicate(contact, candidate.id, 'SAME_PERSON')}
                  >
                    Mark as same person
                  </Button>
                  <Button
                    type="button"
                    variant="secondary"
                    size="small"
                    disabled={saving}
                    onClick={() => void reviewDuplicate(contact, candidate.id, 'DISTINCT')}
                  >
                    Keep as distinct contacts
                  </Button>
                </div>
              </div>
            ))}
          </section>
        )}

        <details
          key={`contact-links-${contact.id}`}
          open={Boolean(openDisclosures[`${contact.id}:links`])}
          onToggle={event => {
            const open = event.currentTarget.open;
            const key = `${contact.id}:links`;
            setOpenDisclosures(previous => (previous[key] === open ? previous : {...previous, [key]: open}));
          }}
          className="contact-disclosure contact-links-disclosure"
          data-contact-disclosure="links"
        >
          <summary className="contact-disclosure-summary">
            <span>Linked companies, jobs, and applications</span>
            <span className="contact-disclosure-meta">
              <span className="contact-subsection-count">{contact.links.length}</span>
              <Icon name="chevron" size={16} className="contact-disclosure-chevron" />
            </span>
          </summary>
          <div className="contact-disclosure-body">
            <section className="contact-subsection" aria-label={`Linked records for ${contact.name}`}>
              {contact.links.length > 0 ? (
                <ul className="contact-links-list">
                  {contact.links.map(link => (
                    <li key={link.id}>
                      <span className="contact-link-summary">
                        <span>{link.type}: {link.label || link.entity_id}</span>
                        <code>{link.entity_id}</code>
                      </span>
                      <Button
                        type="button"
                        variant="quiet"
                        size="small"
                        disabled={saving}
                        onClick={() => void removeLink(contact, link.id)}
                      >
                        Remove link
                      </Button>
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="contacts-empty-inline">No linked companies, jobs, or applications yet.</p>
              )}
              <div className="contact-inline-form">
                <div className="contact-link-grid">
                  <Field id={`contact-link-type-${contact.id}`} label="Link type">
                    <select
                      value={linkDraft.type}
                      disabled={saving}
                      onChange={event => setLinkDraft({type: event.target.value as ProfessionalContactLinkDraft['type']})}
                    >
                      <option value="company">Company</option>
                      <option value="job">Job</option>
                      <option value="application">Application</option>
                    </select>
                  </Field>
                  <Field id={`contact-link-id-${contact.id}`} label="Linked record ID">
                    <input
                      value={linkDraft.entity_id}
                      disabled={saving}
                      onChange={event => setLinkDraft({entity_id: event.target.value})}
                    />
                  </Field>
                  <Field id={`contact-link-label-${contact.id}`} label="Link label">
                    <input
                      value={linkDraft.label}
                      maxLength={200}
                      disabled={saving}
                      onChange={event => setLinkDraft({label: event.target.value})}
                    />
                  </Field>
                </div>
                <div className="contact-inline-form-actions">
                  <Button
                    type="button"
                    variant="secondary"
                    size="small"
                    disabled={saving || !linkDraft.entity_id.trim()}
                    onClick={() => void addLink(contact)}
                  >
                    Save link
                  </Button>
                </div>
              </div>
            </section>
          </div>
        </details>

        <details
          key={`contact-history-${contact.id}`}
          open={Boolean(openDisclosures[`${contact.id}:history`])}
          onToggle={event => {
            const open = event.currentTarget.open;
            const key = `${contact.id}:history`;
            setOpenDisclosures(previous => (previous[key] === open ? previous : {...previous, [key]: open}));
          }}
          className="contact-disclosure contact-history-disclosure"
          data-contact-disclosure="history"
        >
          <summary className="contact-disclosure-summary">
            <span>Interaction history</span>
            <span className="contact-disclosure-meta">
              <span className="contact-subsection-count">{contact.interactions.length}</span>
              <Icon name="chevron" size={16} className="contact-disclosure-chevron" />
            </span>
          </summary>
          <div className="contact-disclosure-body">
            <section className="contact-subsection" aria-label={`Interaction notes for ${contact.name}`}>
              <ol className="contact-history-list" aria-label={`Interaction history for ${contact.name}`}>
                {contact.interactions.map(entry => (
                  <li key={entry.id}>
                    <div className="contact-history-entry-head">
                      <StatusChip variant="attribute">{interactionKindLabel(entry.kind)}</StatusChip>
                      <time dateTime={entry.occurred_at}>{formatReadableTimestamp(entry.occurred_at)}</time>
                    </div>
                    <p className="contact-history-text">{entry.text}</p>
                  </li>
                ))}
              </ol>
              {contact.interactions.length === 0 && (
                <p className="contacts-empty-inline">No interactions recorded yet.</p>
              )}
              <div className="contact-inline-form">
                <div className="contact-interaction-grid">
                  <Field id={`contact-interaction-type-${contact.id}`} label="Interaction type">
                    <select
                      value={interactionDraft.kind}
                      disabled={saving}
                      onChange={event => setInteractionDraft({kind: event.target.value as ProfessionalContactInteractionDraft['kind']})}
                    >
                      <option value="NOTE">Note</option>
                      <option value="MEETING">Meeting</option>
                      <option value="CALL">Call</option>
                      <option value="EMAIL">Email</option>
                      <option value="OTHER">Other</option>
                    </select>
                  </Field>
                  <Field id={`contact-interaction-when-${contact.id}`} label="When">
                    <input
                      type="datetime-local"
                      value={interactionDraft.occurred_at ? localDateTimeInput(new Date(interactionDraft.occurred_at)) : ''}
                      disabled={saving}
                      onChange={event => setInteractionDraft({occurred_at: toUtcTimestamp(event.target.value)})}
                    />
                  </Field>
                </div>
                <Field id={`contact-interaction-text-${contact.id}`} label="Note or interaction summary">
                  <textarea
                    maxLength={4000}
                    value={interactionDraft.text}
                    disabled={saving}
                    onChange={event => setInteractionDraft({text: event.target.value})}
                  />
                </Field>
                <div className="contact-inline-form-actions">
                  <Button
                    type="button"
                    variant="secondary"
                    size="small"
                    disabled={saving || !interactionDraft.text.trim() || !interactionDraft.occurred_at}
                    onClick={() => void addInteraction(contact)}
                  >
                    Add to history
                  </Button>
                </div>
              </div>
            </section>
          </div>
        </details>
      </article>
    );
  };

  return (
    <section className="professional-contacts-screen" aria-label="Professional contacts">
      <PageHeader
        headingLevel={2}
        title="Professional contacts"
        description="Save contact identities, opportunity links, notes, interaction history, and follow-up state locally."
        action={
          <div className="contacts-header-actions">
            <Button
              type="button"
              variant="secondary"
              disabled={!profileId || loading || saving}
              onClick={() => void downloadExport()}
            >
              Export contacts and history
            </Button>
            <Button
              type="button"
              variant="primary"
              disabled={!profileId || loading || saving}
              onClick={openCreateDialog}
            >
              <Icon name="plus" size={16}/>
              <span>Add contact</span>
            </Button>
          </div>
        }
      />

      <dl className="contacts-scope-strip" aria-label="Contacts summary">
        <div>
          <dt>Saved contacts</dt>
          <dd className="num">{contacts.length}</dd>
        </div>
        <div>
          <dt>Follow-ups planned</dt>
          <dd className="num">{plannedFollowUps}</dd>
        </div>
        <div>
          <dt>Duplicate reviews</dt>
          <dd className="num">{possibleDuplicates}</dd>
        </div>
        <div>
          <dt>Storage</dt>
          <dd>Local profile only</dd>
        </div>
      </dl>

      {!profileId && (
        <ErrorState
          title="No profile selected"
          problem="Select a profile to view professional contacts."
          recovery="Choose an active profile in the header bar before adding or viewing contacts."
        />
      )}
      {!dialogOpen && error && renderAlert()}
      {!dialogOpen && message && (
        <div className="contacts-status-banner" role="status">
          <Icon name="check" size={16}/>
          <span>{message}</span>
        </div>
      )}

      {profileId && (
        <LedgerSection
          title="Saved contacts"
          description="Select a contact to inspect details, linked opportunities, duplicate reviews, and interaction history."
        >
          <div className="contacts-ledger-section">
            {loading ? (
              <SkeletonRows count={3}/>
            ) : contacts.length === 0 ? (
              <EmptyState
                title="No professional contacts yet"
                reason="No professional contacts are saved for this profile."
                action={
                  <Button type="button" variant="primary" disabled={saving} onClick={openCreateDialog}>
                    <Icon name="plus" size={16}/>
                    <span>Add contact</span>
                  </Button>
                }
              />
            ) : (
              <SplitView
                detailLabel={selectedContact ? `Details for ${selectedContact.name}` : 'Contact details'}
                list={
                  <div className="contacts-table-wrap">
                    <RecordTable label="Saved professional contacts">
                      <div className="contacts-table">
                        <RecordHeader columns={['Contact', 'Follow-up', 'Source']}/>
                        {contacts.map((contact, index) => {
                          const isSelected = selectedContact?.id === contact.id;
                          const secondary = [contact.role, contact.organization].filter(Boolean).join(' · ');
                          return (
                            <RecordRow
                              key={contact.id}
                              selected={isSelected}
                              onClick={() => setSelectedContactId(contact.id)}
                            >
                              <RecordCell className="contacts-cell-primary">
                                <button
                                  type="button"
                                  ref={node => { rowButtonRefs.current[contact.id] = node; }}
                                  className="contact-row-select"
                                  aria-pressed={isSelected}
                                  onClick={event => {
                                    event.stopPropagation();
                                    setSelectedContactId(contact.id);
                                  }}
                                  onKeyDown={event => handleRowKeyDown(event, index)}
                                >
                                  <span className="contact-row-name">{contact.name}</span>
                                  {secondary && <span className="contact-row-meta">{secondary}</span>}
                                  {contact.duplicate_review === 'POSSIBLE_DUPLICATE' && (
                                    <span className="contact-row-flags">
                                      <StatusChip variant="stale" icon="warning">Possible duplicate</StatusChip>
                                    </span>
                                  )}
                                </button>
                              </RecordCell>
                              <RecordCell className="contacts-cell-followup">
                                <div className="contacts-followup-cell">
                                  {renderFollowUpChip(contact)}
                                  {contact.follow_up_at && (
                                    <time className="contacts-followup-date" dateTime={contact.follow_up_at}>
                                      {formatShortDate(contact.follow_up_at)}
                                    </time>
                                  )}
                                </div>
                              </RecordCell>
                              <RecordCell className="contacts-cell-source">
                                {renderSourceChip(contact)}
                              </RecordCell>
                            </RecordRow>
                          );
                        })}
                      </div>
                    </RecordTable>
                  </div>
                }
                detail={selectedContact ? renderContactDetail(selectedContact) : null}
              />
            )}
          </div>
        </LedgerSection>
      )}

      <p className="contacts-footnote">
        Contacts and their linked notes/history are stored locally and scoped to the selected profile. Deleting a contact permanently removes its linked contact history. Export before deleting if you need a local copy.
      </p>

      <Dialog
        open={dialogOpen}
        title={editingId ? 'Edit contact' : 'Add professional contact'}
        onClose={closeDialog}
      >
        <form className="contacts-dialog-form" onSubmit={event => void saveContact(event)}>
          {dialogOpen && error && renderAlert()}
          {dialogOpen && message && (
            <div className="contacts-status-banner" role="status">
              <Icon name="check" size={16}/>
              <span>{message}</span>
            </div>
          )}
          <div className="contacts-dialog-grid">
            <Field id="contact-form-name" label="Name" error={nameError || undefined}>
              <input
                required
                maxLength={200}
                value={draft.name}
                disabled={saving || !profileId}
                onChange={event => {
                  setDraft({...draft, name: event.target.value});
                  if (nameError && event.target.value.trim()) setNameError('');
                }}
              />
            </Field>
            <Field id="contact-form-role" label="Role">
              <input
                maxLength={200}
                value={draft.role}
                disabled={saving || !profileId}
                onChange={event => setDraft({...draft, role: event.target.value})}
              />
            </Field>
            <Field id="contact-form-org" label="Organization">
              <input
                maxLength={200}
                value={draft.organization}
                disabled={saving || !profileId}
                onChange={event => setDraft({...draft, organization: event.target.value})}
              />
            </Field>
            <Field id="contact-form-email" label="Email">
              <input
                type="email"
                maxLength={320}
                value={draft.email}
                disabled={saving || !profileId}
                onChange={event => setDraft({...draft, email: event.target.value})}
              />
            </Field>
            <Field id="contact-form-source-type" label="Identity source" hint="Manual entry or cited link.">
              <select
                value={draft.source_type}
                disabled={saving || !profileId}
                onChange={event => setDraft({...draft, source_type: event.target.value as ProfessionalContactDraft['source_type']})}
              >
                <option value="USER_ENTERED">Entered by me</option>
                <option value="CITED_SOURCE">Cited source</option>
              </select>
            </Field>
            <Field id="contact-form-source-url" label="Source URL" hint="Optional http or https link.">
              <input
                type="url"
                maxLength={2000}
                value={draft.source_url}
                disabled={saving || !profileId}
                onChange={event => setDraft({...draft, source_url: event.target.value})}
              />
            </Field>
            <Field id="contact-form-follow-up-at" label="Follow-up date and time">
              <input
                type="datetime-local"
                value={draft.follow_up_at ? localDateTimeInput(new Date(draft.follow_up_at)) : ''}
                disabled={saving || !profileId}
                onChange={event => setDraft({
                  ...draft,
                  follow_up_at: event.target.value ? toUtcTimestamp(event.target.value) : null,
                  follow_up_state: event.target.value ? 'PLANNED' : 'NONE',
                })}
              />
            </Field>
            <Field id="contact-form-follow-up-state" label="Follow-up state">
              <select
                value={draft.follow_up_state}
                disabled={saving || !profileId}
                onChange={event => setDraft({...draft, follow_up_state: event.target.value as ProfessionalContactDraft['follow_up_state']})}
              >
                <option value="NONE">None</option>
                <option value="PLANNED">Planned</option>
                <option value="DONE">Done</option>
              </select>
            </Field>
          </div>
          <p className="contacts-dialog-note">
            This saves local records only. It does not draft or send outreach.
          </p>
          <div className="contacts-dialog-actions">
            <Button
              type="submit"
              variant="primary"
              loading={saving}
              disabled={saving || loading || !profileId || !draft.name.trim()}
            >
              {saving ? 'Saving…' : editingId ? 'Save contact changes' : 'Save contact'}
            </Button>
            <Button
              type="button"
              variant="secondary"
              disabled={saving}
              onClick={closeDialog}
            >
              {editingId ? 'Cancel edit' : 'Cancel'}
            </Button>
          </div>
        </form>
      </Dialog>
    </section>
  );
}

export function ProfessionalContacts(props: ProfessionalContactsProps) {
  return <ProfessionalContactsProfile key={props.profileId} {...props} />;
}
