import {describe, expect, it} from 'vitest';
import {
  buildInterviewFeedbackInputForSession, evaluateSessionInterviewFeedback, LOCAL_INTERVIEW_RUBRIC_ID,
  LOCAL_INTERVIEW_RUBRIC_VERSION, sessionFeedbackSegments, sessionFeedbackVersion,
} from './interview-feedback-session';
import type {MockInterviewSession} from './mock-interview-history';

function session(overrides: Partial<MockInterviewSession> = {}): MockInterviewSession {
  return {
    id: 'session-1', profileId: 'profile', jobId: 'job', packId: 'pack-1', packVersion: 1,
    startedAt: '2026-12-18T12:00:00.000Z', stoppedAt: '2026-12-18T12:05:00.000Z', retentionDays: 90,
    questions: [
      {id: 'q1', prompt: 'Describe a migration challenge.'},
      {id: 'q2', prompt: 'How did you improve a process?'},
    ],
    responses: [
      {
        questionId: 'q1',
        text: 'I led the migration because the old service failed, and we reduced outages as a result.',
        updatedAt: '2026-12-18T12:02:00.000Z',
      },
      {
        questionId: 'q2',
        text: 'We improved the onboarding process for new engineers.',
        updatedAt: '2026-12-18T12:03:00.000Z',
      },
    ],
    ...overrides,
  };
}

