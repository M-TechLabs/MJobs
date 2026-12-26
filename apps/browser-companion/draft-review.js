(function attachDraftReview(root) {
  'use strict';

  const HEX_SHA256 = /^[0-9a-f]{64}$/;
  const SAFE_ID = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;
  const SAFE_SECTION = /^[a-z][a-z0-9_-]{0,63}$/;
  const MAX_TEXT = 50_000;
  const MAX_COVER_TEXT = 20_000;
  const MAX_FACTS = 1_000;
  const COVER_STYLES = ['professional', 'warm', 'technical', 'direct', 'conversational', 'formal'];
  const COVER_LENGTHS = ['very short', 'concise', 'normal', 'detailed'];
  const COVER_APP_STATES = ['PREPARED', 'DRY_RUN_COMPLETE', 'REVIEW_REQUIRED'];
  const COVER_FORMATS = ['docx', 'pdf', 'txt'];
  const MAX_DOC_VERSION = 2147483647;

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

  function validSha256(value) {
    return typeof value === 'string' && HEX_SHA256.test(value);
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

  // Python hashes document snapshots with json.dumps(..., sort_keys=True,
  // ensure_ascii=False, separators=(",", ":")). This canonical serializer keeps
  // the companion's independent verification byte-compatible for UTF-8 text.
  function canonicalJson(value) {
    if (value === null || typeof value === 'string' || typeof value === 'boolean') {
      return JSON.stringify(value);
    }
    if (typeof value === 'number') {
      if (!Number.isFinite(value)) throw new Error('Canonical JSON rejects non-finite numbers.');
      return JSON.stringify(value);
    }
    if (Array.isArray(value)) return `[${value.map(canonicalJson).join(',')}]`;
    if (!value || typeof value !== 'object') throw new Error('Unsupported canonical JSON value.');
    return `{${Object.keys(value).sort().map(key => `${JSON.stringify(key)}:${canonicalJson(value[key])}`).join(',')}}`;
  }

  // Keep the diff bounded to the changed middle block. Resume previews can be large,
  // so avoid a quadratic LCS table in the side panel; unchanged leading/trailing lines
  // are implicit and the complete before/after text remains available beside it.
  function textDiff(beforeText, afterText) {
    if (!validText(beforeText) || !validText(afterText)) return '';
    if (beforeText === '' && afterText === '') return 'No text changes.';
    if (beforeText === '') return afterText.split('\n').map(line => `+ ${line}`).join('\n');
    if (afterText === '') return beforeText.split('\n').map(line => `− ${line}`).join('\n');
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

  // Draft resume previews list a fact once per visible section that uses it.
  // Exact repeats are allowed and deduplicated for display; conflicting repeats
  // and duplicate hashes under different IDs still fail closed.
  function normalizeDraftFactRefs(preview, approvedFacts, profileVersion) {
    const refs = preview.source_refs.facts;
    if (refs.length < 1 || refs.length > MAX_FACTS) return null;
    const byId = new Map();
    const seenHashes = new Set();
    const normalized = [];
    for (const ref of refs) {
      if (!ref || !validId(ref.fact_id) || !validText(ref.source, 200) || !ref.source.trim()
          || !validText(ref.kind, 80) || !ref.kind.trim()
          || ref.profile_version !== profileVersion || !HEX_SHA256.test(ref.fact_fingerprint || '')) return null;
      const approved = approvedFacts.get(ref.fact_id);
      if (!approved || approved.source !== ref.source || approved.kind !== ref.kind
          || approved.profile_version !== profileVersion
          || approved.fact_fingerprint !== ref.fact_fingerprint
          || approved.verified !== true || approved.user_approved !== true
          || !Number.isFinite(approved.confidence) || approved.confidence < 80) return null;
      if (byId.has(ref.fact_id)) {
        if (byId.get(ref.fact_id) !== ref.fact_fingerprint) return null;
        continue;
      }
      if (seenHashes.has(ref.fact_fingerprint)) return null;
      byId.set(ref.fact_id, ref.fact_fingerprint);
      seenHashes.add(ref.fact_fingerprint);
      normalized.push({
        factId: ref.fact_id, source: ref.source, kind: ref.kind,
        profileVersion: ref.profile_version, fingerprint: ref.fact_fingerprint,
      });
    }
    return normalized;
  }

  function normalizeApprovedFacts(list, profileVersion) {
    if (!Array.isArray(list) || list.length > MAX_FACTS) return null;
    const approvedFacts = new Map();
    for (const fact of list) {
      if (!fact || !validId(fact.fact_id) || !validText(fact.source, 200) || !fact.source.trim()
          || !validText(fact.kind, 80) || !fact.kind.trim()
          || fact.profile_version !== profileVersion
          || !HEX_SHA256.test(fact.fact_fingerprint || '')
          || fact.verified !== true || fact.user_approved !== true
          || !Number.isFinite(fact.confidence) || fact.confidence < 80
          || approvedFacts.has(fact.fact_id)) return null;
      approvedFacts.set(fact.fact_id, fact);
    }
    return approvedFacts;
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

    const approvedFacts = normalizeApprovedFacts(authority.approvedFacts, identity.profileVersion);
    if (!approvedFacts) return blocked();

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

  function validCoverPreview(response, identity) {
    if (!response || typeof response !== 'object' || Array.isArray(response)) return false;
    if (response.profile_id !== identity.profileId || response.job_id !== identity.canonicalJobId
        || response.profile_version !== identity.profileVersion
        || response.job_fingerprint !== identity.jobFingerprint
        || response.status !== 'READY' || response.style !== identity.style
        || response.length !== identity.length
        || response.read_only !== true || response.document_created !== false
        || !validText(response.preview_text, MAX_COVER_TEXT)
        || !response.preview_text.trim()) return false;
    const factIds = response.fact_ids;
    if (!Array.isArray(factIds) || factIds.length < 1 || factIds.length > MAX_FACTS
        || factIds.some(id => !validId(id)) || new Set(factIds).size !== factIds.length) return false;
    if (!Array.isArray(response.source_fact_ids) || response.source_fact_ids.length !== factIds.length
        || response.source_fact_ids.some((id, index) => id !== factIds[index])) return false;
    const sourceFacts = response.source_facts;
    if (!Array.isArray(sourceFacts) || sourceFacts.length !== factIds.length) return false;
    const fingerprints = response.source_fact_fingerprints;
    if (!fingerprints || typeof fingerprints !== 'object' || Array.isArray(fingerprints)) return false;
    const keys = Object.keys(fingerprints);
    if (keys.length !== factIds.length || keys.some(key => !factIds.includes(key))) return false;
    const matched = response.matched_terms;
    if (!matched || typeof matched !== 'object' || Array.isArray(matched)) return false;
    for (let index = 0; index < sourceFacts.length; index += 1) {
      const fact = sourceFacts[index];
      if (!fact || typeof fact !== 'object' || fact.fact_id !== factIds[index]
          || !validText(fact.kind, 80) || !fact.kind.trim()
          || !validText(fact.source, 200) || !fact.source.trim()
          || fact.verified !== true || fact.user_approved !== true
          || !Number.isFinite(fact.confidence) || fact.confidence < 80
          || !validSha256(fact.sha256) || fingerprints[fact.fact_id] !== fact.sha256) return false;
      const terms = matched[fact.fact_id];
      if (!Array.isArray(terms) || terms.length > 100
          || terms.some(term => !validText(term, 200) || !term.trim())) return false;
      if (Array.isArray(fact.matched_terms)
          && (fact.matched_terms.length !== terms.length
              || fact.matched_terms.some((term, position) => term !== terms[position]))) return false;
      if (fact.matched_terms !== undefined && !Array.isArray(fact.matched_terms)) return false;
    }
    if (response.company_context !== null) {
      const context = response.company_context;
      if (!context || typeof context !== 'object' || Array.isArray(context)
          || !['USER_PROVIDED', 'GENERATED'].includes(context.content_origin)
          || !['UNVERIFIED', 'SOURCE_GROUNDED'].includes(context.content_status)
          || !validText(context.source_url, 2048)
          || !/^https?:\/\//i.test(context.source_url)) return false;
    }
    return companyClaimsText(response) !== null;
  }

  // Source sentences for every company claim in the letter, or null when any
  // claim cannot be shown. The local API checks words only, never meaning.
  function companyClaimsText(response) {
    const context = response.company_context;
    const claims = response.company_claims;
    if (context === null) {
      return claims === undefined || (Array.isArray(claims) && !claims.length) ? '' : null;
    }
    if (!Array.isArray(claims) || !claims.length || claims.length > 50) return null;
    const typed = context.content_origin === 'USER_PROVIDED';
    const lines = ['MJobs checks only that the quoted words appear on the source. It does not check meaning.'];
    for (const claim of claims) {
      if (!claim || !validText(claim.text, 20000) || !Array.isArray(claim.sources)
          || (typed ? claim.sources.length > 0 : claim.sources.length === 0)) return null;
      lines.push('', `Company claim: ${claim.text}`);
      if (typed) {
        lines.push(`No source sentence was captured for text you typed. Check it yourself at ${context.source_url}`);
      }
      for (const source of claim.sources) {
        if (!source || !validText(source.sentence, 20000) || !source.sentence.trim()
            || !Array.isArray(source.preceding)
            || !source.preceding.every(text => validText(text, 20000))
            || typeof source.cut_off !== 'boolean') return null;
        for (const text of source.preceding) lines.push(`Text just before: ${text}`);
        lines.push(`Source sentence: ${source.sentence}`);
        if (source.cut_off) lines.push('The captured page text ends here, so this sentence may be incomplete.');
      }
    }
    return lines.join('\n');
  }

  function validateCoverLetterApplication(application, expected) {
    if (!application || typeof application !== 'object' || Array.isArray(application)
        || !expected || !validId(expected.profileId) || !validId(expected.jobId)) return null;
    if (!validSha256(application.id)
        || application.profile_id !== expected.profileId
        || application.job_id !== expected.jobId
        || !validSha256(application.profile_version)
        || !Number.isSafeInteger(application.document_version)
        || application.document_version < 1
        || application.document_version >= MAX_DOC_VERSION
        || !COVER_APP_STATES.includes(application.state)) return null;
    return {
      applicationId: application.id,
      profileId: application.profile_id,
      jobId: application.job_id,
      profileVersion: application.profile_version,
      baseDocumentVersion: application.document_version,
      state: application.state,
    };
  }

  function validateCoverLetterSaveReceipt({ receipt, expected }) {
    if (!receipt || typeof receipt !== 'object' || Array.isArray(receipt)
        || !expected || typeof receipt.replayed !== 'boolean') return null;
    if (receipt.application_id !== expected.applicationId
        || !validSha256(receipt.document_id)
        || receipt.base_document_version !== expected.baseDocumentVersion
        || receipt.version !== expected.baseDocumentVersion + 1
        || receipt.preview_sha256 !== expected.previewSha256
        || !receipt.sha256 || typeof receipt.sha256 !== 'object' || Array.isArray(receipt.sha256)
        || COVER_FORMATS.some(format => !validSha256(receipt.sha256[format]))) return null;
    return {
      applicationId: receipt.application_id,
      documentId: receipt.document_id,
      baseDocumentVersion: receipt.base_document_version,
      version: receipt.version,
      previewSha256: receipt.preview_sha256,
      sha256: {
        docx: receipt.sha256.docx,
        pdf: receipt.sha256.pdf,
        txt: receipt.sha256.txt,
      },
      replayed: receipt.replayed,
    };
  }

  async function validateReviewedCoverLetterReadback({ documents, expected }) {
    if (!Array.isArray(documents) || !expected) return null;
    const targetVersion = expected.baseDocumentVersion + 1;
    const candidates = documents.filter(row => row && typeof row === 'object' && !Array.isArray(row)
      && row.kind === 'cover-letter' && row.version === targetVersion);
    if (candidates.length !== 1) return null;
    const row = candidates[0];
    const saved = row.generation_context;
    if (!saved || typeof saved !== 'object' || Array.isArray(saved)
        || !validSha256(row.id)
        || (expected.documentId !== undefined && row.id !== expected.documentId)
        || row.application_id !== expected.applicationId
        || row.profile_id !== expected.profileId
        || row.job_id !== expected.jobId
        || row.profile_version !== expected.profileVersion
        || saved.review_status !== 'APPROVED'
        || saved.user_edited !== true
        || saved.edited_text_sha256 !== expected.previewSha256
        || saved.base_document_version !== expected.baseDocumentVersion
        || saved.profile_id !== expected.profileId
        || saved.profile_version !== expected.profileVersion
        || saved.job_id !== expected.jobId
        || saved.job_fingerprint !== expected.jobFingerprint
        || saved.reviewed_preview_sha256 !== expected.previewSha256
        || saved.approval_request_id !== expected.requestId
        || saved.style !== expected.style
        || saved.length !== expected.length
        || !row.files || typeof row.files !== 'object' || Array.isArray(row.files)
        || !row.sha256 || typeof row.sha256 !== 'object' || Array.isArray(row.sha256)
        || COVER_FORMATS.some(format => typeof row.files[format] !== 'string' || !row.files[format]
          || !validSha256(row.sha256[format])
          || (expected.sha256 && row.sha256[format] !== expected.sha256[format]))
        || row.preview_error !== null || row.avoid_list_error != null
        || !validText(row.preview_text, MAX_COVER_TEXT) || !row.preview_text.trim()
        || !Array.isArray(row.missing_fact_ids) || row.missing_fact_ids.length !== 0) return null;
    const txtHash = await sha256Hex(`${row.preview_text}\n`);
    if (txtHash !== row.sha256.txt) return null;
    return {
      documentId: row.id,
      applicationId: row.application_id,
      baseDocumentVersion: expected.baseDocumentVersion,
      version: targetVersion,
      previewSha256: saved.reviewed_preview_sha256,
      requestId: saved.approval_request_id,
      style: saved.style,
      length: saved.length,
      sha256: {
        docx: row.sha256.docx,
        pdf: row.sha256.pdf,
        txt: row.sha256.txt,
      },
      text: row.preview_text,
    };
  }

  function coverIssuedFingerprints(preview) {
    const issued = new Map();
    const map = preview && preview.source_fact_fingerprints;
    if (!map || typeof map !== 'object' || Array.isArray(map)) return issued;
    for (const [factId, fingerprint] of Object.entries(map)) {
      if (!validId(factId) || !validSha256(fingerprint)) continue;
      if (!issued.has(factId)) issued.set(factId, new Set());
      issued.get(factId).add(fingerprint);
    }
    return issued;
  }

  // Cover-letter previews are deterministic read-only output from the local
  // MJobs API. Only the current profile's approved facts can be cited; any
  // unverified, stale, duplicated, or page-derived claim blocks the review.
  function adaptCoverLetterPreview({ response, context, authority, action }) {
    if (action !== 'REVIEW_COVER_LETTER') return blocked();
    if (!authority || authority.status !== 'CHECKED_LOCAL_API' || !authority.identity
        || !Array.isArray(authority.approvedFacts)) return unavailable();
    if (!response || !context) return blocked();
    const capture = context.capture;
    const identity = {
      canonicalJobId: capture && capture.canonicalJobId,
      profileId: context.profileId,
      profileVersion: context.profileVersion,
      jobFingerprint: context.jobFingerprint,
      style: context.style,
      length: context.length,
      captureRequestId: capture && capture.requestId,
      captureRevision: capture && capture.revision,
      connectionRevision: context.connectionRevision,
      backendOrigin: context.backendOrigin,
    };
    if (!capture || capture.status !== 'MATCH' || !validId(identity.canonicalJobId)
        || !validId(identity.profileId) || !validSha256(identity.profileVersion)
        || !validSha256(identity.jobFingerprint)
        || !COVER_STYLES.includes(identity.style) || !COVER_LENGTHS.includes(identity.length)
        || !validId(identity.captureRequestId)
        || !Number.isSafeInteger(identity.captureRevision) || identity.captureRevision < 0
        || !Number.isSafeInteger(identity.connectionRevision) || identity.connectionRevision < 0
        || !validLoopbackOrigin(identity.backendOrigin)) return blocked();
    if (!sameIdentity(identity, authority.identity) || !validCoverPreview(response, identity)) return blocked();
    const approvedFacts = normalizeApprovedFacts(authority.approvedFacts, identity.profileVersion);
    if (!approvedFacts) return blocked();
    const evidence = [];
    for (const source of response.source_facts) {
      const approved = approvedFacts.get(source.fact_id);
      if (!approved || approved.source !== source.source || approved.kind !== source.kind
          || approved.profile_version !== identity.profileVersion
          || approved.fact_fingerprint !== source.sha256
          || approved.verified !== true || approved.user_approved !== true
          || !Number.isFinite(approved.confidence) || approved.confidence < 80
          || !Array.isArray(response.matched_terms[source.fact_id])) return blocked();
      evidence.push({
        factId: source.fact_id, source: source.source, kind: source.kind,
        profileVersion: identity.profileVersion, fingerprint: source.sha256,
        matchedTerms: [...response.matched_terms[source.fact_id]],
      });
    }
    let beforeText = null;
    let beforeStyle = null;
    let beforeLength = null;
    if (authority.previousPreview !== undefined && authority.previousPreview !== null) {
      const previous = authority.previousPreview;
      if (!previous || !previous.identity || !sameIdentity(identity, previous.identity)
          || !COVER_STYLES.includes(previous.identity.style)
          || !COVER_LENGTHS.includes(previous.identity.length)
          || !validText(previous.previewText, MAX_COVER_TEXT)
          || !previous.previewText.trim()) return blocked();
      beforeText = previous.previewText;
      beforeStyle = previous.identity.style;
      beforeLength = previous.identity.length;
    }
    return {
      status: 'READY_FOR_USER_REVIEW',
      actionRequired: 'REVIEW_COVER_LETTER',
      identity: {
        canonicalJobId: identity.canonicalJobId,
        profileId: identity.profileId,
        profileVersion: identity.profileVersion,
        jobFingerprint: identity.jobFingerprint,
        style: identity.style,
        length: identity.length,
        captureRequestId: identity.captureRequestId,
        captureRevision: identity.captureRevision,
        connectionRevision: identity.connectionRevision,
        backendOrigin: identity.backendOrigin,
      },
      previewText: response.preview_text,
      companyClaimTexts: (response.company_claims || []).map(claim => claim.text),
      companyClaimsHaveSources: (response.company_claims || []).every(claim => claim.sources.length > 0),
      companyClaimsText: companyClaimsText(response),
      beforeText,
      beforeStyle,
      beforeLength,
      factEvidence: evidence,
      companyContext: response.company_context === null ? null : {
        content_origin: response.company_context.content_origin,
        content_status: response.company_context.content_status,
        source_url: response.company_context.source_url,
      },
    };
  }

  // User edits remain bound to the exact verified preview. Every company claim
  // must retain its generated, source-grounded wording before it can be saved.
  function adaptCoverLetterEdit({ reviewed, text }) {
    if (!reviewed || reviewed.status !== 'READY_FOR_USER_REVIEW'
        || !reviewed.identity || !validText(text, MAX_COVER_TEXT) || !text.trim()
        || reviewed.companyClaimsHaveSources !== true
        || !Array.isArray(reviewed.companyClaimTexts)
        || reviewed.companyClaimTexts.some(claim => typeof claim !== 'string'
          || !claim.trim() || !text.includes(claim))) return blocked();
    return {
      status: 'READY_FOR_REVIEW',
      identity: reviewed.identity,
      beforeText: reviewed.previewText,
      afterText: text,
      factEvidence: reviewed.factEvidence,
      companyClaimsText: reviewed.companyClaimsText,
    };
  }

  function validResumeSections(sections) {
    if (!Array.isArray(sections) || sections.length < 1 || sections.length > 50) return false;
    const seen = new Set();
    let visible = 0;
    for (let position = 0; position < sections.length; position += 1) {
      const section = sections[position];
      if (!section || typeof section !== 'object' || Array.isArray(section)
          || Object.keys(section).length !== 4
          || typeof section.section_id !== 'string' || !SAFE_SECTION.test(section.section_id)
          || seen.has(section.section_id)
          || typeof section.visible !== 'boolean' || section.position !== position
          || !Array.isArray(section.fact_ids) || section.fact_ids.length < 1
          || section.fact_ids.length > 100
          || section.fact_ids.some(id => !validId(id))
          || new Set(section.fact_ids).size !== section.fact_ids.length) return false;
      seen.add(section.section_id);
      if (section.visible) visible += 1;
    }
    return visible > 0;
  }

  function sameResumeSections(left, right) {
    if (!validResumeSections(left) || !validResumeSections(right) || left.length !== right.length) return false;
    for (let index = 0; index < left.length; index += 1) {
      const a = left[index];
      const b = right[index];
      if (a.section_id !== b.section_id || a.visible !== b.visible
          || a.position !== b.position || a.fact_ids.length !== b.fact_ids.length
          || a.fact_ids.some((id, position) => id !== b.fact_ids[position])) return false;
    }
    return true;
  }

  function validResumeDraftPreview(response, identity) {
    if (!response || typeof response !== 'object' || Array.isArray(response)) return false;
    if (response.profile_id !== identity.profileId || response.job_id !== identity.canonicalJobId
        || response.profile_version !== identity.profileVersion
        || response.job_fingerprint !== identity.jobFingerprint
        || response.template_id !== identity.templateId
        || response.template_version !== identity.templateVersion
        || response.read_only !== true || response.text_only !== true
        || response.ats_safe !== true || response.document_generated !== false
        || !validText(response.rendered_text, MAX_TEXT) || !response.rendered_text.trim()
        || !validSha256(response.preview_fingerprint)) return false;
    if (identity.workspaceVersion === null) {
      if (Object.prototype.hasOwnProperty.call(response, 'base_workspace_version')) return false;
    } else if (response.base_workspace_version !== identity.workspaceVersion) return false;
    if (!validResumeSections(response.sections)) return false;
    if (!response.source_refs || typeof response.source_refs !== 'object'
        || !Array.isArray(response.source_refs.facts)
        || response.source_refs.facts.length < 1
        || response.source_refs.facts.length > MAX_FACTS) return false;
    return true;
  }

  async function resumePreviewFingerprint(response) {
    return sha256Hex(canonicalJson({
      profile_id: response.profile_id,
      profile_version: response.profile_version,
      job_id: response.job_id,
      job_fingerprint: response.job_fingerprint,
      template_id: response.template_id,
      template_version: response.template_version,
      sections: response.sections,
      rendered_text: response.rendered_text,
      source_refs: response.source_refs,
    }));
  }

  // Edited resume previews are rendered from the user's approved facts and an
  // exact saved workspace baseline. The fingerprint binds the preview bytes to
  // the layout and profile/job/template versions that will be saved.
  async function adaptResumeDraftEdit({ response, context, authority, action }) {
    if (action !== 'PREVIEW_RESUME_EDIT') return blocked();
    if (!authority || authority.status !== 'CHECKED_LOCAL_API' || !authority.identity
        || !Array.isArray(authority.approvedFacts)) return unavailable();
    if (!response || !context) return blocked();
    const capture = context.capture;
    const identity = {
      canonicalJobId: capture && capture.canonicalJobId,
      profileId: context.profileId,
      profileVersion: context.profileVersion,
      jobFingerprint: context.jobFingerprint,
      templateId: context.templateId,
      templateVersion: context.templateVersion,
      workspaceVersion: context.workspaceVersion,
      captureRequestId: capture && capture.requestId,
      captureRevision: capture && capture.revision,
      connectionRevision: context.connectionRevision,
      backendOrigin: context.backendOrigin,
    };
    if (!capture || capture.status !== 'MATCH' || !validId(identity.canonicalJobId)
        || !validId(identity.profileId) || !validId(identity.profileVersion)
        || !validSha256(identity.jobFingerprint)
        || !validId(identity.templateId) || !validId(identity.templateVersion)
        || !(identity.workspaceVersion === null
          || (Number.isSafeInteger(identity.workspaceVersion) && identity.workspaceVersion >= 1))
        || !validId(identity.captureRequestId)
        || !Number.isSafeInteger(identity.captureRevision) || identity.captureRevision < 0
        || !Number.isSafeInteger(identity.connectionRevision) || identity.connectionRevision < 0
        || !validLoopbackOrigin(identity.backendOrigin)) return blocked();
    if (!sameIdentity(identity, authority.identity)
        || authority.identity.templateId !== identity.templateId
        || authority.identity.templateVersion !== identity.templateVersion
        || (authority.identity.workspaceVersion ?? null) !== identity.workspaceVersion) return blocked();
    const expectedSections = context.sections;
    if (!validResumeSections(expectedSections) || !validResumeDraftPreview(response, identity)
        || !sameResumeSections(expectedSections, response.sections)) return blocked();
    const approvedFacts = normalizeApprovedFacts(authority.approvedFacts, identity.profileVersion);
    if (!approvedFacts) return blocked();
    for (const section of expectedSections) {
      for (const factId of section.fact_ids) if (!approvedFacts.has(factId)) return blocked();
    }
    let fingerprint;
    try {
      fingerprint = await resumePreviewFingerprint(response);
    } catch {
      return blocked();
    }
    if (fingerprint !== response.preview_fingerprint) return blocked();

    let beforeText = null;
    let beforeFacts = [];
    if (identity.workspaceVersion === null) {
      if (authority.beforePreview !== null && authority.beforePreview !== undefined) return blocked();
    } else {
      if (!authority.beforePreview
          || !validPreview(authority.beforePreview, identity, identity.workspaceVersion)) return blocked();
      beforeFacts = normalizeDraftFactRefs(authority.beforePreview, approvedFacts, identity.profileVersion);
      if (!beforeFacts) return blocked();
      beforeText = authority.beforePreview.preview_text;
    }
    const afterFacts = normalizeDraftFactRefs(response, approvedFacts, identity.profileVersion);
    if (!afterFacts) return blocked();
    const sourceIds = new Set(response.source_refs.facts.map(ref => ref.fact_id));
    const visibleIds = [];
    for (const section of response.sections) {
      if (!section.visible) continue;
      for (const factId of section.fact_ids) if (!visibleIds.includes(factId)) visibleIds.push(factId);
    }
    if (visibleIds.some(id => !sourceIds.has(id))
        || [...sourceIds].some(id => !visibleIds.includes(id))) return blocked();
    const evidenceById = new Map([...beforeFacts, ...afterFacts].map(fact => [fact.factId, fact]));
    return {
      status: 'READY_FOR_REVIEW',
      actionRequired: 'REVIEW_RESUME_EDIT',
      identity: {
        canonicalJobId: identity.canonicalJobId,
        profileId: identity.profileId,
        profileVersion: identity.profileVersion,
        jobFingerprint: identity.jobFingerprint,
        templateId: identity.templateId,
        templateVersion: identity.templateVersion,
        baseWorkspaceVersion: identity.workspaceVersion,
        captureRequestId: identity.captureRequestId,
        captureRevision: identity.captureRevision,
        connectionRevision: identity.connectionRevision,
        backendOrigin: identity.backendOrigin,
      },
      previewFingerprint: response.preview_fingerprint,
      beforeText,
      afterText: response.rendered_text,
      sections: response.sections.map(section => ({
        section_id: section.section_id, visible: section.visible,
        position: section.position, fact_ids: [...section.fact_ids],
      })),
      factEvidence: [...evidenceById.values()],
    };
  }

  function validateResumeSaveReceipt({ receipt, expected }) {
    if (!receipt || typeof receipt !== 'object' || Array.isArray(receipt)
        || typeof receipt.replayed !== 'boolean') return null;
    const row = receipt.workspace_revision;
    const baseVersion = expected.expectedVersion === null ? 0 : expected.expectedVersion;
    if (!row || typeof row !== 'object' || Array.isArray(row)
        || !validId(row.id) || row.version !== baseVersion + 1
        || row.profile_id !== expected.profileId || row.job_id !== expected.jobId
        || row.profile_version !== expected.profileVersion
        || row.job_fingerprint !== expected.jobFingerprint
        || row.template_id !== expected.templateId
        || !validResumeSections(row.sections)
        || !sameResumeSections(row.sections, expected.sections)
        || row.preview_fingerprint !== expected.previewFingerprint
        || row.request_id !== expected.requestId) return null;
    return {
      id: row.id,
      version: row.version,
      replayed: receipt.replayed,
      renderedText: validText(row.rendered_text, MAX_TEXT) ? row.rendered_text : null,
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

  const api = {
    adaptResumeDraftReview, adaptCoverLetterPreview, adaptCoverLetterEdit, adaptResumeDraftEdit,
    validateResumeSaveReceipt, validateCoverLetterApplication,
    validateCoverLetterSaveReceipt, validateReviewedCoverLetterReadback,
    coverIssuedFingerprints, resumePreviewFingerprint, sha256Hex,
    canonicalJson, sameResumeSections, buildApprovedFacts, issuedFingerprints, factFingerprints, textDiff,
  };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  root.MJobsCompanionDraftReview = api;
})(globalThis);
