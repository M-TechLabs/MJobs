import {describe, expect, it} from 'vitest';
import {evaluateInterviewFeedback, type InterviewFeedbackInput} from './interview-feedback';

const baseInput: InterviewFeedbackInput = {
  sessionId: 'session-1',
  sessionVersion: 'session-v2',
  transcriptQuality: 'HIGH',
  segments: [
    {id: 'segment-a', text: 'Um, I planned the release.', startMs: 0, endMs: 15_000},
    {id: 'segment-b', text: 'I led delivery and reached the target through leadership.', startMs: 15_000, endMs: 30_000},
  ],
};

describe('evaluateInterviewFeedback', () => {
  it('repeats pace and filler counts from complete high-quality timing', () => {
    const first = evaluateInterviewFeedback(baseInput);
    const second = evaluateInterviewFeedback(baseInput);
    expect(first).toEqual(second);
    expect(first.observations).toContainEqual(expect.objectContaining({
      kind: 'PACE', status: 'AVAILABLE', value: 28, unit: 'WORDS_PER_MINUTE',
      segmentIds: ['segment-a', 'segment-b'],
    }));
    expect(first.observations).toContainEqual(expect.objectContaining({
      kind: 'FILLER', status: 'AVAILABLE', value: 1, unit: 'COUNT', segmentIds: ['segment-a'],
    }));
  });

  it('counts exact filler tokens but not substrings in ordinary words', () => {
    const result = evaluateInterviewFeedback({
      ...baseInput,
      segments: [{id: 's', text: 'Um, the umbrella is over there; I am human.', startMs: 0, endMs: 10_000}],
    });
    expect(result.observations.find(row => row.kind === 'FILLER')).toMatchObject({value: 1, segmentIds: ['s']});
  });

  it('marks timing gaps, overlaps, and malformed segments unavailable', () => {
    const noTimes = evaluateInterviewFeedback({...baseInput, segments: [{id: 's', text: 'A clear answer.'}]});
    const overlap = evaluateInterviewFeedback({...baseInput, segments: [
      {id: 'a', text: 'One answer.', startMs: 0, endMs: 10_000},
      {id: 'b', text: 'Second answer.', startMs: 9_000, endMs: 20_000},
    ]});
    const malformed = evaluateInterviewFeedback({...baseInput, segments: [
      {id: 'bad', text: 'No timing', startMs: 1_000} as InterviewFeedbackInput['segments'][number],
    ]});
    for (const result of [noTimes, overlap, malformed]) {
      expect(result.observations.filter(row => row.kind === 'PACE' || row.kind === 'FILLER'))
        .toEqual(expect.arrayContaining([
          expect.objectContaining({kind: 'PACE', status: 'UNAVAILABLE'}),
          expect.objectContaining({kind: 'FILLER', status: 'UNAVAILABLE'}),
        ]));
    }
  });

  it('does not report pace or filler counts when transcript quality is uncertain', () => {
    const result = evaluateInterviewFeedback({...baseInput, transcriptQuality: 'UNCERTAIN'});
    expect(result.observations).toEqual(expect.arrayContaining([
      expect.objectContaining({kind: 'PACE', status: 'UNAVAILABLE'}),
      expect.objectContaining({kind: 'FILLER', status: 'UNAVAILABLE'}),
    ]));
  });

  it('returns rubric observations only for versioned, in-scope exact evidence', () => {
    const result = evaluateInterviewFeedback({
      ...baseInput,
      rubric: {
        id: 'answer-rubric', version: '3', sessionId: 'session-1', sessionVersion: 'session-v2',
        signals: [
          {criterionId: 'action', kind: 'STRUCTURE', evidenceTerms: ['led delivery'], evidenceSegmentIds: ['segment-b']},
          {criterionId: 'unmatched', kind: 'RELEVANCE', evidenceTerms: ['customer outcomes'], evidenceSegmentIds: ['segment-b']},
          {criterionId: 'substring', kind: 'RELEVANCE', evidenceTerms: ['lead'], evidenceSegmentIds: ['segment-b']},
        ],
      },
    });
    expect(result.observations).toContainEqual(expect.objectContaining({
      kind: 'RUBRIC_LEXICAL_EVIDENCE', status: 'OBSERVED', criterionId: 'action',
      rubricId: 'answer-rubric', rubricVersion: '3', segmentIds: ['segment-b'],
    }));
    expect(result.observations.filter(row => row.kind === 'RUBRIC_LEXICAL_EVIDENCE')).toHaveLength(1);
    expect(result.observations.some(row => row.criterionId === 'unmatched' || row.criterionId === 'substring')).toBe(false);
    expect(JSON.stringify(result)).not.toContain('I led delivery');
    expect(JSON.stringify(result)).not.toContain('Um, I planned');
  });

  it('rejects rubric evidence scoped to a different session ID or version', () => {
    const result = evaluateInterviewFeedback({...baseInput, rubric: {
      id: 'other-rubric', version: '1', sessionId: 'session-1', sessionVersion: 'session-v1',
      signals: [{criterionId: 'action', kind: 'STRUCTURE', evidenceTerms: ['led delivery'], evidenceSegmentIds: ['segment-b']}],
    }});
    const wrongId = evaluateInterviewFeedback({...baseInput, rubric: {
      id: 'other-rubric', version: '1', sessionId: 'session-2', sessionVersion: 'session-v2',
      signals: [{criterionId: 'action', kind: 'STRUCTURE', evidenceTerms: ['led delivery'], evidenceSegmentIds: ['segment-b']}],
    }});
    expect(result.observations.some(row => row.kind === 'RUBRIC_LEXICAL_EVIDENCE')).toBe(false);
    expect(wrongId.observations.some(row => row.kind === 'RUBRIC_LEXICAL_EVIDENCE')).toBe(false);
  });

  it('rejects evidence IDs that are absent, duplicated, or outside the supplied session segments', () => {
    const rubric = {
      id: 'answer-rubric', version: '3', sessionId: 'session-1', sessionVersion: 'session-v2',
      signals: [
        {criterionId: 'missing', kind: 'STRUCTURE' as const, evidenceTerms: ['led delivery'], evidenceSegmentIds: ['untrusted-segment']},
        {criterionId: 'duplicate', kind: 'RELEVANCE' as const, evidenceTerms: ['led delivery'], evidenceSegmentIds: ['segment-b', 'segment-b']},
      ],
    };
    const result = evaluateInterviewFeedback({...baseInput, rubric});
    expect(result.observations.some(row => row.kind === 'RUBRIC_LEXICAL_EVIDENCE')).toBe(false);
  });

  it('gates rubric lexical observations on high transcript quality', () => {
    const result = evaluateInterviewFeedback({...baseInput, transcriptQuality: 'LOW', rubric: {
      id: 'answer-rubric', version: '3', sessionId: 'session-1', sessionVersion: 'session-v2',
      signals: [{criterionId: 'action', kind: 'STRUCTURE', evidenceTerms: ['led delivery'], evidenceSegmentIds: ['segment-b']}],
    }});
    expect(result.observations.some(row => row.kind === 'RUBRIC_LEXICAL_EVIDENCE')).toBe(false);
    expect(result.observations).toEqual(expect.arrayContaining([
      expect.objectContaining({kind: 'PACE', status: 'UNAVAILABLE'}),
      expect.objectContaining({kind: 'FILLER', status: 'UNAVAILABLE'}),
    ]));
  });

  it('orders rubric evidence timings by segment time and omits overlapping timing evidence', () => {
    const rubric = (evidenceSegmentIds: string[]) => ({
      id: 'answer-rubric', version: '3', sessionId: 'session-1', sessionVersion: 'session-v2',
      signals: [{criterionId: 'action', kind: 'STRUCTURE' as const, evidenceTerms: ['led', 'results'], evidenceSegmentIds}],
    });
    const ordered = evaluateInterviewFeedback({
      ...baseInput,
      segments: [
        {id: 'later', text: 'I led delivery.', startMs: 15_000, endMs: 30_000},
        {id: 'earlier', text: 'I reported results.', startMs: 0, endMs: 15_000},
      ],
      rubric: rubric(['later', 'earlier']),
    });
    expect(ordered.observations.find(row => row.kind === 'RUBRIC_LEXICAL_EVIDENCE')?.timings).toEqual([
      {segmentId: 'earlier', startMs: 0, endMs: 15_000},
      {segmentId: 'later', startMs: 15_000, endMs: 30_000},
    ]);
    const overlapping = evaluateInterviewFeedback({
      ...baseInput,
      segments: [
        {id: 'a', text: 'I led delivery.', startMs: 0, endMs: 10_000},
        {id: 'b', text: 'I reported results.', startMs: 9_000, endMs: 20_000},
      ],
      rubric: rubric(['a', 'b']),
    });
    expect(overlapping.observations.find(row => row.kind === 'RUBRIC_LEXICAL_EVIDENCE')?.timings).toBeUndefined();
  });

  it('rejects oversized transcript, identifiers, rubric, evidence lists, and terms', () => {
    const oversizedText = evaluateInterviewFeedback({...baseInput, segments: [
      {id: 'segment', text: 'x'.repeat(12_001), startMs: 0, endMs: 10_000},
    ]});
    const oversizedTranscript = evaluateInterviewFeedback({...baseInput, segments: Array.from({length: 9}, (_, index) => ({
      id: `segment-${index}`, text: 'x'.repeat(12_000),
    }))});
    const oversizedId = evaluateInterviewFeedback({...baseInput, sessionId: 's'.repeat(129)});
    const oversizedSignals = evaluateInterviewFeedback({...baseInput, rubric: {
      id: 'r', version: '1', sessionId: 'session-1', sessionVersion: 'session-v2',
      signals: Array.from({length: 51}, (_, index) => ({
        criterionId: `criterion-${index}`, kind: 'STRUCTURE' as const,
        evidenceTerms: ['led'], evidenceSegmentIds: ['segment-b'],
      })),
    }});
    const oversizedTerms = evaluateInterviewFeedback({...baseInput, rubric: {
      id: 'r', version: '1', sessionId: 'session-1', sessionVersion: 'session-v2',
      signals: [{criterionId: 'c', kind: 'STRUCTURE', evidenceTerms: Array(21).fill('led'), evidenceSegmentIds: ['segment-b']}],
    }});
    expect(oversizedText.observations.some(row => row.status === 'UNAVAILABLE')).toBe(true);
    expect(oversizedTranscript.observations.some(row => row.status === 'UNAVAILABLE')).toBe(true);
    expect(oversizedId).toEqual({sessionId: '', sessionVersion: '', observations: []});
    expect(oversizedSignals.observations.some(row => row.kind === 'RUBRIC_LEXICAL_EVIDENCE')).toBe(false);
    expect(oversizedTerms.observations.some(row => row.kind === 'RUBRIC_LEXICAL_EVIDENCE')).toBe(false);
  });
});
