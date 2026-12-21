import {
  evaluateInterviewFeedback,
  type InterviewFeedbackInput,
  type InterviewFeedbackResult,
  type InterviewFeedbackRubric,
  type InterviewFeedbackRubricSignal,
  type InterviewTranscriptSegment,
} from './interview-feedback';
import type {MockInterviewSession} from './mock-interview-history';
import {parseLocalInterviewWebVtt, type LocalInterviewTranscriptEvidence} from './interview-transcript';

/** Fixed local rubric identity recorded with every feedback observation. */
export const LOCAL_INTERVIEW_RUBRIC_ID = 'mj-local-practice';
export const LOCAL_INTERVIEW_RUBRIC_VERSION = '1';

const MAX_SEGMENT_ID_LENGTH = 128;
const MAX_RELEVANCE_TERMS = 8;
const MAX_TERM_LENGTH = 100;
const MAX_LOCAL_RUBRIC_SIGNALS = 50;
// Whole-word action/result cues for a conservative, versioned local structure rubric.
// These are lexical evidence only and never a score or judgment.
const STRUCTURE_TERMS = [
  'because', 'therefore', 'first', 'then', 'finally', 'result', 'outcome', 'impact',
  'led', 'built', 'created', 'designed', 'implemented', 'delivered', 'solved', 'improved',
  'reduced', 'increased', 'coordinated', 'managed',
] as const;
const RELEVANCE_STOP_WORDS = new Set([
  'about', 'after', 'all', 'also', 'and', 'any', 'are', 'been', 'before', 'between', 'both',
  'but', 'can', 'could', 'describe', 'did', 'does', 'example', 'explain', 'from', 'give', 'have',
  'here', 'how', 'into', 'like', 'make', 'many', 'most', 'much', 'once', 'only', 'over', 'same',
  'should', 'some', 'such', 'tell', 'than', 'that', 'their', 'them', 'then', 'there', 'they',
  'this', 'through', 'time', 'under', 'using', 'what', 'when', 'where', 'which', 'while', 'will',
  'with', 'would', 'your',
]);

function stableHash(value: string): string {
  // Deterministic local content fingerprint (not a cryptographic hash).
  let first = 0x811c9dc5;
  let second = 0x9e3779b9;
  for (let index = 0; index < value.length; index += 1) {
    const code = value.charCodeAt(index);
    first = Math.imul(first ^ code, 0x01000193) >>> 0;
    second = Math.imul(second ^ code, 0x85ebca6b) >>> 0;
  }
  first = Math.imul(first ^ (first >>> 16), 0x7feb352d) >>> 0;
  second = Math.imul(second ^ (second >>> 15), 0x846ca68b) >>> 0;
  return `${first.toString(16).padStart(8, '0')}${second.toString(16).padStart(8, '0')}`;
}

function canonicalSession(session: MockInterviewSession): string {
  return JSON.stringify([
    session.id, session.profileId, session.jobId, session.packId, session.packVersion,
    session.startedAt, session.stoppedAt, session.retentionDays,
    session.questions.map(question => [question.id, question.prompt]),
    [...session.responses]
      .sort((left, right) => left.questionId < right.questionId ? -1 : left.questionId > right.questionId ? 1 : 0)
      .map(response => [response.questionId, response.updatedAt, response.text]),
  ]);
}

/**
 * Content-bound version for one saved session. Any response edit, stop, or
 * question change invalidates previously computed feedback for that session.
 */
export function sessionFeedbackVersion(session: MockInterviewSession): string {
  return `sv1-${stableHash(canonicalSession(session))}`;
}

function segmentIdForQuestion(questionId: string, questionIndex: number, used: ReadonlySet<string>): string {
  const direct = `response:${questionId}`;
  if (direct.length <= MAX_SEGMENT_ID_LENGTH && !used.has(direct)) return direct;
  const base = `response:q${questionIndex + 1}-${stableHash(questionId)}`;
  let candidate = base;
  let suffix = 1;
  while (used.has(candidate)) {
    candidate = `${base}-${suffix}`;
    suffix += 1;
  }
  return candidate;
}

export type SessionFeedbackSegment = {id: string; questionId: string; prompt: string};

/** Stable evidence-segment links for each saved text response, without its text. */
export function sessionFeedbackSegments(session: MockInterviewSession): SessionFeedbackSegment[] {
  const result: SessionFeedbackSegment[] = [];
  const used = new Set<string>();
  session.questions.forEach((question, questionIndex) => {
    const response = session.responses.find(row => row.questionId === question.id);
    if (!response?.text.length) return;
    const id = segmentIdForQuestion(question.id, questionIndex, used);
    used.add(id);
    result.push({id, questionId: question.id, prompt: question.prompt});
  });
  return result;
}

