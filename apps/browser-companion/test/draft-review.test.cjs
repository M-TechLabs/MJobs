const test = require('node:test');
const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const {
  adaptResumeDraftReview, adaptCoverLetterPreview, adaptCoverLetterEdit, adaptResumeDraftEdit,
  validateResumeSaveReceipt, validateCoverLetterApplication,
  validateCoverLetterSaveReceipt, validateReviewedCoverLetterReadback,
  coverIssuedFingerprints, canonicalJson, textDiff,
} = require('../draft-review.js');

const jobFingerprint = 'a'.repeat(64);
const factFingerprint = 'b'.repeat(64);

function fixture() {
  const identity = {
    canonicalJobId: 'job-7', profileId: 'profile-2', workspaceVersion: 3,
    profileVersion: 'profile-revision-4', jobFingerprint, templateVersion: 'template-v2',
    captureRequestId: 'capture-9', captureRevision: 5, connectionRevision: 2,
    backendOrigin: 'http://127.0.0.1:8000',
  };
  const fact = {
    fact_id: 'fact-1', source: 'resume_upload', kind: 'experience',
    profile_version: identity.profileVersion, fact_fingerprint: factFingerprint,
  };
  const preview = (text, version = identity.workspaceVersion) => ({
    profile_id: identity.profileId,
    job_id: identity.canonicalJobId,
    workspace_version: version,
    profile_version: identity.profileVersion,
    job_fingerprint: identity.jobFingerprint,
    template: { version: identity.templateVersion },
    preview_text: text,
    rendered_sections: [],
    source_refs: { facts: [fact] },
    read_only: true,
    text_only: true,
    document_generated: false,
  });
  return {
    context: {
      capture: {
        status: 'MATCH', canonicalJobId: identity.canonicalJobId,
        requestId: identity.captureRequestId, revision: identity.captureRevision,
        pageUrl: 'https://jobs.example/private-session/secret',
        title: 'Untrusted page title must not be rendered by the adapter',
      },
      profileId: identity.profileId,
      workspaceVersion: identity.workspaceVersion,
      profileVersion: identity.profileVersion,
      jobFingerprint: identity.jobFingerprint,
      templateVersion: identity.templateVersion,
      connectionRevision: identity.connectionRevision,
      backendOrigin: identity.backendOrigin,
    },
    authority: {
      status: 'CHECKED_LOCAL_API',
      identity,
      beforePreview: preview('Previously saved resume text', identity.workspaceVersion - 1),
      approvedFacts: [{ ...fact, verified: true, user_approved: true, confidence: 92 }],
    },
    response: preview('Proposed resume text'),
  };
}

test('review requires explicit action and a trusted checked before/fact envelope', () => {
  const values = fixture();
  assert.equal(adaptResumeDraftReview({ ...values, action: 'LOAD' }).status, 'BLOCKED');
  assert.equal(adaptResumeDraftReview({ context: values.context, response: values.response, action: 'REVIEW_DRAFT' }).status, 'UNAVAILABLE');
  const result = adaptResumeDraftReview({ ...values, action: 'REVIEW_DRAFT' });
  assert.equal(result.status, 'READY_FOR_USER_REVIEW');
  assert.equal(result.identity.canonicalJobId, 'job-7');
  assert.equal(result.identity.artifactRevision, 3);
  assert.equal(result.beforeText, 'Previously saved resume text');
  assert.equal(result.afterText, 'Proposed resume text');
  assert.deepEqual(result.factEvidence, [{
    factId: 'fact-1', source: 'resume_upload', kind: 'experience',
    profileVersion: 'profile-revision-4', fingerprint: factFingerprint,
  }]);
  assert.equal(JSON.stringify(result).includes('jobs.example'), false);
  assert.equal(JSON.stringify(result).includes('Untrusted page title'), false);
});

test('capture, backend, profile, job, workspace, template, and snapshot mismatches fail closed', () => {
  const variants = [
    values => ({ ...values, context: { ...values.context, capture: { ...values.context.capture, status: 'AMBIGUOUS' } } }),
    values => ({ ...values, authority: { ...values.authority, identity: { ...values.authority.identity, captureRevision: 4 } } }),
    values => ({ ...values, authority: { ...values.authority, identity: { ...values.authority.identity, backendOrigin: 'http://localhost:9000' } } }),
    values => ({ ...values, response: { ...values.response, profile_id: 'other-profile' } }),
    values => ({ ...values, response: { ...values.response, job_id: 'other-job' } }),
    values => ({ ...values, response: { ...values.response, workspace_version: 2 } }),
    values => ({ ...values, response: { ...values.response, template: { version: 'old-template' } } }),
    values => ({ ...values, authority: { ...values.authority, beforePreview: { ...values.authority.beforePreview, job_fingerprint: 'c'.repeat(64) } } }),
  ];
  for (const variant of variants) {
    const result = adaptResumeDraftReview({ ...variant(fixture()), action: 'REVIEW_DRAFT' });
    assert.equal(result.status, 'BLOCKED');
  }
});

