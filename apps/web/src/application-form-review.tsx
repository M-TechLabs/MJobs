export type FormSourcePrecedence =
  | 'OCR_FALLBACK_ELIGIBLE'
  | 'SOURCE_DATA_AVAILABLE'
  | 'MANUAL_REVIEW_REQUIRED';

export type ApplicationFormOcrSummary = {
  reason: string;
  invoked: boolean;
  sourcePrecedence: FormSourcePrecedence;
  engine: 'tesseract' | null;
  language: 'eng' | null;
  inputSha256Prefix: string | null;
  lineCount: number;
  wordCount: number;
  confidenceMin: number | null;
  confidenceMean: number | null;
  uncertain: boolean;
  truncated: boolean;
  redacted: boolean;
};

export type ApplicationFormReviewField = {
  name: string;
  type: string;
  required: boolean;
  reviewRequired: boolean;
};

export type ApplicationFormReviewProps = {
  status: string;
  fields: readonly ApplicationFormReviewField[];
  sourcePrecedence?: FormSourcePrecedence | null;
  ocr?: ApplicationFormOcrSummary | null;
  onInspect: () => void;
};

const SOURCE_PRECEDENCE_LABELS: Record<FormSourcePrecedence, string> = {
  SOURCE_DATA_AVAILABLE: 'Source data available (DOM, accessibility, or form metadata)',
  OCR_FALLBACK_ELIGIBLE: 'OCR fallback eligible (structured sources absent)',
  MANUAL_REVIEW_REQUIRED: 'Manual review required (source precedence unconfirmed)',
};

const OCR_REASON_LABELS: Record<string, string> = {
  OCR_PRECEDENCE_NOT_ELIGIBLE: 'OCR skipped: structured source data or manual review applies',
  OCR_BACKEND_UNAVAILABLE: 'OCR unavailable in this runtime',
  OCR_BUSY: 'OCR busy; retry later or review manually',
  OCR_IMAGE_INVALID: 'OCR skipped: image input invalid',
  OCR_IMAGE_TOO_LARGE: 'OCR skipped: image exceeds size limit',
  OCR_TOOL_TIMEOUT: 'OCR timed out before completing',
  OCR_TOOL_LAUNCH_FAILED: 'OCR could not be started',
  OCR_TOOL_FAILED: 'OCR tool failed',
  OCR_OUTPUT_MISSING: 'OCR produced no output',
  OCR_OUTPUT_INVALID: 'OCR output could not be validated',
  OCR_TEXT_EMPTY: 'OCR completed without recognizing text',
  OCR_TEXT_UNCERTAIN: 'OCR text uncertain (low confidence); review manually',
  OCR_TEXT_REVIEW_REQUIRED: 'OCR text requires manual review',
  OCR_STORAGE_UNAVAILABLE: 'OCR storage unavailable',
  OCR_STORAGE_TIMEOUT: 'OCR storage timed out; review the form manually',
};

const SAFE_FIELD_TYPES = new Set([
  'text', 'email', 'tel', 'number', 'url', 'textarea', 'select', 'radio',
  'checkbox', 'file', 'date', 'datetime-local', 'password', 'other',
]);

function safeFieldName(value: string): string {
  const withoutContactValues = value
    .replace(/[\p{L}\p{N}._%+-]+@[\p{L}\p{N}.-]+\.[\p{L}]{2,}/giu, ' [redacted] ')
    .replace(/\+?\d[\d\s().-]{6,}\d/gu, ' [redacted] ');
  const cleaned = withoutContactValues
    .replace(/[^\p{L}\p{N}_ -]/gu, ' ')
    .replace(/\s+/gu, ' ')
    .trim()
    .slice(0, 80);
  return cleaned || 'Unnamed field';
}

function safeFieldType(value: string): string {
  const normalized = value.trim().toLowerCase();
  return SAFE_FIELD_TYPES.has(normalized) ? normalized : 'Other';
}

