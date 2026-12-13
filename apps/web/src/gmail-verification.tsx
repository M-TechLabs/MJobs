import { useEffect, useRef, useState } from 'react';
import { api } from './api';

type ProfileConnection = { profile_id: string; configured: boolean; masked?: string };
export type GmailConnection = ProfileConnection & { client_configured: boolean };
export type GmailCandidate = {
  sender: string;
  subject: string;
  received_at: string;
  code: string;
  link: string;
};
export type GmailScan = {
  profile_id: string;
  application_id: string;
  headers_scanned: number;
  candidates: GmailCandidate[];
};
export type GmailVerificationClient = {
  load: (profileId: string) => Promise<GmailConnection>;
  save: (profileId: string, refreshToken: string) => Promise<ProfileConnection>;
  disconnect: (profileId: string) => Promise<ProfileConnection & { revocation_status: string }>;
  scan: (profileId: string, applicationId: string) => Promise<GmailScan>;
};

const connectionPath = (profileId: string) =>
  '/profiles/' + encodeURIComponent(profileId) + '/gmail-verification';

export const gmailVerificationClient: GmailVerificationClient = {
  load: profileId => api<GmailConnection>(connectionPath(profileId)),
  save: (profileId, refreshToken) => api<ProfileConnection>(connectionPath(profileId), {
    method: 'PUT', body: JSON.stringify({ refresh_token: refreshToken }),
  }),
  disconnect: profileId => api<ProfileConnection & { revocation_status: string }>(
    connectionPath(profileId), { method: 'DELETE' },
  ),
  scan: (profileId, applicationId) => api<GmailScan>(
    '/profiles/' + encodeURIComponent(profileId) + '/applications/' +
      encodeURIComponent(applicationId) + '/gmail-verification/scan',
    { method: 'POST' },
  ),
};

type Props = {
  profileId: string;
  applicationId: string;
  disabled?: boolean;
  client?: GmailVerificationClient;
  copyText?: (text: string) => Promise<void>;
};
const copyToClipboard = (text: string) => navigator.clipboard.writeText(text);

export function GmailVerificationPanel(props: Props) {
  return <ScopedGmailVerification key={JSON.stringify([props.profileId, props.applicationId])} {...props} />;
}

