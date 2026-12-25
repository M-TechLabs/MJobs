// @vitest-environment jsdom
import React from 'react';
import { readFileSync } from 'node:fs';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { ProfileLedger, type ProfileLedgerProps, type ProfileRecord } from './profile-ledger';
import { FACT_REVIEW_VERSION_MISMATCH_MESSAGE } from './career-fact-rejection';

function makeProfile(overrides: Partial<ProfileRecord> = {}): ProfileRecord {
  return {
    id: 'profile-1',
    name: 'Morgan Example',
    email: 'morgan@example.invalid',
    version: 'v1',
    contact: {
      first_name: 'Morgan',
      last_name: 'Example',
      address_line1: '100 Example Way',
      city: 'Sampletown',
      state: 'CA',
      postal_code: '94000',
      country: 'United States',
      linkedin: 'https://linkedin.example.invalid/morgan',
      github: 'https://github.example.invalid/morgan',
    },
    preferences: {
      desired_roles: ['Staff Engineer'],
      employment_types: ['FULL_TIME'],
      work_arrangements: ['REMOTE'],
      shifts: ['DAY'],
      form_preparation_enabled: true,
      company_discovery: { company_discovery_enabled: true },
    },
    facts: [
      {
        id: 'fact-1',
        kind: 'skill',
        text: 'Python',
        source: 'Fictional test profile',
        confidence: 100,
        verified: true,
        user_approved: true,
      },
      {
        id: 'fact-2',
        kind: 'experience',
        text: 'Built resilient job queues',
        source: 'Fictional test profile',
        confidence: 70,
        verified: false,
        user_approved: false,
      },
    ],
    answers: [
      {
        id: 'answer-1',
        question: 'Are you authorized to work remotely?',
        text: 'Yes',
        source: 'Fictional test profile',
        confidence: 100,
        verified: true,
        user_approved: true,
      },
      {
        id: 'answer-2',
        text: 'Legacy fictional answer',
        source: 'Fictional test profile',
        confidence: 100,
        verified: false,
        user_approved: false,
      },
    ],
    ...overrides,
  };
}

function makeProps(overrides: Partial<ProfileLedgerProps> = {}): ProfileLedgerProps {
  const editor = overrides.editor ?? makeProfile();
  return {
    profileId: 'profile-1',
    profileSaved: true,
    editor,
    baseline: editor,
    resumes: [],
    busy: false,
    operationMode: 'STANDARD',
    factRejectionError: '',
    eligibleFact: fact => fact.verified && fact.user_approved && fact.confidence >= 80 && Boolean(fact.source.trim()),
    currentFactReview: () => undefined,
    onSubmit: vi.fn(event => event.preventDefault()),
    onEditorChange: vi.fn(),
    onContactChange: vi.fn(),
    onPreferenceChange: vi.fn(),
    onAddFact: vi.fn(),
    onEditFact: vi.fn(),
    onRemoveFact: vi.fn(),
    onRejectFact: vi.fn(),
    onReloadFactReview: vi.fn(),
    onAddAnswer: vi.fn(),
    onEditAnswer: vi.fn(),
    onRemoveAnswer: vi.fn(),
    action: vi.fn(async (_label, run) => { await run(); }),
    onResumesStored: vi.fn(),
    onApplyExtraction: vi.fn(),
    onLoadDemo: vi.fn(),
    onExportSettings: vi.fn(async () => '{}'),
    onImportSettings: vi.fn(async () => ({ ok: true, importedCount: 0 })),
    onProfileRestored: vi.fn(),
    ...overrides,
  };
}

