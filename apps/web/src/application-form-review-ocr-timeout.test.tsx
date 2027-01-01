import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { parseApplicationFormReviewSnapshot } from './application-form-inspection-client';
import { ApplicationFormReview } from './application-form-review';

const digest = 'b'.repeat(64);

function snapshotFor(invoked: boolean) {
  return {
    profile_id: 'profile-a',
    application_id: 'application-a',
    request_id: 'review-timeout',
    state: 'COMPLETED',
    error_code: null,
    source_precedence: 'OCR_FALLBACK_ELIGIBLE',
    analysis: {
      status: 'ANALYZED',
      fields: [
        { name: 'Email address', type: 'email', required: true, review_reason: null },
        { name: 'Cover letter', type: 'textarea', required: false, review_reason: null },
      ],
    },
    ocr: {
      status: 'REVIEW_REQUIRED',
      reason: 'OCR_STORAGE_TIMEOUT',
      invoked,
      source_precedence: 'OCR_FALLBACK_ELIGIBLE',
      engine: invoked ? 'tesseract' : null,
      language: invoked ? 'eng' : null,
      page_segmentation: invoked ? 6 : null,
      input_sha256: digest,
      image_width: 640,
      image_height: 240,
      line_count: 0,
      word_count: 0,
      confidence_min: null,
      confidence_mean: null,
      truncated: false,
      redacted: false,
      lines: [],
    },
  };
}

describe('application form review OCR storage timeout', () => {
  it.each([false, true])(
    'keeps completed fields and renders a manual review state when OCR storage times out (invoked=%s)',
    (invoked) => {
      const snapshot = parseApplicationFormReviewSnapshot(
        snapshotFor(invoked), 'profile-a', 'application-a',
      );

      expect(snapshot.status).toBe('completed');
      expect(snapshot.fields).toEqual([
        { name: 'Email address', type: 'email', required: true, reviewRequired: false },
        { name: 'Cover letter', type: 'textarea', required: false, reviewRequired: false },
      ]);
      expect(snapshot.ocr).toEqual({
        reason: 'OCR_STORAGE_TIMEOUT',
        invoked,
        sourcePrecedence: 'OCR_FALLBACK_ELIGIBLE',
        engine: invoked ? 'tesseract' : null,
        language: invoked ? 'eng' : null,
        inputSha256Prefix: 'bbbbbbbbbbbb',
        lineCount: 0,
        wordCount: 0,
        confidenceMin: null,
        confidenceMean: null,
        uncertain: false,
        truncated: false,
        redacted: false,
      });

      const html = renderToStaticMarkup(
        <ApplicationFormReview
          status={snapshot.status}
          fields={snapshot.fields}
          sourcePrecedence={snapshot.sourcePrecedence ?? null}
          ocr={snapshot.ocr ?? null}
          onInspect={vi.fn()}
        />,
      );

      expect(html).toContain('OCR storage timed out; review the form manually');
      expect(html).toContain('Email address');
      expect(html).toContain('Cover letter');
      expect(html).not.toContain('Inspection could not be completed');
      expect(html).not.toContain('OCR review required');
    },
  );
});
