import type {
  ApplicationFormOcrSummary,
  ApplicationFormReviewField,
  FormSourcePrecedence,
} from './application-form-review';

export type ApplicationFormReviewSnapshot = {
  status: 'idle' | 'unavailable' | 'completed' | 'error';
  fields: ApplicationFormReviewField[];
  sourcePrecedence?: FormSourcePrecedence | null;
  ocr?: ApplicationFormOcrSummary | null;
};

type ReviewIdentity = { requestId?: string; operationId?: string; routeId?: string };
type InspectionOptions = ReviewIdentity & { signal?: AbortSignal; isScopeCurrent?: () => boolean };
type ReviewRequest = <T>(path: string, options?: RequestInit) => Promise<T>;

const empty = (status: ApplicationFormReviewSnapshot['status']): ApplicationFormReviewSnapshot => ({ status, fields: [] });
const record = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);
const nonempty = (value: unknown): value is string => typeof value === 'string' && value.trim().length > 0;
// Match the durable worker's nullable identifier schema without accepting a trailing newline.
const safeFieldId = (value: unknown): value is string => typeof value === 'string'
  && value.match(/^[A-Za-z0-9_][A-Za-z0-9_.:\-\[\]]{0,99}$/)?.[0] === value;
const terminal = new Set(['COMPLETED', 'FAILED', 'DEAD_LETTERED', 'BLOCKED', 'CANCELLED', 'DISCARDED']);
const pending = new Set(['QUEUED', 'RUNNING', 'RETRY_PENDING', 'RETRYING', 'PENDING']);

const ALLOWED_SOURCE_PRECEDENCE = new Set<FormSourcePrecedence>([
  'OCR_FALLBACK_ELIGIBLE',
  'SOURCE_DATA_AVAILABLE',
  'MANUAL_REVIEW_REQUIRED',
]);
const OCR_NEVER_INVOKED_REASONS = new Set([
  'OCR_PRECEDENCE_NOT_ELIGIBLE',
  'OCR_BACKEND_UNAVAILABLE',
  'OCR_BUSY',
  'OCR_IMAGE_INVALID',
  'OCR_IMAGE_TOO_LARGE',
]);
const OCR_TEXT_REASONS = new Set([
  'OCR_TEXT_REVIEW_REQUIRED',
  'OCR_TEXT_UNCERTAIN',
]);
const OCR_INVOKED_ONLY_REASONS = new Set([
  ...OCR_TEXT_REASONS,
  'OCR_TOOL_TIMEOUT',
  'OCR_TOOL_LAUNCH_FAILED',
  'OCR_TOOL_FAILED',
  'OCR_OUTPUT_MISSING',
  'OCR_OUTPUT_INVALID',
  'OCR_TEXT_EMPTY',
]);
const OCR_FLEXIBLE_REASONS = new Set([
  'OCR_STORAGE_UNAVAILABLE',
  'OCR_STORAGE_TIMEOUT',
]);
const OCR_ALLOWED_REASONS = new Set([
  ...OCR_NEVER_INVOKED_REASONS,
  ...OCR_INVOKED_ONLY_REASONS,
  ...OCR_FLEXIBLE_REASONS,
]);
const OCR_SHA256 = /^[a-f0-9]{64}$/;
const OCR_MAX_IMAGE_DIMENSION = 2400;
const OCR_MAX_IMAGE_PIXELS = 4_000_000;
const OCR_MAX_LINES = 80;
const OCR_MAX_LINE_CHARS = 240;
const OCR_MAX_WORDS = 1000;
const OCR_MIN_CONFIDENCE = 70;
const OCR_LINE_CONTROL = /[\x00-\x1f\x7f]/;
// Match Python str.strip() whitespace exactly (includes U+0085 and U+001C-U+001F; excludes U+FEFF).
const OCR_PY_EDGE_WHITESPACE = /^[\u0009-\u000D\u001C-\u0020\u0085\u00A0\u1680\u2000-\u200A\u2028\u2029\u202F\u205F\u3000]|[\u0009-\u000D\u001C-\u0020\u0085\u00A0\u1680\u2000-\u200A\u2028\u2029\u202F\u205F\u3000]$/;
const OCR_RESULT_KEYS = new Set([
  'status',
  'reason',
  'invoked',
  'source_precedence',
  'engine',
  'language',
  'page_segmentation',
  'input_sha256',
  'image_width',
  'image_height',
  'line_count',
  'word_count',
  'confidence_min',
  'confidence_mean',
  'truncated',
  'redacted',
  'lines',
]);
const OCR_LINE_KEYS = new Set(['text', 'confidence']);