function questionRelevanceTerms(prompt: string): string[] {
  const tokens = prompt.toLowerCase().match(/[\p{L}\p{N}]+(?:['’][\p{L}\p{N}]+)*/gu) ?? [];
  const terms: string[] = [];
  for (const token of tokens) {
    if (token.length < 4 || token.length > MAX_TERM_LENGTH || RELEVANCE_STOP_WORDS.has(token)) continue;
    if (!terms.includes(token)) terms.push(token);
    if (terms.length >= MAX_RELEVANCE_TERMS) break;
  }
  return terms;
}

function buildLocalRubric(
  session: MockInterviewSession, sessionVersion: string, segments: readonly SessionFeedbackSegment[],
): InterviewFeedbackRubric {
  const signals: InterviewFeedbackRubricSignal[] = [];
  segments.forEach((segment, index) => {
    if (signals.length >= MAX_LOCAL_RUBRIC_SIGNALS) return;
    signals.push({
      criterionId: `structure:answer-${index + 1}`,
      kind: 'STRUCTURE',
      evidenceTerms: [...STRUCTURE_TERMS],
      evidenceSegmentIds: [segment.id],
    });
    const terms = questionRelevanceTerms(segment.prompt);
    if (terms.length && signals.length < MAX_LOCAL_RUBRIC_SIGNALS) {
      signals.push({
        criterionId: `relevance:answer-${index + 1}`,
        kind: 'RELEVANCE',
        evidenceTerms: terms,
        evidenceSegmentIds: [segment.id],
      });
    }
  });
  return {
    id: LOCAL_INTERVIEW_RUBRIC_ID,
    version: LOCAL_INTERVIEW_RUBRIC_VERSION,
    sessionId: session.id,
    sessionVersion,
    signals,
  };
}

/**
 * Build the evaluator input for stored typed responses. Saved responses carry no
 * reliable segment timing, so pace and filler measurements stay honestly
 * unavailable until timed transcript evidence exists.
 */
export function buildInterviewFeedbackInputForSession(session: MockInterviewSession): InterviewFeedbackInput {
  const sessionVersion = sessionFeedbackVersion(session);
  const linked = sessionFeedbackSegments(session);
  const responses = new Map(session.responses.map(response => [response.questionId, response.text]));
  const segments: InterviewTranscriptSegment[] = linked.map(segment => ({
    id: segment.id,
    text: responses.get(segment.questionId) ?? '',
  }));
  return {
    sessionId: session.id,
    sessionVersion,
    // Typed answers are exact user-authored text rather than an audio transcript;
    // delivery timing is still absent, which keeps PACE and FILLER unavailable.
    transcriptQuality: segments.length ? 'HIGH' : 'UNCERTAIN',
    segments,
    rubric: buildLocalRubric(session, sessionVersion, linked),
  };
}

export function evaluateSessionInterviewFeedback(
  session: MockInterviewSession, evidence?: LocalInterviewTranscriptEvidence,
): InterviewFeedbackResult {
  const input = buildInterviewFeedbackInputForSession(session);
  if (!evidence) return evaluateInterviewFeedback(input);

  const transcriptSegments = parseLocalInterviewWebVtt(evidence.webVtt);
  if (evidence.quality === 'HIGH') {
    if (transcriptSegments.length !== input.segments.length) {
      throw new Error('High-quality WebVTT must contain exactly one cue for each saved response.');
    }
    if (new Set(input.segments.map(segment => segment.text)).size !== input.segments.length
        || new Set(transcriptSegments.map(segment => segment.text)).size !== transcriptSegments.length) {
      throw new Error('High-quality WebVTT cannot bind repeated response text to distinct saved responses.');
    }
    const remaining = [...transcriptSegments];
    const timedSegments = input.segments.map(segment => {
      const index = remaining.findIndex(cue => cue.text === segment.text);
      if (index < 0) throw new Error('High-quality WebVTT cue text must exactly match each saved response once.');
      return {...segment, startMs: remaining[index].startMs, endMs: remaining[index].endMs};
    });
    return evaluateInterviewFeedback({...input, segments: timedSegments});
  }

  const delivery = evaluateInterviewFeedback({
    sessionId: input.sessionId,
    sessionVersion: input.sessionVersion,
    transcriptQuality: evidence.quality,
    segments: transcriptSegments,
  });
  return {
    sessionId: input.sessionId,
    sessionVersion: input.sessionVersion,
    observations: [
      ...evaluateInterviewFeedback(input).observations.filter(row => row.kind === 'RUBRIC_LEXICAL_EVIDENCE'),
      ...delivery.observations.filter(row => row.kind === 'PACE' || row.kind === 'FILLER'),
    ],
  };
}