describe('ProfileLedger (Career Ledger #1851)', () => {
  it('uses only design tokens in profile-screen.css with no raw hex colors or gradients', () => {
    const raw = readFileSync('src/profile-screen.css', 'utf8');
    const css = raw.replace(/\/\*[\s\S]*?\*\//g, '');
    expect(css).not.toMatch(/#[0-9A-Fa-f]{3,8}\b/);
    expect(css).not.toMatch(/linear-gradient|radial-gradient|conic-gradient/i);
    expect(css).not.toMatch(/rgba?\(/i);
    expect(css).not.toMatch(/[\s:]-(?:clamp|min|max|var)\(/);
  });

  it('uses one primary Save profile action, single h2 heading hierarchy, and sentence-case field labels', () => {
    const html = renderToStaticMarkup(<ProfileLedger {...makeProps()} />);

    expect(html).toContain('<h2');
    expect(html).not.toContain('<h1');
    expect((html.match(/Save profile/g) || [])).toHaveLength(1);
    expect(html).not.toContain('Save profile and answers');

    for (const label of [
      'First name',
      'Middle name',
      'Last name',
      'Preferred name',
      'Address line 1',
      'Address line 2',
      'City',
      'State or province',
      'Postal code',
      'Country',
      'LinkedIn',
      'GitHub',
      'Portfolio',
    ]) {
      expect(html).toContain(label);
    }
    expect(html).not.toContain('>first name<');
    expect(html).not.toContain('>address line1<');
    expect(html).not.toContain('>address line2<');
    expect(html).not.toContain('<select multiple');
  });

  it('offers an opt-in policy for separately tracking evidence-proven application channels', () => {
    const html = renderToStaticMarkup(<ProfileLedger {...makeProps()} />);
    expect(html).toContain('Applications across distinct submission channels');
    expect(html).toContain('Keep one application');
    expect(html).toContain('Track each proven channel separately');
    expect(html).toContain('This preference never submits an application.');
    expect(html).toContain('value="SINGLE_APPLICATION" selected');
  });

  it('sends the selected channel policy through the existing profile save flow', () => {
    const onPreferenceChange = vi.fn();
    const host = document.createElement('div');
    const root = createRoot(host);
    act(() => root.render(<ProfileLedger {...makeProps({ onPreferenceChange })} />));
    const select = host.querySelector('#application-channel-policy') as HTMLSelectElement;
    select.value = 'SEPARATE_APPLICATIONS';
    act(() => select.dispatchEvent(new Event('change', { bubbles: true })));
    expect(onPreferenceChange).toHaveBeenCalledWith('application_channel_policy', 'SEPARATE_APPLICATIONS');
    act(() => root.unmount());
  });

  it('prioritizes daily career editing for saved profiles and Contact first for new profiles', () => {
    const savedHtml = renderToStaticMarkup(<ProfileLedger {...makeProps()} />);
    expect(savedHtml.indexOf('id="profile-facts"')).toBeLessThan(savedHtml.indexOf('id="profile-answers"'));
    expect(savedHtml.indexOf('id="profile-answers"')).toBeLessThan(savedHtml.indexOf('id="profile-resumes"'));
    expect(savedHtml.indexOf('id="profile-resumes"')).toBeLessThan(savedHtml.indexOf('id="profile-contact"'));
    expect(savedHtml.indexOf('id="profile-contact"')).toBeLessThan(savedHtml.indexOf('id="profile-preferences"'));

    const newProfileEditor = makeProfile({ id: '', name: '', email: '', facts: [], answers: [] });
    const newHtml = renderToStaticMarkup(
      <ProfileLedger
        {...makeProps({
          profileId: '',
          profileSaved: false,
          editor: newProfileEditor,
          baseline: null,
        })}
      />,
    );
    expect(newHtml).toContain('Create profile');
    expect(newHtml.indexOf('id="profile-contact"')).toBeLessThan(newHtml.indexOf('id="profile-facts"'));
  });

  it('preserves every first-run anchor, legacy test contracts, and keeps policy/admin disclosures open by default', () => {
    const html = renderToStaticMarkup(<ProfileLedger {...makeProps({ operationMode: 'FIXTURE' })} />);
    for (const anchor of [
      'create-profile',
      'configure-location',
      'configure-application-preferences',
      'review-extracted-facts',
      'upload-resume',
    ]) {
      expect(html).toContain(`data-first-run-anchor="${anchor}"`);
    }
    expect(html).toContain('Evidence / source');
    expect(html).toContain('class="fact profile-record-item"');
    expect(html).toContain('class="panel profile-section-host');
    expect(html).toContain('Company discovery policy');
    expect(html).toContain('Sensitive answer preferences');
    expect(html).toContain('Settings transfer');
    expect(html).toContain('Data export');
    expect(html).toContain('Google Sheets tracker sync (append-only)');
    expect(html).toContain('Restore a profile backup');
    expect(html).toContain('Try the local demo');
    expect((html.match(/<details class="ledger-disclosure" open=""/g) || [])).toHaveLength(7);
  });

  it('uses SkeletonRows while loading, ErrorState for fact errors, and StatusChip for review states', () => {
    const loadingHtml = renderToStaticMarkup(
      <ProfileLedger {...makeProps({ editor: makeProfile({ id: 'other-profile' }) })} />,
    );
    expect(loadingHtml).toContain('class="skeleton-rows"');
    expect(loadingHtml).toContain('aria-label="Loading records"');
    expect(loadingHtml).toContain('role="status">Loading the selected profile before edits can be made.');

    const errorHtml = renderToStaticMarkup(
      <ProfileLedger {...makeProps({ factRejectionError: 'Server rejected request.' })} />,
    );
    expect(errorHtml).toContain('class="error-state"');
    expect(errorHtml).toContain('role="alert"');
    expect(errorHtml).toContain('Could not update fact review');
    expect(errorHtml).toContain('Server rejected request.');

    const staleHtml = renderToStaticMarkup(
      <ProfileLedger {...makeProps({ factRejectionError: FACT_REVIEW_VERSION_MISMATCH_MESSAGE })} />,
    );
    expect(staleHtml).toContain('fact-review-reload');

    const statusHtml = renderToStaticMarkup(<ProfileLedger {...makeProps()} />);
    expect(statusHtml).toContain('status-chip-current');
    expect(statusHtml).toContain('Eligible');
    expect(statusHtml).toContain('status-chip-stale');
    expect(statusHtml).toContain('Pending');
    expect(statusHtml).toContain('Approved');
  });

  it('disables profile fields and remove controls while the selected profile is loading', () => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    try {
      act(() => {
        root.render(
          <ProfileLedger {...makeProps({ editor: makeProfile({ id: 'other-profile' }) })} />,
        );
      });
      const fieldset = host.querySelector<HTMLFieldSetElement>('.profile-editor-gate');
      expect(fieldset?.disabled).toBe(true);

      const textInput = fieldset?.querySelector('input');
      const checkbox = fieldset?.querySelector('input[type="checkbox"]');
      const select = fieldset?.querySelector('select');
      const removeButton = Array.from(fieldset?.querySelectorAll('button') || [])
        .find(button => button.textContent?.trim() === 'Remove');
      expect(textInput?.matches(':disabled')).toBe(true);
      expect(checkbox?.matches(':disabled')).toBe(true);
      expect(select?.matches(':disabled')).toBe(true);
      expect(removeButton?.matches(':disabled')).toBe(true);
    } finally {
      act(() => root.unmount());
      host.remove();
    }
  });

  it('renders empty states cleanly without duplicating Add fact or Add answer buttons', () => {
    const emptyEditor = makeProfile({ facts: [], answers: [] });
    const html = renderToStaticMarkup(<ProfileLedger {...makeProps({ editor: emptyEditor })} />);
    expect(html).toContain('No career facts yet');
    expect(html).toContain('No reusable answers yet');
    expect((html.match(/>Add fact</g) || [])).toHaveLength(1);
    expect((html.match(/>Add answer</g) || [])).toHaveLength(1);
  });

  it('includes fact and answer status inside the fieldset accessible label', () => {
    const html = renderToStaticMarkup(<ProfileLedger {...makeProps()} />);
    expect(html).toMatch(/id="profile-fact-fact-1-heading"[^>]*><h3>Fact 1<\/h3>[\s\S]*?Eligible/);
    expect(html).toMatch(/id="profile-fact-fact-2-heading"[^>]*><h3>Fact 2<\/h3>[\s\S]*?Pending/);
  });

  it('keeps the visible City label and the exact lowercase browser-acceptance name', () => {
    const html = renderToStaticMarkup(<ProfileLedger {...makeProps()} />);
    expect(html).toContain('<label for="profile-contact-city">City</label>');
    expect(html).toContain('aria-label="city"');
  });

  it('toggles accessible checkbox chips for employment types and work arrangements', () => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    const onPreferenceChange = vi.fn();
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    try {
      act(() => {
        root.render(<ProfileLedger {...makeProps({ onPreferenceChange })} />);
      });
      const checkboxes = Array.from(host.querySelectorAll<HTMLInputElement>('.profile-chip-option input[type="checkbox"]'));
      const contract = checkboxes.find(input => input.parentElement?.textContent?.trim() === 'Contract');
      expect(contract).toBeTruthy();
      act(() => {
        contract!.click();
      });
      expect(onPreferenceChange).toHaveBeenCalledWith('employment_types', ['FULL_TIME', 'CONTRACT']);
    } finally {
      act(() => root.unmount());
      host.remove();
    }
  });

  it('mounts profile application rules and reports edits as a profile preference', () => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    const onPreferenceChange = vi.fn();
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    try {
      act(() => {
        root.render(<ProfileLedger {...makeProps({ onPreferenceChange })} />);
      });
      expect(host.textContent).toContain('Automatic application rules');
      expect(host.textContent).toContain('They do not enable or submit applications.');
      const addRule = Array.from(host.querySelectorAll('button')).find(button => button.textContent === 'Add rule');
      expect(addRule).toBeTruthy();
      act(() => addRule!.click());
      expect(onPreferenceChange).toHaveBeenCalledWith('application_rules', {
        enabled: false,
        rules: [{ id: 'profile-rule-1', field: 'match_score', op: 'gte', value: 85, allow_unknown: false }],
      });
    } finally {
      act(() => root.unmount());
      host.remove();
    }
  });
});

describe('MJ-REQ-107 legal declarations', () => {
  const declarations = [
    ['profile-criminal-history', 'criminal_history_attestation'],
    ['profile-minimum-age', 'minimum_age_attestation'],
    ['profile-conflicts', 'conflict_of_interest_disclosure'],
    ['profile-legal-certifications', 'legal_certifications'],
    ['profile-non-compete', 'non_compete_obligations'],
  ] as const;

  it('starts every declaration blank', () => {
    const host = document.createElement('div');
    host.innerHTML = renderToStaticMarkup(<ProfileLedger {...makeProps()} />);
    for (const [id] of declarations) {
      expect(host.querySelector<HTMLInputElement>(`#${id}`)?.value).toBe('');
      expect(host.querySelector(`label[for="${id}"]`)).not.toBeNull();
    }
  });

  it('reports only what the user types, to the matching preference', async () => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    const onPreferenceChange = vi.fn();
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    await act(async () => { root.render(<ProfileLedger {...makeProps({ onPreferenceChange })} />); });
    expect(onPreferenceChange).not.toHaveBeenCalled();
    const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
    for (const [id, key] of declarations) {
      const input = host.querySelector<HTMLInputElement>(`#${id}`)!;
      await act(async () => {
        setValue.call(input, 'Typed by the user');
        input.dispatchEvent(new Event('input', { bubbles: true }));
      });
      expect(onPreferenceChange).toHaveBeenLastCalledWith(key, 'Typed by the user');
    }
    expect(onPreferenceChange).toHaveBeenCalledTimes(declarations.length);
    await act(async () => { root.unmount(); });
    host.remove();
  });

  it('shows saved declarations and reports clearing one as withdrawal', async () => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    const saved: Partial<ProfileRecord> = {
      preferences: {
        criminal_history_attestation: 'Saved disclosure',
        minimum_age_attestation: 'Saved age declaration',
        conflict_of_interest_disclosure: 'Saved conflict declaration',
        legal_certifications: 'Saved certification declaration',
        non_compete_obligations: 'Saved non-compete declaration',
      },
    };
    const onPreferenceChange = vi.fn();
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    await act(async () => {
      root.render(<ProfileLedger {...makeProps({
        editor: makeProfile(saved), baseline: makeProfile(saved), onPreferenceChange,
      })} />);
    });
    const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
    for (const [id, key] of declarations) {
      const input = host.querySelector<HTMLInputElement>(`#${id}`)!;
      expect(input.value).not.toBe('');
      await act(async () => {
        setValue.call(input, '');
        input.dispatchEvent(new Event('input', { bubbles: true }));
      });
      expect(onPreferenceChange).toHaveBeenLastCalledWith(key, '');
    }
    expect(onPreferenceChange).toHaveBeenCalledTimes(declarations.length);
    await act(async () => { root.unmount(); });
    host.remove();
  });
});