function hasExactKeys(value: Record<string, unknown>, expected: ReadonlySet<string>): boolean {
  const keys = Object.keys(value);
  return keys.length === expected.size && keys.every(key => expected.has(key));
}

function isBoundedInt(value: unknown, min: number, max: number): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= min && value <= max;
}

function parseSourcePrecedence(value: unknown): FormSourcePrecedence | null | undefined {
  if (value === undefined) return undefined;
  if (value === null) return null;
  if (typeof value === 'string' && ALLOWED_SOURCE_PRECEDENCE.has(value as FormSourcePrecedence)) {
    return value as FormSourcePrecedence;
  }
  return undefined;
}

function parseOcrSummary(
  value: unknown,
  outerPrecedence: FormSourcePrecedence | null | undefined,
): ApplicationFormOcrSummary | null | 'invalid' {
  if (value === undefined || value === null) return null;
  if (!record(value) || !hasExactKeys(value, OCR_RESULT_KEYS)) return 'invalid';
  if (value.status !== 'REVIEW_REQUIRED') return 'invalid';
  const reason = value.reason;
  if (typeof reason !== 'string' || !OCR_ALLOWED_REASONS.has(reason)) return 'invalid';
  const invoked = value.invoked;
  if (typeof invoked !== 'boolean') return 'invalid';
  if (OCR_NEVER_INVOKED_REASONS.has(reason) && invoked) return 'invalid';
  if (OCR_INVOKED_ONLY_REASONS.has(reason) && !invoked) return 'invalid';
  const sourcePrecedence = parseSourcePrecedence(value.source_precedence);
  if (sourcePrecedence === undefined || sourcePrecedence === null) return 'invalid';
  if (outerPrecedence !== sourcePrecedence) return 'invalid';
  if (reason === 'OCR_PRECEDENCE_NOT_ELIGIBLE' && sourcePrecedence === 'OCR_FALLBACK_ELIGIBLE') return 'invalid';
  if (reason !== 'OCR_PRECEDENCE_NOT_ELIGIBLE' && sourcePrecedence !== 'OCR_FALLBACK_ELIGIBLE') return 'invalid';
  if (invoked) {
    if (value.engine !== 'tesseract' || value.language !== 'eng' || value.page_segmentation !== 6) {
      return 'invalid';
    }
  } else if (value.engine !== null || value.language !== null || value.page_segmentation !== null) {
    return 'invalid';
  }
  const inputSha256 = value.input_sha256;
  if (inputSha256 !== null && (typeof inputSha256 !== 'string' || !OCR_SHA256.test(inputSha256))) {
    return 'invalid';
  }
  const imageWidth = value.image_width;
  const imageHeight = value.image_height;
  if ((imageWidth === null) !== (imageHeight === null)) return 'invalid';
  if (imageWidth !== null) {
    if (!isBoundedInt(imageWidth, 1, OCR_MAX_IMAGE_DIMENSION)
        || !isBoundedInt(imageHeight, 1, OCR_MAX_IMAGE_DIMENSION)
        || imageWidth * imageHeight > OCR_MAX_IMAGE_PIXELS) {
      return 'invalid';
    }
  }
  const lines = value.lines;
  if (!Array.isArray(lines) || lines.length > OCR_MAX_LINES) return 'invalid';
  for (const line of lines) {
    if (!record(line) || !hasExactKeys(line, OCR_LINE_KEYS)) return 'invalid';
    const text = line.text;
    if (typeof text !== 'string' || text.length === 0 || OCR_PY_EDGE_WHITESPACE.test(text)
        || Array.from(text).length > OCR_MAX_LINE_CHARS || OCR_LINE_CONTROL.test(text)) {
      return 'invalid';
    }
    if (!isBoundedInt(line.confidence, 0, 100)) return 'invalid';
  }
  const lineCount = value.line_count;
  const wordCount = value.word_count;
  if (!isBoundedInt(lineCount, 0, OCR_MAX_LINES) || lineCount !== lines.length
      || !isBoundedInt(wordCount, 0, OCR_MAX_WORDS)) {
    return 'invalid';
  }
  if (lineCount > 0 && !OCR_TEXT_REASONS.has(reason)) return 'invalid';
  if (lineCount === 0 && OCR_TEXT_REASONS.has(reason)) return 'invalid';
  const confidenceMin = value.confidence_min;
  const confidenceMean = value.confidence_mean;
  if (lineCount > 0) {
    if (!isBoundedInt(confidenceMin, 0, 100) || !isBoundedInt(confidenceMean, 0, 100)) return 'invalid';
  } else if (confidenceMin !== null || confidenceMean !== null) {
    return 'invalid';
  }
  if (typeof value.truncated !== 'boolean' || typeof value.redacted !== 'boolean') return 'invalid';
  // Never carry OCR line text into UI state; retain review-only provenance metadata only.
  return {
    reason,
    invoked,
    sourcePrecedence,
    engine: invoked ? 'tesseract' : null,
    language: invoked ? 'eng' : null,
    inputSha256Prefix: typeof inputSha256 === 'string' ? inputSha256.slice(0, 12) : null,
    lineCount,
    wordCount,
    confidenceMin: lineCount > 0 ? (confidenceMin as number) : null,
    confidenceMean: lineCount > 0 ? (confidenceMean as number) : null,
    uncertain: reason === 'OCR_TEXT_UNCERTAIN'
      || value.truncated
      || (typeof confidenceMin === 'number' && confidenceMin < OCR_MIN_CONFIDENCE),
    truncated: value.truncated,
    redacted: value.redacted,
  };
}