describe('session interview feedback adapter', () => {
  it('binds the version and result to stable session content, not response order', () => {
    const original = session();
    const reversed = session({responses: [...original.responses].reverse()});
    expect(sessionFeedbackVersion(reversed)).toBe(sessionFeedbackVersion(original));
    expect(evaluateSessionInterviewFeedback(reversed)).toEqual(evaluateSessionInterviewFeedback(original));
    expect(evaluateSessionInterviewFeedback(original)).toEqual(evaluateSessionInterviewFeedback(original));
    expect(sessionFeedbackVersion(session({
      responses: [{...original.responses[0], text: `${original.responses[0].text} Updated.`}, original.responses[1]],
    }))).not.toBe(sessionFeedbackVersion(original));
    expect(sessionFeedbackVersion(session({stoppedAt: null}))).not.toBe(sessionFeedbackVersion(original));
  });

  it('links exact response segments to the versioned local rubric without timings or raw text in results', () => {
    const current = session();
    const input = buildInterviewFeedbackInputForSession(current);
    expect(input.sessionId).toBe('session-1');
    expect(input.sessionVersion).toBe(sessionFeedbackVersion(current));
    expect(input.transcriptQuality).toBe('HIGH');
    expect(input.segments).toEqual([
      {id: 'response:q1', text: current.responses[0].text},
      {id: 'response:q2', text: current.responses[1].text},
    ]);
    expect(input.segments.every(segment => segment.startMs === undefined && segment.endMs === undefined)).toBe(true);
    expect(input.rubric).toMatchObject({
      id: LOCAL_INTERVIEW_RUBRIC_ID, version: LOCAL_INTERVIEW_RUBRIC_VERSION,
      sessionId: 'session-1', sessionVersion: input.sessionVersion,
    });
    expect(input.rubric?.signals).toEqual(expect.arrayContaining([
      expect.objectContaining({criterionId: 'structure:answer-1', kind: 'STRUCTURE', evidenceSegmentIds: ['response:q1']}),
      expect.objectContaining({criterionId: 'relevance:answer-1', kind: 'RELEVANCE', evidenceSegmentIds: ['response:q1']}),
      expect.objectContaining({criterionId: 'relevance:answer-2', kind: 'RELEVANCE', evidenceSegmentIds: ['response:q2']}),
    ]));
    expect(sessionFeedbackSegments(current)).toEqual([
      {id: 'response:q1', questionId: 'q1', prompt: 'Describe a migration challenge.'},
      {id: 'response:q2', questionId: 'q2', prompt: 'How did you improve a process?'},
    ]);
  });

  it('reports conservative rubric lexical evidence and unavailable delivery metrics without timings', () => {
    const result = evaluateSessionInterviewFeedback(session());
    expect(result.observations).toEqual(expect.arrayContaining([
      expect.objectContaining({
        kind: 'PACE', status: 'UNAVAILABLE', sessionId: 'session-1',
        uncertainty: 'Complete, non-overlapping segment timing is unavailable.',
      }),
      expect.objectContaining({
        kind: 'FILLER', status: 'UNAVAILABLE', sessionId: 'session-1',
        uncertainty: 'Complete, non-overlapping segment timing is unavailable.',
      }),
      expect.objectContaining({
        kind: 'RUBRIC_LEXICAL_EVIDENCE', status: 'OBSERVED', criterionId: 'structure:answer-1',
        rubricId: LOCAL_INTERVIEW_RUBRIC_ID, rubricVersion: LOCAL_INTERVIEW_RUBRIC_VERSION,
        segmentIds: ['response:q1'],
      }),
      expect.objectContaining({
        kind: 'RUBRIC_LEXICAL_EVIDENCE', status: 'OBSERVED', criterionId: 'relevance:answer-1',
        segmentIds: ['response:q1'],
      }),
    ]));
    expect(result.observations.some(row => row.kind === 'PACE' && row.status === 'AVAILABLE')).toBe(false);
    expect(result.observations.some(row => row.kind === 'FILLER' && row.status === 'AVAILABLE')).toBe(false);
    const serialized = JSON.stringify(result);
    expect(serialized).not.toContain('I led the migration');
    expect(serialized).not.toContain('onboarding process');
  });

  it('uses exact local WebVTT response cues for timed pace and filler evidence', () => {
    const current = session();
    current.responses[0] = {...current.responses[0], text: `Um, ${current.responses[0].text}`};
    const first = current.responses[0].text;
    const second = current.responses[1].text;
    const result = evaluateSessionInterviewFeedback(current, {
      quality: 'HIGH',
      webVtt: `WEBVTT\n\n00:00:00.000 --> 00:00:12.000\n${first}\n\n00:00:12.000 --> 00:00:24.000\n${second}`,
    });
    expect(result.observations).toContainEqual(expect.objectContaining({
      kind: 'PACE', status: 'AVAILABLE', unit: 'WORDS_PER_MINUTE', value: 63,
      segmentIds: ['response:q1', 'response:q2'],
      timings: [
        {segmentId: 'response:q1', startMs: 0, endMs: 12_000},
        {segmentId: 'response:q2', startMs: 12_000, endMs: 24_000},
      ],
    }));
    expect(result.observations).toContainEqual(expect.objectContaining({
      kind: 'FILLER', status: 'AVAILABLE', value: 1, segmentIds: ['response:q1'],
    }));
    expect(result.observations.some(row => row.kind === 'RUBRIC_LEXICAL_EVIDENCE' && row.segmentIds.includes('response:q1'))).toBe(true);
    expect(JSON.stringify(result)).not.toContain(first);
  });

  it('keeps content feedback while low-quality transcript evidence gates delivery metrics', () => {
    const current = session();
    const result = evaluateSessionInterviewFeedback(current, {
      quality: 'LOW',
      webVtt: `WEBVTT\n\n00:00:00.000 --> 00:00:12.000\n${current.responses[0].text}`,
    });
    expect(result.observations).toEqual(expect.arrayContaining([
      expect.objectContaining({kind: 'PACE', status: 'UNAVAILABLE', uncertainty: 'Transcript quality is not marked high.'}),
      expect.objectContaining({kind: 'FILLER', status: 'UNAVAILABLE', uncertainty: 'Transcript quality is not marked high.'}),
      expect.objectContaining({kind: 'RUBRIC_LEXICAL_EVIDENCE', status: 'OBSERVED', criterionId: 'structure:answer-1'}),
    ]));
  });

  it('rejects high-quality transcript evidence that does not exactly bind to every saved response', () => {
    const current = session();
    expect(() => evaluateSessionInterviewFeedback(current, {
      quality: 'HIGH', webVtt: `WEBVTT\n\n00:00:00.000 --> 00:00:12.000\nA partial answer.\n\n00:00:12.000 --> 00:00:24.000\n${current.responses[1].text}`,
    })).toThrow(/cue text must exactly match each saved response/);
  });

  it('keeps delivery feedback unavailable when no responses were saved', () => {
    const empty = session({responses: []});
    expect(sessionFeedbackSegments(empty)).toEqual([]);
    const input = buildInterviewFeedbackInputForSession(empty);
    expect(input.transcriptQuality).toBe('UNCERTAIN');
    expect(input.rubric?.signals).toEqual([]);
    const result = evaluateSessionInterviewFeedback(empty);
    expect(result.observations).toEqual(expect.arrayContaining([
      expect.objectContaining({kind: 'PACE', status: 'UNAVAILABLE'}),
      expect.objectContaining({kind: 'FILLER', status: 'UNAVAILABLE'}),
    ]));
  });

  it('uses a bounded stable segment identifier when a saved question identifier is oversized', () => {
    const longId = `question-${'x'.repeat(160)}`;
    const current = session({
      questions: [{id: longId, prompt: 'Describe a challenge.'}],
      responses: [{questionId: longId, text: 'I led the fix.', updatedAt: '2026-12-18T12:02:00.000Z'}],
    });
    const input = buildInterviewFeedbackInputForSession(current);
    const segmentId = input.segments[0].id;
    expect(segmentId.length).toBeLessThanOrEqual(128);
    expect(segmentId).toMatch(/^response:q1-[0-9a-f]+$/);
    const result = evaluateSessionInterviewFeedback(current);
    expect(result.observations).toContainEqual(expect.objectContaining({
      kind: 'RUBRIC_LEXICAL_EVIDENCE', criterionId: 'structure:answer-1', segmentIds: [segmentId],
    }));
  });

  it('avoids segment identifier collisions between direct and bounded question identifiers', () => {
    const longId = `question-${'y'.repeat(160)}`;
    const longSession = session({
      questions: [{id: longId, prompt: 'Describe a challenge.'}],
      responses: [{questionId: longId, text: 'I led the fix.', updatedAt: '2026-12-18T12:02:00.000Z'}],
    });
    const bounded = buildInterviewFeedbackInputForSession(longSession).segments[0].id;
    const collisionQuestionId = bounded.replace(/^response:/, '');
    const collision = session({
      questions: [
        {id: longId, prompt: 'Describe a challenge.'},
        {id: collisionQuestionId, prompt: 'Describe another challenge.'},
      ],
      responses: [
        {questionId: longId, text: 'I led the fix.', updatedAt: '2026-12-18T12:02:00.000Z'},
        {questionId: collisionQuestionId, text: 'I led the second fix.', updatedAt: '2026-12-18T12:03:00.000Z'},
      ],
    });
    const segments = sessionFeedbackSegments(collision);
    expect(segments).toHaveLength(2);
    expect(new Set(segments.map(segment => segment.id)).size).toBe(2);
    expect(segments[0].id).toBe(bounded);
    expect(segments[1].id).not.toBe(bounded);
    expect(segments[1].id).toMatch(/^response:q2-[0-9a-f]+$/);
    const result = evaluateSessionInterviewFeedback(collision);
    expect(result.observations.filter(row => row.kind === 'RUBRIC_LEXICAL_EVIDENCE')).toEqual(expect.arrayContaining([
      expect.objectContaining({criterionId: 'structure:answer-1', segmentIds: [segments[0].id]}),
      expect.objectContaining({criterionId: 'structure:answer-2', segmentIds: [segments[1].id]}),
    ]));
  });

  it('keeps the generated rubric within the evaluator signal bound for many answered questions', () => {
    const questions = Array.from({length: 50}, (_, index) => ({id: `q${index + 1}`, prompt: 'Describe a challenge.'}));
    const responses = questions.map((question, index) => ({
      questionId: question.id, text: `I led answer ${index + 1}.`, updatedAt: '2026-12-18T12:02:00.000Z',
    }));
    const current = session({questions, responses});
    const input = buildInterviewFeedbackInputForSession(current);
    expect(input.rubric?.signals).toHaveLength(50);
    const result = evaluateSessionInterviewFeedback(current);
    expect(result.observations.some(row => row.kind === 'RUBRIC_LEXICAL_EVIDENCE')).toBe(true);
  });
});
