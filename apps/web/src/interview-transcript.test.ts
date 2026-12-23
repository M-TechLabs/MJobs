import {describe, expect, it} from 'vitest';
import {parseLocalInterviewWebVtt} from './interview-transcript';

describe('parseLocalInterviewWebVtt', () => {
  it('parses bounded timed cue text without changing its wording', () => {
    expect(parseLocalInterviewWebVtt('\uFEFFWEBVTT\r\n\r\nresponse-one\r\n00:00:01.250 --> 00:00:08.500\r\nUm, I led the change.'))
      .toEqual([{id: 'transcript-cue-1', text: 'Um, I led the change.', startMs: 1_250, endMs: 8_500}]);
  });

  it('rejects missing, invalid, empty, and oversized cue evidence', () => {
    for (const value of [
      'not WebVTT',
      'WEBVTT\n\n00:00:01.000 --> 00:00:01.000\nToo short.',
      'WEBVTT\n\n00:00:00.000 --> 00:00:02.000',
      `WEBVTT\n\n${'x'.repeat(100_001)}`,
    ]) expect(() => parseLocalInterviewWebVtt(value)).toThrow();
  });
});