function matchesScope(value: Record<string, unknown>, profileId: string, applicationId: string, expected: ReviewIdentity) {
  return (value.profile_id === undefined || value.profile_id === profileId)
    && (value.application_id === undefined || value.application_id === applicationId)
    && (expected.requestId === undefined || value.request_id === expected.requestId)
    && (value.operation_id === undefined || expected.operationId === undefined || value.operation_id === expected.operationId)
    && (value.route_id === undefined || expected.routeId === undefined || value.route_id === expected.routeId);
}

/** The wire format contains metadata only; never carry field values or raw errors into UI state. */
export function parseApplicationFormReviewSnapshot(
  value: unknown, profileId: string, applicationId: string, expected: ReviewIdentity = {},
): ApplicationFormReviewSnapshot {
  if (!record(value) || !matchesScope(value, profileId, applicationId, expected)
      || typeof value.state !== 'string'
      || value.error_code !== null && typeof value.error_code !== 'string') return empty('error');
  if (value.error_code !== null || terminal.has(value.state) && value.state !== 'COMPLETED'
      || value.state === 'ERROR') return empty('error');
  if (value.state === 'IDLE') return empty('idle');
  if (value.state !== 'COMPLETED') return empty('unavailable');
  if (!nonempty(value.request_id)) return empty('error');
  const analysis = value.analysis;
  if (!record(analysis) || typeof analysis.status !== 'string') return empty('error');
  if (analysis.status === 'UNKNOWN') return empty('unavailable');
  if (analysis.status === 'ERROR' || analysis.status === 'FAILED') return empty('error');
  if (analysis.status !== 'ANALYZED' && analysis.status !== 'REVIEW_REQUIRED') return empty('unavailable');
  if (!Array.isArray(analysis.fields) || analysis.fields.length > 200) return empty('error');
  const fields: ApplicationFormReviewField[] = [];
  for (const field of analysis.fields) {
    if (!record(field) || field.name !== null && (typeof field.name !== 'string' || field.name.length > 500)
        || field.name === null && field.id === undefined
        || field.id !== undefined && field.id !== null && !safeFieldId(field.id)
        || typeof field.type !== 'string' || field.type.length > 80
        || typeof field.required !== 'boolean'
        || field.review_reason !== null && typeof field.review_reason !== 'string') return empty('error');
    const name = nonempty(field.name) ? field.name : safeFieldId(field.id) ? field.id : 'Unnamed field';
    fields.push({ name, type: field.type, required: field.required,
      reviewRequired: typeof field.review_reason === 'string' && field.review_reason.trim().length > 0 });
  }
  if (value.source_precedence !== undefined && value.source_precedence !== null
      && parseSourcePrecedence(value.source_precedence) === undefined) return empty('error');
  const sourcePrecedence = parseSourcePrecedence(value.source_precedence);
  const ocr = parseOcrSummary(value.ocr, sourcePrecedence);
  if (ocr === 'invalid') return empty('error');
  const snapshot: ApplicationFormReviewSnapshot = { status: 'completed', fields };
  if (sourcePrecedence !== undefined) snapshot.sourcePrecedence = sourcePrecedence;
  if (ocr !== null) snapshot.ocr = ocr;
  return snapshot;
}