function ScopedGmailVerification({
  profileId, applicationId, disabled = false,
  client = gmailVerificationClient, copyText = copyToClipboard,
}: Props) {
  const [connection, setConnection] = useState<GmailConnection | null>(null);
  const [refreshToken, setRefreshToken] = useState('');
  const [consent, setConsent] = useState(false);
  const [candidates, setCandidates] = useState<GmailCandidate[]>([]);
  const [pending, setPending] = useState('Reading connection status');
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  const live = useRef(true);
  const inFlight = useRef(false);

  function checkedConnection(value: GmailConnection) {
    if (value.profile_id !== profileId || typeof value.configured !== 'boolean' ||
        typeof value.client_configured !== 'boolean') throw new Error('GMAIL_SCOPE_MISMATCH');
    return value;
  }

  useEffect(() => {
    live.current = true;
    let current = true;
    inFlight.current = true;
    void client.load(profileId).then(value => {
      if (current) setConnection(checkedConnection(value));
    }).catch(() => {
      if (current) setError('Could not read this profile’s Gmail connection.');
    }).finally(() => {
      if (current) { inFlight.current = false; setPending(''); }
    });
    return () => { current = false; live.current = false; };
  }, [client, profileId]);

  async function run(label: string, operation: () => Promise<void>) {
    if (disabled || inFlight.current) return;
    inFlight.current = true;
    setPending(label); setNotice(''); setError('');
    try { await operation(); }
    catch { if (live.current) setError('Gmail verification could not complete. Check the connection and try again.'); }
    finally { if (live.current) { inFlight.current = false; setPending(''); } }
  }

  async function save() {
    if (!connection?.client_configured || !consent || !refreshToken.trim()) return;
    const token = refreshToken.trim();
    setRefreshToken(''); setConsent(false);
    await run('Saving Gmail connection', async () => {
      const saved = await client.save(profileId, token);
      if (saved.profile_id !== profileId || saved.configured !== true)
        throw new Error('GMAIL_SCOPE_MISMATCH');
      if (live.current) {
        setConnection({ ...connection, ...saved });
        setCandidates([]);
        setNotice('Connection saved for this profile. Read-only permissions are checked before scanning.');
      }
    });
  }

  async function disconnect() {
    await run('Removing Gmail connection', async () => {
      const result = await client.disconnect(profileId);
      if (result.profile_id !== profileId || result.configured !== false)
        throw new Error('GMAIL_SCOPE_MISMATCH');
      if (live.current) {
        setConnection(current => current ? { ...current, configured: false } : null);
        setCandidates([]); setRefreshToken(''); setConsent(false);
        setNotice(result.revocation_status === 'REVOKED' ? 'Gmail connection removed.' :
          'Local connection removed. Provider revocation was not confirmed.');
      }
    });
  }

  async function scan() {
    if (!connection?.configured) return;
    setCandidates([]);
    await run('Scanning recent verification messages', async () => {
      const result = await client.scan(profileId, applicationId);
      if (result.profile_id !== profileId || result.application_id !== applicationId ||
          !Number.isInteger(result.headers_scanned) || result.headers_scanned < 0 ||
          result.headers_scanned > 10 || !Array.isArray(result.candidates) ||
          result.candidates.length > 10 || result.candidates.some(candidate =>
            !['sender', 'subject', 'received_at', 'code', 'link'].every(field =>
              typeof candidate[field as keyof GmailCandidate] === 'string')))
        throw new Error('GMAIL_SCOPE_MISMATCH');
      if (live.current) {
        setCandidates(result.candidates);
        setNotice(result.candidates.length
          ? 'Review the sender, time and destination before using a candidate.'
          : 'No plausible verification code or link was found in this bounded scan.');
      }
    });
  }

  const blocked = disabled || !!pending;
  return <section className="panel" aria-label="Read-only mailbox verification">
    <h3>Find a recent verification code</h3>
    <p>When you start a scan, MJobs requests headers from up to 10 recent messages through Google’s Gmail service. If headers match
      verification patterns, MJobs may fetch those message bodies to look for a code or link.
      Results appear here for your review. The scan leaves your mailbox messages unchanged.
      Choose what to copy and complete the verification yourself.</p>
    {pending && <p role="status">{pending}</p>}
    {error && <p role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {connection && !connection.client_configured &&
      <p>Gmail has not been enabled for this workspace. Ask the workspace owner to configure the connection.</p>}
    {connection?.client_configured && <details>
      <summary>{connection.configured ? 'Replace the profile’s Gmail connection' : 'Connect this profile’s Gmail mailbox'}</summary>
      <p>Use a refresh token issued to this workspace with only the Gmail read-only permission.
        The token is encrypted on the server and is never read back into this page.</p>
      <label>Read-only Gmail refresh token
        <input type="password" autoComplete="off" maxLength={4096} value={refreshToken}
          disabled={blocked} onChange={event => setRefreshToken(event.target.value)} />
      </label>
      <label><input type="checkbox" checked={consent} disabled={blocked}
        onChange={event => setConsent(event.target.checked)} />I authorize read-only access to this mailbox</label>
      <button type="button" disabled={blocked || !consent || !refreshToken.trim()}
        onClick={() => { void save(); }}>Save Gmail connection</button>
    </details>}
    <div className="toolbar">
      <button type="button" disabled={blocked || !connection?.configured}
        onClick={() => { void scan(); }}>Scan recent verification messages</button>
      {connection?.configured && <button type="button" disabled={blocked}
        onClick={() => { void disconnect(); }}>Disconnect Gmail</button>}
      <button type="button" disabled={blocked} onClick={() => {
        void run('Reading connection status', async () => {
          const result = checkedConnection(await client.load(profileId));
          if (live.current) setConnection(result);
        });
      }}>Refresh Gmail connection status</button>
    </div>
    {candidates.length > 0 && <ol aria-label="Verification candidates">
      {candidates.map((candidate, index) => <li key={index} className="provenance">
        <p><strong>From:</strong> {candidate.sender}</p>
        <p><strong>Subject:</strong> {candidate.subject}</p>
        <p><strong>Received:</strong> <time dateTime={candidate.received_at}>{candidate.received_at}</time></p>
        {candidate.code && <div><p><strong>Code:</strong> <code>{candidate.code}</code></p>
          <button type="button" disabled={blocked} onClick={() => {
            void run('Copying verification code', async () => {
              await copyText(candidate.code);
              if (live.current) setNotice('Code copied. Continue verification yourself.');
            });
          }}>Copy code {index + 1}</button></div>}
        {candidate.link && <div>
          <label>Verification destination {index + 1}
            <input readOnly value={candidate.link} />
          </label>
          <button type="button" disabled={blocked} onClick={() => {
            void run('Copying verification link', async () => {
              await copyText(candidate.link);
              if (live.current) setNotice('Link copied. Check the destination before opening it yourself.');
            });
          }}>Copy link {index + 1}</button></div>}
      </li>)}
    </ol>}
  </section>;
}
