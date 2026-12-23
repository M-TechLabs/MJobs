import type {InterviewTranscriptQuality, InterviewTranscriptSegment} from './interview-feedback';

export type LocalInterviewTranscriptEvidence = {
  quality: InterviewTranscriptQuality;
  webVtt: string;
};

const MAX_WEBVTT_CHARS = 100_000;
const MAX_CUES = 200;

function timestamp(value: string): number | null {
  const match = /^(?:(\d{2,}):)?(\d{2}):(\d{2})\.(\d{3})$/.exec(value);
  if (!match) return null;
  const hours = Number(match[1] ?? 0);
  const minutes = Number(match[2]);
  const seconds = Number(match[3]);
  if (minutes > 59 || seconds > 59) return null;
  return ((hours * 60 + minutes) * 60 + seconds) * 1000 + Number(match[4]);
}

/** Parse user-pasted WebVTT without interpreting markup or retaining the source text. */
export function parseLocalInterviewWebVtt(value: string): InterviewTranscriptSegment[] {
  if (typeof value !== 'string' || value.length > MAX_WEBVTT_CHARS) {
    throw new Error('The local WebVTT transcript is too large to evaluate.');
  }
  const normalized = value.replace(/^\uFEFF/, '').replace(/\r\n?/g, '\n');
  const blocks = normalized.split(/\n{2,}/).map(block => block.trim()).filter(Boolean);
  if (!blocks.length || !/^WEBVTT(?:[ \t].*)?$/.test(blocks[0].split('\n', 1)[0])) {
    throw new Error('Paste a valid WebVTT transcript beginning with WEBVTT.');
  }
  const segments: InterviewTranscriptSegment[] = [];
  for (const block of blocks.slice(1)) {
    const lines = block.split('\n');
    if (/^(NOTE|STYLE|REGION)(?:[ \t]|$)/.test(lines[0])) continue;
    const timingIndex = lines[0].includes('-->') ? 0 : 1;
    const timing = /^(\S+)\s+-->\s+(\S+)(?:\s+.*)?$/.exec(lines[timingIndex] ?? '');
    const startMs = timing ? timestamp(timing[1]) : null;
    const endMs = timing ? timestamp(timing[2]) : null;
    const text = lines.slice(timingIndex + 1).join('\n').trim();
    if (startMs === null || endMs === null || endMs <= startMs || !text) {
      throw new Error('Each WebVTT cue needs valid start and end times and transcript text.');
    }
    segments.push({id: `transcript-cue-${segments.length + 1}`, text, startMs, endMs});
    if (segments.length > MAX_CUES) throw new Error('The WebVTT transcript has too many cues to evaluate.');
  }
  if (!segments.length) throw new Error('The WebVTT transcript has no timed text cues.');
  return segments;
}
