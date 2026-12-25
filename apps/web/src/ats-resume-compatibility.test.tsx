// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import {fireEvent, getByRole} from '@testing-library/dom';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';

const {apiMock} = vi.hoisted(() => ({apiMock: vi.fn()}));
vi.mock('./api', () => ({api: apiMock}));

import {
  AtsResumeCompatibility,
  type AtsCompatibilityEvaluation,
  type AtsCompatibilityDocument,
  type AtsCompatibilityProfilesResponse,
} from './ats-resume-compatibility';

const DOCUMENT_SHA = 'a'.repeat(64);
const resume = {
  id: 'resume-1',
  revision_id: 'revision-1',
  label: 'Platform resume',
  filename: 'resume.txt',
  version: 2,
  format: 'txt',
  sha256: DOCUMENT_SHA,
};
const profilesResponse: AtsCompatibilityProfilesResponse = {
  owner_profile_id: 'profile-1',
  as_of: null,
  supported_ats_providers: ['ashby', 'greenhouse', 'lever'],
  profiles: [
    {
      ats_profile_id: 'generic-v1',
      provider: null,
      applicability: 'GENERIC_LOCAL_ONLY',
      version: '1.0.0',
      effective_from: '2026-01-01',
      expires_on: '2027-12-31',
      validity: 'UNSPECIFIED',
      rules: [
        {
          id: 'format', scope: 'GENERIC', evaluator: 'LOCAL_FORMAT_SUPPORTED',
          confidence: 1.0, explanation: 'The local resume parser accepts this file format.',
          evidence_refs: ['local-parser-contract'],
        },
        {
          id: 'text', scope: 'GENERIC', evaluator: 'LOCAL_PARSER_TEXT_AVAILABLE',
          confidence: 1.0, explanation: 'The local parser reported readable text.',
          evidence_refs: ['local-parser-contract'],
        },
      ],
      evidence: [
        {
          id: 'local-parser-contract',
          source: 'canonical://mjobs/local-parser-contract/v1',
          sha256: 'b'.repeat(64),
        },
      ],
      limitations: ['Profile applicability is limited to recorded rule scope.'],
    },
  ],
};

function evaluation(
  overrides: Partial<AtsCompatibilityEvaluation> = {},
): AtsCompatibilityEvaluation {
  return {
    schema_version: 1,
    status: 'AVAILABLE',
    reason: 'EVIDENCE_BOUND_OBSERVATIONS',
    provider: null,
    profile: {
      version: '1.0.0',
      effective_from: '2026-01-01',
      expires_on: '2027-12-31',
      evidence: [
        {
          id: 'local-parser-contract',
          source: 'canonical://mjobs/local-parser-contract/v1',
          sha256: 'b'.repeat(64),
        },
        {
          id: 'provider-evidence',
          source: 'canonical://mjobs/unverified-provider-rule-note/v1',
          sha256: 'c'.repeat(64),
        },
      ],
    },
    owner_profile_id: 'profile-1',
    ats_profile_id: 'generic-v1',
    requested_ats_provider: null,
    profile_scope: 'EXPLICIT_PROFILE',
    document_sha256: DOCUMENT_SHA,
    input_sha256_after: DOCUMENT_SHA,
    document_unchanged: true,
    read_only: true,
    signals: [
      {
        id: 'format', scope: 'GENERIC', status: 'OBSERVED', reason: 'SUPPORTED_LOCAL_FORMAT',
        applicability: 'APPLICABLE', confidence: 1.0,
        explanation: 'The local resume parser accepts this file format.',
        evidence_refs: ['local-parser-contract'], applicability_evidence: [],
      },
      {
        id: 'text', scope: 'GENERIC', status: 'NOT_OBSERVED',
        reason: 'LOCAL_TEXT_EXTRACTION_NOT_READY', applicability: 'APPLICABLE',
        confidence: 1.0, explanation: 'The local parser reported no readable text.',
        evidence_refs: ['local-parser-contract'], applicability_evidence: [],
      },
      {
        id: 'vendor-format', scope: 'PROVIDER', status: 'UNKNOWN',
        reason: 'NO_VERIFIED_PROVIDER_APPLICABILITY_OR_RULE',
        applicability: 'UNKNOWN_PROVIDER_APPLICABILITY', confidence: 0.0,
        explanation: 'No verified provider rule is available.',
        evidence_refs: ['provider-evidence'], applicability_evidence: [],
      },
    ],
    score: 50,
    score_kind: 'LOCAL_FORMAT_PARSE_COMPATIBILITY',
    scoring_explanation: {
      basis: 'confidence-weighted share of evaluated generic local format/parser signals observed',
      eligible_signal_ids: ['format', 'text'],
      excluded_unknown_signal_ids: ['vendor-format'],
      denominator: 2,
    },
    limitations: [
      'These are local format and text-parser observations, not an employer hiring score.',
      'Provider-specific applicability remains UNKNOWN.',
      'The original document was read only; no resume bytes were modified.',
    ],
    ...overrides,
  };
}

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  (globalThis as typeof globalThis & {IS_REACT_ACT_ENVIRONMENT?: boolean})
    .IS_REACT_ACT_ENVIRONMENT = true;
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
  apiMock.mockReset();
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.clearAllMocks();
});

