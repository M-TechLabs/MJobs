import {
  createCoverLetterPreviewClient, isCoverLetterPreviewIdentifier, mapApprovedCoverLetterFactSources,
  type ApprovedCoverLetterFact, type CoverLetterPreviewApi, type CoverLetterPreviewLength,
  type CoverLetterPreviewResult, type CoverLetterPreviewSelection, type CoverLetterPreviewStyle,
} from './cover-letter-review-preview';
import {parseCompanyClaims, savedCompanyContext, type CompanyClaim} from './company-claim-sources';

type Row = Record<string, unknown>;
export type CoverLetterApplicationTarget = {profileId: string; applicationId: string; jobId: string};
export type CoverLetterApplication = {
  id: string; profile_id: string; job_id: string; document_version: number;
  profile_version: string; state: 'PREPARED'|'DRY_RUN_COMPLETE'|'REVIEW_REQUIRED';
};
export type CoverLetterApplicationContext = {
  target: CoverLetterApplicationTarget; application: CoverLetterApplication;
  selection: CoverLetterPreviewSelection; jobTitle: string; company: string;
  facts: ApprovedCoverLetterFact[]; documents: unknown[];
  /** Set when the newest preparation deliberately omitted the cover letter. */
  omittedCoverLetter: {code: string; reason: string}|null;
};
export type CoverLetterApprovalDraft = {
  preview: CoverLetterPreviewResult; style: CoverLetterPreviewStyle;
  length: CoverLetterPreviewLength; previewSha256: string; requestId: string;
};
export type ReviewedCoverLetter = {
  documentId: string; baseVersion: number; version: number; previewSha256: string;
  requestId: string; style: CoverLetterPreviewStyle; length: CoverLetterPreviewLength;
  sha256: Record<'docx'|'pdf'|'txt', string>; text: string;
  companyClaims: CompanyClaim[]; companySourceUrl: string;
};
export class ApplicationCoverLetterError extends Error {
  constructor(readonly code: 'INVALID_CONTEXT'|'STALE_CONTEXT'|'INVALID_READBACK'|'UNCERTAIN'|'CANCELLED', message: string) {
    super(message); this.name = 'ApplicationCoverLetterError';
  }
}
const styles = ['professional','warm','technical','direct','conversational','formal'] as const;
const lengths = ['VERY_SHORT','CONCISE','NORMAL','DETAILED'] as const;
const formats = ['docx','pdf','txt'] as const;
const states = ['PREPARED','DRY_RUN_COMPLETE','REVIEW_REQUIRED'];
const record = (value: unknown): value is Row => !!value && typeof value === 'object' && !Array.isArray(value);
const hash = (value: unknown): value is string => typeof value === 'string' && /^[0-9a-f]{64}$/.test(value);
const identifier = isCoverLetterPreviewIdentifier;
const requestId = (value: unknown): value is string => typeof value === 'string' && /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/.test(value);
const version = (value: unknown): value is number => Number.isSafeInteger(value) && Number(value) >= 1 && Number(value) < 2147483647;
function fail(message: string, code: ApplicationCoverLetterError['code'] = 'INVALID_READBACK'): never {
  throw new ApplicationCoverLetterError(code, message);
}
function assertCurrent(isCurrent: () => boolean) {
  if (!isCurrent()) fail('The selected profile or application changed. Reload its saved status.', 'CANCELLED');
}
function validateTarget(target: CoverLetterApplicationTarget) {
  if (!identifier(target.profileId) || !hash(target.applicationId) || !identifier(target.jobId)) {
    fail('Select an existing application owned by the active profile.', 'INVALID_CONTEXT');
  }
}
async function digest(text: string): Promise<string> {
  if (!globalThis.crypto?.subtle) fail('This browser cannot verify the cover letter checksum. Approval is unavailable.', 'INVALID_CONTEXT');
  const bytes = await globalThis.crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
  return Array.from(new Uint8Array(bytes), value => value.toString(16).padStart(2, '0')).join('');
}
function application(value: unknown, target: CoverLetterApplicationTarget): CoverLetterApplication {
  if (!record(value) || value.id !== target.applicationId || value.profile_id !== target.profileId ||
      value.job_id !== target.jobId || !version(value.document_version) || !hash(value.profile_version) ||
      typeof value.state !== 'string' || !states.includes(value.state)) {
    fail('The existing application is unavailable or is not in a state that supports preparation.', 'INVALID_CONTEXT');
  }
  return {id: target.applicationId, profile_id: target.profileId, job_id: target.jobId,
    document_version: value.document_version, profile_version: value.profile_version,
    state: value.state as CoverLetterApplication['state']};
}
function omittedCoverLetter(value: unknown): {code: string; reason: string}|null {
  if (!Array.isArray(value)) return null;
  const row = value.find(item => record(item) && item.kind === 'cover-letter');
  return record(row) && typeof row.code === 'string' && typeof row.reason === 'string' && row.reason.trim()
    ? {code: row.code, reason: row.reason} : null;
}
function sameContext(left: CoverLetterApplicationContext, right: CoverLetterApplicationContext) {
  return left.application.id === right.application.id && left.application.profile_id === right.application.profile_id &&
    left.application.job_id === right.application.job_id && left.application.document_version === right.application.document_version &&
    left.application.profile_version === right.application.profile_version && left.application.state === right.application.state &&
    left.selection.profileVersion === right.selection.profileVersion && left.selection.jobFingerprint === right.selection.jobFingerprint;
}
function sameApproval(left: ReviewedCoverLetter, right: ReviewedCoverLetter) {
  return left.documentId === right.documentId && left.baseVersion === right.baseVersion && left.version === right.version &&
    left.previewSha256 === right.previewSha256 && left.requestId === right.requestId && left.style === right.style &&
    left.length === right.length && formats.every(format => left.sha256[format] === right.sha256[format]) && left.text === right.text;
}

