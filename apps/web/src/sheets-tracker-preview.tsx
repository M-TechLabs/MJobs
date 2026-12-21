import React, { useEffect, useRef, useState } from 'react';
import { api } from './api';

export type SheetsTrackerTarget = {
  profile_id: string;
  configured: boolean;
  enabled: boolean;
  spreadsheet_id: string | null;
  sheet_name: string | null;
  updated_at: string | null;
};

export type SheetsTrackerTargetSettings = {
  enabled: boolean;
  spreadsheet_id: string;
  sheet_name: string;
};

export type SheetsTrackerSnapshot = {
  headers: unknown[];
  rows: unknown[][];
};

export type SheetsTrackerDecision = {
  application_index: number;
  decision: 'MATCHED' | 'HELD' | 'SUPPRESSED' | 'PROPOSED';
  reason: string;
  existing_row_indexes: number[];
  prior_application_indexes?: number[];
  proposed_row_index?: number;
};

export type SheetsTrackerPlan = {
  profile_id: string;
  target: {
    configured: boolean;
    enabled: boolean;
    spreadsheet_id: string;
    sheet_name: string;
  };
  preview_only: true;
  append_only: true;
  plan_sha256: string;
  header_mapping: Record<string, number | null>;
  ambiguous_header_fields: string[];
  default_headers: string[] | null;
  preserved_header_count: number;
  existing_row_count: number;
  proposed_rows: {application_index: number; cells: string[]}[];
  proposed_row_count: number;
  will_append_header_row: boolean;
  rows_to_append_count: number;
  decisions: SheetsTrackerDecision[];
  held_rows: SheetsTrackerDecision[];
  matched_count: number;
  suppressed_count: number;
};

export type SheetsTrackerReceipt = {
  mode: 'APPEND_ONLY';
  profile_id: string;
  confirmed: true;
  plan_sha256: string;
  target: {spreadsheet_id: string; sheet_name: string};
  appended_row_count: number;
  header_row_appended: boolean;
  new_application_count: number;
  existing_row_count: number;
  held_count: number;
  external_rows_modified: 0;
  external_rows_deleted: 0;
  mjobs_source_of_truth: true;
  already_in_sync: boolean;
  recorded_at: string;
};

export type SheetsTrackerClient = {
  readTarget(profileId: string): Promise<SheetsTrackerTarget>;
  saveTarget(profileId: string, settings: SheetsTrackerTargetSettings): Promise<SheetsTrackerTarget>;
  previewPlan(profileId: string, snapshot: SheetsTrackerSnapshot): Promise<SheetsTrackerPlan>;
  executeSync(profileId: string, confirmed: boolean, planSha256: string): Promise<SheetsTrackerReceipt>;
};

function profilePath(profileId: string): string {
  return `/profiles/${encodeURIComponent(profileId)}/sheets-tracker`;
}

export function createSheetsTrackerClient(): SheetsTrackerClient {
  return {
    readTarget: profileId =>
      api<SheetsTrackerTarget>(`${profilePath(profileId)}/target`),
    saveTarget: (profileId, settings) =>
      api<SheetsTrackerTarget>(`${profilePath(profileId)}/target`, {
        method: 'PUT',
        body: JSON.stringify(settings),
      }),
    previewPlan: (profileId, snapshot) =>
      api<SheetsTrackerPlan>(`${profilePath(profileId)}/plan`, {
        method: 'POST',
        body: JSON.stringify(snapshot),
      }),
    executeSync: (profileId, confirmed, planSha256) =>
      api<SheetsTrackerReceipt>(`${profilePath(profileId)}/sync`, {
        method: 'POST',
        body: JSON.stringify({confirmed, expected_plan_sha256: planSha256}),
      }),
  };
}

const defaultClient = createSheetsTrackerClient();
const DEFAULT_SNAPSHOT = '{"headers": [], "rows": []}';

type Draft = SheetsTrackerTargetSettings;
const EMPTY_DRAFT: Draft = {enabled: false, spreadsheet_id: '', sheet_name: 'Sheet1'};

function errorDetails(error: unknown): {status?: number; code?: string} {
  if (typeof error !== 'object' || error === null) return {};
  const candidate = error as {status?: unknown; code?: unknown};
  return {
    status: typeof candidate.status === 'number' ? candidate.status : undefined,
    code: typeof candidate.code === 'string' ? candidate.code : undefined,
  };
}

