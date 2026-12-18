/**
 * Deterministic, in-memory observations for a single explicitly scoped practice
 * session. This module deliberately does not capture, persist, or transmit media.
 */

export type InterviewTranscriptQuality = 'HIGH' | 'UNCERTAIN' | 'LOW';

export type InterviewTranscriptSegment = {
  id: string;
  text: string;
  startMs?: number;
  endMs?: number;
};

export type InterviewFeedbackRubricSignal = {
  criterionId: string;
  kind: 'STRUCTURE' | 'RELEVANCE';
  /** Short rubric terms used only for exact whole-word evidence matching. */
  evidenceTerms: string[];
  /** Exact transcript segment IDs selected as this signal's evidence scope. */
  evidenceSegmentIds: string[];
};

export type InterviewFeedbackRubric = {
  id: string;
  version: string;
  sessionId: string;
  sessionVersion: string;
  signals: InterviewFeedbackRubricSignal[];
};

export type InterviewFeedbackInput = {
  sessionId: string;
  sessionVersion: string;
  transcriptQuality: InterviewTranscriptQuality;
  segments: InterviewTranscriptSegment[];
  rubric?: InterviewFeedbackRubric;
};

export type InterviewFeedbackObservation = {
  kind: 'PACE' | 'FILLER' | 'RUBRIC_LEXICAL_EVIDENCE';
  status: 'AVAILABLE' | 'UNAVAILABLE' | 'OBSERVED';
  sessionId: string;
  sessionVersion: string;
  rubricId?: string;
  rubricVersion?: string;
  criterionId?: string;
  value?: number;
  unit?: 'WORDS_PER_MINUTE' | 'COUNT';
  segmentIds: string[];
  timings?: Array<{segmentId: string; startMs: number; endMs: number}>;
  uncertainty?: string;
};

export type InterviewFeedbackResult = {
  sessionId: string;
  sessionVersion: string;
  observations: InterviewFeedbackObservation[];
};