/** Validate the independently read, immutable future revision. History validates all
 * three saved formats; the browser also hashes the exact returned plain text bytes. */
export async function readReviewedCoverLetter(context: CoverLetterApplicationContext,
  documents: unknown[] = context.documents): Promise<ReviewedCoverLetter|null> {
  const baseVersion = context.application.document_version;
  const candidates = documents.filter(value => record(value) && value.kind === 'cover-letter' && value.version === baseVersion + 1);
  if (!candidates.length) return null;
  if (candidates.length !== 1) fail('The next document revision is ambiguous. Reload document history.');
  const row = candidates[0] as Row, saved = row.generation_context;
  if (!record(saved) || !hash(row.id) || row.application_id !== context.target.applicationId ||
      row.profile_id !== context.target.profileId || row.job_id !== context.target.jobId ||
      row.profile_version !== context.selection.profileVersion || saved.review_status !== 'APPROVED' ||
      saved.base_document_version !== baseVersion || saved.profile_id !== context.target.profileId ||
      saved.profile_version !== context.selection.profileVersion || saved.job_id !== context.target.jobId ||
      saved.job_fingerprint !== context.selection.jobFingerprint || !hash(saved.reviewed_preview_sha256) ||
      !requestId(saved.approval_request_id) || !styles.includes(saved.style as CoverLetterPreviewStyle) ||
      typeof saved.length !== 'string' || !lengths.includes(saved.length.toUpperCase().replace(' ', '_') as CoverLetterPreviewLength) ||
      !record(row.files) || !record(row.sha256) || formats.some(format =>
        typeof (row.files as Row)[format] !== 'string' || !(row.files as Row)[format] || !hash((row.sha256 as Row)[format])) ||
      row.preview_error !== null || row.avoid_list_error != null || typeof row.preview_text !== 'string' ||
      !row.preview_text.trim() || row.preview_text.length > 20000 || !Array.isArray(row.missing_fact_ids) || row.missing_fact_ids.length) {
    fail('An approved future revision is unavailable, stale, or could not be verified. Its immutable history is held; no replacement is saved.');
  }
  const checksums = row.sha256 as Record<'docx'|'pdf'|'txt', string>;
  if (await digest(row.preview_text + '\n') !== checksums.txt) {
    fail('The saved cover letter text does not match its document checksum. Reload document history.');
  }
  const companyContext = savedCompanyContext(saved);
  const companyClaims = parseCompanyClaims(row.company_claims, companyContext?.origin ?? null);
  if (!companyClaims) fail('The source sentences for this saved letter are unavailable. It cannot be reviewed or prepared.');
  return {companyClaims, companySourceUrl: companyContext?.sourceUrl ?? '', documentId: row.id, baseVersion, version: baseVersion + 1,
    previewSha256: saved.reviewed_preview_sha256, requestId: saved.approval_request_id,
    style: saved.style as CoverLetterPreviewStyle,
    length: saved.length.toUpperCase().replace(' ', '_') as CoverLetterPreviewLength,
    sha256: {...checksums}, text: row.preview_text};
}