function messageForError(error: unknown): string {
  const {status, code} = errorDetails(error);
  if (code === 'SHEETS_TRACKER_CONFIRMATION_REQUIRED') {
    return 'Explicit confirmation is required before any append.';
  }
  if (code === 'SHEETS_TRACKER_PLAN_STALE') {
    return 'The sheet changed after this preview. Preview again; nothing was appended.';
  }
  if (code === 'SHEETS_TRACKER_TARGET_DISABLED') {
    return 'Enable a saved tracker target before previewing or syncing.';
  }
  if (code === 'SHEETS_TRACKER_TRANSPORT_UNAVAILABLE') {
    return 'No append-only Sheets transport is configured; sync was not attempted.';
  }
  if (status === 404) return 'This profile or tracker target is not available.';
  if (status === 413) return 'The sheet snapshot is too large to preview.';
  if (status === 422) return 'Check the tracker target or snapshot values and try again.';
  return 'The tracker request failed. Check the sheet before retrying; the append outcome may be unknown.';
}

export type SheetsTrackerPreviewProps = {
  profileId?: string;
  busy?: boolean;
  client?: SheetsTrackerClient;
};

export function SheetsTrackerPreview({
  profileId,
  busy = false,
  client = defaultClient,
}: SheetsTrackerPreviewProps) {
  const [target, setTarget] = useState<SheetsTrackerTarget | null>(null);
  const [draft, setDraft] = useState<Draft>(EMPTY_DRAFT);
  const [snapshotText, setSnapshotText] = useState(DEFAULT_SNAPSHOT);
  const [plan, setPlan] = useState<SheetsTrackerPlan | null>(null);
  const [confirmed, setConfirmed] = useState(false);
  const [receipt, setReceipt] = useState<SheetsTrackerReceipt | null>(null);
  const [loading, setLoading] = useState(false);
  const [working, setWorking] = useState<'saving' | 'previewing' | 'syncing' | null>(null);
  const [feedback, setFeedback] = useState<{kind: 'status' | 'alert'; message: string} | null>(null);
  const sequence = useRef(0);
  const isBusy = busy || working !== null;

  useEffect(() => {
    const current = ++sequence.current;
    setTarget(null);
    setDraft(EMPTY_DRAFT);
    setSnapshotText(DEFAULT_SNAPSHOT);
    setPlan(null);
    setConfirmed(false);
    setReceipt(null);
    setFeedback(null);
    setWorking(null);
    if (!profileId) {
      setLoading(false);
      return;
    }
    setLoading(true);
    void client.readTarget(profileId).then(result => {
      if (sequence.current !== current) return;
      if (result.profile_id !== profileId) {
        setFeedback({kind: 'alert', message: 'Tracker settings did not match the selected profile.'});
        setLoading(false);
        return;
      }
      setTarget(result);
      setDraft({
        enabled: result.enabled,
        spreadsheet_id: result.spreadsheet_id ?? '',
        sheet_name: result.sheet_name ?? 'Sheet1',
      });
      setLoading(false);
    }).catch((error: unknown) => {
      if (sequence.current !== current) return;
      setFeedback({kind: 'alert', message: messageForError(error)});
      setLoading(false);
    });
    return () => { sequence.current += 1; };
  }, [profileId, client]);

  async function saveTarget() {
    if (!profileId || isBusy) return;
    const current = sequence.current;
    setWorking('saving');
    setFeedback({kind: 'status', message: 'Saving tracker target…'});
    try {
      const saved = await client.saveTarget(profileId, {
        enabled: draft.enabled,
        spreadsheet_id: draft.spreadsheet_id.trim(),
        sheet_name: draft.sheet_name.trim(),
      });
      if (sequence.current !== current) return;
      if (saved.profile_id !== profileId) throw new Error('SHEETS_TRACKER_SCOPE_MISMATCH');
      setTarget(saved);
      setDraft({
        enabled: saved.enabled,
        spreadsheet_id: saved.spreadsheet_id ?? '',
        sheet_name: saved.sheet_name ?? 'Sheet1',
      });
      setPlan(null);
      setConfirmed(false);
      setReceipt(null);
      setFeedback({kind: 'status', message: 'Tracker target saved. No sheet was contacted.'});
    } catch (error: unknown) {
      if (sequence.current !== current) return;
      setFeedback({kind: 'alert', message: messageForError(error)});
    } finally {
      if (sequence.current === current) setWorking(null);
    }
  }

  async function previewPlan() {
    if (!profileId || isBusy || !target?.configured || !target.enabled) return;
    let snapshot: SheetsTrackerSnapshot;
    try {
      const parsed: unknown = JSON.parse(snapshotText);
      if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
        throw new Error('SHEETS_TRACKER_SNAPSHOT_INVALID');
      }
      const record = parsed as Record<string, unknown>;
      if (Object.keys(record).length !== 2
          || !Array.isArray(record.headers) || !Array.isArray(record.rows)
          || !record.rows.every(Array.isArray)) {
        throw new Error('SHEETS_TRACKER_SNAPSHOT_INVALID');
      }
      snapshot = {headers: record.headers, rows: record.rows as unknown[][]};
    } catch {
      setFeedback({kind: 'alert', message: 'Snapshot must be JSON with only headers and rows arrays.'});
      return;
    }
    const current = sequence.current;
    setWorking('previewing');
    setFeedback({kind: 'status', message: 'Building append-only plan…'});
    try {
      const result = await client.previewPlan(profileId, snapshot);
      if (sequence.current !== current) return;
      if (result.profile_id !== profileId) throw new Error('SHEETS_TRACKER_SCOPE_MISMATCH');
      setPlan(result);
      setConfirmed(false);
      setReceipt(null);
      setFeedback({
        kind: 'status',
        message: `Previewed ${result.proposed_row_count} new row${result.proposed_row_count === 1 ? '' : 's'} to append. No sheet was contacted.`,
      });
    } catch (error: unknown) {
      if (sequence.current !== current) return;
      setFeedback({kind: 'alert', message: messageForError(error)});
    } finally {
      if (sequence.current === current) setWorking(null);
    }
  }

  async function syncPlan() {
    if (!profileId || isBusy || !plan || !confirmed || plan.proposed_row_count === 0) return;
    const current = sequence.current;
    setWorking('syncing');
    setFeedback({kind: 'status', message: 'Appending only the confirmed new rows…'});
    try {
      const saved = await client.executeSync(profileId, true, plan.plan_sha256);
      if (sequence.current !== current) return;
      if (saved.profile_id !== profileId || saved.plan_sha256 !== plan.plan_sha256) {
        throw new Error('SHEETS_TRACKER_SCOPE_MISMATCH');
      }
      setReceipt(saved);
      setPlan(null);
      setConfirmed(false);
      setFeedback({
        kind: 'status',
        message: `Appended ${saved.appended_row_count} row${saved.appended_row_count === 1 ? '' : 's'}. Existing rows were not modified or deleted.`,
      });
    } catch (error: unknown) {
      if (sequence.current !== current) return;
      setFeedback({kind: 'alert', message: messageForError(error)});
    } finally {
      if (sequence.current === current) setWorking(null);
    }
  }

  return <section className="panel" aria-labelledby="sheets-tracker-title" aria-busy={isBusy}>
    <h2 id="sheets-tracker-title">Google Sheets tracker sync (append-only)</h2>
    <p>Optionally mirror new MJobs applications into an external tracker sheet. MJobs remains the source of truth; existing external rows are never edited or deleted.</p>
    {!profileId && <p role="status">Select a profile to configure an optional tracker target.</p>}
    {profileId && loading && <p role="status">Loading tracker target…</p>}
    {profileId && !loading && <>
      <section className="fact" aria-label="Optional connection">
        <h3>Optional connection</h3>
        <p role="status">{target?.configured
          ? `Saved target: ${target.spreadsheet_id} · ${target.sheet_name} · ${target.enabled ? 'enabled' : 'disabled'}.`
          : 'No tracker target configured. Default: disabled, no network.'}</p>
        <label className="consent"><input
          type="checkbox"
          aria-label="Enable append-only tracker sync"
          checked={draft.enabled}
          disabled={isBusy}
          onChange={event => setDraft(current => ({...current, enabled: event.target.checked}))}
        /> Enable append-only tracker sync</label>
        <label>Spreadsheet ID<input
          aria-label="Spreadsheet ID"
          maxLength={128}
          value={draft.spreadsheet_id}
          disabled={isBusy}
          onChange={event => setDraft(current => ({...current, spreadsheet_id: event.target.value}))}
        /></label>
        <label>Sheet name<input
          aria-label="Sheet name"
          maxLength={128}
          value={draft.sheet_name}
          disabled={isBusy}
          onChange={event => setDraft(current => ({...current, sheet_name: event.target.value}))}
        /></label>
        <button
          type="button"
          disabled={isBusy || !draft.spreadsheet_id.trim() || !draft.sheet_name.trim()}
          onClick={() => void saveTarget()}
        >{working === 'saving' ? 'Saving target…' : 'Save tracker target'}</button>
        <p className="muted">Only the target spreadsheet ID and sheet name are stored. No credentials are accepted or stored here, and saving makes no network call.</p>
      </section>
      <section className="fact" aria-label="Compare sheet snapshot">
        <h3>Preview new rows</h3>
        <p className="muted">Provide the existing sheet headers and rows as local JSON. Preview performs no network call and no writes.</p>
        <label>Existing sheet snapshot JSON<textarea
          aria-label="Existing sheet snapshot JSON"
          maxLength={1048576}
          value={snapshotText}
          disabled={isBusy}
          onChange={event => setSnapshotText(event.target.value)}
        /></label>
        <button
          type="button"
          disabled={isBusy || !target?.configured || !target.enabled}
          onClick={() => void previewPlan()}
        >{working === 'previewing' ? 'Building plan…' : 'Preview append-only plan'}</button>
      </section>
      {plan && <section className="fact" aria-label="Append-only sync plan">
        <h3>Append-only plan</h3>
        <p role="status">{plan.proposed_row_count} new row{plan.proposed_row_count === 1 ? '' : 's'} to append · {plan.held_rows.length} held for review · {plan.existing_row_count} existing row{plan.existing_row_count === 1 ? '' : 's'} preserved</p>
        {plan.default_headers && <p>Empty sheet: safe default headers will be created ({plan.default_headers.join(', ')}).</p>}
        <p>Header mapping: {Object.entries(plan.header_mapping).map(([field, index]) => `${field} → ${index === null ? 'unmapped' : `column ${index + 1}`}`).join(' · ')}</p>
        {plan.ambiguous_header_fields.length > 0 && <p role="note">Ambiguous headers: {plan.ambiguous_header_fields.join(', ')}. Affected rows are held.</p>}
        {plan.proposed_rows.length > 0 && <ul aria-label="New rows to append">{plan.proposed_rows.map(row =>
          <li key={row.application_index}>Application {row.application_index + 1}: {row.cells.map(cell => cell || '—').join(' | ')}</li>)}</ul>}
        {plan.held_rows.length > 0 && <>
          <h4>Rows held for review</h4>
          <ul aria-label="Held rows">{plan.held_rows.map(row =>
            <li key={`${row.application_index}:${row.reason}`}>Application {row.application_index + 1}: {row.reason}</li>)}</ul>
        </>}
        {plan.proposed_row_count === 0
          ? <p role="status">Nothing new to append.</p>
          : <>
            <label className="consent"><input
              type="checkbox"
              aria-label="I reviewed this plan and confirm appending only these rows"
              checked={confirmed}
              disabled={isBusy}
              onChange={event => setConfirmed(event.target.checked)}
            /> I reviewed this plan and confirm appending only these rows</label>
            <button
              type="button"
              className="primary"
              disabled={isBusy || !confirmed}
              onClick={() => void syncPlan()}
            >{working === 'syncing' ? 'Appending rows…' : 'Confirm append-only sync'}</button>
            <p className="muted">Only new rows are appended. Existing rows are never edited or deleted. Any sheet change after preview rejects this plan.</p>
          </>}
      </section>}
      {receipt && <section className="fact" aria-label="Sync receipt">
        <h3>Sanitized sync receipt</h3>
        <p role="status">Appended {receipt.appended_row_count} row{receipt.appended_row_count === 1 ? '' : 's'} to {receipt.target.sheet_name}. Header row {receipt.header_row_appended ? 'created' : 'not created'}. {receipt.held_count} held · {receipt.external_rows_modified} external rows modified · {receipt.external_rows_deleted} external rows deleted.</p>
        <p className="muted">Mode {receipt.mode}. MJobs remains the source of truth. Recorded {receipt.recorded_at}. Plan {receipt.plan_sha256.slice(0, 12)}…</p>
      </section>}
      {feedback && <p role={feedback.kind} aria-live="polite">{feedback.message}</p>}
    </>}
  </section>;
}