test('unverified, duplicate, malformed, stale, and hash-shaped facts cannot be displayed', () => {
  const cases = [
    facts => [{ ...facts[0], verified: false }],
    facts => [{ ...facts[0], user_approved: false }],
    facts => [{ ...facts[0], confidence: 79 }],
    facts => [facts[0], { ...facts[0] }],
    facts => [{ ...facts[0], fact_id: 'bad id', fact_fingerprint: factFingerprint }],
    facts => [{ ...facts[0], profile_version: 'stale' }],
    facts => [{ ...facts[0], source: 'page supplied', fact_fingerprint: factFingerprint }],
  ];
  for (const alter of cases) {
    const values = fixture();
    values.authority.approvedFacts = alter(values.authority.approvedFacts);
    assert.equal(adaptResumeDraftReview({ ...values, action: 'REVIEW_DRAFT' }).status, 'BLOCKED');
  }

  const duplicatedResponse = fixture();
  duplicatedResponse.response.source_refs.facts.push({ ...duplicatedResponse.response.source_refs.facts[0] });
  assert.equal(adaptResumeDraftReview({ ...duplicatedResponse, action: 'REVIEW_DRAFT' }).status, 'BLOCKED');
});

test('bounds reject oversized texts, identifiers, fact counts, and raw NUL material', () => {
  const oversizedText = fixture();
  oversizedText.response.preview_text = 'x'.repeat(50_001);
  assert.equal(adaptResumeDraftReview({ ...oversizedText, action: 'REVIEW_DRAFT' }).status, 'BLOCKED');

  const nulText = fixture();
  nulText.authority.beforePreview.preview_text = 'safe\0page material';
  assert.equal(adaptResumeDraftReview({ ...nulText, action: 'REVIEW_DRAFT' }).status, 'BLOCKED');

  const oversizedFacts = fixture();
  oversizedFacts.authority.approvedFacts = Array(1_001).fill(oversizedFacts.authority.approvedFacts[0]);
  assert.equal(adaptResumeDraftReview({ ...oversizedFacts, action: 'REVIEW_DRAFT' }).status, 'BLOCKED');

  const badOrigin = fixture();
  badOrigin.context.backendOrigin = 'https://127.0.0.1:8000';
  assert.equal(adaptResumeDraftReview({ ...badOrigin, action: 'REVIEW_DRAFT' }).status, 'BLOCKED');

  const oversizedId = fixture();
  oversizedId.context.capture.canonicalJobId = `j${'x'.repeat(128)}`;
  assert.equal(adaptResumeDraftReview({ ...oversizedId, action: 'REVIEW_DRAFT' }).status, 'BLOCKED');

  const oversizedSource = fixture();
  oversizedSource.authority.approvedFacts[0].source = 's'.repeat(201);
  assert.equal(adaptResumeDraftReview({ ...oversizedSource, action: 'REVIEW_DRAFT' }).status, 'BLOCKED');
});

test('before preview must be the immediately preceding saved revision; first revision uses itself', () => {
  const values = fixture();
  const sameVersion = { ...values, authority: { ...values.authority,
    beforePreview: { ...values.authority.beforePreview, workspace_version: 3 } } };
  assert.equal(adaptResumeDraftReview({ ...sameVersion, action: 'REVIEW_DRAFT' }).status, 'BLOCKED');
  const skipped = { ...values, authority: { ...values.authority,
    beforePreview: { ...values.authority.beforePreview, workspace_version: 1 } } };
  assert.equal(adaptResumeDraftReview({ ...skipped, action: 'REVIEW_DRAFT' }).status, 'BLOCKED');
  const first = fixture();
  for (const holder of [first.context, first.authority.identity]) holder.workspaceVersion = 1;
  first.authority.beforePreview.workspace_version = 1;
  first.response.workspace_version = 1;
  assert.equal(adaptResumeDraftReview({ ...first, action: 'REVIEW_DRAFT' }).status, 'READY_FOR_USER_REVIEW');
});

test('integer-valued confidence is accepted in either Python encoding but tampering is not', async () => {
  const { createHash } = require('node:crypto');
  const { buildApprovedFacts, issuedFingerprints } = require('../draft-review.js');
  const row = { fact_id: 'f1', kind: 'skill', source: 'upload', text: 'Python', confidence: 100, verified: true, user_approved: true };
  const hash = confidence => createHash('sha256').update(
    `{"confidence":${confidence},"fact_id":"f1","kind":"skill","source":"upload","text":"Python","user_approved":true,"verified":true}`).digest('hex');
  const profile = { version: 'pv', facts: [row] };
  const preview = fp => ({ source_refs: { facts: [{ fact_id: 'f1', fact_fingerprint: fp }] } });
  for (const encoded of ['100', '100.0']) {
    const [fact] = await buildApprovedFacts(profile, issuedFingerprints(preview(hash(encoded))));
    assert.equal(fact.fact_fingerprint, hash(encoded));
  }
  const [tampered] = await buildApprovedFacts({ ...profile, facts: [{ ...row, text: 'Other' }] },
    issuedFingerprints(preview(hash('100.0'))));
  assert.notEqual(tampered.fact_fingerprint, hash('100.0'));
  assert.notEqual(tampered.fact_fingerprint, hash('100'));
  const [fractional] = await buildApprovedFacts({ ...profile, facts: [{ ...row, confidence: 90.5 }] }, new Map());
  assert.equal(fractional.fact_fingerprint.length, 64);
});

test('text diff reports only the changed middle lines and handles invalid or unchanged input', () => {
  assert.equal(textDiff('A\nold\nC', 'A\nnew\nC'), '− old\n+ new');
  assert.equal(textDiff('A\nB', 'A\nB\nC'), '+ C');
  assert.equal(textDiff('A\nB\nC', 'A\nC'), '− B');
  assert.equal(textDiff('same', 'same'), 'No text changes.');
  assert.equal(textDiff('safe', 'bad\0text'), '');
  assert.equal(textDiff('', 'A\nB'), '+ A\n+ B');
  assert.equal(textDiff('A\nB', ''), '− A\n− B');
  assert.equal(textDiff('', ''), 'No text changes.');
});

