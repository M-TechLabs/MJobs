import { describe, expect, it } from 'vitest';
import { mapSemanticFormFields, resolveOfflineCachedFields } from './semantic-form-mapper';

describe('shared semantic form mapper', () => {
  it.each([
    'First name and sponsorship',
    'Current company for travel',
    'Current title and email',
    'Email address and home address',
    'Email address and address',
    'Work authorization and country of residence',
    'Are you authorized to work in this country? First name',
  ])('withholds conflicting concepts in one metadata string: %s', label => {
    expect(mapSemanticFormFields([{ label }])).toEqual([null]);
  });

  it('keeps a shorter alias contained within one unambiguous phrase', () => {
    expect(mapSemanticFormFields([
      { label: 'Email address' },
      { label: 'Professional profile URL' },
      { label: 'Fírst näme' },
    ]).map(field => field?.field_id)).toEqual(['email', 'professional_profile_url', 'first_name']);
  });

  it('keeps LinkedIn distinct from generic professional profiles and offline cache', () => {
    const matches = mapSemanticFormFields([
      { name: 'linkedin', label: 'LinkedIn URL' },
      { label: 'Professional profile URL' },
      { name: 'linkedin', aria_label: 'GitHub profile' },
    ]);
    expect(matches.map(field => field?.field_id ?? null)).toEqual([
      'linkedin', 'professional_profile_url', null,
    ]);
    expect(matches[0]).toMatchObject({
      classification: 'standard', offline_eligible: false,
      online_suggestion_requires_review: false,
    });
  });

  it.each([
    { input_type: 'password' },
    { inputType: ' password ' },
    { type: 'password' },
    { fieldset_legend: 'Voluntary disability status' },
    { fieldsetLegend: 'Voluntary disability status' },
    { nearby_text: 'Account password' },
    { options: ['Prefer not to disclose citizenship'] },
    { options: [{ label: 'Voluntary disability status', value: 'opaque' }] },
    { name: 'first_name_password' },
    { name: 'first_name_gender' },
    { unsafe_text_context: true },
    { ambiguous: true },
    { sensitivity: 'UNKNOWN' },
    { sensitivity: 'SENSITIVE' },
    { sensitivity: ['STANDARD'] },
  ])('withholds standard matches in unsafe or sensitive context: %j', context => {
    expect(mapSemanticFormFields([
      { name: 'first_name', label: 'First name', ...context },
    ])).toEqual([null]);
  });

  it('maps the versioned taxonomy and sends sensitive matches through review', () => {
    const fields = mapSemanticFormFields([
      { name: 'first_name', label: 'First name' },
      { name: 'work_authorization', label: 'Are you authorized to work in this country?' },
      { name: 'first_name', label: 'Last name' },
    ]);

    expect(fields.map(field => field?.field_id ?? null)).toEqual([
      'first_name', 'work_authorization', null,
    ]);
    expect(fields[0]).toMatchObject({
      contract_version: 1, classification: 'standard', offline_eligible: true,
      online_suggestion_requires_review: false,
    });
    expect(fields[1]).toMatchObject({
      classification: 'sensitive', offline_eligible: false,
      online_suggestion_requires_review: true,
    });
  });

  it('returns only verified, fresh, taxonomy-approved offline values after explicit opt-in', () => {
    const now = 100_000_000;
    const cache = {
      contract: 'mjobs.semantic-field-taxonomy',
      contract_version: 1,
      entries: [
        { field_id: 'first_name', value: 'Morgan', verified: true, captured_at_ms: now - 1_000 },
        { field_id: 'professional_profile_url', value: 'https://profiles.example/morgan', verified: true, captured_at_ms: now - 1_000 },
        { field_id: 'linkedin', value: 'https://linkedin.example/morgan', verified: true, captured_at_ms: now - 1_000 },
        { field_id: 'work_authorization', value: 'yes', verified: true, captured_at_ms: now - 1_000 },
        { field_id: 'email', value: 'morgan@example.test', verified: true, captured_at_ms: now - 1_000 },
        { field_id: 'experience', value: 'Engineer', verified: false, captured_at_ms: now - 1_000 },
        { field_id: 'education', value: 'BSc', verified: true, captured_at_ms: now - 1_000 },
        { field_id: 'github', value: 'https://github.example/morgan', verified: true, captured_at_ms: now - 86_400_001 },
      ],
    };

    expect(resolveOfflineCachedFields(cache, true, now)).toEqual([
      { field_id: 'first_name', value: 'Morgan' },
      { field_id: 'professional_profile_url', value: 'https://profiles.example/morgan' },
    ]);
    expect(resolveOfflineCachedFields(cache, false, now)).toEqual([]);
  });

  it('rejects malformed or over-limit cache snapshots as a whole', () => {
    const entries = Array.from({ length: 33 }, (_, index) => ({
      field_id: 'first_name', value: `Name ${index}`, verified: true, captured_at_ms: 100,
    }));
    expect(resolveOfflineCachedFields({ contract_version: 1, entries }, true, 100)).toEqual([]);
    expect(resolveOfflineCachedFields({ contract_version: 2, entries: [] }, true, 100)).toEqual([]);
    expect(resolveOfflineCachedFields({
      contract: 'other.field-contract', contract_version: 1,
      entries: [{ field_id: 'first_name', value: 'Morgan', verified: true, captured_at_ms: 100 }],
    }, true, 100)).toEqual([]);
    expect(resolveOfflineCachedFields({
      contract_version: 1,
      entries: [{ field_id: 'first_name', value: 'x'.repeat(70_000), verified: true, captured_at_ms: 100 }],
    }, true, 100)).toEqual([]);
    expect(resolveOfflineCachedFields({
      contract: 'mjobs.semantic-field-taxonomy',
      contract_version: 1,
      entries: Array.from({ length: 20 }, () => ({
        field_id: 'unknown', value: 'x'.repeat(4_096), verified: true, captured_at_ms: 100,
      })),
    }, true, 100)).toEqual([]);
  });

  it('checks cache limits before serializing or reading unbounded fields', () => {
    let countCacheSerialized = false;
    const tooManyEntries = {
      contract: 'mjobs.semantic-field-taxonomy',
      contract_version: 1,
      entries: Array.from({ length: 33 }, (_, index) => ({
        field_id: 'first_name', value: `Name ${index}`, verified: true, captured_at_ms: 100,
      })),
    };
    Object.defineProperty(tooManyEntries, 'toJSON', {
      value: () => {
        countCacheSerialized = true;
        return { ...tooManyEntries };
      },
    });
    expect(resolveOfflineCachedFields(tooManyEntries, true, 100)).toEqual([]);
    expect(countCacheSerialized).toBe(false);

    let valueCacheSerialized = false;
    const oversizedValue = {
      contract: 'mjobs.semantic-field-taxonomy',
      contract_version: 1,
      entries: [{ field_id: 'first_name', value: 'x'.repeat(70_000), verified: true, captured_at_ms: 100 }],
    };
    Object.defineProperty(oversizedValue, 'toJSON', {
      value: () => {
        valueCacheSerialized = true;
        return { ...oversizedValue };
      },
    });
    expect(resolveOfflineCachedFields(oversizedValue, true, 100)).toEqual([]);
    expect(valueCacheSerialized).toBe(false);

    let unboundedFieldRead = false;
    const hostileField = {
      contract: 'mjobs.semantic-field-taxonomy',
      contract_version: 1,
      entries: [],
    };
    Object.defineProperty(hostileField, 'unbounded', {
      enumerable: true,
      get: () => {
        unboundedFieldRead = true;
        return 'x'.repeat(70_000);
      },
    });
    expect(resolveOfflineCachedFields(hostileField, true, 100)).toEqual([]);
    expect(unboundedFieldRead).toBe(false);
  });

  it('splits camelCase and separator identifiers before sensitive and credential review', () => {
    for (const context of [
      { name: 'passwordHint' }, { label: 'accessToken' }, { name: 'secret_Token' },
      { name: 'api-key' }, { label: 'applicantSSN' }, { name: 'visaSponsorship' },
    ]) {
      expect(mapSemanticFormFields([{ name: 'first_name', label: 'First name', ...context }]))
        .toEqual([null]);
    }
    expect(mapSemanticFormFields([{ name: 'homepage', label: 'Website' }])[0]?.field_id)
      .toBe('portfolio');
    expect(mapSemanticFormFields([{ name: 'packageVersion', label: 'First name' }])[0]?.field_id)
      .toBe('first_name');
  });

  it('withholds a standard match when an ambiguous camelCase token is sensitive', () => {
    expect(mapSemanticFormFields([{ name: 'raceCourse', label: 'First name' }])).toEqual([null]);
  });

  it('fails closed on oversized identifier context', () => {
    expect(mapSemanticFormFields([{ name: 'first_name', label: 'y'.repeat(1025) }])).toEqual([null]);
  });

  it('counts astral code points like Python and keeps supported multi-source context', () => {
    // 500 astral code points are 1000 UTF-16 units; the bound counts code points.
    expect(mapSemanticFormFields([{ name: 'first_name', label: 'First name', nearby_text: '\u{1F600}'.repeat(500) }])[0]?.field_id)
      .toBe('first_name');
    expect(mapSemanticFormFields([{ name: 'first_name', label: 'First name', nearby_text: '\u{1F600}'.repeat(501) }]))
      .toEqual([null]);
    expect(mapSemanticFormFields([{
      name: 'first_name', label: 'First name',
      placeholder: 'a'.repeat(400), nearby_text: 'b'.repeat(400), section_heading: 'c'.repeat(400),
    }])[0]?.field_id).toBe('first_name');
  });

  it('remaps the current control snapshot so newly visible fields are not skipped', () => {
    const beforeFill = mapSemanticFormFields([{ name: 'current_title', label: 'Current title' }]);
    const afterFill = mapSemanticFormFields([
      { name: 'current_title', label: 'Current title' },
      { name: 'work_authorization', label: 'Authorized to work?' },
    ]);

    expect(beforeFill.map(field => field?.field_id ?? null)).toEqual(['current_title']);
    expect(afterFill.map(field => field?.field_id ?? null)).toEqual(['current_title', 'work_authorization']);
  });
});
