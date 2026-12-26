import { describe, expect, it } from 'vitest';
import { manualCaptureSourceDetailsError } from './jobs-manual-capture-validation';

describe('manual capture source-details validation', () => {
  it('accepts a JSON object including an empty default', () => {
    expect(manualCaptureSourceDetailsError('{}')).toBeNull();
    expect(manualCaptureSourceDetailsError('{"original_level":"unspecified","custom":true}')).toBeNull();
  });

  it('names malformed JSON without exposing the parser message', () => {
    expect(manualCaptureSourceDetailsError('{')).toBe('Other source fields must be valid JSON.');
  });

  it('requires an object rather than null or an array', () => {
    expect(manualCaptureSourceDetailsError('null')).toBe('Other source fields must be a JSON object.');
    expect(manualCaptureSourceDetailsError('[]')).toBe('Other source fields must be a JSON object.');
    expect(manualCaptureSourceDetailsError('"text"')).toBe('Other source fields must be a JSON object.');
  });
});