const PROFILE_VERSION = 'c'.repeat(64);
const COVER_JOB_FP = 'd'.repeat(64);
const RESUME_JOB_FP = 'e'.repeat(64);

function sha256(text) {
  return createHash('sha256').update(text, 'utf8').digest('hex');
}

function computeFactFingerprint(row) {
  return sha256(canonicalJson({
    confidence: row.confidence, fact_id: row.fact_id, kind: row.kind,
    source: row.source, text: row.text, user_approved: row.user_approved,
    verified: row.verified,
  }));
}

function approvedFactRow(overrides = {}) {
  const row = {
    fact_id: 'fact-1', id: 'fact-1', kind: 'experience', source: 'resume_upload',
    text: 'Ran platforms', confidence: 92, verified: true, user_approved: true,
    ...overrides,
  };
  return { ...row, fact_fingerprint: computeFactFingerprint(row) };
}

function coverFixture() {
  const fact = approvedFactRow();
  const identity = {
    canonicalJobId: 'job-7', profileId: 'profile-2', profileVersion: PROFILE_VERSION,
    jobFingerprint: COVER_JOB_FP, style: 'professional', length: 'normal',
    captureRequestId: 'capture-9', captureRevision: 5, connectionRevision: 2,
    backendOrigin: 'http://127.0.0.1:8000',
  };
  const preview = (text, style = identity.style, length = identity.length) => ({
    schema_version: 1, status: 'READY', preview_text: text,
    profile_id: identity.profileId, profile_version: identity.profileVersion,
    job_id: identity.canonicalJobId, job_fingerprint: identity.jobFingerprint,
    fact_ids: ['fact-1'], source_fact_ids: ['fact-1'],
    source_fact_fingerprints: { 'fact-1': fact.fact_fingerprint },
    source_facts: [{
      fact_id: 'fact-1', kind: fact.kind, source: fact.source, verified: true,
      user_approved: true, confidence: fact.confidence, sha256: fact.fact_fingerprint,
      matched_terms: ['platforms'],
    }],
    matched_terms: { 'fact-1': ['platforms'] },
    responsibilities: ['Run platforms'], skills: ['platforms'],
    skill_strengths: { platforms: 'REQUIRED' }, company_identity: 'SOURCE_LISTED',
    company_context: null, company_context_evidence: { included: false },
    company_context_caveat: '', company_claims: [], job_evidence: {}, style, length,
    read_only: true, document_created: false,
  });
  return {
    fact,
    identity,
    context: {
      capture: {
        status: 'MATCH', canonicalJobId: identity.canonicalJobId,
        requestId: identity.captureRequestId, revision: identity.captureRevision,
        pageUrl: 'https://jobs.example/private-session/secret',
        title: 'Untrusted page title must not be rendered by the adapter',
      },
      profileId: identity.profileId, profileVersion: identity.profileVersion,
      jobFingerprint: identity.jobFingerprint, style: identity.style, length: identity.length,
      connectionRevision: identity.connectionRevision, backendOrigin: identity.backendOrigin,
    },
    authority: {
      status: 'CHECKED_LOCAL_API', identity,
      approvedFacts: [{
        fact_id: fact.fact_id, source: fact.source, kind: fact.kind,
        profile_version: PROFILE_VERSION, fact_fingerprint: fact.fact_fingerprint,
        verified: true, user_approved: true, confidence: fact.confidence,
      }],
    },
    response: preview('Dear hiring manager,\nI ran platforms.'),
    preview,
  };
}

test('canonical JSON matches Python sorted compact JSON with UTF-8 text', () => {
  const material = {
    profile_id: 'profile-1', profile_version: 'p'.repeat(64), job_id: 'job-7',
    job_fingerprint: 'a'.repeat(64), template_id: 'verified-headings-v1',
    template_version: '1',
    sections: [{ section_id: 'summary', visible: true, position: 0, fact_ids: ['fact-1'] }],
    rendered_text: 'Line one\nLine two — ü',
    source_refs: { facts: [{
      fact_id: 'fact-1', source: 'resume_upload', kind: 'summary',
      profile_version: 'p'.repeat(64), fact_fingerprint: 'b'.repeat(64),
    }] },
  };
  const encoded = canonicalJson(material);
  assert.equal(encoded, '{"job_fingerprint":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","job_id":"job-7","profile_id":"profile-1","profile_version":"pppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppp","rendered_text":"Line one\\nLine two — ü","sections":[{"fact_ids":["fact-1"],"position":0,"section_id":"summary","visible":true}],"source_refs":{"facts":[{"fact_fingerprint":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","fact_id":"fact-1","kind":"summary","profile_version":"pppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppp","source":"resume_upload"}]},"template_id":"verified-headings-v1","template_version":"1"}');
  assert.equal(sha256(encoded), '4999d829a10402a8b2e92c1d3659f71412d5e62c8c791d64ee27100b0731aba0');
});

