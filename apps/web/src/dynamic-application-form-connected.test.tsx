// @vitest-environment jsdom

import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { describe, expect, it, vi } from 'vitest';
import {
  type DynamicApplicationFieldsClient,
  DynamicApplicationFormConnected,
  clearDynamicApplicationFormDeviceDraft,
  loadDynamicApplicationFormDeviceDraft,
  dynamicApplicationFormDraftStorageKey,
  dynamicApplicationFormDeviceDraftStorageKey,
  saveDynamicApplicationFormDeviceDraft,
  parseDynamicApplicationFormDraft,
} from './dynamic-application-form-connected';
import {
  DynamicApplicationForm,
  type DynamicApplicationField,
} from './dynamic-application-form';

function memoryStorage(): Storage {
  const values = new Map<string, string>();
  return {
    get length() { return values.size; },
    clear: () => values.clear(),
    getItem: key => values.get(key) ?? null,
    key: index => [...values.keys()][index] ?? null,
    removeItem: key => { values.delete(key); },
    setItem: (key, value) => { values.set(key, String(value)); },
  };
}

describe('connected dynamic application review scope and recovery', () => {
  it('restores only the exact profile, application, and form fingerprint', () => {
    const draft = {
      profile_id: 'profile-a', application_id: 'application-a', fingerprint: 'f'.repeat(64),
      answers: { country: 'United States' },
    };

    expect(parseDynamicApplicationFormDraft(draft, 'profile-a', 'application-a', 'f'.repeat(64)))
      .toEqual({ profile_id: 'profile-a', application_id: 'application-a', answers: draft.answers });
    expect(parseDynamicApplicationFormDraft(draft, 'profile-b', 'application-a', 'f'.repeat(64)))
      .toBeUndefined();
    expect(parseDynamicApplicationFormDraft(draft, 'profile-a', 'application-a', 'e'.repeat(64)))
      .toBeUndefined();
  });

  it('uses distinct local recovery keys for profiles, applications, and metadata revisions', () => {
    const key = dynamicApplicationFormDraftStorageKey('profile/a', 'application-a', 'f'.repeat(64));
    expect(key).toContain('profile%2Fa');
    expect(key).not.toBe(dynamicApplicationFormDraftStorageKey('profile-b', 'application-a', 'f'.repeat(64)));
    expect(key).not.toBe(dynamicApplicationFormDraftStorageKey('profile/a', 'application-a', 'e'.repeat(64)));
  });

  it('saves an explicitly selected device draft without storing review approval', () => {
    const storage = memoryStorage();
    const fingerprint = 'f'.repeat(64);
    const draft = { answers: { country: 'United States' }, enabled_optional_sections: ['benefits'] };
    const key = saveDynamicApplicationFormDeviceDraft(storage, 'profile-a', 'application-a', fingerprint, draft);

    expect(key).toBe(dynamicApplicationFormDeviceDraftStorageKey('profile-a', 'application-a', fingerprint));
    expect(loadDynamicApplicationFormDeviceDraft(storage, 'profile-a', 'application-a', fingerprint))
      .toEqual({ profile_id: 'profile-a', application_id: 'application-a', ...draft });
    expect(storage.getItem(key)).not.toContain('reviewed');
  });

  it('does not restore device answers across profile, application, or form revisions', () => {
    const storage = memoryStorage();
    const fingerprint = 'f'.repeat(64);
    saveDynamicApplicationFormDeviceDraft(storage, 'profile-a', 'application-a', fingerprint,
      { answers: { country: 'United States' } });

    expect(loadDynamicApplicationFormDeviceDraft(storage, 'profile-b', 'application-a', fingerprint)).toBeUndefined();
    expect(loadDynamicApplicationFormDeviceDraft(storage, 'profile-a', 'application-b', fingerprint)).toBeUndefined();
    expect(loadDynamicApplicationFormDeviceDraft(storage, 'profile-a', 'application-a', 'e'.repeat(64))).toBeUndefined();
  });

  it('clears only the selected profile, application, and form device draft', () => {
    const storage = memoryStorage();
    const fingerprint = 'f'.repeat(64);
    const key = saveDynamicApplicationFormDeviceDraft(storage, 'profile-a', 'application-a', fingerprint,
      { answers: { country: 'United States' } });
    saveDynamicApplicationFormDeviceDraft(storage, 'profile-b', 'application-a', fingerprint,
      { answers: { country: 'Canada' } });

    clearDynamicApplicationFormDeviceDraft(storage, 'profile-a', 'application-a', fingerprint);

    expect(storage.getItem(key)).toBeNull();
    expect(loadDynamicApplicationFormDeviceDraft(storage, 'profile-b', 'application-a', fingerprint)?.answers.country)
      .toBe('Canada');
  });

  it('rejects reserved answer keys and oversized restored payloads', () => {
    const fingerprint = 'f'.repeat(64);
    expect(parseDynamicApplicationFormDraft({profile_id: 'profile-a', application_id: 'application-a', fingerprint,
      answers: JSON.parse('{"__proto__":"unsafe"}')}, 'profile-a', 'application-a', fingerprint)).toBeUndefined();
    expect(parseDynamicApplicationFormDraft({profile_id: 'profile-a', application_id: 'application-a', fingerprint,
      answers: {country: 'x'.repeat(256_001)}}, 'profile-a', 'application-a', fingerprint)).toBeUndefined();
  });

  it('shows loading state without starting a form action during render', () => {
    const html = renderToStaticMarkup(<DynamicApplicationFormConnected
      profileId="profile-a" applicationId="application-a" provider="mock-ats"
    />);
    expect(html).toContain('Loading current profile-scoped form fields');
    expect(html).not.toContain('submit');
  });

  it('shows a truthful review-required state without enabling answers before a fingerprint exists', async () => {
    const client = {
      load: vi.fn().mockResolvedValue({ profile_id: 'profile-a', application_id: 'application-a',
        fingerprint: null, status: 'REVIEW_REQUIRED', fields: [] }),
    } as unknown as DynamicApplicationFieldsClient;
    const container = document.createElement('div');
    document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => {
        root.render(<DynamicApplicationFormConnected profileId="profile-a" applicationId="application-a"
          provider="mock-ats" client={client} />);
      });

      expect(container.textContent).toContain('Manual review is required before current dynamic fields can be loaded.');
      expect(container.textContent).toContain('The form has no current fingerprint, so answer fields are unavailable.');
      expect(container.textContent).toContain('No answer is enabled, sent, or submitted.');
      expect(container.querySelector('input, textarea, select, form')).toBeNull();
      expect(container.querySelector('[aria-label="Save reviewed answers on this device"]')).toBeNull();
      expect(container.querySelector('button')?.textContent).toContain('Retry loading current fields');
      expect(client.load).toHaveBeenCalledTimes(1);
    } finally {
      await act(async () => { root.unmount(); });
      container.remove();
    }
  });

  it('revalidates the current fingerprint before saving a reviewed local draft', async () => {
    window.localStorage.clear();
    window.sessionStorage.clear();
    const fingerprint = 'f'.repeat(64);
    const ready = {
      profile_id: 'profile-a', application_id: 'application-a', fingerprint, status: 'READY' as const,
      fields: [{ id: 'note', label: 'Additional note', kind: 'text' as const,
        required: false, supported: true }],
    };
    const load = vi.fn().mockResolvedValue(ready);
    const client = { load } as unknown as DynamicApplicationFieldsClient;
    const container = document.createElement('div');
    document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => {
        root.render(<DynamicApplicationFormConnected profileId="profile-a" applicationId="application-a"
          provider="mock-ats" client={client} />);
      });
      const button = [...container.querySelectorAll('button')]
        .find(candidate => candidate.textContent === 'Continue') as HTMLButtonElement;
      expect(button.disabled).toBe(false);
      await act(async () => { button.click(); });
      expect(load).toHaveBeenCalledTimes(2);
      expect(load.mock.calls[1][3]).toBe(fingerprint);
      expect(container.textContent).toContain('Reviewed answers are saved in this browser tab');
      expect([...Array(window.sessionStorage.length).keys()].map(index => window.sessionStorage.key(index)))
        .toContain(dynamicApplicationFormDraftStorageKey('profile-a', 'application-a', fingerprint));
    } finally {
      await act(async () => { root.unmount(); });
      container.remove();
    }
  });

  it('refuses to save a draft when fingerprint revalidation returns a different form', async () => {
    window.localStorage.clear();
    window.sessionStorage.clear();
    const fingerprint = 'f'.repeat(64);
    const ready = {
      profile_id: 'profile-a', application_id: 'application-a', fingerprint, status: 'READY' as const,
      fields: [{ id: 'note', label: 'Additional note', kind: 'text' as const,
        required: false, supported: true }],
    };
    const load = vi.fn().mockResolvedValueOnce(ready)
      .mockResolvedValueOnce({ ...ready, fingerprint: 'e'.repeat(64) });
    const client = { load } as unknown as DynamicApplicationFieldsClient;
    const container = document.createElement('div');
    document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => {
        root.render(<DynamicApplicationFormConnected profileId="profile-a" applicationId="application-a"
          provider="mock-ats" client={client} />);
      });
      const button = [...container.querySelectorAll('button')]
        .find(candidate => candidate.textContent === 'Continue') as HTMLButtonElement;
      await act(async () => { button.click(); });
      expect(container.textContent).toContain('The application form changed after you reviewed it');
      expect([...Array(window.sessionStorage.length).keys()]
        .map(index => window.sessionStorage.key(index))
        .filter(key => key?.startsWith('mjobs.dynamic-form.'))).toEqual([]);
    } finally {
      await act(async () => { root.unmount(); });
      container.remove();
    }
  });

  it('removes stale hidden restored answers from the reviewed Continue payload', async () => {
    const fields: DynamicApplicationField[] = [
      { id: 'employment-type', label: 'Employment type', kind: 'select', required: true,
        supported: true, options: ['Employee', 'Contractor'] },
      { id: 'employee-location', label: 'Employee work location', kind: 'select', required: true,
        supported: true, visible_when: { field_id: 'employment-type', equals: 'Employee' },
        options: ['Remote', 'On site'] },
      { id: 'onsite-days', label: 'On-site days', kind: 'text', required: true,
        supported: true, visible_when: { field_id: 'employee-location', equals: 'On site' } },
    ];
    const onContinue = vi.fn();
    const container = document.createElement('div');
    document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => {
        root.render(<DynamicApplicationForm provider="mock-ats" profileId="profile-a"
          applicationId="application-a" fields={fields}
          restoredDraft={{ profile_id: 'profile-a', application_id: 'application-a',
            answers: { 'employment-type': 'Contractor', 'employee-location': 'On site',
              'onsite-days': '5' } }}
          onContinue={onContinue} />);
      });
      expect(container.textContent).not.toContain('Employee work location');
      expect(container.textContent).not.toContain('On-site days');
      const review = container.querySelector(
        '[aria-label="Review this answer for Employment type"]',
      ) as HTMLInputElement;
      await act(async () => { review.click(); });
      const button = [...container.querySelectorAll('button')]
        .find(candidate => candidate.textContent === 'Continue') as HTMLButtonElement;
      expect(button.disabled).toBe(false);
      await act(async () => { button.click(); });
      expect(onContinue).toHaveBeenCalledWith({
        profile_id: 'profile-a',
        application_id: 'application-a',
        answers: { 'employment-type': 'Contractor' },
        reviewed_fields: ['employment-type'],
        enabled_optional_sections: [],
      });
    } finally {
      await act(async () => { root.unmount(); });
      container.remove();
    }
  });
});