export function ApplicationFormReview({
  status,
  fields,
  sourcePrecedence = null,
  ocr = null,
  onInspect,
}: ApplicationFormReviewProps) {
  const knownStatus = ['idle', 'pending', 'completed', 'unavailable', 'error'].includes(status);
  const isPending = status === 'pending';
  const canInspect = status === 'idle' || status === 'completed' || status === 'error';
  const precedenceLabel = sourcePrecedence ? SOURCE_PRECEDENCE_LABELS[sourcePrecedence] : null;
  const ocrReasonLabel = ocr ? (OCR_REASON_LABELS[ocr.reason] ?? 'OCR review required') : null;

  return (
    <section className="panel" aria-label="Application form review">
      <h2>Application form review</h2>
      <p className="muted">
        Inspect the current form structure in read-only mode. Field values are never displayed or changed.
      </p>

      {status === 'pending' && (
        <p role="status" aria-live="polite">Inspecting the application form. No values will be stored or submitted.</p>
      )}
      {status === 'unavailable' && (
        <p role="status" aria-live="polite">
          Form inspection is unavailable for this application. Review the form manually in its original window.
        </p>
      )}
      {(status === 'error' || !knownStatus) && (
        <p role="alert" aria-live="assertive">
          Inspection could not be completed. Try again. No form values or raw error details were shown.
        </p>
      )}
      {status === 'completed' && (
        <>
          {(precedenceLabel || ocr) && (
            <div aria-label="OCR review provenance">
              <h3>Source precedence &amp; OCR provenance</h3>
              <p className="muted">Review-only provenance. Recognized text is never shown here or used to submit.</p>
              <dl>
                {precedenceLabel && (
                  <>
                    <dt>Source precedence</dt>
                    <dd>{precedenceLabel}</dd>
                  </>
                )}
                {ocr && (
                  <>
                    <dt>OCR outcome</dt>
                    <dd>{ocrReasonLabel}</dd>
                    <dt>OCR invoked</dt>
                    <dd>{ocr.invoked ? 'Yes' : 'No'}</dd>
                    {ocr.invoked && ocr.engine && ocr.language && (
                      <>
                        <dt>OCR engine</dt>
                        <dd>{ocr.engine} ({ocr.language})</dd>
                      </>
                    )}
                    {ocr.lineCount > 0 && (
                      <>
                        <dt>Recognized summary</dt>
                        <dd>{ocr.lineCount} lines · {ocr.wordCount} words</dd>
                      </>
                    )}
                    {ocr.confidenceMin !== null && ocr.confidenceMean !== null && (
                      <>
                        <dt>OCR confidence</dt>
                        <dd>
                          min {ocr.confidenceMin}% · mean {ocr.confidenceMean}%
                          {ocr.uncertain ? ' (uncertain — review manually)' : ''}
                        </dd>
                      </>
                    )}
                    {ocr.inputSha256Prefix && (
                      <>
                        <dt>Image digest</dt>
                        <dd>{ocr.inputSha256Prefix}</dd>
                      </>
                    )}
                    {(ocr.redacted || ocr.truncated) && (
                      <>
                        <dt>Safety flags</dt>
                        <dd>
                          {[
                            ocr.redacted ? 'Sensitive patterns redacted' : null,
                            ocr.truncated ? 'Output truncated' : null,
                          ].filter(Boolean).join(' · ')}
                        </dd>
                      </>
                    )}
                  </>
                )}
              </dl>
            </div>
          )}
          <div aria-label="Inspected form fields">
            <h3>Form fields</h3>
            {fields.length === 0 ? (
              <p>No field metadata is available for review.</p>
            ) : (
              <ul>
                {fields.map((field, index) => (
                  <li key={`${index}-${field.name}`}>
                    <strong>{safeFieldName(field.name)}</strong>
                    <dl>
                      <dt>Type</dt><dd>{safeFieldType(field.type)}</dd>
                      <dt>Requirement</dt><dd>{field.required ? 'Required' : 'Optional'}</dd>
                      <dt>Review</dt><dd>{field.reviewRequired ? 'Review required' : 'No additional review flagged'}</dd>
                    </dl>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </>
      )}

      <button type="button" className="primary" disabled={!canInspect || isPending} onClick={onInspect}>
        Inspect form fields (read-only)
      </button>
    </section>
  );
}