const FILLER_WORDS = new Set(['um', 'uh', 'erm', 'hmm']);
const WORD_PATTERN = /[\p{L}\p{N}]+(?:['’][\p{L}\p{N}]+)*/gu;
const MIN_PACE_DURATION_MS = 5_000;
const MAX_PACE_DURATION_MS = 30 * 60 * 1000;
const MAX_SEGMENTS = 2_000;
const MAX_ID_LENGTH = 128;
const MAX_TEXT_LENGTH = 12_000;
const MAX_TOTAL_TEXT_LENGTH = 100_000;
const MAX_RUBRIC_SIGNALS = 50;
const MAX_EVIDENCE_TERMS = 20;
const MAX_TERM_LENGTH = 100;
const MAX_EVIDENCE_SEGMENTS = 50;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function words(text: string): string[] {
  return text.match(WORD_PATTERN) ?? [];
}

function validIdentifier(value: unknown): value is string {
  return typeof value === 'string' && value.trim() !== '' && value.length <= MAX_ID_LENGTH;
}

function emptyResult(sessionId: string, sessionVersion: string): InterviewFeedbackResult {
  return {sessionId, sessionVersion, observations: []};
}

function unavailable(
  kind: 'PACE' | 'FILLER',
  input: InterviewFeedbackInput,
  uncertainty: string,
): InterviewFeedbackObservation {
  return {
    kind,
    status: 'UNAVAILABLE',
    sessionId: input.sessionId,
    sessionVersion: input.sessionVersion,
    segmentIds: [],
    uncertainty,
  };
}

function validSegments(segments: unknown): InterviewTranscriptSegment[] | null {
  if (!Array.isArray(segments) || segments.length === 0 || segments.length > MAX_SEGMENTS) return null;
  const ids = new Set<string>();
  const result: InterviewTranscriptSegment[] = [];
  let totalTextLength = 0;
  for (const value of segments) {
    if (!isRecord(value) || !validIdentifier(value.id) || ids.has(value.id)
        || typeof value.text !== 'string' || value.text.length > MAX_TEXT_LENGTH) return null;
    totalTextLength += value.text.length;
    if (totalTextLength > MAX_TOTAL_TEXT_LENGTH) return null;
    ids.add(value.id);
    const {startMs, endMs} = value;
    if ((startMs !== undefined && (typeof startMs !== 'number' || !Number.isFinite(startMs)))
        || (endMs !== undefined && (typeof endMs !== 'number' || !Number.isFinite(endMs)))) return null;
    if ((startMs === undefined) !== (endMs === undefined)) return null;
    if (startMs !== undefined && endMs !== undefined && (startMs < 0 || endMs <= startMs)) return null;
    result.push({id: value.id, text: value.text, startMs: startMs as number | undefined, endMs: endMs as number | undefined});
  }
  return result;
}

function timingEvidence(segments: InterviewTranscriptSegment[]): InterviewFeedbackObservation['timings'] | null {
  if (segments.some(segment => segment.startMs === undefined || segment.endMs === undefined)) return null;
  const sorted = [...segments].sort((a, b) => (a.startMs as number) - (b.startMs as number));
  for (let index = 1; index < sorted.length; index += 1) {
    if ((sorted[index].startMs as number) < (sorted[index - 1].endMs as number)) return null;
  }
  return sorted.map(segment => ({segmentId: segment.id, startMs: segment.startMs as number, endMs: segment.endMs as number}));
}

function exactTermPresent(text: string, term: string): boolean {
  const normalizedTerm = term.trim().toLowerCase();
  if (!normalizedTerm) return false;
  const escaped = normalizedTerm.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  return new RegExp(`(?:^|[^\\p{L}\\p{N}])${escaped}(?=$|[^\\p{L}\\p{N}])`, 'iu').test(text);
}

function rubricObservations(input: InterviewFeedbackInput, segments: InterviewTranscriptSegment[]): InterviewFeedbackObservation[] {
  const rubric = input.rubric;
  if (!isRecord(rubric) || rubric.sessionId !== input.sessionId || rubric.sessionVersion !== input.sessionVersion
      || !validIdentifier(rubric.id) || !validIdentifier(rubric.version)
      || !Array.isArray(rubric.signals) || rubric.signals.length > MAX_RUBRIC_SIGNALS) return [];
  const segmentsById = new Map(segments.map(segment => [segment.id, segment]));
  const seen = new Set<string>();
  const observations: InterviewFeedbackObservation[] = [];
  for (const signal of rubric.signals) {
    if (!isRecord(signal) || !validIdentifier(signal.criterionId)
        || seen.has(signal.criterionId) || (signal.kind !== 'STRUCTURE' && signal.kind !== 'RELEVANCE')
        || !Array.isArray(signal.evidenceTerms) || signal.evidenceTerms.length === 0
        || signal.evidenceTerms.length > MAX_EVIDENCE_TERMS
        || !signal.evidenceTerms.every(term => typeof term === 'string' && term.trim() !== '' && term.length <= MAX_TERM_LENGTH)
        || !Array.isArray(signal.evidenceSegmentIds) || signal.evidenceSegmentIds.length === 0
        || signal.evidenceSegmentIds.length > MAX_EVIDENCE_SEGMENTS
        || !signal.evidenceSegmentIds.every(validIdentifier)
        || new Set(signal.evidenceSegmentIds).size !== signal.evidenceSegmentIds.length
        || !signal.evidenceSegmentIds.every(id => segmentsById.has(id))) continue;
    seen.add(signal.criterionId);
    const matched = signal.evidenceSegmentIds
      .map(id => segmentsById.get(id) as InterviewTranscriptSegment)
      .filter(segment => signal.evidenceTerms.some(term => exactTermPresent(segment.text, term as string)));
    if (matched.length === 0) continue;
    observations.push({
      kind: 'RUBRIC_LEXICAL_EVIDENCE',
      status: 'OBSERVED',
      sessionId: input.sessionId,
      sessionVersion: input.sessionVersion,
      rubricId: rubric.id,
      rubricVersion: rubric.version,
      criterionId: signal.criterionId,
      segmentIds: matched.map(segment => segment.id),
      timings: matched.every(segment => segment.startMs !== undefined && segment.endMs !== undefined)
        ? matched.map(segment => ({segmentId: segment.id, startMs: segment.startMs as number, endMs: segment.endMs as number}))
        : undefined,
    });
  }
  return observations;
}

/** Evaluate only supplied local transcript text and rubric metadata for one session. */
export function evaluateInterviewFeedback(input: InterviewFeedbackInput): InterviewFeedbackResult {
  if (!isRecord(input) || !validIdentifier(input.sessionId) || !validIdentifier(input.sessionVersion)) {
    return emptyResult('', '');
  }
  const result = emptyResult(input.sessionId, input.sessionVersion);
  const segments = validSegments(input.segments);
  if (!segments) {
    result.observations.push(unavailable('PACE', input, 'Transcript segments are missing or malformed.'));
    result.observations.push(unavailable('FILLER', input, 'Transcript segments are missing or malformed.'));
    return result;
  }

  if (input.transcriptQuality !== 'HIGH') {
    result.observations.push(unavailable('PACE', input, 'Transcript quality is not marked high.'));
    result.observations.push(unavailable('FILLER', input, 'Transcript quality is not marked high.'));
    return result;
  }

  result.observations.push(...rubricObservations(input, segments));

  const timings = timingEvidence(segments);
  if (!timings) {
    result.observations.push(unavailable('PACE', input, 'Complete, non-overlapping segment timing is unavailable.'));
    result.observations.push(unavailable('FILLER', input, 'Complete, non-overlapping segment timing is unavailable.'));
    return result;
  }
  const durationMs = Math.max(...timings.map(timing => timing.endMs)) - Math.min(...timings.map(timing => timing.startMs));
  if (durationMs < MIN_PACE_DURATION_MS || durationMs > MAX_PACE_DURATION_MS) {
    const reason = 'Session timing is outside the supported pace window.';
    result.observations.push(unavailable('PACE', input, reason));
    result.observations.push(unavailable('FILLER', input, reason));
    return result;
  }

  const allWords = segments.flatMap(segment => words(segment.text));
  if (allWords.length === 0) {
    const reason = 'Transcript contains no words to measure.';
    result.observations.push(unavailable('PACE', input, reason));
    result.observations.push(unavailable('FILLER', input, reason));
    return result;
  }
  const fillerMatches = segments.map(segment => ({
    segment,
    count: words(segment.text).filter(word => FILLER_WORDS.has(word.toLocaleLowerCase())).length,
  })).filter(row => row.count > 0);
  result.observations.push({
    kind: 'PACE', status: 'AVAILABLE', sessionId: input.sessionId, sessionVersion: input.sessionVersion,
    value: Math.round(allWords.length * 60_000 / durationMs), unit: 'WORDS_PER_MINUTE',
    segmentIds: timings.map(timing => timing.segmentId), timings,
  });
  result.observations.push({
    kind: 'FILLER', status: 'AVAILABLE', sessionId: input.sessionId, sessionVersion: input.sessionVersion,
    value: fillerMatches.reduce((sum, row) => sum + row.count, 0), unit: 'COUNT',
    segmentIds: fillerMatches.map(row => row.segment.id),
    timings: fillerMatches.every(row => row.segment.startMs !== undefined && row.segment.endMs !== undefined)
      ? fillerMatches.map(row => ({segmentId: row.segment.id, startMs: row.segment.startMs as number, endMs: row.segment.endMs as number}))
      : undefined,
  });
  return result;
}