/** Start one explicit read-only review. A stale or cancelled scope cannot queue follow-up work. */
export async function inspectApplicationForm(
  request: ReviewRequest,
  profileId: string,
  applicationId: string,
  requestId: string = crypto.randomUUID(),
  delay: (milliseconds: number) => Promise<void> = milliseconds => new Promise(resolve => globalThis.setTimeout(resolve, milliseconds)),
  options: InspectionOptions = {},
): Promise<ApplicationFormReviewSnapshot> {
  const current = () => !options.signal?.aborted && (options.isScopeCurrent?.() ?? true);
  if (!profileId.trim() || !applicationId.trim() || !/^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/.test(requestId)
      || !current()) return empty('error');
  const path = `/profiles/${encodeURIComponent(profileId)}/applications/${encodeURIComponent(applicationId)}/form-reviews`;
  try {
    const acknowledgement = await request<unknown>(path, {
      method: 'POST', body: JSON.stringify({ request_id: requestId }), signal: options.signal,
    });
    if (!current() || !record(acknowledgement)
        || !matchesScope(acknowledgement, profileId, applicationId, { ...options, requestId })
        || !nonempty(acknowledgement.operation_id) || !nonempty(acknowledgement.state)
        || acknowledgement.route_id !== undefined && !nonempty(acknowledgement.route_id)
        || !pending.has(acknowledgement.state) && !terminal.has(acknowledgement.state)) return empty('error');
    const expected = { ...options, requestId, operationId: acknowledgement.operation_id,
      routeId: options.routeId ?? (typeof acknowledgement.route_id === 'string' ? acknowledgement.route_id : undefined) };
    for (let attempt = 0; attempt < 30; attempt += 1) {
      if (!current()) return empty('error');
      const result = await request<unknown>(`${path}/${encodeURIComponent(requestId)}`, { signal: options.signal });
      if (!current() || !record(result) || !matchesScope(result, profileId, applicationId, expected)
          || typeof result.state !== 'string' || result.error_code !== null) return empty('error');
      if (terminal.has(result.state)) return parseApplicationFormReviewSnapshot(result, profileId, applicationId, expected);
      if (!pending.has(result.state)) return empty('error');
      if (attempt < 29) await delay(1000);
    }
  } catch {
    // Network/provider details can contain applicant data. Return only a fixed UI state.
  }
  return empty('error');
}