test('cover letter review requires an explicit action, checked facts and a trusted envelope', () => {
  const values = coverFixture();
  assert.equal(adaptCoverLetterPreview({ ...values, action: 'LOAD' }).status, 'BLOCKED');
  assert.equal(adaptCoverLetterPreview({
    context: values.context, response: values.response, action: 'REVIEW_COVER_LETTER',
  }).status, 'UNAVAILABLE');
  const result = adaptCoverLetterPreview({ ...values, action: 'REVIEW_COVER_LETTER' });
  assert.equal(result.status, 'READY_FOR_USER_REVIEW');
  assert.equal(result.identity.canonicalJobId, 'job-7');
  assert.equal(result.identity.style, 'professional');
  assert.equal(result.previewText, 'Dear hiring manager,\nI ran platforms.');
  assert.equal(result.beforeText, null);
  assert.deepEqual(result.factEvidence, [{
    factId: 'fact-1', source: 'resume_upload', kind: 'experience',
    profileVersion: PROFILE_VERSION, fingerprint: values.fact.fact_fingerprint,
    matchedTerms: ['platforms'],
  }]);
  assert.equal(JSON.stringify(result).includes('jobs.example'), false);
  assert.equal(JSON.stringify(result).includes('Untrusted page title'), false);
});

test('cover letter review accepts a verified previous preview as before text', () => {
  const values = coverFixture();
  const previousIdentity = { ...values.identity, style: 'warm', length: 'concise' };
  const result = adaptCoverLetterPreview({
    ...values,
    response: values.preview('Dear team,\nI ran platforms.', 'technical', 'concise'),
    context: { ...values.context, style: 'technical', length: 'concise' },
    authority: {
      ...values.authority,
      identity: { ...values.identity, style: 'technical', length: 'concise' },
      previousPreview: { identity: previousIdentity, previewText: 'Dear team,\nEarlier wording.' },
    },
    action: 'REVIEW_COVER_LETTER',
  });
  assert.equal(result.status, 'READY_FOR_USER_REVIEW');
  assert.equal(result.beforeText, 'Dear team,\nEarlier wording.');
  assert.equal(result.beforeStyle, 'warm');
  assert.equal(result.beforeLength, 'concise');
  assert.equal(result.identity.style, 'technical');
  assert.equal(result.identity.length, 'concise');

  const mismatched = adaptCoverLetterPreview({
    ...values,
    authority: {
      ...values.authority,
      previousPreview: {
        identity: { ...values.identity, profileId: 'other-profile' },
        previewText: 'Earlier wording.',
      },
    },
    action: 'REVIEW_COVER_LETTER',
  });
  assert.equal(mismatched.status, 'BLOCKED');
});

test('cover letter edits retain source-grounded company claims and verified fact provenance', () => {
  const values = coverFixture();
  const claim = { field: 'summary', text: 'builds rail', sources: [
    { origin: 'PAGE', sentence: 'We build rail.', preceding: [], cut_off: false },
  ] };
  const response = { ...values.response,
    preview_text: 'Dear team,\nI ran platforms.\n\nExample builds rail.',
    company_context: { content_origin: 'GENERATED', content_status: 'SOURCE_GROUNDED', source_url: 'https://x.example/about' },
    company_claims: [claim],
  };
  const reviewed = adaptCoverLetterPreview({ ...values, response, action: 'REVIEW_COVER_LETTER' });
  assert.equal(reviewed.status, 'READY_FOR_USER_REVIEW');
  const edited = adaptCoverLetterEdit({ reviewed, text: `${reviewed.previewText}\n\nI can contribute.` });
  assert.equal(edited.status, 'READY_FOR_REVIEW');
  assert.equal(edited.factEvidence.length, 1);
  assert.equal(adaptCoverLetterEdit({ reviewed, text: 'Dear team,\nI can contribute.' }).status, 'BLOCKED');
  assert.equal(adaptCoverLetterEdit({ reviewed, text: '   ' }).status, 'BLOCKED');
  const userProvided = adaptCoverLetterPreview({ ...values,
    response: { ...response,
      company_context: { content_origin: 'USER_PROVIDED', content_status: 'UNVERIFIED', source_url: 'https://x.example/about' },
      company_claims: [{ ...claim, sources: [] }],
    }, action: 'REVIEW_COVER_LETTER' });
  assert.equal(userProvided.status, 'READY_FOR_USER_REVIEW');
  assert.equal(adaptCoverLetterEdit({ reviewed: userProvided, text: userProvided.previewText }).status, 'BLOCKED');
});

test('cover letter preview lists the source sentence for every company claim or blocks', () => {
  const values = coverFixture();
  const company_context = { content_origin: 'GENERATED', content_status: 'SOURCE_GROUNDED', source_url: 'https://x.example/about' };
  const claim = { field: 'summary', text: 'builds rail', sources: [
    { origin: 'PAGE', sentence: 'We no longer builds rail.', preceding: ['Our history.'], cut_off: false },
  ] };
  const adapt = company_claims => adaptCoverLetterPreview({ ...values,
    response: { ...values.response, company_context, company_claims }, action: 'REVIEW_COVER_LETTER' });
  const ready = adapt([claim]);
  assert.equal(ready.status, 'READY_FOR_USER_REVIEW');
  assert.match(ready.companyClaimsText, /Source sentence: We no longer builds rail\./);
  assert.match(ready.companyClaimsText, /Text just before: Our history\./);
  assert.match(ready.companyClaimsText, /does not check meaning/);
  for (const claims of [undefined, [], [{ ...claim, sources: [] }]]) {
    assert.equal(adapt(claims).status, 'BLOCKED');
  }
});