export function createApplicationCoverLetterClient(api: CoverLetterPreviewApi, target: CoverLetterApplicationTarget,
  isCurrent: () => boolean = () => true) {
  validateTarget(target);
  const profilePath = `/profiles/${encodeURIComponent(target.profileId)}`;
  const applicationPath = `${profilePath}/applications/${encodeURIComponent(target.applicationId)}`;
  async function load(): Promise<CoverLetterApplicationContext> {
    assertCurrent(isCurrent);
    const [rawApplication, rawProfile, rawJob, rawDocuments] = await Promise.all([
      api(applicationPath, {method: 'GET'}), api(profilePath, {method: 'GET'}),
      api(`/jobs/${encodeURIComponent(target.jobId)}?profile_id=${encodeURIComponent(target.profileId)}`, {method: 'GET'}),
      api(`${applicationPath}/documents`, {method: 'GET'}),
    ]);
    assertCurrent(isCurrent);
    const currentApplication = application(rawApplication, target);
    if (!record(rawProfile) || rawProfile.id !== target.profileId || !hash(rawProfile.version) || !Array.isArray(rawProfile.facts) ||
        !record(rawJob) || rawJob.id !== target.jobId || !hash(rawJob.cover_letter_preview_fingerprint) ||
        typeof rawJob.title !== 'string' || !rawJob.title.trim() || typeof rawJob.company !== 'string' || !rawJob.company.trim() ||
        !record(rawDocuments) || !Array.isArray(rawDocuments.documents)) {
      fail('Current profile, saved job, or application document history could not be verified.', 'INVALID_CONTEXT');
    }
    const facts = rawProfile.facts.filter((fact): fact is Row => record(fact) && fact.verified === true &&
      fact.user_approved === true && typeof fact.confidence === 'number' && fact.confidence >= 80 &&
      typeof fact.text === 'string' && !!fact.text.trim() && typeof fact.source === 'string' && !!fact.source.trim() &&
      identifier(fact.fact_id || fact.id)).map(fact => ({id: String(fact.fact_id || fact.id), text: String(fact.text),
        source: String(fact.source), verified: true, user_approved: true}));
    return {target: {...target}, application: currentApplication,
      selection: {profileId: target.profileId, profileVersion: rawProfile.version, jobId: target.jobId,
        jobFingerprint: rawJob.cover_letter_preview_fingerprint},
      jobTitle: rawJob.title, company: rawJob.company, facts, documents: rawDocuments.documents,
      omittedCoverLetter: omittedCoverLetter(rawDocuments.omitted_documents)};
  }
  async function requireSame(context: CoverLetterApplicationContext) {
    const fresh = await load();
    if (!sameContext(context, fresh)) fail('The profile, job, application state, or document revision changed. Reload saved status and review a fresh preview.', 'STALE_CONTEXT');
    return fresh;
  }
  async function preview(context: CoverLetterApplicationContext, style: CoverLetterPreviewStyle,
    length: CoverLetterPreviewLength): Promise<CoverLetterApprovalDraft> {
    const fresh = await requireSame(context);
    if (await readReviewedCoverLetter(fresh)) fail('An approved future revision already exists. Review that saved revision before preparing it.', 'STALE_CONTEXT');
    assertCurrent(isCurrent);
    const value = await createCoverLetterPreviewClient({api, ...fresh.selection}).generate({style, length});
    mapApprovedCoverLetterFactSources(value, fresh.facts);
    const previewSha256 = await digest(value.preview_text);
    const id = await digest(JSON.stringify([target.profileId, target.applicationId, target.jobId,
      fresh.application.document_version, fresh.selection.profileVersion, fresh.selection.jobFingerprint,
      style, length, previewSha256]));
    assertCurrent(isCurrent);
    return {preview: value, style, length, previewSha256, requestId: `cover-letter-review:${id}`};
  }
  async function approve(context: CoverLetterApplicationContext, draft: CoverLetterApprovalDraft,
    explicitlyReviewed: boolean): Promise<ReviewedCoverLetter> {
    if (explicitlyReviewed !== true) fail('Confirm that you reviewed this exact cover letter before approving it.', 'INVALID_CONTEXT');
    const fresh = await requireSame(context);
    if (draft.preview.profile_id !== target.profileId || draft.preview.job_id !== target.jobId ||
        draft.preview.profile_version !== fresh.selection.profileVersion || draft.preview.job_fingerprint !== fresh.selection.jobFingerprint ||
        !styles.includes(draft.style) || !lengths.includes(draft.length) || !requestId(draft.requestId) ||
        await digest(draft.preview.preview_text) !== draft.previewSha256) {
      fail('The reviewed preview no longer matches this application. Generate and review a fresh preview.', 'STALE_CONTEXT');
    }
    mapApprovedCoverLetterFactSources(draft.preview, fresh.facts);
    const existing = await readReviewedCoverLetter(fresh);
    if (existing) {
      if (existing.previewSha256 !== draft.previewSha256 || existing.requestId !== draft.requestId ||
          existing.style !== draft.style || existing.length !== draft.length) {
        fail('A different approved revision already occupies this version. Reload its saved history.', 'STALE_CONTEXT');
      }
      return existing;
    }
    assertCurrent(isCurrent);
    let response: unknown;
    try {
      response = await api(`${applicationPath}/cover-letter-reviews`, {method: 'POST',
        body: JSON.stringify({expected_profile_version: fresh.selection.profileVersion,
          expected_job_fingerprint: fresh.selection.jobFingerprint, expected_base_document_version: fresh.application.document_version,
          style: draft.style, length: draft.length.toLowerCase().replace('_', ' '),
          preview_sha256: draft.previewSha256, request_id: draft.requestId})});
    } catch (error) {
      if (record(error) && error.status === 409) fail('The review conflicts with current saved data. Reload saved status before another approval.', 'STALE_CONTEXT');
      fail('The approval result is uncertain. Check saved status before trying again.', 'UNCERTAIN');
    }
    assertCurrent(isCurrent);
    if (!record(response) || response.application_id !== target.applicationId || !hash(response.document_id) ||
        response.base_document_version !== fresh.application.document_version || response.version !== fresh.application.document_version + 1 ||
        response.preview_sha256 !== draft.previewSha256 || typeof response.replayed !== 'boolean' ||
        !record(response.sha256) || formats.some(format => !hash((response.sha256 as Row)[format]))) {
      fail('The approval response could not be verified. Check saved status before trying again.', 'UNCERTAIN');
    }
    const after = await requireSame(fresh);
    const saved = await readReviewedCoverLetter(after);
    if (!saved || saved.documentId !== response.document_id || saved.previewSha256 !== draft.previewSha256 ||
        saved.requestId !== draft.requestId || saved.style !== draft.style || saved.length !== draft.length ||
        formats.some(format => saved.sha256[format] !== (response.sha256 as Row)[format])) {
      fail('The approved document was not confirmed by exact history readback. Check saved status.', 'UNCERTAIN');
    }
    assertCurrent(isCurrent);
    return saved;
  }
  async function check(context: CoverLetterApplicationContext, saved: ReviewedCoverLetter) {
    const fresh = await load();
    if (fresh.selection.profileVersion !== context.selection.profileVersion || fresh.selection.jobFingerprint !== context.selection.jobFingerprint) {
      fail('The approved revision is stale for the current profile or job. Its history is held.', 'STALE_CONTEXT');
    }
    const readback = await readReviewedCoverLetter(context, fresh.documents);
    if (!readback || !sameApproval(saved, readback)) fail('The exact approved revision could not be read back. Preparation is unavailable.');
    if (sameContext(context, fresh)) return {status: 'APPROVED' as const, context: fresh, saved: readback};
    if (fresh.application.document_version === saved.version && fresh.application.profile_version === context.selection.profileVersion &&
        fresh.application.state === 'PREPARED') {
      return {status: 'PREPARED' as const, context: fresh, saved: readback};
    }
    fail('The application state or revision changed. Reload saved status before continuing.', 'STALE_CONTEXT');
  }
  async function prepare(context: CoverLetterApplicationContext, saved: ReviewedCoverLetter,
    explicitlyRequested: boolean) {
    if (explicitlyRequested !== true) fail('Choose Prepare to promote this exact approved revision.', 'INVALID_CONTEXT');
    const before = await check(context, saved);
    if (before.status === 'PREPARED') return before;
    assertCurrent(isCurrent);
    let response: unknown;
    try {
      response = await api(`${applicationPath}/reprepare`, {method: 'POST', body: JSON.stringify({
        expected_document_version: context.application.document_version,
        expected_application_profile_version: context.application.profile_version,
        expected_profile_version: context.selection.profileVersion, expected_state: context.application.state,
        reviewed_cover_letter_document_id: saved.documentId, reviewed_cover_letter_sha256: saved.previewSha256,
      })});
    } catch {
      fail('Preparation was not confirmed. Check saved status before retrying; it may have completed.', 'UNCERTAIN');
    }
    assertCurrent(isCurrent);
    const promoted = application(response, target);
    if (promoted.document_version !== saved.version || promoted.profile_version !== context.selection.profileVersion || promoted.state !== 'PREPARED') {
      fail('The preparation response did not confirm this exact revision. Check saved status.', 'UNCERTAIN');
    }
    const result = await check(context, saved);
    if (result.status !== 'PREPARED') fail('Preparation was not confirmed by application and document readback. Check saved status.', 'UNCERTAIN');
    assertCurrent(isCurrent);
    return result;
  }
  return {load, preview, approve, check, prepare};
}
