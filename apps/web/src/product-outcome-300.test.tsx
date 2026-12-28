import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { OperationProgress, type OperationProgressRecord } from './operation-progress';

describe('saved product outcome readback', () => {
  it('explains a failed operation using only its safe category', () => {
    const failed = { operation_id: 'fixture', operation_type: 'PREPARE', entity_id: 'fixture',
      state: 'FAILED', error_category: 'NETWORK_ERROR', error: 'PRIVATE_SENTINEL' } as OperationProgressRecord;
    const html = renderToStaticMarkup(<OperationProgress operations={[failed]} recovered />);
    expect(html).toContain('The network connection failed.');
    expect(html).not.toContain('PRIVATE_SENTINEL');
    const unknown = renderToStaticMarkup(<OperationProgress operations={[
      { ...failed, error_category: 'PRIVATE_SENTINEL' } as OperationProgressRecord,
    ]} />);
    expect(unknown).not.toContain('PRIVATE_SENTINEL');
  });

  it('reads back a discarded operation with its safe failure reason and status', () => {
    const discarded = {
      operation_id: 'discarded-fixture',
      operation_type: 'APPLICATION_DRY_RUN',
      entity_id: 'application-fixture',
      state: 'DISCARDED',
      current_step: 'PAUSED',
      progress: 18,
      error_category: 'FORM_CHANGED',
      error: 'PRIVATE_SENTINEL',
      recovery_summary: 'MANUAL_REVIEW',
    } as OperationProgressRecord;
    const html = renderToStaticMarkup(<OperationProgress operations={[discarded]} />);
    expect(html).toContain('Application dry run');
    expect(html).toContain('Operation status: Discarded');
    expect(html).toContain('Reason:</strong> The application form changed.');
    expect(html).toContain('Current step: <strong>Paused</strong>');
    expect(html).toContain('This operation was discarded. Its saved failure record remains available.');
    expect(html).not.toContain('PRIVATE_SENTINEL');
    expect(html).not.toContain('Status unavailable');
    expect(html).not.toContain('Manual review is required before continuing.');
  });

  it.each([
    ['COMPANY_SOURCE_REFRESH', 'Company source refresh'],
    ['APPLICATION_DRY_RUN', 'Application dry run'],
    ['APPLICATION_FORM_REVIEW', 'Application form review'],
    ['MANUAL_AUTH', 'Manual sign-in'],
    ['BROWSER_COLLECTION_DIAGNOSTIC', 'Browser collection diagnostic'],
    ['AI_EVALUATE_QUEUED', 'AI evaluation'],
    ['AI_EVALUATE', 'AI evaluation'],
    ['UPLOADED_RESUME_COMPARE_QUEUED', 'Resume comparison'],
    ['UPLOADED_RESUME_COMPARE', 'Resume comparison'],
    ['RESUME_EXTRACT_QUEUED', 'Resume extraction'],
  ])('labels supported attempted operation kind %s safely', (operationType, label) => {
    const html = renderToStaticMarkup(<OperationProgress operations={[{
      operation_id: `kind-${operationType}`,
      operation_type: operationType,
      entity_id: 'profile-fixture',
      state: 'RUNNING',
    } as OperationProgressRecord]} />);
    expect(html).toContain(label);
    expect(html).not.toContain('<h3>Background operation</h3>');
    expect(html).not.toContain(operationType);
  });

  it.each([
    ['EVALUATING_CANDIDATES', 'Evaluating candidates'],
    ['PAUSED', 'Paused'],
    ['DETECT_FORM', 'Detecting application form'],
    ['FILL_CONTACT', 'Filling contact details'],
    ['NAVIGATE', 'Opening page'],
    ['UPLOAD_RESUME', 'Uploading resume'],
    ['UPLOAD_SUPPORTING_DOCUMENTS', 'Uploading supporting documents'],
    ['VALIDATE', 'Validating'],
    ['MANUAL_AUTH_NAVIGATE', 'Opening sign-in page'],
    ['MANUAL_AUTH_WAIT', 'Waiting for sign-in'],
  ])('labels supported saved progress step %s safely', (step, label) => {
    const html = renderToStaticMarkup(<OperationProgress operations={[{
      operation_id: `step-${step}`,
      operation_type: 'PREPARE',
      entity_id: 'profile-fixture',
      state: 'RUNNING',
      current_step: step,
    } as OperationProgressRecord]} />);
    expect(html).toContain(`Current step: <strong>${label}</strong>`);
    expect(html).not.toContain('Progress step unavailable');
    expect(html).not.toContain(step);
  });

  it.each([
    ['NETWORK_ERROR', 'The network connection failed.'],
    ['RATE_LIMITED', 'The source rate limit was reached.'],
    ['SOURCE_CHANGED', 'The source changed.'],
    ['SOURCE_BLOCKED', 'The source blocked the request.'],
    ['AUTH_REQUIRED', 'Sign-in is required.'],
    ['CAPTCHA_REQUIRED', 'A CAPTCHA requires your attention.'],
    ['ATS_UNSUPPORTED', 'The application system is not supported.'],
    ['FORM_CHANGED', 'The application form changed.'],
    ['FIELD_UNKNOWN', 'An application field needs review.'],
    ['UPLOAD_FAILED', 'A document upload failed.'],
    ['VALIDATION_FAILED', 'Validation failed.'],
    ['JOB_CLOSED', 'The job is closed.'],
    ['SUBMISSION_UNCONFIRMED', 'Submission could not be confirmed.'],
    ['AI_ERROR', 'The AI operation failed.'],
    ['DOCUMENT_ERROR', 'Document preparation failed.'],
  ])('explains every supported operation failure category %s safely', (category, summary) => {
    const html = renderToStaticMarkup(<OperationProgress operations={[{
      operation_id: `error-${category}`,
      operation_type: 'PREPARE',
      entity_id: 'profile-fixture',
      state: 'FAILED',
      error_category: category,
      error: 'PRIVATE_SENTINEL',
    } as OperationProgressRecord]} />);
    expect(html).toContain(summary);
    expect(html).not.toContain(category);
    expect(html).not.toContain('PRIVATE_SENTINEL');
  });

  it.each(['COMPLETED', 'CANCELLED'])('keeps a stale failure category hidden on %s operations', state => {
    const html = renderToStaticMarkup(<OperationProgress operations={[{
      operation_id: `terminal-${state}`,
      operation_type: 'PREPARE',
      entity_id: 'profile-fixture',
      state,
      error_category: 'NETWORK_ERROR',
      error: 'PRIVATE_SENTINEL',
    } as OperationProgressRecord]} />);
    expect(html).not.toContain('The network connection failed.');
    expect(html).not.toContain('PRIVATE_SENTINEL');
  });
});