test('cover letter previews fail closed on mismatched identity, provenance, or unsafe content', () => {
  const variants = [
    values => ({ ...values, context: { ...values.context, capture: { ...values.context.capture, status: 'AMBIGUOUS' } } }),
    values => ({ ...values, authority: { ...values.authority, identity: { ...values.authority.identity, captureRevision: 4 } } }),
    values => ({ ...values, authority: { ...values.authority, identity: { ...values.authority.identity, backendOrigin: 'http://localhost:9000' } } }),
    values => ({ ...values, response: { ...values.response, profile_id: 'other-profile' } }),
    values => ({ ...values, response: { ...values.response, job_id: 'other-job' } }),
    values => ({ ...values, response: { ...values.response, profile_version: 'f'.repeat(64) } }),
    values => ({ ...values, response: { ...values.response, job_fingerprint: 'f'.repeat(64) } }),
    values => ({ ...values, response: { ...values.response, style: 'warm' } }),
    values => ({ ...values, response: { ...values.response, length: 'detailed' } }),
    values => ({ ...values, response: { ...values.response, read_only: false } }),
    values => ({ ...values, response: { ...values.response, document_created: true } }),
    values => ({ ...values, response: { ...values.response, preview_text: '' } }),
    values => ({ ...values, response: { ...values.response, preview_text: 'x'.repeat(20_001) } }),
    values => ({ ...values, response: { ...values.response, preview_text: 'safe\0page material' } }),
    values => ({ ...values, response: { ...values.response, fact_ids: [] } }),
    values => ({ ...values, response: { ...values.response, source_fact_ids: ['other-fact'] } }),
    values => ({ ...values, response: { ...values.response, source_fact_fingerprints: { 'fact-1': 'f'.repeat(64) } } }),
    values => ({ ...values, response: { ...values.response, source_facts: [{ ...values.response.source_facts[0], verified: false }] } }),
    values => ({ ...values, response: { ...values.response, source_facts: [{ ...values.response.source_facts[0], user_approved: false }] } }),
    values => ({ ...values, response: { ...values.response, source_facts: [{ ...values.response.source_facts[0], confidence: 79 }] } }),
    values => ({ ...values, response: { ...values.response, source_facts: [{ ...values.response.source_facts[0], source: 'page supplied' }] } }),
    values => ({ ...values, response: { ...values.response, matched_terms: {} } }),
    values => ({ ...values, response: { ...values.response, company_context: { content_origin: 'PAGE', content_status: 'UNVERIFIED', source_url: 'https://x.example' } } }),
    values => ({ ...values, authority: { ...values.authority, approvedFacts: [{ ...values.authority.approvedFacts[0], verified: false }] } }),
    values => ({ ...values, authority: { ...values.authority, approvedFacts: [{ ...values.authority.approvedFacts[0], user_approved: false }] } }),
    values => ({ ...values, authority: { ...values.authority, approvedFacts: [{ ...values.authority.approvedFacts[0], confidence: 79 }] } }),
    values => ({ ...values, authority: { ...values.authority, approvedFacts: [{ ...values.authority.approvedFacts[0], fact_fingerprint: 'f'.repeat(64) }] } }),
    values => ({ ...values, authority: { ...values.authority, approvedFacts: [values.authority.approvedFacts[0], { ...values.authority.approvedFacts[0] }] } }),
    values => ({ ...values, context: { ...values.context, style: 'unsupported' } }),
    values => ({ ...values, context: { ...values.context, length: 'epic' } }),
    values => ({ ...values, context: { ...values.context, profileVersion: 'short' } }),
    values => ({ ...values, context: { ...values.context, backendOrigin: 'http://127.0.0.1:8000/other' } }),
  ];
  for (const variant of variants) {
    assert.equal(adaptCoverLetterPreview({ ...variant(coverFixture()), action: 'REVIEW_COVER_LETTER' }).status, 'BLOCKED');
  }
});

test('cover letter issued fingerprints rebuild approved profile facts and detect tampering', async () => {
  const { buildApprovedFacts } = require('../draft-review.js');
  const values = coverFixture();
  const profile = {
    id: values.identity.profileId, version: PROFILE_VERSION,
    facts: [{ ...values.fact }],
  };
  const [fact] = await buildApprovedFacts(profile, coverIssuedFingerprints(values.response));
  assert.equal(fact.fact_fingerprint, values.fact.fact_fingerprint);
  const [tampered] = await buildApprovedFacts(
    { ...profile, facts: [{ ...values.fact, text: 'Invented claim' }] },
    coverIssuedFingerprints(values.response));
  assert.notEqual(tampered.fact_fingerprint, values.fact.fact_fingerprint);
});

