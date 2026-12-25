import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import {
  ApplicationFormReviewConnected,
  createApplicationFormReviewClient,
  type ApplicationFormReviewSnapshot,
} from './application-form-review-connected';

const base = { profile_id: 'profile/a', application_id: 'application&b' };
const completedResponse = {
  request_id: 'request-1', state: 'COMPLETED', error_code: null,
  analysis: {
    status: 'REVIEW_REQUIRED', fields: [
      { id: 'field-1', name: 'Email address', type: 'email', required: true, review_reason: 'Confirm this field manually' },
      { id: 'field-2', name: 'Preferred name', type: 'text', required: false, review_reason: null },
    ],
  },
};

describe('connected application form review hydration', () => {
  it('loads the latest profile and application review with a read-only GET', async () => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(Response.json({ ...base, ...completedResponse }));
    const client = createApplicationFormReviewClient(base.profile_id, base.application_id, fetcher);

    await expect(client.load()).resolves.toEqual({
      status: 'completed',
      fields: [
        { name: 'Email address', type: 'email', required: true, reviewRequired: true },
        { name: 'Preferred name', type: 'text', required: false, reviewRequired: false },
      ],
    } satisfies ApplicationFormReviewSnapshot);
    expect(fetcher).toHaveBeenCalledWith(
      '/profiles/profile%2Fa/applications/application%26b/form-reviews/latest',
      expect.objectContaining({ method: 'GET', cache: 'no-store', credentials: 'same-origin' }),
    );
  });

  it('restores only sanitized field metadata and ignores persisted values', async () => {
    const secret = 'private-applicant@example.test';
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(Response.json({
      ...base, ...completedResponse,
      analysis: { ...completedResponse.analysis, fields: [
        { ...completedResponse.analysis.fields[0], value: secret },
      ] },
    }));
    const snapshot = await createApplicationFormReviewClient(base.profile_id, base.application_id, fetcher).load();

    expect(snapshot).toEqual({ status: 'completed', fields: [
      { name: 'Email address', type: 'email', required: true, reviewRequired: true },
    ] });
    expect(JSON.stringify(snapshot)).not.toContain(secret);
  });

  it('maps an IDLE response to an empty idle state', async () => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(Response.json({
      ...base, request_id: null, state: 'IDLE', error_code: null, analysis: null,
    }));

    await expect(createApplicationFormReviewClient(base.profile_id, base.application_id, fetcher).load())
      .resolves.toEqual({ status: 'idle', fields: [] });
  });

  it('maps UNKNOWN and other unsupported states to unavailable without retaining analysis', async () => {
    for (const state of ['UNKNOWN', 'WORKER_PENDING']) {
      const fetcher = vi.fn<typeof fetch>().mockResolvedValue(Response.json({
        ...base, ...completedResponse, state,
      }));
      await expect(createApplicationFormReviewClient(base.profile_id, base.application_id, fetcher).load())
        .resolves.toEqual({ status: 'unavailable', fields: [] });
    }
  });

  it('maps API errors to a fixed error state without exposing error codes or bodies', async () => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(Response.json({
      ...base, request_id: 'request-private', state: 'ERROR', error_code: 'PRIVATE_PROVIDER_RESPONSE',
      analysis: { status: 'ERROR', fields: [{ name: 'Do not render', value: 'PRIVATE_VALUE' }] },
    }));
    const client = createApplicationFormReviewClient(base.profile_id, base.application_id, fetcher);

    await expect(client.load()).resolves.toEqual({ status: 'error', fields: [] });
  });

  it('rejects a response bound to another profile or application', async () => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(Response.json({
      ...base, ...completedResponse, application_id: 'other-application',
    }));

    await expect(createApplicationFormReviewClient(base.profile_id, base.application_id, fetcher).load())
      .resolves.toEqual({ status: 'error', fields: [] });
  });

  it('renders a loading state while mounting and never starts inspection automatically', () => {
    const inspect = vi.fn();
    const fetcher = vi.fn<typeof fetch>();
    const html = renderToStaticMarkup(<ApplicationFormReviewConnected
      profileId={base.profile_id} applicationId={base.application_id} onInspect={inspect} fetcher={fetcher}
    />);

    expect(html).toContain('Loading saved form review');
    expect(fetcher).not.toHaveBeenCalled();
    expect(inspect).not.toHaveBeenCalled();
  });

  it('drops an in-flight response after its profile or application scope becomes stale', async () => {
    let scopeCurrent = true;
    let resolveResponse!: (response: Response) => void;
    const fetcher = vi.fn<typeof fetch>().mockReturnValue(new Promise<Response>((resolve) => {
      resolveResponse = resolve;
    }));
    const client = createApplicationFormReviewClient(
      base.profile_id, base.application_id, fetcher, () => scopeCurrent,
    );
    const pending = client.load();
    scopeCurrent = false;
    resolveResponse(Response.json({ ...base, ...completedResponse }));

    await expect(pending).resolves.toEqual({ status: 'error', fields: [] });
  });

  it('hides network and HTTP failure details behind the fixed error state', async () => {
    const rejected = vi.fn<typeof fetch>().mockRejectedValue(new Error('PRIVATE_KEY network failure'));
    const failedResponse = vi.fn<typeof fetch>().mockResolvedValue(new Response('PRIVATE_RESPONSE', { status: 503 }));

    await expect(createApplicationFormReviewClient(base.profile_id, base.application_id, rejected).load())
      .resolves.toEqual({ status: 'error', fields: [] });
    await expect(createApplicationFormReviewClient(base.profile_id, base.application_id, failedResponse).load())
      .resolves.toEqual({ status: 'error', fields: [] });
  });


  it('marks analysis UNKNOWN unavailable and discards any supplied fields', async () => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(Response.json({
      ...base, ...completedResponse,
      analysis: { status: 'UNKNOWN', fields: [
        { id: 'private-field', name: 'Private applicant data', type: 'text', required: true,
          review_reason: null, value: 'PRIVATE_VALUE' },
      ] },
    }));

    await expect(createApplicationFormReviewClient(base.profile_id, base.application_id, fetcher).load())
      .resolves.toEqual({ status: 'unavailable', fields: [] });
  });

  it('requests a fresh latest result after the selected profile and application change', async () => {
    const nextProfile = 'profile-b';
    const nextApplication = 'application-c';
    const fetcher = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(Response.json({
        ...base, request_id: null, state: 'IDLE', error_code: null, analysis: null,
      }))
      .mockResolvedValueOnce(Response.json({
        profile_id: nextProfile, application_id: nextApplication, ...completedResponse,
      }));

    const previous = await createApplicationFormReviewClient(base.profile_id, base.application_id, fetcher).load();
    const current = await createApplicationFormReviewClient(nextProfile, nextApplication, fetcher).load();

    expect(previous).toEqual({ status: 'idle', fields: [] });
    expect(current.status).toBe('completed');
    expect(fetcher.mock.calls.map(([url]) => url)).toEqual([
      '/profiles/profile%2Fa/applications/application%26b/form-reviews/latest',
      '/profiles/profile-b/applications/application-c/form-reviews/latest',
    ]);
  });

  it('parses review-only OCR provenance and strips raw recognized text', async () => {
    const secretLine = 'private-ocr-applicant@example.test';
    const digest = 'a'.repeat(64);
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(Response.json({
      ...base,
      ...completedResponse,
      source_precedence: 'OCR_FALLBACK_ELIGIBLE',
      ocr: {
        status: 'REVIEW_REQUIRED',
        reason: 'OCR_TEXT_UNCERTAIN',
        invoked: true,
        source_precedence: 'OCR_FALLBACK_ELIGIBLE',
        engine: 'tesseract',
        language: 'eng',
        page_segmentation: 6,
        input_sha256: digest,
        image_width: 640,
        image_height: 240,
        line_count: 1,
        word_count: 3,
        confidence_min: 55,
        confidence_mean: 64,
        truncated: false,
        redacted: true,
        lines: [{ text: secretLine, confidence: 55 }],
      },
    }));

    const snapshot = await createApplicationFormReviewClient(base.profile_id, base.application_id, fetcher).load();
    expect(snapshot.status).toBe('completed');
    expect(snapshot.sourcePrecedence).toBe('OCR_FALLBACK_ELIGIBLE');
    expect(snapshot.ocr).toEqual({
      reason: 'OCR_TEXT_UNCERTAIN',
      invoked: true,
      sourcePrecedence: 'OCR_FALLBACK_ELIGIBLE',
      engine: 'tesseract',
      language: 'eng',
      inputSha256Prefix: 'aaaaaaaaaaaa',
      lineCount: 1,
      wordCount: 3,
      confidenceMin: 55,
      confidenceMean: 64,
      uncertain: true,
      truncated: false,
      redacted: true,
    });
    expect(JSON.stringify(snapshot)).not.toContain(secretLine);
  });

  it('fails closed when OCR provenance contradicts source precedence or invocation', async () => {
    const contradictory = [
      {
        source_precedence: 'SOURCE_DATA_AVAILABLE',
        ocr: {
          status: 'REVIEW_REQUIRED',
          reason: 'OCR_TEXT_UNCERTAIN',
          invoked: true,
          source_precedence: 'OCR_FALLBACK_ELIGIBLE',
          engine: 'tesseract',
          language: 'eng',
          page_segmentation: 6,
          input_sha256: null,
          image_width: null,
          image_height: null,
          line_count: 1,
          word_count: 1,
          confidence_min: 40,
          confidence_mean: 40,
          truncated: false,
          redacted: false,
          lines: [],
        },
      },
      {
        source_precedence: 'SOURCE_DATA_AVAILABLE',
        ocr: {
          status: 'REVIEW_REQUIRED',
          reason: 'OCR_PRECEDENCE_NOT_ELIGIBLE',
          invoked: true,
          source_precedence: 'SOURCE_DATA_AVAILABLE',
          engine: 'tesseract',
          language: 'eng',
          page_segmentation: 6,
          input_sha256: null,
          image_width: null,
          image_height: null,
          line_count: 0,
          word_count: 0,
          confidence_min: null,
          confidence_mean: null,
          truncated: false,
          redacted: false,
          lines: [],
        },
      },
    ];
    for (const extra of contradictory) {
      const fetcher = vi.fn<typeof fetch>().mockResolvedValue(Response.json({
        ...base, ...completedResponse, ...extra,
      }));
      await expect(createApplicationFormReviewClient(base.profile_id, base.application_id, fetcher).load())
        .resolves.toEqual({ status: 'error', fields: [] });
    }
  });

  it('rejects malformed OCR keys, dimensions, lines, line_count, and missing outer precedence', async () => {
    const validOcr = {
      status: 'REVIEW_REQUIRED',
      reason: 'OCR_TEXT_REVIEW_REQUIRED',
      invoked: true,
      source_precedence: 'OCR_FALLBACK_ELIGIBLE',
      engine: 'tesseract',
      language: 'eng',
      page_segmentation: 6,
      input_sha256: 'c'.repeat(64),
      image_width: 640,
      image_height: 240,
      line_count: 1,
      word_count: 2,
      confidence_min: 85,
      confidence_mean: 90,
      truncated: false,
      redacted: false,
      lines: [{ text: 'First name', confidence: 85 }],
    };
    const { redacted: _omit, ...missingKeyOcr } = validOcr;
    const invalidPayloads: Record<string, unknown>[] = [
      // Absent or null outer source_precedence with non-null ocr
      { ocr: validOcr },
      { source_precedence: null, ocr: validOcr },
      // Missing or extra OCR keys
      { source_precedence: 'OCR_FALLBACK_ELIGIBLE', ocr: missingKeyOcr },
      { source_precedence: 'OCR_FALLBACK_ELIGIBLE', ocr: { ...validOcr, extra: 'unexpected' } },
      // Invalid or incomplete image dimensions
      { source_precedence: 'OCR_FALLBACK_ELIGIBLE', ocr: { ...validOcr, image_width: 640, image_height: null } },
      { source_precedence: 'OCR_FALLBACK_ELIGIBLE', ocr: { ...validOcr, image_width: 0, image_height: 100 } },
      { source_precedence: 'OCR_FALLBACK_ELIGIBLE', ocr: { ...validOcr, image_width: 2401, image_height: 100 } },
      { source_precedence: 'OCR_FALLBACK_ELIGIBLE', ocr: { ...validOcr, image_width: 2400, image_height: 2000 } },
      // Inconsistent line_count or malformed lines entries
      { source_precedence: 'OCR_FALLBACK_ELIGIBLE', ocr: { ...validOcr, line_count: 2 } },
      { source_precedence: 'OCR_FALLBACK_ELIGIBLE', ocr: { ...validOcr, lines: [{ text: ' padded ', confidence: 85 }] } },
      { source_precedence: 'OCR_FALLBACK_ELIGIBLE', ocr: { ...validOcr, lines: [{ text: 'bad\nline', confidence: 85 }] } },
      { source_precedence: 'OCR_FALLBACK_ELIGIBLE', ocr: { ...validOcr, lines: [{ text: 'ok', confidence: 85, extra: true }] } },
      { source_precedence: 'OCR_FALLBACK_ELIGIBLE', ocr: { ...validOcr, lines: [{ text: 'ok', confidence: 101 }] } },
    ];
    for (const extra of invalidPayloads) {
      const fetcher = vi.fn<typeof fetch>().mockResolvedValue(Response.json({
        ...base, ...completedResponse, ...extra,
      }));
      await expect(createApplicationFormReviewClient(base.profile_id, base.application_id, fetcher).load())
        .resolves.toEqual({ status: 'error', fields: [] });
    }
  });

  it('marks truncated OCR summaries as uncertain even when confidence is high', async () => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(Response.json({
      ...base,
      ...completedResponse,
      source_precedence: 'OCR_FALLBACK_ELIGIBLE',
      ocr: {
        status: 'REVIEW_REQUIRED',
        reason: 'OCR_TEXT_REVIEW_REQUIRED',
        invoked: true,
        source_precedence: 'OCR_FALLBACK_ELIGIBLE',
        engine: 'tesseract',
        language: 'eng',
        page_segmentation: 6,
        input_sha256: 'd'.repeat(64),
        image_width: 640,
        image_height: 240,
        line_count: 1,
        word_count: 2,
        confidence_min: 92,
        confidence_mean: 95,
        truncated: true,
        redacted: false,
        lines: [{ text: 'Should stay hidden', confidence: 92 }],
      },
    }));

    const snapshot = await createApplicationFormReviewClient(base.profile_id, base.application_id, fetcher).load();
    expect(snapshot.status).toBe('completed');
    expect(snapshot.ocr?.uncertain).toBe(true);
    expect(snapshot.ocr?.truncated).toBe(true);
    expect(JSON.stringify(snapshot)).not.toContain('Should stay hidden');
  });

  it('matches Python validate_form_ocr_result whitespace and code-point length rules', async () => {
    const baseOcr = {
      status: 'REVIEW_REQUIRED',
      reason: 'OCR_TEXT_REVIEW_REQUIRED',
      invoked: true,
      source_precedence: 'OCR_FALLBACK_ELIGIBLE',
      engine: 'tesseract',
      language: 'eng',
      page_segmentation: 6,
      input_sha256: 'e'.repeat(64),
      image_width: 640,
      image_height: 240,
      line_count: 1,
      word_count: 1,
      confidence_min: 90,
      confidence_mean: 90,
      truncated: false,
      redacted: false,
    };

    // U+0085 (NEL) is stripped by Python str.strip() and must be rejected at line edges.
    for (const badText of ['\u0085text', 'text\u0085', '\u0085']) {
      const fetcher = vi.fn<typeof fetch>().mockResolvedValue(Response.json({
        ...base,
        ...completedResponse,
        source_precedence: 'OCR_FALLBACK_ELIGIBLE',
        ocr: { ...baseOcr, lines: [{ text: badText, confidence: 90 }] },
      }));
      await expect(createApplicationFormReviewClient(base.profile_id, base.application_id, fetcher).load())
        .resolves.toEqual({ status: 'error', fields: [] });
    }

    // U+FEFF (BOM) is NOT stripped by Python str.strip() and must be accepted when otherwise valid.
    for (const okText of ['\uFEFFtext', 'text\uFEFF', '\uFEFF']) {
      const fetcher = vi.fn<typeof fetch>().mockResolvedValue(Response.json({
        ...base,
        ...completedResponse,
        source_precedence: 'OCR_FALLBACK_ELIGIBLE',
        ocr: { ...baseOcr, lines: [{ text: okText, confidence: 90 }] },
      }));
      const snapshot = await createApplicationFormReviewClient(base.profile_id, base.application_id, fetcher).load();
      expect(snapshot.status).toBe('completed');
      expect(JSON.stringify(snapshot)).not.toContain('\uFEFF');
    }

    // 240 non-BMP code points (480 UTF-16 units) must pass; 241 code points must fail.
    const ok240 = '\u{1F600}'.repeat(240);
    const bad241 = '\u{1F600}'.repeat(241);
    const okFetcher = vi.fn<typeof fetch>().mockResolvedValue(Response.json({
      ...base,
      ...completedResponse,
      source_precedence: 'OCR_FALLBACK_ELIGIBLE',
      ocr: { ...baseOcr, lines: [{ text: ok240, confidence: 90 }] },
    }));
    await expect(createApplicationFormReviewClient(base.profile_id, base.application_id, okFetcher).load())
      .resolves.toMatchObject({ status: 'completed' });

    const badFetcher = vi.fn<typeof fetch>().mockResolvedValue(Response.json({
      ...base,
      ...completedResponse,
      source_precedence: 'OCR_FALLBACK_ELIGIBLE',
      ocr: { ...baseOcr, lines: [{ text: bad241, confidence: 90 }] },
    }));
    await expect(createApplicationFormReviewClient(base.profile_id, base.application_id, badFetcher).load())
      .resolves.toEqual({ status: 'error', fields: [] });
  });
});
