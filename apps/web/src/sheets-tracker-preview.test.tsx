// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, within } from '@testing-library/dom';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import {
  SheetsTrackerPreview,
  type SheetsTrackerClient,
  type SheetsTrackerPlan,
  type SheetsTrackerReceipt,
  type SheetsTrackerTarget,
} from './sheets-tracker-preview';

function target(profileId: string, overrides: Partial<SheetsTrackerTarget> = {}): SheetsTrackerTarget {
  return {
    profile_id: profileId,
    configured: true,
    enabled: true,
    spreadsheet_id: 'sheet-tracker-alpha-1',
    sheet_name: 'Tracker',
    updated_at: '2026-12-18T00:00:00+00:00',
    ...overrides,
  };
}

function plan(profileId: string, overrides: Partial<SheetsTrackerPlan> = {}): SheetsTrackerPlan {
  return {
    profile_id: profileId,
    target: {
      configured: true,
      enabled: true,
      spreadsheet_id: 'sheet-tracker-alpha-1',
      sheet_name: 'Tracker',
    },
    preview_only: true,
    append_only: true,
    plan_sha256: 'a'.repeat(64),
    header_mapping: {
      company: 0, title: 1, application_url: 2,
      state: 3, created_at: null, submitted_at: null,
    },
    ambiguous_header_fields: [],
    default_headers: [
      'Company', 'Title', 'Application URL', 'Status', 'Created At', 'Submitted At',
    ],
    preserved_header_count: 6,
    existing_row_count: 0,
    proposed_rows: [{
      application_index: 0,
      cells: ['New Co', 'New Role', 'https://jobs.example.test/new/2', 'PREPARED', '', ''],
    }],
    proposed_row_count: 1,
    will_append_header_row: true,
    rows_to_append_count: 2,
    decisions: [
      {
        application_index: 0, decision: 'PROPOSED',
        reason: 'NO_EXISTING_MATCH', existing_row_indexes: [],
        proposed_row_index: 0,
      },
      {
        application_index: 1, decision: 'HELD',
        reason: 'AMBIGUOUS_COMPANY_TITLE', existing_row_indexes: [0, 1],
      },
    ],
    held_rows: [{
      application_index: 1, decision: 'HELD',
      reason: 'AMBIGUOUS_COMPANY_TITLE', existing_row_indexes: [0, 1],
    }],
    matched_count: 0,
    suppressed_count: 0,
    ...overrides,
  };
}

function receipt(profileId: string, digest: string): SheetsTrackerReceipt {
  return {
    mode: 'APPEND_ONLY',
    profile_id: profileId,
    confirmed: true,
    plan_sha256: digest,
    target: {spreadsheet_id: 'sheet-tracker-alpha-1', sheet_name: 'Tracker'},
    appended_row_count: 1,
    header_row_appended: false,
    new_application_count: 1,
    existing_row_count: 1,
    held_count: 1,
    external_rows_modified: 0,
    external_rows_deleted: 0,
    mjobs_source_of_truth: true,
    already_in_sync: false,
    recorded_at: '2026-12-18T00:00:00+00:00',
  };
}

function makeClient(overrides: Partial<SheetsTrackerClient> = {}): SheetsTrackerClient {
  return {
    readTarget: vi.fn(async profileId => target(profileId, {
      configured: false, enabled: false,
      spreadsheet_id: null, sheet_name: null, updated_at: null,
    })),
    saveTarget: vi.fn(async (profileId, settings) => target(profileId, settings)),
    previewPlan: vi.fn(async profileId => plan(profileId)),
    executeSync: vi.fn(async (profileId, _confirmed, digest) => receipt(profileId, digest)),
    ...overrides,
  };
}

let container: HTMLDivElement | undefined;
let root: Root | undefined;

beforeAll(() => {
  (globalThis as typeof globalThis & {IS_REACT_ACT_ENVIRONMENT?: boolean}).IS_REACT_ACT_ENVIRONMENT = true;
});

afterEach(async () => {
  if (root) await act(async () => root?.unmount());
  container?.remove();
  root = undefined;
  container = undefined;
  vi.restoreAllMocks();
});

async function mount(props: React.ComponentProps<typeof SheetsTrackerPreview>) {
  container?.remove();
  container = document.createElement('div');
  document.body.append(container);
  const nextRoot = createRoot(container);
  root = nextRoot;
  await act(async () => { nextRoot.render(<SheetsTrackerPreview {...props}/>); });
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
  return within(container);
}

async function flush() {
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
}