function resumeEditFixture({ workspaceVersion = 2 } = {}) {
  const fact = approvedFactRow({ fact_id: 'fact-1', id: 'fact-1', kind: 'summary', text: 'Ships reliable services', source: 'resume_upload' });
  const identity = {
    canonicalJobId: 'job-7', profileId: 'profile-2', profileVersion: 'profile-revision-4',
    jobFingerprint: RESUME_JOB_FP, templateId: 'verified-headings-v1', templateVersion: '1',
    workspaceVersion,
    captureRequestId: 'capture-9', captureRevision: 5, connectionRevision: 2,
    backendOrigin: 'http://127.0.0.1:8000',
  };
  const sections = [
    { section_id: 'summary', visible: true, position: 0, fact_ids: ['fact-1'] },
    { section_id: 'experience', visible: true, position: 1, fact_ids: ['fact-1'] },
  ];
  const ref = {
    fact_id: 'fact-1', source: fact.source, kind: fact.kind,
    profile_version: identity.profileVersion, fact_fingerprint: fact.fact_fingerprint,
  };
  const beforePreview = {
    profile_id: identity.profileId, job_id: identity.canonicalJobId,
    workspace_version: workspaceVersion, profile_version: identity.profileVersion,
    job_fingerprint: identity.jobFingerprint, template: { version: '1' },
    preview_text: 'Before summary', rendered_sections: [],
    source_refs: { facts: [ref] }, read_only: true, text_only: true, document_generated: false,
  };
  const response = {
    profile_id: identity.profileId, profile_version: identity.profileVersion,
    job_id: identity.canonicalJobId, job_fingerprint: identity.jobFingerprint,
    template_id: identity.templateId, template_version: identity.templateVersion,
    sections, rendered_text: 'After summary', source_refs: { facts: [ref, { ...ref }] },
    rendered_sections: [], keyword_alignment: {},
    read_only: true, text_only: true, ats_safe: true, document_generated: false,
    ...(workspaceVersion === null ? {} : { base_workspace_version: workspaceVersion }),
  };
  response.preview_fingerprint = sha256(canonicalJson({
    profile_id: response.profile_id, profile_version: response.profile_version,
    job_id: response.job_id, job_fingerprint: response.job_fingerprint,
    template_id: response.template_id, template_version: response.template_version,
    sections: response.sections, rendered_text: response.rendered_text,
    source_refs: response.source_refs,
  }));
  return {
    fact,
    identity,
    sections,
    context: {
      capture: {
        status: 'MATCH', canonicalJobId: identity.canonicalJobId,
        requestId: identity.captureRequestId, revision: identity.captureRevision,
        pageUrl: 'https://jobs.example/private-session/secret',
        title: 'Untrusted page title must not be rendered by the adapter',
      },
      profileId: identity.profileId, profileVersion: identity.profileVersion,
      jobFingerprint: identity.jobFingerprint, templateId: identity.templateId,
      templateVersion: identity.templateVersion, sections,
      workspaceVersion, connectionRevision: identity.connectionRevision,
      backendOrigin: identity.backendOrigin,
    },
    authority: {
      status: 'CHECKED_LOCAL_API', identity,
      beforePreview: workspaceVersion === null ? null : beforePreview,
      approvedFacts: [{
        fact_id: 'fact-1', source: fact.source, kind: fact.kind,
        profile_version: 'profile-revision-4', fact_fingerprint: fact.fact_fingerprint,
        verified: true, user_approved: true, confidence: 92,
      }],
    },
    response,
  };
}

test('resume draft edit requires an explicit action, verified preview fingerprint and approved facts', async () => {
  const values = resumeEditFixture();
  assert.equal((await adaptResumeDraftEdit({ ...values, action: 'LOAD' })).status, 'BLOCKED');
  assert.equal((await adaptResumeDraftEdit({
    context: values.context, response: values.response, action: 'PREVIEW_RESUME_EDIT',
  })).status, 'UNAVAILABLE');
  const result = await adaptResumeDraftEdit({ ...values, action: 'PREVIEW_RESUME_EDIT' });
  assert.equal(result.status, 'READY_FOR_REVIEW');
  assert.equal(result.identity.baseWorkspaceVersion, 2);
  assert.equal(result.previewFingerprint, values.response.preview_fingerprint);
  assert.equal(result.beforeText, 'Before summary');
  assert.equal(result.afterText, 'After summary');
  assert.equal(result.factEvidence.length, 1);
  assert.equal(JSON.stringify(result).includes('jobs.example'), false);
  assert.equal(JSON.stringify(result).includes('Untrusted page title'), false);
});