async function settle() {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
}

async function renderConnected(resumes: AtsCompatibilityDocument[] = [resume], profileId = 'profile-1') {
  await act(async () => root.render(
    <AtsResumeCompatibility profileId={profileId} resumes={resumes}/>,
  ));
  await settle();
}

async function selectOptions() {
  const documentSelect = container.querySelector<HTMLSelectElement>(
    'select[aria-label="Resume document"]',
  )!;
  const profileSelect = container.querySelector<HTMLSelectElement>(
    'select[aria-label="ATS compatibility profile"]',
  )!;
  await act(async () => fireEvent.change(documentSelect, {target: {value: 'revision-1'}}));
  await act(async () => fireEvent.change(profileSelect, {target: {value: 'generic-v1'}}));
}

describe('ATS resume compatibility panel', () => {
  it('loads profiles, evaluates read-only, and shows signals evidence limitations and unchanged hash', async () => {
    apiMock.mockImplementation(async (path: string) => {
      if (path.endsWith('/ats-resume-compatibility/profiles')) return profilesResponse;
      if (path.includes('/ats-resume-compatibility/evaluation?')) return evaluation();
      throw new Error(`Unexpected path ${path}`);
    });
    await renderConnected();
    expect(apiMock).toHaveBeenCalledWith(
      '/profiles/profile-1/ats-resume-compatibility/profiles',
    );
    expect(container.textContent).toContain('Platform resume v2 · TXT');
    expect(container.textContent).toContain('Generic local parser only · v1.0.0');
    expect(container.textContent).toContain('canonical://mjobs/local-parser-contract/v1');
    const button = getByRole(container, 'button', {name: 'Check ATS compatibility'}) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    await selectOptions();
    expect(button.disabled).toBe(false);

    await act(async () => fireEvent.click(button));
    await settle();
    const evaluationCall = apiMock.mock.calls.find(call =>
      String(call[0]).includes('/ats-resume-compatibility/evaluation?'));
    expect(evaluationCall?.[0]).toBe(
      '/profiles/profile-1/ats-resume-compatibility/evaluation?'
      + 'revision_id=revision-1&ats_profile_id=generic-v1',
    );
    expect(evaluationCall?.[1]).toBeUndefined();
    // Every request was a read-only GET (no init method supplied to api()).
    expect(apiMock.mock.calls.every(call => call[1] === undefined)).toBe(true);

    expect(container.textContent).toContain('Compatibility observations: AVAILABLE');
    expect(container.textContent).toContain('OBSERVED');
    expect(container.textContent).toContain('NOT_OBSERVED');
    expect(container.textContent).toContain('UNKNOWN');
    expect(container.textContent).toContain('UNKNOWN_PROVIDER_APPLICABILITY');
    expect(container.textContent).toContain('No verified provider rule is available.');
    expect(container.textContent).toContain('local-parser-contract');
    expect(container.textContent).toContain('Evidence provenance');
    expect(container.querySelector('[aria-label="Evaluation evidence provenance"]')?.textContent)
      .toContain('canonical://mjobs/local-parser-contract/v1');
    expect(container.querySelector('[aria-label="Evaluation evidence provenance"]')?.textContent)
      .toContain('b'.repeat(64));
    expect(container.textContent).toContain('confidence 1');
    expect(container.textContent).toContain('not an employer hiring score');
    expect(container.textContent).toContain('Local format and parse compatibility: 50%');
    expect(container.textContent).toContain('Unknown signals excluded: vendor-format');
    expect(container.textContent).toContain('Original document hash unchanged');
    expect(container.textContent).toContain(DOCUMENT_SHA);
    expect(container.textContent).toContain('Provider-specific applicability remains UNKNOWN.');
    expect(container.textContent).not.toContain('Generate resume');
    expect(container.textContent).not.toContain('Edit resume');
  });

  it('uses resume_id for base resumes without a revision id', async () => {
    const baseOnly: AtsCompatibilityDocument = {...resume, revision_id: undefined};
    apiMock.mockImplementation(async (path: string) => {
      if (path.endsWith('/ats-resume-compatibility/profiles')) return profilesResponse;
      return evaluation();
    });
    await renderConnected([baseOnly]);
    const documentSelect = container.querySelector<HTMLSelectElement>(
      'select[aria-label="Resume document"]',
    )!;
    await act(async () => fireEvent.change(documentSelect, {target: {value: 'resume-1'}}));
    const profileSelect = container.querySelector<HTMLSelectElement>(
      'select[aria-label="ATS compatibility profile"]',
    )!;
    await act(async () => fireEvent.change(profileSelect, {target: {value: 'generic-v1'}}));
    await act(async () => fireEvent.click(
      getByRole(container, 'button', {name: 'Check ATS compatibility'}),
    ));
    await settle();
    expect(apiMock).toHaveBeenCalledWith(
      '/profiles/profile-1/ats-resume-compatibility/evaluation?'
      + 'resume_id=resume-1&ats_profile_id=generic-v1',
    );
  });

  it('evaluates a selected ATS provider and shows the generic fallback readback', async () => {
    apiMock.mockImplementation(async (path: string) => {
      if (path.endsWith('/ats-resume-compatibility/profiles')) return profilesResponse;
      if (path.includes('/ats-resume-compatibility/evaluation?')) return evaluation({
        requested_ats_provider: 'greenhouse',
        profile_scope: 'GENERIC_FALLBACK',
        limitations: [
          'These are local format and text-parser observations, not an employer hiring score.',
          'No provider-scoped compatibility profile is registered for this ATS provider; '
            + 'only generic local observations are shown.',
        ],
      });
      throw new Error(`Unexpected path ${path}`);
    });
    await renderConnected();
    const documentSelect = container.querySelector<HTMLSelectElement>(
      'select[aria-label="Resume document"]',
    )!;
    await act(async () => fireEvent.change(documentSelect, {target: {value: 'revision-1'}}));
    const providerSelect = container.querySelector<HTMLSelectElement>(
      'select[aria-label="ATS provider"]',
    )!;
    expect(Array.from(providerSelect.options).map(option => option.value))
      .toEqual(['', 'ashby', 'greenhouse', 'lever']);
    await act(async () => fireEvent.change(providerSelect, {target: {value: 'greenhouse'}}));
    expect(container.querySelector<HTMLSelectElement>(
      'select[aria-label="ATS compatibility profile"]',
    )!.value).toBe('');
    const button = getByRole(container, 'button', {name: 'Check ATS compatibility'}) as HTMLButtonElement;
    expect(button.disabled).toBe(false);
    await act(async () => fireEvent.click(button));
    await settle();
    expect(apiMock).toHaveBeenCalledWith(
      '/profiles/profile-1/ats-resume-compatibility/evaluation?'
      + 'revision_id=revision-1&ats_provider=greenhouse',
    );
    expect(container.textContent).toContain('Requested ATS provider: greenhouse');
    expect(container.textContent).toContain('provider applicability: UNKNOWN');
    expect(container.textContent).toContain('No provider-scoped compatibility profile is registered');
    expect(container.textContent).toContain('Local format and parse compatibility: 50%');
  });

  it('rejects a provider readback for a different ATS provider', async () => {
    apiMock.mockImplementation(async (path: string) => {
      if (path.endsWith('/ats-resume-compatibility/profiles')) return profilesResponse;
      return evaluation({
        requested_ats_provider: 'lever',
        profile_scope: 'GENERIC_FALLBACK',
      });
    });
    await renderConnected();
    const documentSelect = container.querySelector<HTMLSelectElement>(
      'select[aria-label="Resume document"]',
    )!;
    await act(async () => fireEvent.change(documentSelect, {target: {value: 'revision-1'}}));
    const providerSelect = container.querySelector<HTMLSelectElement>(
      'select[aria-label="ATS provider"]',
    )!;
    await act(async () => fireEvent.change(providerSelect, {target: {value: 'greenhouse'}}));
    await act(async () => fireEvent.click(
      getByRole(container, 'button', {name: 'Check ATS compatibility'}),
    ));
    await settle();
    expect(container.textContent).toContain(
      'ATS compatibility readback did not match the selected ATS provider and unchanged document.',
    );
    expect(container.textContent).not.toContain('Compatibility observations:');
  });

  it('shows explicit UNKNOWN with no signals for an unsupported provider result', async () => {
    apiMock.mockImplementation(async (path: string) => {
      if (path.endsWith('/ats-resume-compatibility/profiles')) return profilesResponse;
      return evaluation({
        status: 'UNKNOWN',
        reason: 'UNSUPPORTED_OR_UNKNOWN_ATS_PROVIDER',
        profile: null,
        signals: [],
        requested_ats_provider: 'imaginary_ats',
        profile_scope: 'UNKNOWN_PROVIDER',
        limitations: ['The selected ATS provider is not in the supported provider catalog.'],
        score: null,
        score_kind: null,
        scoring_explanation: null,
      });
    });
    await renderConnected();
    await selectOptions();
    await act(async () => fireEvent.click(
      getByRole(container, 'button', {name: 'Check ATS compatibility'}),
    ));
    await settle();
    expect(container.textContent).toContain('Compatibility observations: UNKNOWN');
    expect(container.textContent).toContain('UNSUPPORTED_OR_UNKNOWN_ATS_PROVIDER');
    expect(container.textContent).toContain(
      'No evaluable compatibility signals are available; the result remains UNKNOWN.',
    );
    expect(container.querySelectorAll('[data-signal-id]').length).toBe(0);
    expect(container.textContent).toContain('No compatibility score is reported for this result.');
    expect(container.textContent).not.toContain('Local format and parse compatibility:');
  });

  it('shows explicit stale-profile UNKNOWN instead of rejecting it as malformed', async () => {
    apiMock.mockImplementation(async (path: string) => {
      if (path.endsWith('/ats-resume-compatibility/profiles')) return profilesResponse;
      return evaluation({
        status: 'UNKNOWN',
        reason: 'PROFILE_STALE',
        profile: null,
        signals: [],
        requested_ats_provider: null,
        profile_scope: 'EXPLICIT_PROFILE',
        limitations: [
          'These are local format and text-parser observations, not an employer hiring score.',
          'Provider-specific applicability and rules remain UNKNOWN.',
          'The original document was read only; no resume bytes were modified.',
        ],
        score: null,
        score_kind: null,
        scoring_explanation: null,
      });
    });
    await renderConnected();
    await selectOptions();
    await act(async () => fireEvent.click(
      getByRole(container, 'button', {name: 'Check ATS compatibility'}),
    ));
    await settle();
    expect(container.textContent).toContain('Compatibility observations: UNKNOWN');
    expect(container.textContent).toContain('PROFILE_STALE');
    expect(container.querySelectorAll('[data-signal-id]').length).toBe(0);
    expect(container.textContent).toContain('No compatibility score is reported for this result.');
    expect(container.textContent).not.toContain('did not match the selected');
    expect(container.textContent).not.toContain('Local format and parse compatibility:');
  });

  it('rejects malformed evidence provenance in an evaluation readback', async () => {
    apiMock.mockImplementation(async (path: string) => {
      if (path.endsWith('/ats-resume-compatibility/profiles')) return profilesResponse;
      return evaluation({
        profile: {
          version: '1.0.0',
          effective_from: '2026-01-01',
          expires_on: '2027-12-31',
          evidence: [{id: 'local-parser-contract', source: 'canonical://x', sha256: 'not-a-sha'}],
        },
      });
    });
    await renderConnected();
    await selectOptions();
    await act(async () => fireEvent.click(
      getByRole(container, 'button', {name: 'Check ATS compatibility'}),
    ));
    await settle();
    expect(container.textContent).toContain(
      'ATS compatibility readback did not match the selected profile and unchanged document.',
    );
    expect(container.textContent).not.toContain('Compatibility observations:');
  });

  it('rejects a mismatched document hash readback and shows no result', async () => {
    apiMock.mockImplementation(async (path: string) => {
      if (path.endsWith('/ats-resume-compatibility/profiles')) return profilesResponse;
      return evaluation({document_sha256: 'f'.repeat(64)});
    });
    await renderConnected();
    await selectOptions();
    await act(async () => fireEvent.click(
      getByRole(container, 'button', {name: 'Check ATS compatibility'}),
    ));
    await settle();
    expect(container.textContent).toContain(
      'ATS compatibility readback did not match the selected profile and unchanged document.',
    );
    expect(container.textContent).not.toContain('Compatibility observations:');
  });

  it('rejects profiles belonging to another subject profile', async () => {
    apiMock.mockResolvedValue({...profilesResponse, owner_profile_id: 'other-profile'});
    await renderConnected();
    expect(container.textContent).toContain(
      'Compatibility profiles belong to another profile or are malformed.',
    );
    expect(container.querySelectorAll('select[aria-label="ATS compatibility profile"] option').length)
      .toBe(1);
  });

  it('rejects a score outside the supported range as malformed', async () => {
    apiMock.mockImplementation(async (path: string) => {
      if (path.endsWith('/ats-resume-compatibility/profiles')) return profilesResponse;
      return {...evaluation(), score: 101};
    });
    await renderConnected();
    await selectOptions();
    await act(async () => fireEvent.click(
      getByRole(container, 'button', {name: 'Check ATS compatibility'}),
    ));
    await settle();
    expect(container.textContent).toContain(
      'ATS compatibility readback did not match the selected profile and unchanged document.',
    );
    expect(container.textContent).not.toContain('87');
  });

  it('shows empty states when no documents or profiles are registered', async () => {
    apiMock.mockResolvedValue({
      owner_profile_id: 'profile-1',
      as_of: null,
      supported_ats_providers: [],
      profiles: [],
    });
    await renderConnected([]);
    expect(container.textContent).toContain(
      'Upload a resume document before checking ATS compatibility.',
    );
    expect(container.textContent).toContain(
      'No ATS compatibility profiles are registered in this workspace.',
    );
  });
});