describe('SheetsTrackerPreview', () => {
  it('loads default disabled target and saves settings without contacting the sheet', async () => {
    const client = makeClient();
    const ui = await mount({profileId: 'profile-A', client});

    expect(client.readTarget).toHaveBeenCalledExactlyOnceWith('profile-A');
    expect(client.previewPlan).not.toHaveBeenCalled();
    expect(client.executeSync).not.toHaveBeenCalled();
    expect(container!.querySelectorAll('fieldset.fact')).toHaveLength(0);
    expect(ui.getByRole('status').textContent).toContain('No tracker target configured');

    fireEvent.change(ui.getByLabelText('Spreadsheet ID'), {target: {value: 'sheet-1'}});
    fireEvent.click(ui.getByLabelText('Enable append-only tracker sync'));
    fireEvent.click(ui.getByRole('button', {name: 'Save tracker target'}));
    await flush();

    expect(client.saveTarget).toHaveBeenCalledExactlyOnceWith('profile-A', {
      enabled: true, spreadsheet_id: 'sheet-1', sheet_name: 'Sheet1',
    });
    expect(container!.textContent).toContain(
      'Tracker target saved. No sheet was contacted.');
    expect(client.previewPlan).not.toHaveBeenCalled();
    expect(client.executeSync).not.toHaveBeenCalled();
  });

  it('shows mapped new rows and held rows, and requires explicit confirmation before sync', async () => {
    const client = makeClient({
      readTarget: vi.fn(async profileId => target(profileId)),
    });
    const ui = await mount({profileId: 'profile-A', client});
    expect(ui.getByRole('button', {name: 'Preview append-only plan'})).toBeTruthy();

    fireEvent.change(ui.getByLabelText('Existing sheet snapshot JSON'), {
      target: {value: '{"headers": [], "rows": []}'},
    });
    fireEvent.click(ui.getByRole('button', {name: 'Preview append-only plan'}));
    await flush();

    expect(client.previewPlan).toHaveBeenCalledExactlyOnceWith('profile-A', {headers: [], rows: []});
    expect(client.executeSync).not.toHaveBeenCalled();
    expect(container!.textContent).toContain('1 new row to append');
    expect(container!.textContent).toContain('1 held for review');
    expect(container!.textContent).toContain('safe default headers will be created');
    expect(container!.textContent).toContain('Header mapping: company → column 1');
    expect(ui.getByLabelText('Held rows').textContent).toContain('AMBIGUOUS_COMPANY_TITLE');

    const syncButton = ui.getByRole('button', {name: 'Confirm append-only sync'}) as HTMLButtonElement;
    expect(syncButton.disabled).toBe(true);
    fireEvent.click(syncButton);
    await flush();
    expect(client.executeSync).not.toHaveBeenCalled();

    fireEvent.click(ui.getByLabelText('I reviewed this plan and confirm appending only these rows'));
    expect(syncButton.disabled).toBe(false);
    fireEvent.click(syncButton);
    await flush();

    expect(client.executeSync).toHaveBeenCalledExactlyOnceWith('profile-A', true, 'a'.repeat(64));
    expect(container!.textContent).toContain('Sanitized sync receipt');
    expect(container!.textContent).toContain('Appended 1 row to Tracker.');
    expect(container!.textContent).toContain('0 external rows modified');
    expect(container!.textContent).toContain('MJobs remains the source of truth');
    expect(container!.textContent).not.toContain('PRIVATE_GOOGLE_TOKEN_LEAK');
  });

  it('rejects invalid snapshot JSON locally without any client call', async () => {
    const client = makeClient({
      readTarget: vi.fn(async profileId => target(profileId)),
    });
    const ui = await mount({profileId: 'profile-A', client});
    fireEvent.change(ui.getByLabelText('Existing sheet snapshot JSON'), {
      target: {value: 'not json'},
    });
    fireEvent.click(ui.getByRole('button', {name: 'Preview append-only plan'}));
    await flush();
    expect(client.previewPlan).not.toHaveBeenCalled();
    expect(ui.getByRole('alert').textContent).toContain(
      'Snapshot must be JSON with only headers and rows arrays.');
  });

  it('redacts provider errors and never claims a write occurred', async () => {
    const client = makeClient({
      readTarget: vi.fn(async profileId => target(profileId)),
      previewPlan: vi.fn(async () => {
        throw Object.assign(new Error('PRIVATE_GOOGLE_TOKEN_LEAK'), {
          status: 502, code: 'SHEETS_TRACKER_TRANSPORT_FAILED',
        });
      }),
    });
    const ui = await mount({profileId: 'profile-A', client});
    fireEvent.click(ui.getByRole('button', {name: 'Preview append-only plan'}));
    await flush();
    const alert = ui.getByRole('alert').textContent || '';
    expect(alert).not.toContain('PRIVATE_GOOGLE_TOKEN_LEAK');
    expect(alert).toContain('Check the sheet before retrying; the append outcome may be unknown.');
    expect(client.executeSync).not.toHaveBeenCalled();
  });

  it('resets state on profile switch and ignores late responses from the previous profile', async () => {
    let resolveFirst!: (value: SheetsTrackerTarget) => void;
    const readTarget = vi.fn((profileId: string) => {
      if (profileId === 'profile-A') {
        return new Promise<SheetsTrackerTarget>(resolve => { resolveFirst = resolve; });
      }
      return Promise.resolve(target('profile-B', {
        spreadsheet_id: 'sheet-B', sheet_name: 'SheetB',
      }));
    });
    const client = makeClient({readTarget});
    const ui = await mount({profileId: 'profile-A', client});
    expect(ui.getByRole('status').textContent).toContain('Loading tracker target');
    expect(readTarget).toHaveBeenCalledWith('profile-A');

    await act(async () => {
      root!.render(<SheetsTrackerPreview profileId="profile-B" client={client}/>);
    });
    await flush();
    expect(readTarget).toHaveBeenCalledWith('profile-B');
    expect(container!.textContent).toContain('sheet-B');
    expect(container!.textContent).not.toContain('sheet-A');

    await act(async () => {
      resolveFirst(target('profile-A', {
        spreadsheet_id: 'sheet-A', sheet_name: 'SheetA',
      }));
    });
    await flush();
    expect(container!.textContent).toContain('sheet-B');
    expect(container!.textContent).not.toContain('sheet-A');
  });

  it('renders a select-profile state without requesting a target', () => {
    const client = makeClient();
    const rendered = renderToStaticMarkup(<SheetsTrackerPreview client={client}/>);
    expect(rendered).toContain('Select a profile to configure an optional tracker target.');
    expect(rendered).toContain('Google Sheets tracker sync (append-only)');
    expect(client.readTarget).not.toHaveBeenCalled();
  });
});