test('resume draft edit supports a first revision and rejects stale or tampered previews', async () => {
  const first = resumeEditFixture({ workspaceVersion: null });
  const firstResult = await adaptResumeDraftEdit({ ...first, action: 'PREVIEW_RESUME_EDIT' });
  assert.equal(firstResult.status, 'READY_FOR_REVIEW');
  assert.equal(firstResult.beforeText, null);
  assert.equal(firstResult.identity.baseWorkspaceVersion, null);
  const withBefore = await adaptResumeDraftEdit({
    ...first,
    authority: { ...first.authority, beforePreview: resumeEditFixture().authority.beforePreview },
    action: 'PREVIEW_RESUME_EDIT',
  });
  assert.equal(withBefore.status, 'BLOCKED');

  const variants = [
    values => ({ ...values, context: { ...values.context, capture: { ...values.context.capture, status: 'AMBIGUOUS' } } }),
    values => ({ ...values, context: { ...values.context, sections: [{ ...values.sections[0], fact_ids: ['fact-2'] }, values.sections[1]] } }),
    values => ({ ...values, context: { ...values.context, templateVersion: '2' } }),
    values => ({ ...values, context: { ...values.context, workspaceVersion: null } }),
    values => ({ ...values, authority: { ...values.authority, identity: { ...values.authority.identity, workspaceVersion: 1 } } }),
    values => ({ ...values, authority: { ...values.authority, identity: { ...values.authority.identity, templateId: 'other-template' } } }),
    values => ({ ...values, authority: { ...values.authority, beforePreview: null } }),
    values => ({ ...values, authority: { ...values.authority, beforePreview: { ...values.authority.beforePreview, workspace_version: 1 } } }),
    values => ({ ...values, response: { ...values.response, profile_version: 'other-version' } }),
    values => ({ ...values, response: { ...values.response, job_fingerprint: 'f'.repeat(64) } }),
    values => ({ ...values, response: { ...values.response, template_id: 'other-template' } }),
    values => ({ ...values, response: { ...values.response, template_version: '2' } }),
    values => ({ ...values, response: { ...values.response, base_workspace_version: 1 } }),
    values => ({ ...values, response: { ...values.response, read_only: false } }),
    values => ({ ...values, response: { ...values.response, text_only: false } }),
    values => ({ ...values, response: { ...values.response, ats_safe: false } }),
    values => ({ ...values, response: { ...values.response, document_generated: true } }),
    values => ({ ...values, response: { ...values.response, rendered_text: '' } }),
    values => ({ ...values, response: { ...values.response, rendered_text: 'bad\0text' } }),
    values => ({ ...values, response: { ...values.response, sections: [{ ...values.response.sections[0], position: 1 }, values.response.sections[1]] } }),
    values => ({ ...values, response: { ...values.response, source_refs: { facts: [] } } }),
    values => ({ ...values, response: { ...values.response, source_refs: { facts: [{ ...values.response.source_refs.facts[0], source: 'page supplied' }] } } }),
    values => ({ ...values, authority: { ...values.authority, approvedFacts: [{ ...values.authority.approvedFacts[0], verified: false }] } }),
    values => ({ ...values, authority: { ...values.authority, approvedFacts: [{ ...values.authority.approvedFacts[0], fact_fingerprint: 'f'.repeat(64) }] } }),
    values => ({ ...values, context: { ...values.context, backendOrigin: 'https://127.0.0.1:8000' } }),
    values => ({ ...values, context: { ...values.context, workspaceVersion: 0 } }),
  ];
  for (const variant of variants) {
    const altered = variant(resumeEditFixture());
    assert.equal((await adaptResumeDraftEdit({ ...altered, action: 'PREVIEW_RESUME_EDIT' })).status, 'BLOCKED');
  }

  const tampered = resumeEditFixture();
  tampered.response.rendered_text = 'Tampered after summary';
  assert.equal((await adaptResumeDraftEdit({ ...tampered, action: 'PREVIEW_RESUME_EDIT' })).status, 'BLOCKED');

  const conflicting = resumeEditFixture();
  conflicting.response.source_refs.facts = [
    conflicting.response.source_refs.facts[0],
    { ...conflicting.response.source_refs.facts[0], fact_fingerprint: 'f'.repeat(64) },
  ];
  conflicting.response.preview_fingerprint = sha256(canonicalJson({
    profile_id: conflicting.response.profile_id, profile_version: conflicting.response.profile_version,
    job_id: conflicting.response.job_id, job_fingerprint: conflicting.response.job_fingerprint,
    template_id: conflicting.response.template_id, template_version: conflicting.response.template_version,
    sections: conflicting.response.sections, rendered_text: conflicting.response.rendered_text,
    source_refs: conflicting.response.source_refs,
  }));
  assert.equal((await adaptResumeDraftEdit({ ...conflicting, action: 'PREVIEW_RESUME_EDIT' })).status, 'BLOCKED');
});

test('resume save receipt must match job, profile, template, version, preview and request identity', () => {
  const expected = {
    profileId: 'profile-2', jobId: 'job-7', expectedVersion: 2,
    profileVersion: 'profile-revision-4', jobFingerprint: RESUME_JOB_FP,
    templateId: 'verified-headings-v1',
    sections: [{ section_id: 'summary', visible: true, position: 0, fact_ids: ['fact-1'] }],
    previewFingerprint: '9'.repeat(64), requestId: 'request-123',
  };
  const row = {
    id: 'revision-3', version: 3, profile_id: 'profile-2', job_id: 'job-7',
    profile_version: 'profile-revision-4', job_fingerprint: RESUME_JOB_FP,
    template_id: 'verified-headings-v1', sections: expected.sections,
    preview_fingerprint: '9'.repeat(64), request_id: 'request-123',
    rendered_text: 'After summary',
  };
  const receipt = { workspace_revision: row, replayed: false };
  const saved = validateResumeSaveReceipt({ receipt, expected });
  assert.deepEqual(saved, { id: 'revision-3', version: 3, replayed: false, renderedText: 'After summary' });
  const firstExpected = { ...expected, expectedVersion: null };
  assert.equal(validateResumeSaveReceipt({
    receipt: { workspace_revision: { ...row, version: 1 }, replayed: true }, expected: firstExpected,
  }).version, 1);
  const variants = [
    { ...receipt, replayed: 'yes' },
    { ...receipt, workspace_revision: { ...row, version: 4 } },
    { ...receipt, workspace_revision: { ...row, profile_id: 'other' } },
    { ...receipt, workspace_revision: { ...row, job_id: 'other' } },
    { ...receipt, workspace_revision: { ...row, profile_version: 'other' } },
    { ...receipt, workspace_revision: { ...row, job_fingerprint: 'f'.repeat(64) } },
    { ...receipt, workspace_revision: { ...row, template_id: 'other' } },
    { ...receipt, workspace_revision: { ...row, sections: [] } },
    { ...receipt, workspace_revision: { ...row, preview_fingerprint: '8'.repeat(64) } },
    { ...receipt, workspace_revision: { ...row, request_id: 'other-request' } },
    { ...receipt, workspace_revision: { ...row, id: '' } },
  ];
  for (const altered of variants) assert.equal(validateResumeSaveReceipt({ receipt: altered, expected }), null);
});

