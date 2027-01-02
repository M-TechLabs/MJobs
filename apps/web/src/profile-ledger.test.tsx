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

describe('Profile management layout (item 67)', () => {
  it('puts current selection, saved state, section navigation and the single save action in the management rail', () => {
    const html = renderToStaticMarkup(<ProfileLedger {...makeProps()} />);

    expect(html).toContain('class="profile-management-layout"');
    expect(html).toContain('<aside class="profile-management-rail" aria-label="Profile management"');
    expect(html).toContain('<form id="profile-editor-form" class="profile-editor-form" aria-label="Profile editor"');
    expect(html).toMatch(/<button type="submit" form="profile-editor-form" class="ui-button ui-button-primary ui-button-default"[^>]*>Save profile<\/button>/);
    expect((html.match(/Save profile/g) || [])).toHaveLength(1);
    expect(html).toContain('class="profile-scope-active"');
    expect(html).toContain('<dt>Active profile</dt><dd>Morgan Example</dd>');
    expect(html).toContain('class="profile-status-row"');
    expect(html).toContain('Saved profile');
    expect(html).toMatch(/<button type="button" aria-current="location">Career facts<\/button>/);
  });

  it('distinguishes saved, unsaved, loading and new profile states', () => {
    const saved = renderToStaticMarkup(<ProfileLedger {...makeProps()} />);
    expect(saved).toContain('Saved profile');

    const dirty = renderToStaticMarkup(
      <ProfileLedger {...makeProps({
        editor: makeProfile({ name: 'Morgan Updated' }),
        baseline: makeProfile(),
      })}
      />,
    );
    expect(dirty).toContain('Unsaved changes');
    expect(dirty).not.toContain('Saved profile</span>');

    const loading = renderToStaticMarkup(
      <ProfileLedger {...makeProps({ editor: makeProfile({ id: 'other-profile' }) })} />,
    );
    expect(loading).toContain('Loading profile');

    const newProfileEditor = makeProfile({ id: '', name: '', email: '', facts: [], answers: [] });
    const newProfile = renderToStaticMarkup(
      <ProfileLedger {...makeProps({
        profileId: '',
        profileSaved: false,
        editor: newProfileEditor,
        baseline: null,
      })}
      />,
    );
    expect(newProfile).toContain('New profile');
    expect(newProfile).toContain('<dt>Active profile</dt><dd>New unsaved profile</dd>');
    expect(newProfile).toMatch(/<button type="button" aria-current="location">Contact<\/button>/);
  });

  it('moves the current-section marker on navigation and keeps focus on the target section', () => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    try {
      act(() => {
        root.render(<ProfileLedger {...makeProps()} />);
      });
      const answersButton = Array.from(host.querySelectorAll<HTMLButtonElement>('.profile-section-nav button'))
        .find(button => button.textContent === 'Answers');
      expect(answersButton).toBeTruthy();
      expect(answersButton?.getAttribute('aria-current')).toBeNull();
      act(() => {
        answersButton!.click();
      });
      expect(answersButton?.getAttribute('aria-current')).toBe('location');
      expect(document.activeElement?.id).toBe('profile-answers');
      const factsButton = Array.from(host.querySelectorAll<HTMLButtonElement>('.profile-section-nav button'))
        .find(button => button.textContent === 'Career facts');
      expect(factsButton?.getAttribute('aria-current')).toBeNull();
    } finally {
      act(() => root.unmount());
      host.remove();
    }
  });

  it('keeps the jumped section current when the previous section still spans the scroll probe', async () => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    const setRect = (id: string, top: number, height = 600) => {
      const element = host.querySelector<HTMLElement>(`#${id}`)!;
      Object.defineProperty(element, 'getBoundingClientRect', {
        configurable: true,
        value: () => ({
          x: 0, y: top, top, left: 0, right: 500, bottom: top + height,
          width: 500, height, toJSON: () => undefined,
        }),
      });
    };
    try {
      act(() => {
        root.render(<ProfileLedger {...makeProps()} />);
      });
      setRect('profile-facts', 600, 600);
      setRect('profile-answers', 1200, 600);
      setRect('profile-resumes', 1800, 600);
      setRect('profile-contact', 2400, 600);
      setRect('profile-preferences', 3000, 600);
      setRect('profile-data', 3600, 600);
      act(() => {
        window.dispatchEvent(new Event('scrollend'));
      });
      const activeLabel = () => host.querySelector('.profile-section-nav button[aria-current="location"]')?.textContent;
      expect(activeLabel()).toBe('Career facts');

      const contactButton = Array.from(host.querySelectorAll<HTMLButtonElement>('.profile-section-nav button'))
        .find(button => button.textContent === 'Contact');
      expect(contactButton).toBeTruthy();
      act(() => {
        contactButton!.click();
      });
      expect(contactButton?.getAttribute('aria-current')).toBe('location');
      expect(document.activeElement?.id).toBe('profile-contact');

      // The previous Resumes section still reaches past the probe line after the jump settles.
      setRect('profile-facts', -2600, 600);
      setRect('profile-answers', -2000, 600);
      setRect('profile-resumes', -300, 600);
      setRect('profile-contact', 40, 2000);
      setRect('profile-preferences', 2100, 600);
      setRect('profile-data', 4000, 600);
      act(() => {
        window.dispatchEvent(new Event('scroll'));
      });
      expect(activeLabel()).toBe('Contact');
      act(() => {
        window.dispatchEvent(new Event('scrollend'));
      });
      expect(activeLabel()).toBe('Contact');
      expect(contactButton?.getAttribute('aria-current')).toBe('location');
      expect(document.activeElement?.id).toBe('profile-contact');
    } finally {
      act(() => root.unmount());
      host.remove();
    }
  });

  it('compacts optional contact metadata without hiding controls or losing resume, version, restore and privacy entry points', () => {
    const html = renderToStaticMarkup(
      <ProfileLedger {...makeProps({
        resumes: [
          {
            id: 'resume-1',
            profile_id: 'profile-1',
            filename: 'fictional-resume.txt',
            format: 'txt',
            size_bytes: 100,
            sha256: 'a'.repeat(64),
            status: 'STORED_UNREVIEWED',
            created_at: '2026-01-01T00:00:00Z',
            series_id: 'series-1',
            label: 'Engineering',
            version: 1,
          },
          {
            id: 'resume-2',
            profile_id: 'profile-1',
            filename: 'fictional-resume-v2.txt',
            format: 'txt',
            size_bytes: 120,
            sha256: 'b'.repeat(64),
            status: 'STORED_UNREVIEWED',
            created_at: '2026-01-02T00:00:00Z',
            series_id: 'series-1',
            label: 'Engineering',
            version: 2,
          },
        ],
      })}
      />,
    );

    expect(html).toContain('class="profile-field-grid profile-field-grid-compact profile-field-grid-four profile-contact-names"');
    expect(html).toContain('class="profile-field-grid profile-field-grid-compact profile-field-grid-three"');
    for (const label of [
      'Middle name',
      'Preferred name',
      'Phone numbers (one per line)',
      'Address line 2',
      'GitHub',
      'Portfolio',
      'Criminal history declaration',
      'Non-compete obligations',
    ]) {
      expect(html).toContain(label);
    }
    expect(html).toContain('Resume contact details are included only when you select that option.');
    expect(html).toContain('Choose a resume (up to 10 MiB)');
    expect(html).toContain('data-resume-version="1"');
    expect(html).toContain('data-resume-version="2"');
    expect(html).toContain('Download original');
    expect(html).toContain('id="profile-restore-file"');
    expect(html).toContain('Restore a profile backup');
    expect(html).toContain('Data export');
    expect(html).toContain('Move search profiles, automation rules, and source configuration');
  });
});
