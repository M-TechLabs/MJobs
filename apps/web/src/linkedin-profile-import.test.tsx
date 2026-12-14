// @vitest-environment jsdom
import React from 'react';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('./api', () => ({ api: vi.fn() }));
import { api } from './api';
import { LinkedInProfileImport } from './linkedin-profile-import';

const importRow = {
  id: 'import-owner', profile_id: 'owner', filename: 'profile.zip', size_bytes: 100,
  sha256: 'a'.repeat(64), created_at: '2026-12-14T00:00:00Z',
};
const pendingClaim = {
  id: 'claim-one', section: 'skills', source_file: 'skills.csv', source_field: 'Name',
  source_row: 2, kind: 'skill', original_text: 'Python', reviewed_text: null,
  state: 'PENDING' as const, text_sha256: 'b'.repeat(64), fact_id: null,
};

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}

describe('LinkedIn profile export review', () => {
  let container: HTMLDivElement;
  let root: ReturnType<typeof createRoot>;
  beforeEach(() => {
    vi.clearAllMocks();
    container = document.createElement('div');
    document.body.append(container);
    root = createRoot(container);
    vi.mocked(api).mockImplementation(async path => {
      if (path === '/profiles/owner/linkedin-exports') return { profile_id: 'owner', imports: [importRow] } as never;
      if (path === '/profiles/owner/linkedin-exports/import-owner') return { ...importRow, claims: [pendingClaim] } as never;
      throw new Error(`Unexpected API call: ${path}`);
    });
  });
  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  it('keeps an edited claim pending until explicit approval and confirms each readback', async () => {
    await act(async () => { root.render(<LinkedInProfileImport profileId="owner" saved />); });
    const openReview = [...container.querySelectorAll('button')].find(button => button.textContent === 'Review claims')!;
    await act(async () => openReview.click());
    expect(vi.mocked(api)).toHaveBeenCalledWith('/profiles/owner/linkedin-exports/import-owner');
    expect(container.querySelector('textarea')).not.toBeNull();
    expect(container.textContent).toContain('Unverified claim. Saving an edit keeps it pending');

    const textarea = container.querySelector('textarea') as HTMLTextAreaElement;
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')?.set;
      setter?.call(textarea, 'Improved Python');
      textarea.dispatchEvent(new Event('input', { bubbles: true }));
    });
    const editReadback = {
      ...pendingClaim, reviewed_text: 'Improved Python', text_sha256: 'c'.repeat(64), state: 'PENDING' as const,
    };
    vi.mocked(api).mockImplementation(async (path, init) => {
      if (path.endsWith('/review')) {
        expect(JSON.parse(String(init?.body))).toEqual({
          decision: 'EDIT', expected_text_sha256: 'b'.repeat(64), edited_text: 'Improved Python',
        });
        return { claim_id: pendingClaim.id, state: 'PENDING' } as never;
      }
      if (path === '/profiles/owner/linkedin-exports/import-owner') {
        return { ...importRow, claims: [editReadback] } as never;
      }
      if (path === '/profiles/owner/linkedin-exports') return { profile_id: 'owner', imports: [importRow] } as never;
      throw new Error(`Unexpected API call: ${path}`);
    });
    const buttons = [...container.querySelectorAll('button')];
    const saveEdit = buttons.find(button => button.textContent === 'Save edit')!;
    await act(async () => saveEdit.click());
    expect(container.querySelector('[data-claim-state="PENDING"]')).not.toBeNull();
    expect(container.textContent).toContain('Edit saved. This claim is still pending approval.');

    vi.mocked(api).mockImplementation(async (path, init) => {
      if (path.endsWith('/review')) {
        expect(JSON.parse(String(init?.body))).toEqual({
          decision: 'APPROVE', expected_text_sha256: 'c'.repeat(64), edited_text: 'Improved Python',
        });
        return { claim_id: pendingClaim.id, state: 'APPROVED', fact_id: 'fact-one' } as never;
      }
      if (path === '/profiles/owner/linkedin-exports/import-owner') {
        return { ...importRow, claims: [{ ...editReadback, state: 'APPROVED', fact_id: 'fact-one' }] } as never;
      }
      throw new Error(`Unexpected API call: ${path}`);
    });
    const approve = [...container.querySelectorAll('button')].find(button => button.textContent === 'Approve claim')!;
    await act(async () => approve.click());
    expect(container.querySelector('[data-claim-state="APPROVED"]')).not.toBeNull();
    expect(container.textContent).toContain('Approved and linked to a career fact.');
  });

  it('requires an explicit retry confirmation bound to the displayed current profile version', async () => {
    const approvingClaim = {
      ...pendingClaim, state: 'APPROVING' as const, reviewed_text: 'Python',
      decision_token: 'd'.repeat(64), expected_profile_version: 'e'.repeat(64),
      fact_id: 'fact-one',
    };
    let approved = false;
    vi.mocked(api).mockImplementation(async (path, init) => {
      if (path === '/profiles/owner/linkedin-exports') {
        return { profile_id: 'owner', imports: [importRow] } as never;
      }
      if (path === '/profiles/owner/linkedin-exports/import-owner') {
        return { ...importRow, claims: [{ ...approvingClaim, state: approved ? 'APPROVED' : 'APPROVING' }] } as never;
      }
      if (path === '/profiles/owner') return { id: 'owner', version: 'f'.repeat(64) } as never;
      if (path.endsWith('/review')) {
        expect(JSON.parse(String(init?.body))).toEqual({
          decision: 'APPROVE', expected_text_sha256: 'b'.repeat(64), edited_text: 'Python',
          confirm_retry: true, decision_token: 'd'.repeat(64),
          expected_current_profile_version: 'f'.repeat(64),
        });
        approved = true;
        return { claim_id: approvingClaim.id, state: 'APPROVED', fact_id: 'fact-one' } as never;
      }
      throw new Error(`Unexpected API call: ${path}`);
    });
    await act(async () => { root.render(<LinkedInProfileImport profileId="owner" saved />); });
    const openReview = [...container.querySelectorAll('button')].find(button => button.textContent === 'Review claims')!;
    await act(async () => { openReview.click(); });
    expect(container.querySelector('[data-claim-state="APPROVING"]')).not.toBeNull();
    expect(container.querySelector('[aria-label="Confirm approval retry"]')).toBeNull();

    const checkVersion = [...container.querySelectorAll('button')]
      .find(button => button.textContent === 'Check current profile version')!;
    await act(async () => { checkVersion.click(); });
    expect(container.textContent).toContain(`Current profile version ${'f'.repeat(64)} loaded`);
    const confirm = [...container.querySelectorAll('button')]
      .find(button => button.textContent === 'Confirm retry on this version')!;
    await act(async () => { confirm.click(); });
    expect(container.querySelector('[data-claim-state="APPROVED"]')).not.toBeNull();
    expect(container.textContent).toContain('Approved and linked to a career fact.');
    expect(vi.mocked(api).mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1);
  });

  it('does not show claim review for an unsaved profile', async () => {
    await act(async () => { root.render(<LinkedInProfileImport profileId="owner" saved={false} />); });
    expect(container.textContent).toContain('Save this career profile before importing');
    expect(vi.mocked(api)).not.toHaveBeenCalled();
  });

  it('ignores delayed old-profile import lists after a synchronous profile switch', async () => {
    const oldList = deferred<{ profile_id: string; imports: (typeof importRow)[] }>();
    const newList = deferred<{ profile_id: string; imports: (typeof importRow)[] }>();
    vi.mocked(api).mockImplementation(path => {
      if (path === '/profiles/owner/linkedin-exports') return oldList.promise as never;
      if (path === '/profiles/other/linkedin-exports') return newList.promise as never;
      throw new Error(`Unexpected API call: ${path}`);
    });
    await act(async () => { root.render(<LinkedInProfileImport profileId="owner" saved />); });
    await act(async () => { root.render(<LinkedInProfileImport profileId="other" saved />); });
    await act(async () => { newList.resolve({
      profile_id: 'other', imports: [{ ...importRow, id: 'other-import', profile_id: 'other' }],
    }); });
    await act(async () => { oldList.resolve({ profile_id: 'owner', imports: [importRow] }); });
    expect(container.querySelector('[data-import-profile="owner"]')).toBeNull();
    expect(container.querySelector('[data-import-profile="other"]')).not.toBeNull();
  });

  it('hides already loaded imports immediately when the active profile changes', async () => {
    const newList = deferred<{ profile_id: string; imports: (typeof importRow)[] }>();
    vi.mocked(api).mockImplementation(async path => {
      if (path === '/profiles/owner/linkedin-exports') return { profile_id: 'owner', imports: [importRow] } as never;
      if (path === '/profiles/other/linkedin-exports') return newList.promise as never;
      throw new Error(`Unexpected API call: ${path}`);
    });
    await act(async () => { root.render(<LinkedInProfileImport profileId="owner" saved />); });
    expect(container.querySelector('[data-import-profile="owner"]')).not.toBeNull();
    await act(async () => { root.render(<LinkedInProfileImport profileId="other" saved />); });
    expect(container.querySelector('[data-import-profile="owner"]')).toBeNull();
    await act(async () => { newList.resolve({ profile_id: 'other', imports: [] }); });
  });

  it('clears a selected file on profile change and never submits it for the new profile', async () => {
    await act(async () => { root.render(<LinkedInProfileImport profileId="owner" saved />); });
    const oldInput = container.querySelector('input[type="file"]') as HTMLInputElement;
    const file = new File(['synthetic'], 'synthetic.zip', { type: 'application/zip' });
    await act(async () => {
      Object.defineProperty(oldInput, 'files', { configurable: true, value: [file] });
      oldInput.dispatchEvent(new Event('change', { bubbles: true }));
    });
    expect([...container.querySelectorAll('button')].find(button => button.textContent === 'Import export')?.disabled).toBe(false);
    vi.mocked(api).mockImplementation(async path => {
      if (path === '/profiles/other/linkedin-exports') return { profile_id: 'other', imports: [] } as never;
      throw new Error(`Unexpected API call after profile change: ${path}`);
    });
    await act(async () => { root.render(<LinkedInProfileImport profileId="other" saved />); });
    const newInput = container.querySelector('input[type="file"]') as HTMLInputElement;
    expect(newInput).not.toBe(oldInput);
    expect(newInput.files?.length || 0).toBe(0);
    const importButton = [...container.querySelectorAll('button')].find(button => button.textContent === 'Import export')!;
    expect(importButton.disabled).toBe(true);
    await act(async () => { importButton.click(); });
    const calls = vi.mocked(api).mock.calls;
    expect(calls.map(([path]) => path)).toEqual([
      '/profiles/owner/linkedin-exports', '/profiles/other/linkedin-exports',
    ]);
    expect(calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0);
  });

  it('does not read back an old-profile upload after switching profiles while POST is pending', async () => {
    const upload = deferred<{ import: typeof importRow; claims: typeof pendingClaim[] }>();
    // The upload and list share a route; distinguish the POST explicitly.
    vi.mocked(api).mockImplementation((path, init) => {
      if (path === '/profiles/owner/linkedin-exports' && init?.method === 'POST') return upload.promise as never;
      if (path === '/profiles/owner/linkedin-exports') return Promise.resolve({ profile_id: 'owner', imports: [] }) as never;
      if (path === '/profiles/other/linkedin-exports') return Promise.resolve({ profile_id: 'other', imports: [] }) as never;
      throw new Error(`Unexpected API call: ${path}`);
    });
    await act(async () => { root.render(<LinkedInProfileImport profileId="owner" saved />); });
    const file = new File(['synthetic'], 'synthetic.zip', { type: 'application/zip' });
    const input = container.querySelector('input[type="file"]') as HTMLInputElement;
    await act(async () => {
      Object.defineProperty(input, 'files', { configurable: true, value: [file] });
      input.dispatchEvent(new Event('change', { bubbles: true }));
    });
    await act(async () => {
      [...container.querySelectorAll('button')].find(button => button.textContent === 'Import export')!.click();
    });
    expect(vi.mocked(api)).toHaveBeenCalledWith('/profiles/owner/linkedin-exports', expect.objectContaining({ method: 'POST' }));
    await act(async () => { root.render(<LinkedInProfileImport profileId="other" saved />); });
    await act(async () => { upload.resolve({ import: importRow, claims: [pendingClaim] }); });
    expect(vi.mocked(api).mock.calls.map(call => call[0])).toEqual([
      '/profiles/owner/linkedin-exports', '/profiles/owner/linkedin-exports', '/profiles/other/linkedin-exports',
    ]);
    expect(container.textContent).not.toContain('Review profile.zip');
  });

  it('ignores an old-profile detail read that resolves after a profile switch', async () => {
    const detail = deferred<typeof importRow & { claims: (typeof pendingClaim)[] }>();
    vi.mocked(api).mockImplementation(path => {
      if (path === '/profiles/owner/linkedin-exports') return Promise.resolve({
        profile_id: 'owner', imports: [importRow],
      }) as never;
      if (path === '/profiles/owner/linkedin-exports/import-owner') return detail.promise as never;
      if (path === '/profiles/other/linkedin-exports') return Promise.resolve({ profile_id: 'other', imports: [] }) as never;
      throw new Error(`Unexpected API call: ${path}`);
    });
    await act(async () => { root.render(<LinkedInProfileImport profileId="owner" saved />); });
    const openReview = [...container.querySelectorAll('button')].find(button => button.textContent === 'Review claims')!;
    await act(async () => { openReview.click(); });
    expect(vi.mocked(api)).toHaveBeenCalledWith('/profiles/owner/linkedin-exports/import-owner');
    await act(async () => { root.render(<LinkedInProfileImport profileId="other" saved />); });
    await act(async () => { detail.resolve({ ...importRow, claims: [pendingClaim] }); });
    expect(container.querySelector('[aria-label="Imported claim review"]')).toBeNull();
    expect(container.textContent).not.toContain('Review profile.zip');
    expect(vi.mocked(api).mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0);
  });
});