test('cover letter application validation accepts only eligible exact profile/job rows', () => {
  const appId = '1'.repeat(64);
  const valid = {
    id: appId,
    profile_id: 'profile-2',
    job_id: 'job-7',
    profile_version: PROFILE_VERSION,
    document_version: 2,
    state: 'PREPARED',
  };
  assert.deepEqual(
    validateCoverLetterApplication(valid, { profileId: 'profile-2', jobId: 'job-7' }),
    {
      applicationId: appId,
      profileId: 'profile-2',
      jobId: 'job-7',
      profileVersion: PROFILE_VERSION,
      baseDocumentVersion: 2,
      state: 'PREPARED',
    },
  );
  for (const state of ['DRY_RUN_COMPLETE', 'REVIEW_REQUIRED']) {
    assert.ok(validateCoverLetterApplication({ ...valid, state }, { profileId: 'profile-2', jobId: 'job-7' }));
  }
  const invalid = [
    { ...valid, id: 'not-a-hex-id' },
    { ...valid, profile_id: 'other-profile' },
    { ...valid, job_id: 'other-job' },
    { ...valid, profile_version: 'bad' },
    { ...valid, document_version: 0 },
    { ...valid, document_version: 2147483647 },
    { ...valid, state: 'SUBMITTED' },
    { ...valid, state: 'DRAFT' },
    null,
  ];
  for (const row of invalid) {
    assert.equal(validateCoverLetterApplication(row, { profileId: 'profile-2', jobId: 'job-7' }), null);
  }
});

test('cover letter save receipt and durable readback fail closed on any mismatch or tampering', async () => {
  const appId = '1'.repeat(64);
  const docId = '2'.repeat(64);
  const text = 'Dear hiring manager,\nI ran platforms.';
  const previewSha256 = sha256(text);
  const txtSha = sha256(`${text}\n`);
  const shaMap = { docx: '3'.repeat(64), pdf: '4'.repeat(64), txt: txtSha };
  const requestId = `cover-letter-review:${'5'.repeat(64)}`;
  const receipt = {
    application_id: appId,
    document_id: docId,
    base_document_version: 1,
    version: 2,
    preview_sha256: previewSha256,
    sha256: shaMap,
    replayed: false,
  };
  const receiptExpected = { applicationId: appId, baseDocumentVersion: 1, previewSha256 };
  assert.deepEqual(validateCoverLetterSaveReceipt({ receipt, expected: receiptExpected }), {
    applicationId: appId,
    documentId: docId,
    baseDocumentVersion: 1,
    version: 2,
    previewSha256,
    sha256: shaMap,
    replayed: false,
  });
  for (const bad of [
    { ...receipt, replayed: 'no' },
    { ...receipt, application_id: '9'.repeat(64) },
    { ...receipt, document_id: 'bad' },
    { ...receipt, base_document_version: 2 },
    { ...receipt, version: 3 },
    { ...receipt, preview_sha256: '9'.repeat(64) },
    { ...receipt, sha256: { docx: '3'.repeat(64), pdf: '4'.repeat(64) } },
    { ...receipt, sha256: { ...shaMap, txt: 'bad' } },
  ]) {
    assert.equal(validateCoverLetterSaveReceipt({ receipt: bad, expected: receiptExpected }), null);
  }

  const doc = {
    id: docId,
    kind: 'cover-letter',
    version: 2,
    application_id: appId,
    profile_id: 'profile-2',
    job_id: 'job-7',
    profile_version: PROFILE_VERSION,
    preview_text: text,
    preview_error: null,
    avoid_list_error: null,
    missing_fact_ids: [],
    files: {
      docx: 'pv/reviewed/cover-letter.docx',
      pdf: 'pv/reviewed/cover-letter.pdf',
      txt: 'pv/reviewed/cover-letter.txt',
    },
    sha256: shaMap,
    generation_context: {
      review_status: 'APPROVED',
      user_edited: true,
      edited_text_sha256: previewSha256,
      base_document_version: 1,
      profile_id: 'profile-2',
      profile_version: PROFILE_VERSION,
      job_id: 'job-7',
      job_fingerprint: COVER_JOB_FP,
      reviewed_preview_sha256: previewSha256,
      approval_request_id: requestId,
      style: 'warm',
      length: 'concise',
    },
  };
  const readbackExpected = {
    documentId: docId,
    applicationId: appId,
    profileId: 'profile-2',
    jobId: 'job-7',
    profileVersion: PROFILE_VERSION,
    jobFingerprint: COVER_JOB_FP,
    baseDocumentVersion: 1,
    previewSha256,
    requestId,
    style: 'warm',
    length: 'concise',
    sha256: shaMap,
  };
  const saved = await validateReviewedCoverLetterReadback({ documents: [doc], expected: readbackExpected });
  assert.deepEqual(saved, {
    documentId: docId,
    applicationId: appId,
    baseDocumentVersion: 1,
    version: 2,
    previewSha256,
    requestId,
    style: 'warm',
    length: 'concise',
    sha256: shaMap,
    text,
  });
  for (const altered of [
    [],
    [doc, { ...doc, id: '6'.repeat(64) }],
    [{ ...doc, preview_text: 'Tampered text' }],
    [{ ...doc, preview_error: 'RENDER_ERROR' }],
    [{ ...doc, missing_fact_ids: ['fact-1'] }],
    [{ ...doc, sha256: { ...shaMap, pdf: '8'.repeat(64) } }],
    [{ ...doc, generation_context: { ...doc.generation_context, review_status: 'DRAFT' } }],
    [{ ...doc, generation_context: { ...doc.generation_context, approval_request_id: 'other' } }],
    [{ ...doc, generation_context: { ...doc.generation_context, style: 'formal' } }],
    [{ ...doc, generation_context: { ...doc.generation_context, length: 'normal' } }],
    [{ ...doc, generation_context: { ...doc.generation_context, job_fingerprint: '8'.repeat(64) } }],
  ]) {
    assert.equal(
      await validateReviewedCoverLetterReadback({ documents: altered, expected: readbackExpected }),
      null,
    );
  }
});
