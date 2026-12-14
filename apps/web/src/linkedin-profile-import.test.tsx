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
    await act(async () => container.querySelector('button')?.click());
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

  it('does not show claim review for an unsaved profile', async () => {
    await act(async () => { root.render(<LinkedInProfileImport profileId="owner" saved={false} />); });
    expect(container.textContent).toContain('Save this career profile before importing');
    expect(vi.mocked(api)).not.toHaveBeenCalled();
  });
});
