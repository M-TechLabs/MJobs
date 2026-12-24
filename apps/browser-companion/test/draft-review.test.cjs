const test = require('node:test');
const assert = require('node:assert/strict');
const { adaptResumeDraftReview, textDiff } = require('../draft-review.js');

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
});
