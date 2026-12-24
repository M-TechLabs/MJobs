(function attachDraftReview(root) {
  'use strict';

  const HEX_SHA256 = /^[0-9a-f]{64}$/;
  const SAFE_ID = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;
  const MAX_TEXT = 50_000;
  const MAX_FACTS = 1_000;

  function unavailable() {
    return { status: 'UNAVAILABLE', reason: 'A checked before snapshot and approved fact authority are required.' };
  }

  function blocked() {
    return { status: 'BLOCKED', reason: 'Draft response or review context is incomplete, untrusted, or stale.' };
  }

  function validText(value, max = MAX_TEXT) {
    return typeof value === 'string' && value.length <= max && !value.includes('\0');
  }

  function validId(value) {
    return typeof value === 'string' && SAFE_ID.test(value);
  }

  function validLoopbackOrigin(value) {
    try {
      if (typeof value !== 'string' || value.length > 128) return false;
      const url = new URL(value);
      return url.protocol === 'http:' && ['localhost', '127.0.0.1'].includes(url.hostname)
        && !url.username && !url.password && url.pathname === '/' && !url.search && !url.hash;
    } catch {
      return false;
    }
  }

  function sameIdentity(left, right) {
    return left && right && left.canonicalJobId === right.canonicalJobId
      && left.profileId === right.profileId && left.workspaceVersion === right.workspaceVersion
      && left.profileVersion === right.profileVersion && left.jobFingerprint === right.jobFingerprint
      && left.templateVersion === right.templateVersion
      && left.captureRequestId === right.captureRequestId
      && left.captureRevision === right.captureRevision
      && left.connectionRevision === right.connectionRevision
      && left.backendOrigin === right.backendOrigin;
  }

  // Review contract: `response` previews saved revision N (the reviewed revision) and
  // `authority.beforePreview` previews revision N-1, the previously saved text. A first
  // revision has no earlier one, so its baseline is itself (an empty diff).
  function beforeWorkspaceVersion(version) {
    return version > 1 ? version - 1 : version;
  }

  // Keep the diff bounded to the changed middle block. Resume previews can be large,
  // so avoid a quadratic LCS table in the side panel; unchanged leading/trailing lines
  // are implicit and the complete before/after text remains available beside it.
  function textDiff(beforeText, afterText) {
    if (!validText(beforeText) || !validText(afterText)) return '';
    const before = beforeText.split('\n');
    const after = afterText.split('\n');
    let prefix = 0;
    while (prefix < before.length && prefix < after.length && before[prefix] === after[prefix]) prefix += 1;
    let beforeEnd = before.length;
    let afterEnd = after.length;
    while (beforeEnd > prefix && afterEnd > prefix && before[beforeEnd - 1] === after[afterEnd - 1]) {
      beforeEnd -= 1;
      afterEnd -= 1;
    }
    if (beforeEnd === prefix && afterEnd === prefix) return 'No text changes.';
    return [
      ...before.slice(prefix, beforeEnd).map(line => `− ${line}`),
      ...after.slice(prefix, afterEnd).map(line => `+ ${line}`),
    ].join('\n');
  }

  function validPreview(preview, identity, workspaceVersion) {
    return preview && preview.profile_id === identity.profileId
      && preview.job_id === identity.canonicalJobId
      && preview.workspace_version === workspaceVersion
      && preview.profile_version === identity.profileVersion
      && preview.job_fingerprint === identity.jobFingerprint
      && preview.template && preview.template.version === identity.templateVersion
      && preview.read_only === true && preview.text_only === true
      && preview.document_generated === false && validText(preview.preview_text)
      && Array.isArray(preview.source_refs && preview.source_refs.facts)
      && Array.isArray(preview.rendered_sections) && preview.rendered_sections.length <= 32;
  }

  function normalizeFactRefs(preview, approvedFacts, profileVersion) {
    const refs = preview.source_refs.facts;
    if (refs.length < 1 || refs.length > MAX_FACTS) return null;
    const seenIds = new Set();
    const seenHashes = new Set();
    const normalized = [];
    for (const ref of refs) {
      if (!ref || !validId(ref.fact_id) || !validText(ref.source, 200) || !ref.source.trim()
          || !validText(ref.kind, 80) || !ref.kind.trim()
          || ref.profile_version !== profileVersion || !HEX_SHA256.test(ref.fact_fingerprint || '')
          || seenIds.has(ref.fact_id) || seenHashes.has(ref.fact_fingerprint)) return null;
      const approved = approvedFacts.get(ref.fact_id);
      if (!approved || approved.source !== ref.source || approved.kind !== ref.kind
          || approved.profile_version !== profileVersion
          || approved.fact_fingerprint !== ref.fact_fingerprint
          || approved.verified !== true || approved.user_approved !== true
          || !Number.isFinite(approved.confidence) || approved.confidence < 80) return null;
      seenIds.add(ref.fact_id);
      seenHashes.add(ref.fact_fingerprint);
      normalized.push({
        factId: ref.fact_id,
        source: ref.source,
        kind: ref.kind,
        profileVersion: ref.profile_version,
        fingerprint: ref.fact_fingerprint,
      });
    }
    return normalized;
  }

  // `authority` is a narrow trusted-caller seam, not data to accept from page
  // content. The caller must read GET /profiles/{profile_id}/jobs/{job_id}/resume-workspace,
  // obtain the saved-revision preview through POST /profiles/{profile_id}/jobs/{job_id}/resume-workspace/preview,
  // and read GET /profiles/{profile_id} to verify fact approval flags and recompute
  // source_fact_fingerprint for exact rows. The preview response alone omits the
  // before text and the fact approval flags, so without those checked reads this
  // adapter intentionally stays unavailable.
  function adaptResumeDraftReview({ response, context, authority, action }) {
    if (action !== 'REVIEW_DRAFT') return blocked();
    if (!authority || authority.status !== 'CHECKED_LOCAL_API'
        || !authority.beforePreview || !Array.isArray(authority.approvedFacts)) return unavailable();
    if (!response || !context) return blocked();

    const capture = context.capture;
    const identity = {
      canonicalJobId: capture && capture.canonicalJobId,
      profileId: context.profileId,
      workspaceVersion: context.workspaceVersion,
      profileVersion: context.profileVersion,
      jobFingerprint: context.jobFingerprint,
      templateVersion: context.templateVersion,
      captureRequestId: capture && capture.requestId,
      captureRevision: capture && capture.revision,
      connectionRevision: context.connectionRevision,
      backendOrigin: context.backendOrigin,
    };
    if (!capture || capture.status !== 'MATCH' || !validId(identity.canonicalJobId)
        || !validId(identity.profileId) || !validId(identity.captureRequestId)
        || !Number.isSafeInteger(identity.captureRevision) || identity.captureRevision < 0
        || !Number.isSafeInteger(identity.connectionRevision) || identity.connectionRevision < 0
        || !validLoopbackOrigin(identity.backendOrigin)
        || !Number.isSafeInteger(identity.workspaceVersion) || identity.workspaceVersion < 1
        || !validId(identity.profileVersion) || !HEX_SHA256.test(identity.jobFingerprint || '')
        || !validId(identity.templateVersion)) return blocked();

    if (!sameIdentity(identity, authority.identity)
        || !validPreview(authority.beforePreview, identity, beforeWorkspaceVersion(identity.workspaceVersion))
        || !validPreview(response, identity, identity.workspaceVersion)) return blocked();

    if (!Array.isArray(authority.approvedFacts) || authority.approvedFacts.length > MAX_FACTS) return blocked();
    const approvedFacts = new Map();
    for (const fact of authority.approvedFacts) {
      if (!fact || !validId(fact.fact_id) || !validText(fact.source, 200) || !fact.source.trim()
          || !validText(fact.kind, 80) || !fact.kind.trim()
          || fact.profile_version !== identity.profileVersion
          || !HEX_SHA256.test(fact.fact_fingerprint || '')
          || fact.verified !== true || fact.user_approved !== true
          || !Number.isFinite(fact.confidence) || fact.confidence < 80
          || approvedFacts.has(fact.fact_id)) return blocked();
      approvedFacts.set(fact.fact_id, fact);
    }

    const beforeFacts = normalizeFactRefs(authority.beforePreview, approvedFacts, identity.profileVersion);
    const afterFacts = normalizeFactRefs(response, approvedFacts, identity.profileVersion);
    if (!beforeFacts || !afterFacts) return blocked();
    const evidenceById = new Map([...beforeFacts, ...afterFacts].map(fact => [fact.factId, fact]));
    return {
      status: 'READY_FOR_USER_REVIEW',
      actionRequired: 'REVIEW_DRAFT',
      identity: {
        canonicalJobId: identity.canonicalJobId,
        profileId: identity.profileId,
        artifactRevision: identity.workspaceVersion,
        profileVersion: identity.profileVersion,
        jobFingerprint: identity.jobFingerprint,
        templateVersion: identity.templateVersion,
        captureRequestId: identity.captureRequestId,
        captureRevision: identity.captureRevision,
        connectionRevision: identity.connectionRevision,
        backendOrigin: identity.backendOrigin,
      },
      beforeText: authority.beforePreview.preview_text,
      afterText: response.preview_text,
      factEvidence: [...evidenceById.values()],
    };
  }

  // Fact fingerprints are SHA-256 over the compact, key-sorted JSON of seven fields
  // (services.documents.tailor.source_fact_fingerprint). Persisted confidence is a SQL
  // Float, so Python hashes 100.0 while JSON.parse yields 100. Changing the Python
  // encoding would invalidate fingerprints already stored with documents, so the
  // panel accepts exactly two encodings of an integer-valued confidence ("100" and
  // "100.0"), and only when the API-issued fingerprint equals one of them. Any other
  // difference in any field still produces a mismatch, which the adapter blocks.
  async function sha256Hex(text) {
    const digest = await globalThis.crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
    return [...new Uint8Array(digest)].map(byte => byte.toString(16).padStart(2, '0')).join('');
  }

  async function factFingerprints(row) {
    const marker = '__CONFIDENCE__';
    const body = JSON.stringify({
      confidence: marker, fact_id: row.fact_id, kind: row.kind, source: row.source,
      text: row.text, user_approved: row.user_approved, verified: row.verified,
    });
    const confidence = row.confidence;
    const encodings = typeof confidence === 'number' && Number.isFinite(confidence)
      ? (Number.isInteger(confidence) && Math.abs(confidence) < 1e15
        ? [String(confidence), `${confidence}.0`] : [JSON.stringify(confidence)])
      : [];
    return Promise.all(encodings.map(value => sha256Hex(body.replace(`"${marker}"`, value))));
  }

  // Builds the trusted approvedFacts list from GET /profiles/{id}. `issued` maps
  // fact_id -> fingerprints the API put in the previews; the matching encoding is kept.
  async function buildApprovedFacts(profile, issued) {
    const approved = [];
    for (const row of Array.isArray(profile && profile.facts) ? profile.facts : []) {
      if (!row || row.verified !== true || row.user_approved !== true
          || !(row.confidence >= 80) || typeof row.source !== 'string' || !row.source.trim()) continue;
      const fact = { ...row, fact_id: row.fact_id || row.id };
      const candidates = await factFingerprints(fact);
      const wanted = issued.get(fact.fact_id) || new Set();
      approved.push({
        fact_id: fact.fact_id, source: fact.source, kind: fact.kind, profile_version: profile.version,
        fact_fingerprint: candidates.find(value => wanted.has(value)) || candidates[0] || '',
        verified: true, user_approved: true, confidence: fact.confidence,
      });
    }
    return approved;
  }

  function issuedFingerprints(...previews) {
    const issued = new Map();
    for (const preview of previews) {
      for (const ref of (preview && preview.source_refs && preview.source_refs.facts) || []) {
        if (!ref || typeof ref.fact_id !== 'string') continue;
        if (!issued.has(ref.fact_id)) issued.set(ref.fact_id, new Set());
        issued.get(ref.fact_id).add(ref.fact_fingerprint);
      }
    }
    return issued;
  }

  const api = { adaptResumeDraftReview, buildApprovedFacts, issuedFingerprints, factFingerprints, textDiff };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  root.MJobsCompanionDraftReview = api;
})(globalThis);
