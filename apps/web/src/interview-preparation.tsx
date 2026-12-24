import { withRequestDeadline } from './api';
import {
  deleteInterviewFeedbackEntry, reconcileInterviewFeedbackHistory, saveInterviewFeedbackEntry,
  type InterviewFeedbackHistoryEntry,
} from './interview-feedback-history';
import {
  evaluateSessionInterviewFeedback, LOCAL_INTERVIEW_RUBRIC_ID, LOCAL_INTERVIEW_RUBRIC_VERSION,
  sessionFeedbackSegments, sessionFeedbackVersion,
} from './interview-feedback-session';
import type {InterviewTranscriptQuality} from './interview-feedback';
import type {LocalInterviewTranscriptEvidence} from './interview-transcript';
import {
  deleteMockInterviewSession, findMockInterviewSession, loadMockInterviewSessions, mockInterviewExportFilename,
  mockInterviewStorageKey, MockInterviewSessionClosed, saveMockInterviewSession, updateMockInterviewSession, withResponseChanges,
  type InterviewResponse, type MockInterviewSession, type SessionStorage,
} from './mock-interview-history';
import {
  MAX_PRIVATE_AUDIO_BYTES, PrivateAudioSuperseded, privateAudioStore, retentionExpiry, type PrivateAudioMeta, type PrivateAudioRecord,
  type PrivateAudioScope, type PrivateAudioStore,
} from './private-audio-store';
import React, {useEffect, useLayoutEffect, useRef, useState} from 'react';
import './interview-feedback.css';

export type InterviewPrepSource = string;

export type InterviewPrepQuestion = {
  id: string;
  prompt: string;
  source_refs: InterviewPrepSource[];
};

export type InterviewPrepTalkingPoint = {
  text: string;
  source_refs: InterviewPrepSource[];
};

export type InterviewPrepStarPrompt = {
  question: string;
  situation_prompt: string;
  task_prompt: string;
  action_prompt: string;
  result_prompt: string;
  source_refs: InterviewPrepSource[];
};

export type InterviewPrepPack = {
  schema_version: 1;
  pack_id: string;
  pack_version: number;
  profile_id: string;
  profile_version: string;
  job_id: string;
  job_fingerprint: string;
  created_at: string;
  questions: InterviewPrepQuestion[];
  talking_points: InterviewPrepTalkingPoint[];
  star_prompts: InterviewPrepStarPrompt[];
  missing_evidence: Array<{topic: string; reason: string}>;
  selected_story_revision_ids: string[];
  export_text: string;
};

/** Story revisions the caller has already verified for this profile and job use. */
export type InterviewPrepStoryOption = {
  revision_id: string;
  title: string;
  revision: number;
  source_refs: InterviewPrepSource[];
};

export type InterviewPreparationProps = {
  profileId: string;
  jobId: string;
  jobTitle?: string;
  companyName?: string;
  availableStories?: readonly InterviewPrepStoryOption[];
  /** Optional preloaded values for a containing view or deterministic rendering. */
  packs?: readonly InterviewPrepPack[];
  fetcher?: typeof fetch;
  /** Local-only storage override for deterministic tests; never sends session text to the server. */
  sessionStorage?: SessionStorage;
  /** Durable private audio store override for deterministic tests; defaults to browser-local IndexedDB. */
  privateAudio?: PrivateAudioStore;
};

type PackCollection = {schema_version: 1; profile_id: string; job_id: string; packs: InterviewPrepPack[]};
type JsonFetcher = (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>;
type RecordingRequest = {sessionId: string; profileId: string; jobId: string; generation: number};
/** `consentGeneration` is the audio consent generation of a durable session's clip; deleting its audio moves past it. */
type OwnedAudioClip = RecordingRequest & {blob: Blob; consentGeneration?: number};
type ActiveAudioRecording = {
  request: RecordingRequest; recorder: MediaRecorder; stream: MediaStream; chunks: Blob[]; interrupted: boolean;
  /** Set only for sessions that explicitly opted in to durable local audio when recording started. */
  durable: {retentionDays: number | null; generation: number} | null;
};

function stopMediaTracks(stream: MediaStream) {
  for (const track of stream.getTracks()) {
    try { track.stop(); } catch { /* Stop remaining tracks even if one browser track throws. */ }
  }
}

function collectionPath(profileId: string, jobId: string) {
  return `/profiles/${encodeURIComponent(profileId)}/jobs/${encodeURIComponent(jobId)}/interview-prep-packs`;
}

async function requestJson<T>(url: string, init: RequestInit, fetcher: JsonFetcher): Promise<T> {
  return withRequestDeadline(async fetcher => {
    const response = await fetcher(url, {
      ...init,
      headers: {'Content-Type': 'application/json', ...init.headers},
    });
    const data = await response.json();
    if (!response.ok) {
      throw new Error(typeof data.detail === 'string' ? data.detail : `Interview prep request rejected (${response.status}).`);
    }
    return data as T;
  }, fetcher, { signal: init.signal });
}

function validId(value: unknown): value is string {
  return typeof value === 'string' && Array.from(value).length <= 128 && value.trim().length > 0;
}

function textList(value: unknown) {
  return Array.isArray(value) && value.every(item => typeof item === 'string');
}

function validRows(rows: unknown, fields: string[], withRefs = true) {
  return Array.isArray(rows) && rows.every(row => row && fields.every(field => typeof row[field] === 'string')
    && (!withRefs || textList(row.source_refs)));
}

function checkedPack(pack: InterviewPrepPack, profileId: string, jobId: string, packId?: string) {
  if (pack?.schema_version !== 1 || !validId(pack.pack_id) || !validId(pack.profile_id) || !validId(pack.job_id)) {
    throw new Error('Invalid interview prep pack identity.');
  }
  if (pack.profile_id !== profileId || pack.job_id !== jobId || (packId !== undefined && pack.pack_id !== packId)) {
    throw new Error('Interview prep pack scope or ID did not match the request.');
  }
  if (!Number.isSafeInteger(pack.pack_version) || pack.pack_version < 1) {
    throw new Error('Interview prep pack has an invalid version.');
  }
  if (!validId(pack.profile_version) || !validId(pack.job_fingerprint) || typeof pack.created_at !== 'string'
      || typeof pack.export_text !== 'string' || !textList(pack.selected_story_revision_ids)
      || !validRows(pack.questions, ['id', 'prompt']) || !validRows(pack.talking_points, ['text'])
      || !validRows(pack.star_prompts, ['question', 'situation_prompt', 'task_prompt', 'action_prompt', 'result_prompt'])
      || !validRows(pack.missing_evidence, ['topic', 'reason'], false)) {
    throw new Error('Invalid interview prep pack response.');
  }
  return pack;
}

// History may arrive in either order. Keep the original ordering of the version buttons.
export function selectLatestInterviewPrepPack(
  history: readonly InterviewPrepPack[], profileId = history?.[0]?.profile_id, jobId = history?.[0]?.job_id,
): InterviewPrepPack | null {
  if (!Array.isArray(history)) throw new Error('Invalid interview prep history.');
  const ids = new Set<string>();
  const versions = new Set<number>();
  let latest: InterviewPrepPack | null = null;
  for (const pack of history) {
    checkedPack(pack, profileId, jobId);
    if (versions.has(pack.pack_version)) throw new Error('Interview prep history contained duplicate versions.');
    if (ids.has(pack.pack_id)) throw new Error('Interview prep history contained duplicate pack IDs.');
    versions.add(pack.pack_version);
    ids.add(pack.pack_id);
    if (!latest || pack.pack_version > latest.pack_version) latest = pack;
  }
  return latest;
}

function snapshot(pack: InterviewPrepPack) {
  // Compare immutable JSON content independently of object key order.
  return JSON.stringify(pack, (_, value: unknown) =>
    value && typeof value === 'object' && !Array.isArray(value)
      ? Object.fromEntries(Object.entries(value).sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0))
      : value);
}

function confirmReadback(expected: InterviewPrepPack, actual?: InterviewPrepPack) {
  if (!actual || actual.pack_version !== expected.pack_version || snapshot(actual) !== snapshot(expected)) {
    throw new Error('Interview prep pack version or content did not match the saved readback.');
  }
  return actual;
}

async function loadHistory(profileId: string, jobId: string, fetcher: JsonFetcher) {
  const result = await requestJson<PackCollection>(collectionPath(profileId, jobId), {}, fetcher);
  if (result?.schema_version !== 1) throw new Error('Invalid interview prep history response.');
  if (result.profile_id !== profileId || result.job_id !== jobId) {
    throw new Error('Interview prep history scope did not match the selected profile and job.');
  }
  return {history: result.packs, latest: selectLatestInterviewPrepPack(result.packs, profileId, jobId)};
}

export async function loadInterviewPrepPacks(
  profileId: string,
  jobId: string,
  fetcher: JsonFetcher = fetch,
): Promise<InterviewPrepPack[]> {
  return (await loadHistory(profileId, jobId, fetcher)).history;
}

export async function loadInterviewPrepPack(
  profileId: string,
  jobId: string,
  packId: string,
  fetcher: JsonFetcher = fetch,
): Promise<InterviewPrepPack> {
  const pack = await requestJson<InterviewPrepPack>(`${collectionPath(profileId, jobId)}/${encodeURIComponent(packId)}`, {}, fetcher);
  return checkedPack(pack, profileId, jobId, packId);
}

export async function createInterviewPrepPack(
  profileId: string,
  jobId: string,
  selectedStoryRevisionIds: readonly string[],
  fetcher: JsonFetcher = fetch,
): Promise<InterviewPrepPack> {
  const pack = await requestJson<InterviewPrepPack>(collectionPath(profileId, jobId), {
    method: 'POST',
    body: JSON.stringify({selected_story_revision_ids: [...new Set(selectedStoryRevisionIds)]}),
  }, fetcher);
  return checkedPack(pack, profileId, jobId);
}

export function interviewPrepExportFilename(pack: InterviewPrepPack): string {
  return `interview-preparation-v${pack.pack_version}.txt`;
}

export function downloadInterviewPrepExport(pack: InterviewPrepPack): void {
  const blob = new Blob([pack.export_text], {type: 'text/plain;charset=utf-8'});
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = interviewPrepExportFilename(pack);
  link.click();
  URL.revokeObjectURL(url);
}

function SourceRefs({refs}: {refs: readonly string[]}) {
  return <p><strong>Sources:</strong> {refs.length ? refs.join(' · ') : 'No source references supplied.'}</p>;
}

function sessionScopeKey(profileId: string, jobId: string) {
  return `${profileId}\u0000${jobId}`;
}

function newClipVersion() {
  return globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

function metaOf(record: PrivateAudioRecord): PrivateAudioMeta {
  const {blob: _blob, ...meta} = record;
  return meta;
}

function kilobytes(bytes: number) {
  return `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

function shortDate(value: string) {
  const date = new Date(value);
  return Number.isNaN(date.valueOf()) ? value : date.toLocaleString();
}

function LocalFeedbackHistory({sessions, entries}: {
  sessions: readonly MockInterviewSession[];
  entries: readonly InterviewFeedbackHistoryEntry[];
}) {
  const sessionsById = new Map(sessions.map(session => [session.id, session]));
  const active = entries
    .filter(entry => {
      const session = sessionsById.get(entry.sessionId);
      return Boolean(session && entry.sessionVersion === sessionFeedbackVersion(session));
    })
    .sort((left, right) => Date.parse(right.recordedAt) - Date.parse(left.recordedAt)
      || Date.parse(right.sessionStartedAt) - Date.parse(left.sessionStartedAt));
  if (!active.length) return null;
  return <section className="interview-feedback-history" aria-label="Local interview feedback history">
    <h5>Local feedback history</h5>
    <p className="interview-feedback-note">
      Saved observations across sessions for this profile and job in this browser. No transcript text is stored; no personality or hiring inference is made. Editing or deleting a session updates this history.
    </p>
    <ol className="interview-feedback-history-list">
      {active.map(entry => {
        const pace = entry.result.observations.find(row => row.kind === 'PACE');
        const filler = entry.result.observations.find(row => row.kind === 'FILLER');
        const rubricCount = entry.result.observations.filter(row => row.kind === 'RUBRIC_LEXICAL_EVIDENCE').length;
        const segmentLinks = new Map<string, string>();
        for (const observation of entry.result.observations) {
          for (const segmentId of observation.segmentIds) {
            if (!segmentLinks.has(segmentId)) segmentLinks.set(segmentId, segmentId);
          }
          for (const timing of observation.timings ?? []) {
            segmentLinks.set(timing.segmentId, `${timing.segmentId} (${timing.startMs}-${timing.endMs}ms)`);
          }
        }
        const uncertainties = [...new Set(
          entry.result.observations
            .filter(row => row.status === 'UNAVAILABLE' && row.uncertainty)
            .map(row => row.uncertainty as string),
        )];
        return <li key={`${entry.sessionId}:${entry.sessionVersion}`} className="interview-feedback-history-item">
          <div className="interview-feedback-history-head">
            <strong>Session {shortDate(entry.sessionStartedAt)}</strong>
            <span>rubric {entry.rubricId} v{entry.rubricVersion}</span>
          </div>
          <div className="interview-feedback-history-metrics">
            <span className={`interview-feedback-pill ${pace?.status === 'AVAILABLE' ? 'is-available' : 'is-unavailable'}`}>
              Pace: {pace?.status === 'AVAILABLE' ? `${pace.value} WPM` : 'unavailable'}
            </span>
            <span className={`interview-feedback-pill ${filler?.status === 'AVAILABLE' ? 'is-available' : 'is-unavailable'}`}>
              Filler: {filler?.status === 'AVAILABLE' ? `${filler.value}` : 'unavailable'}
            </span>
            <span className="interview-feedback-pill is-observed">
              Lexical evidence: {rubricCount}
            </span>
          </div>
          <p className="interview-feedback-meta">
            Recorded {shortDate(entry.recordedAt)} · version {entry.sessionVersion}
            {segmentLinks.size > 0 ? ` · segments ${[...segmentLinks.values()].join(', ')}` : ''}
          </p>
          {uncertainties.length > 0 && <p className="interview-feedback-meta">
            Uncertainty: {uncertainties.join(' ')}
          </p>}
        </li>;
      })}
    </ol>
  </section>;
}

function SessionFeedback({session, entry, onEvaluate, onDelete}: {
  session: MockInterviewSession;
  entry: InterviewFeedbackHistoryEntry | undefined;
  onEvaluate: (session: MockInterviewSession, evidence?: LocalInterviewTranscriptEvidence) => void;
  onDelete: (session: MockInterviewSession) => void;
}) {
  const [transcript, setTranscript] = useState('');
  const [transcriptQuality, setTranscriptQuality] = useState<InterviewTranscriptQuality>('HIGH');
  const current = entry && entry.sessionVersion === sessionFeedbackVersion(session) ? entry : null;
  const segments = sessionFeedbackSegments(session);
  return <section className="interview-feedback-panel" aria-label={`Local delivery and content feedback ${session.startedAt}`}>
    <h6>Local delivery and content feedback</h6>
    <p className="interview-feedback-note">Feedback is evaluated in this browser using saved responses and a fixed local rubric. Pace and filler-word evidence is available only when you provide a high-quality WebVTT transcript with one timed cue that exactly matches each saved response. Transcript text is not stored in browser storage; clear it here when you finish. History stores response links, timings, rubric metadata, and observations. Audio is never transcribed, uploaded, or analysed. No personality or hiring inference is made. Feedback history shares this session's profile and job retention and is deleted with the session.</p>
    <label>Optional timed transcript (WebVTT)
      <textarea value={transcript} onChange={event => setTranscript(event.target.value)} rows={5}
        placeholder={'WEBVTT\n\n00:00:00.000 --> 00:00:12.000\nExact saved response text'} />
    </label>
    {transcript.trim() && <label>Transcript quality
      <select value={transcriptQuality} onChange={event => setTranscriptQuality(event.target.value as InterviewTranscriptQuality)}>
        <option value="HIGH">High</option><option value="UNCERTAIN">Uncertain</option><option value="LOW">Low</option>
      </select>
    </label>}
    <div className="interview-feedback-actions">
      <button type="button" disabled={!segments.length}
        onClick={() => onEvaluate(session, transcript.trim() ? {quality: transcriptQuality, webVtt: transcript} : undefined)}>
        Evaluate local feedback
      </button>
      {transcript && <button type="button" onClick={() => { setTranscript(''); setTranscriptQuality('HIGH'); }}>Clear transcript text</button>}
    </div>
    {!segments.length && <p className="interview-feedback-meta">Add at least one text response before evaluating local feedback.</p>}
    {current && <div className="interview-feedback-results">
      <p className="interview-feedback-meta">Recorded {shortDate(current.recordedAt)} · rubric {current.rubricId} version {current.rubricVersion} · session version {current.sessionVersion}</p>
      <p className="interview-feedback-meta">Evidence segments: {segments.map(segment => `${segment.id} → ${segment.prompt || segment.questionId}`).join(' · ')}</p>
      <ul className="interview-feedback-observations">{current.result.observations.map((observation, index) => <li key={`${observation.kind}-${observation.criterionId ?? index}`}>
        <strong>{observation.kind === 'RUBRIC_LEXICAL_EVIDENCE'
          ? `${observation.criterionId ?? 'rubric'} lexical evidence` : observation.kind.toLowerCase()}</strong>{' '}
        {observation.status === 'AVAILABLE'
          ? `${observation.value} ${observation.unit}`
          : observation.status === 'UNAVAILABLE'
            ? `unavailable${observation.uncertainty ? ` — ${observation.uncertainty}` : ''}`
            : 'observed'}
        {observation.rubricId ? ` · rubric ${observation.rubricId} version ${observation.rubricVersion}` : ''}
        {` · segments ${observation.segmentIds.length ? observation.segmentIds.join(', ') : 'none'}`}
        {observation.timings?.length ? ` · timings ${observation.timings.map(timing => `${timing.segmentId} ${timing.startMs}-${timing.endMs}ms`).join(', ')}` : ''}
      </li>)}</ul>
      <p className="interview-feedback-note">Rubric observations show exact whole-word answer terms only; they are not scores or judgments.</p>
      <div className="interview-feedback-actions">
        <button type="button" onClick={() => onDelete(session)}>Delete local feedback</button>
      </div>
    </div>}
    {!current && segments.length > 0 && <p className="interview-feedback-meta">No saved local feedback matches this session version.</p>}
  </section>;
}

export function InterviewPreparation(props: InterviewPreparationProps) {
  return <ScopedInterviewPreparation key={JSON.stringify([props.profileId, props.jobId])} {...props} />;
}

function ScopedInterviewPreparation({profileId, jobId, jobTitle, companyName, availableStories = [], packs: initialPacks, fetcher = fetch, sessionStorage, privateAudio = privateAudioStore}: InterviewPreparationProps) {
  const [initial] = useState(() => {
    const history = initialPacks === undefined ? [] : initialPacks;
    try {
      return {latest: selectLatestInterviewPrepPack(history, profileId, jobId), history, error: ''};
    } catch {
      return {latest: null, history: [], error: 'Invalid saved interview prep history.'};
    }
  });
  const [packs, setPacks] = useState<readonly InterviewPrepPack[]>(initial.history);
  const [activePack, setActivePack] = useState<InterviewPrepPack | null>(initial.latest);
  const [selectedStoryIds, setSelectedStoryIds] = useState<string[]>([]);
  const [loading, setLoading] = useState(!initialPacks);
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState(initial.error);
  const [sessions, setSessions] = useState<MockInterviewSession[]>([]);
  // Text currently shown in an answer box: edits kept while storage is unavailable or after another tab stopped the session.
  const [responseDrafts, setResponseDrafts] = useState<Record<string, Record<string, string>>>({});
  const [feedbackHistory, setFeedbackHistory] = useState<InterviewFeedbackHistoryEntry[]>([]);
  const [selectedQuestionIds, setSelectedQuestionIds] = useState<string[]>([]);
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [retentionDays, setRetentionDays] = useState<number | null>(90);
  const [sessionClock, setSessionClock] = useState(Date.now());
  const [recordingActive, setRecordingActive] = useState(false);
  const [pendingRecording, setPendingRecording] = useState<RecordingRequest | null>(null);
  const [recordingBlob, setRecordingBlob] = useState<OwnedAudioClip | null>(null);
  const [recordingMessage, setRecordingMessage] = useState('');
  const [audioOptIn, setAudioOptIn] = useState(false);
  const [savedAudio, setSavedAudio] = useState<Record<string, PrivateAudioMeta>>({});
  const [savingAudioSessionId, setSavingAudioSessionId] = useState<string | null>(null);
  const [unknownAudio, setUnknownAudio] = useState<Record<string, true>>({});
  // Answers this tab typed but could not store yet, by session then question. They are retried on the next save.
  const unsavedChanges = useRef(new Map<string, Map<string, InterviewResponse>>());
  // Bumped on deletion or saved-audio deletion, so in-flight audio work for that session stops being live.
  const audioInvalidation = useRef(new Map<string, number>());
  const scope = useRef<AbortController | null>(null);
  const action = useRef<AbortController | null>(null);
  const recording = useRef<ActiveAudioRecording | null>(null);
  const recordingRequest = useRef<RecordingRequest | null>(null);
  const activeSessionIdRef = useRef<string | null>(null);
  const transitionGeneration = useRef(0);
  const scopeIdentity = useRef(sessionScopeKey(profileId, jobId));
  const recordingMessageOwner = useRef<RecordingRequest | null>(null);
  const exportObjectUrl = useRef<string | null>(null);
  const mounted = useRef(false);

  const currentScopeKey = sessionScopeKey(profileId, jobId);
  if (scopeIdentity.current !== currentScopeKey) {
    scopeIdentity.current = currentScopeKey;
    transitionGeneration.current += 1;
    activeSessionIdRef.current = null;
    recordingRequest.current = null;
  }

  function currentRecordingIdentity(sessionId = activeSessionIdRef.current): RecordingRequest | null {
    if (!sessionId) return null;
    return {sessionId, profileId, jobId, generation: transitionGeneration.current};
  }

  function matchesCurrentIdentity(owner: RecordingRequest) {
    return mounted.current && owner.profileId === profileId && owner.jobId === jobId
      && owner.generation === transitionGeneration.current && owner.sessionId === activeSessionIdRef.current;
  }

  function revokeExportObjectUrl() {
    if (exportObjectUrl.current) URL.revokeObjectURL(exportObjectUrl.current);
    exportObjectUrl.current = null;
  }

  function clearAudioClip() {
    revokeExportObjectUrl();
    setRecordingBlob(null);
  }

  function setRecordingNotice(message: string, owner = currentRecordingIdentity()) {
    recordingMessageOwner.current = owner;
    setRecordingMessage(message);
  }

  function clearRecordingNotice() {
    recordingMessageOwner.current = null;
    setRecordingMessage('');
  }

  function disposeActiveRecording() {
    const active = recording.current;
    recording.current = null;
    if (!active) return;
    active.recorder.ondataavailable = null;
    active.recorder.onerror = null;
    active.recorder.onstop = null;
    if (active.recorder.state === 'recording') {
      try { active.recorder.stop(); } catch { /* Release every track even if recorder shutdown fails. */ }
    }
    stopMediaTracks(active.stream);
  }

  function advanceSessionIdentity(sessionId: string | null) {
    transitionGeneration.current += 1;
    activeSessionIdRef.current = sessionId;
    recordingRequest.current = null;
    setPendingRecording(null);
    disposeActiveRecording();
    clearAudioClip();
    setRecordingActive(false);
    clearRecordingNotice();
  }

  useLayoutEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      transitionGeneration.current += 1;
      activeSessionIdRef.current = null;
      recordingRequest.current = null;
      disposeActiveRecording();
      revokeExportObjectUrl();
      recordingMessageOwner.current = null;
    };
  }, [currentScopeKey]);

  useEffect(() => {
    let cancelled = false;
    const controller = new AbortController();
    scope.current = controller;
    setCreating(false);
    setSelectedStoryIds([]);
    setActivePack(null);
    setPacks([]);
    setLoading(true);
    setError('');
    void withRequestDeadline(async request => {
      const {history, latest} = await loadHistory(profileId, jobId, request);
      const exact = latest ? confirmReadback(latest,
        await loadInterviewPrepPack(profileId, jobId, latest.pack_id, request)) : null;
      return { history, exact };
    }, fetcher, { signal: controller.signal }).then(({ history, exact }) => {
      if (cancelled) return;
      setPacks(history); setActivePack(exact);
    }).catch(failure => {
      if (!cancelled) setError(failure instanceof Error ? failure.message : String(failure));
    }).finally(() => {
      if (!cancelled) setLoading(false);
    });
    return () => { cancelled = true; controller.abort(); action.current?.abort(); action.current = null; };
  }, [profileId, jobId, fetcher]);

  useEffect(() => {
    let cancelled = false;
    advanceSessionIdentity(null);
    unsavedChanges.current.clear();
    setResponseDrafts({});
    setSavedAudio({});
    setUnknownAudio({});
    setFeedbackHistory([]);
    try {
      const saved = loadMockInterviewSessions(profileId, jobId, sessionStorage);
      setSessions(saved);
      setActiveSessionId(saved.find(session => !session.stoppedAt)?.id ?? null);
      activeSessionIdRef.current = saved.find(session => !session.stoppedAt)?.id ?? null;
      try {
        const feedback = reconcileInterviewFeedbackHistory(profileId, jobId, saved, sessionStorage, Date.now());
        setFeedbackHistory(feedback.entries);
        if (feedback.error) setError(feedback.error);
      } catch (feedbackFailure) {
        setFeedbackHistory([]);
        setError(feedbackFailure instanceof Error ? feedbackFailure.message : 'Private interview feedback history is unavailable.');
      }
      // Expired or deleted text sessions also drop their durable audio; a failed store leaves text untouched.
      void privateAudio.reconcile(profileId, jobId, new Set(saved.map(session => session.id)), Date.now())
        .then(metas => {
          if (!cancelled) setSavedAudio(Object.fromEntries(metas.map(meta => [meta.sessionId, meta])));
        })
        .catch(() => { if (!cancelled) setSavedAudio({}); });
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Private interview history is unavailable.');
    }
    return () => { cancelled = true; };
  }, [profileId, jobId, sessionStorage, privateAudio]);

  useEffect(() => {
    if (!activeSessionId) return;
    const timer = window.setInterval(() => setSessionClock(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [activeSessionId]);

  // Other tabs announce their successful localStorage writes with a storage event. Refresh from that stored
  // truth without overwriting it, and stop this tab's microphone if its session was closed elsewhere.
  useEffect(() => {
    const storage = sessionStorage ?? window.localStorage;
    if (storage !== window.localStorage) return;
    const key = mockInterviewStorageKey(profileId, jobId);
    const onStorage = (event: StorageEvent) => {
      if (event.key !== null && event.key !== key) return;
      if (event.storageArea && event.storageArea !== window.localStorage) return;
      syncFromStorage();
    };
    window.addEventListener('storage', onStorage);
    return () => window.removeEventListener('storage', onStorage);
  }, [profileId, jobId, sessionStorage, privateAudio]);

  function storedSession(sessionId: string) {
    return findMockInterviewSession(profileId, jobId, sessionId, sessionStorage);
  }

  function setResponseDraft(sessionId: string, questionId: string, text: string) {
    setResponseDrafts(current => ({...current, [sessionId]: {...current[sessionId], [questionId]: text}}));
  }

  function clearSessionDrafts(sessionId: string) {
    setResponseDrafts(current => {
      if (!(sessionId in current)) return current;
      const next = {...current};
      delete next[sessionId];
      return next;
    });
  }

  function syncFromStorage() {
    let saved: MockInterviewSession[];
    try { saved = loadMockInterviewSessions(profileId, jobId, sessionStorage); }
    catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Private interview history is unavailable.');
      return;
    }
    const byId = new Map(saved.map(session => [session.id, session]));
    for (const id of [...unsavedChanges.current.keys()]) {
      const stored = byId.get(id);
      if (!stored || stored.stoppedAt) unsavedChanges.current.delete(id);
    }
    try {
      const feedback = reconcileInterviewFeedbackHistory(profileId, jobId, saved, sessionStorage, Date.now());
      setFeedbackHistory(feedback.entries);
      void privateAudio.reconcile(profileId, jobId, new Set(saved.map(session => session.id)), Date.now())
        .then(metas => {
          if (matchesScopeOf({profileId, jobId})) setSavedAudio(Object.fromEntries(metas.map(meta => [meta.sessionId, meta])));
        })
        .catch(() => { if (matchesScopeOf({profileId, jobId})) setSavedAudio({}); });
      if (feedback.error) setError(feedback.error);
    } catch (failure) {
      setFeedbackHistory([]);
      setError(failure instanceof Error ? failure.message : 'Private interview feedback history is unavailable.');
    }
    const watched = [activeSessionIdRef.current, recording.current?.request.sessionId, recordingRequest.current?.sessionId]
      .filter((id): id is string => Boolean(id));
    for (const id of watched) {
      const stored = byId.get(id);
      if (stored && !stored.stoppedAt) continue;
      if (recording.current?.request.sessionId === id && activeSessionIdRef.current !== id) {
        disposeActiveRecording();
        setRecordingActive(false);
        clearAudioClip();
        clearRecordingNotice();
      }
      if (!stored) clearSessionDrafts(id);
      closeStaleSession(id, stored ? 'stopped' : 'missing');
      return;
    }
    setSessions(saved.map(session => !session.stoppedAt && unsavedChanges.current.has(session.id)
      ? withUnsavedChanges(session) : session));
  }

  // Another tab may have deleted, expired or stopped what this tab still shows. Show the stored truth instead.
  function closeStaleSession(sessionId: string, reason: 'missing' | 'stopped') {
    unsavedChanges.current.delete(sessionId);
    if (reason === 'missing') clearSessionDrafts(sessionId);
    const wasRecording = recording.current?.request.sessionId === sessionId;
    if (activeSessionIdRef.current === sessionId) advanceSessionIdentity(null);
    setActiveSessionId(current => current === sessionId ? null : current);
    try { setSessions(loadMockInterviewSessions(profileId, jobId, sessionStorage)); }
    catch { setSessions(current => current.filter(item => item.id !== sessionId)); }
    setError((reason === 'missing'
      ? 'This session was deleted or has expired, possibly in another tab. Nothing was written back to it.'
      : 'This session was already stopped, possibly in another tab, so nothing was written over it. Text typed here since then is not saved; copy it from the answer box if you need it.')
      + (wasRecording ? ' The recording in this tab was stopped and not kept.' : ''));
  }

  // The stored record, not this tab's copy, decides whether a microphone may be used for this session.
  function confirmSessionStillOpen(request: RecordingRequest) {
    let stored: MockInterviewSession | null;
    try { stored = storedSession(request.sessionId); }
    catch {
      if (recordingRequest.current === request) recordingRequest.current = null;
      setPendingRecording(null);
      setRecordingNotice('Saved session history could not be read, so audio was not recorded. Your text responses were not changed.', request);
      return false;
    }
    if (stored && !stored.stoppedAt) return true;
    closeStaleSession(request.sessionId, stored ? 'stopped' : 'missing');
    return false;
  }

  function startMockSession() {
    if (!activePack || !selectedQuestionIds.length) return;
    // Fail closed before creating a session that promises durable audio this browser cannot store.
    if (audioOptIn && !privateAudio.available()) {
      setError('Durable local audio storage is unavailable in this browser, so this session cannot keep audio. Turn off audio keeping to start a text-only session.');
      return;
    }
    const session: MockInterviewSession = {
      id: globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}`,
      profileId, jobId, packId: activePack.pack_id, packVersion: activePack.pack_version,
      startedAt: new Date().toISOString(), stoppedAt: null, retentionDays,
      audioPersistence: audioOptIn ? 'local' : 'volatile',
      questions: activePack.questions.filter(question => selectedQuestionIds.includes(question.id))
        .map(question => ({id: question.id, prompt: question.prompt})),
      responses: [],
    };
    try {
      setSessions(saveMockInterviewSession(session, sessionStorage));
      advanceSessionIdentity(session.id);
      setActiveSessionId(session.id);
      setSessionClock(Date.now());
      setError('');
    } catch (failure) { setError(failure instanceof Error ? failure.message : 'Could not save the private session.'); }
  }

  /** Writes one confirmed clip to durable local storage. Only a matching readback is reported as saved. */
  async function persistAudio(request: RecordingRequest, blob: Blob, mimeType: string, retentionDays: number | null, generation: number) {
    const owner = {profileId: request.profileId, jobId: request.jobId, sessionId: request.sessionId};
    const epoch = audioEpoch(owner.sessionId);
    // Live: same mounted scope, no deletion or saved-audio invalidation since recording stopped, and the session is still durable.
    const live = () => matchesScopeOf(request) && audioEpoch(owner.sessionId) === epoch
      && sessionAcceptsDurableAudio(owner.sessionId);
    const savedAt = new Date().toISOString();
    const version = newClipVersion();
    const meta: PrivateAudioMeta = {
      ...owner, mimeType, bytes: blob.size, savedAt, expiresAt: retentionExpiry(savedAt, retentionDays), version,
    };
    const failNotice = (reason: string) => {
      if (matchesScopeOf(request) && recordingMessageOwner.current?.sessionId === request.sessionId) {
        setRecordingNotice(`Audio could not be saved in this browser (${reason}). The clip stays available to export in this tab; text responses remain saved.`, request);
      }
    };
    const stopSaving = () => { if (matchesScopeOf(request)) setSavingAudioSessionId(null); };
    // This tab's own deletions already reset the notice; a stop or deletion made in another tab has to be reported here.
    const reportClosedElsewhere = () => {
      if (!matchesScopeOf(request) || audioEpoch(owner.sessionId) !== epoch) return;
      let stored: MockInterviewSession | null;
      try { stored = storedSession(owner.sessionId); }
      catch { failNotice('saved session history could not be read'); return; }
      if (!stored) closeStaleSession(owner.sessionId, 'missing');
      else if (stored.stoppedAt) closeStaleSession(owner.sessionId, 'stopped');
      else failNotice('this session no longer keeps audio in this browser');
    };
    if (blob.size > MAX_PRIVATE_AUDIO_BYTES) { failNotice('it is larger than the local storage limit'); return; }
    if (!live()) { reportClosedElsewhere(); return; }
    setSavingAudioSessionId(owner.sessionId);
    // Snapshot the accepted clip before writing; restoration may use only this snapshot, and only for this version.
    let previous: PrivateAudioRecord | null;
    try {
      previous = await privateAudio.get(owner);
    } catch {
      stopSaving();
      failNotice('existing saved audio could not be read, so the new clip was not saved');
      return;
    }
    if (!live()) { stopSaving(); reportClosedElsewhere(); return; }
    try {
      await privateAudio.put({...meta, blob}, generation);
    } catch (failure) {
      stopSaving();
      if (failure instanceof PrivateAudioSuperseded) {
        // Consent or deletion superseded this clip inside the store transaction: nothing was written, so show the store's truth.
        await refreshSavedAudio(owner);
        reportClosedElsewhere();
        return;
      }
      failNotice(failure instanceof Error ? failure.message : 'local storage write failed');
      return;
    }
    // Every compensation is keyed by this exact version, so it never deletes or revives a later write or deletion.
    const compensate = async (restore: PrivateAudioRecord | null) => {
      try { return await privateAudio.compensate(owner, version, restore, generation); }
      catch { return 'failed' as const; }
    };
    if (!live()) {
      stopSaving();
      await compensate(null);
      await refreshSavedAudio(owner);
      reportClosedElsewhere();
      return;
    }
    stopSaving();
    let confirmed = false;
    try {
      const readback = await privateAudio.get(owner);
      confirmed = Boolean(readback && readback.version === version && readback.bytes === meta.bytes
        && readback.savedAt === meta.savedAt && readback.sessionId === request.sessionId && readback.blob.size === blob.size);
    } catch { confirmed = false; }
    if (confirmed && live()) {
      setAudioState(owner.sessionId, meta);
      if (recordingMessageOwner.current?.sessionId === request.sessionId) {
        setRecordingNotice(`Audio saved in this browser only, ${meta.expiresAt ? `until ${shortDate(meta.expiresAt)}` : 'until you delete it'}. It has not been uploaded.`, request);
      }
      return;
    }
    if (!live()) {
      await compensate(null);
      await refreshSavedAudio(owner);
      reportClosedElsewhere();
      return;
    }
    // Verification failed while live: restore the accepted prior clip if our version is still current.
    const outcome = await compensate(previous);
    if (!matchesScopeOf(request)) return;
    if (!live()) {
      await refreshSavedAudio(owner);
      reportClosedElsewhere();
      return;
    }
    if (outcome === 'restored' && previous) {
      const {blob: _blob, ...restored} = previous;
      setAudioState(owner.sessionId, restored);
      failNotice('the new clip could not be confirmed, so the previously saved clip was kept');
    } else if (outcome === 'removed') {
      setAudioState(owner.sessionId, null);
      failNotice('the saved copy could not be confirmed, so it was removed');
    } else if (outcome === 'skipped') {
      await refreshSavedAudio(owner);
    } else {
      // Verification and compensation both failed: a copy may remain, so claim neither saved nor removed.
      setAudioState(owner.sessionId, null, true);
      failNotice('the unverified copy could not be removed; its saved state is unknown until you delete saved audio');
    }
  }

  // Shows exactly what the store holds now. An unreadable store is reported as unknown, never as saved.
  async function refreshSavedAudio(owner: PrivateAudioScope) {
    try {
      const current = await privateAudio.get(owner);
      if (!matchesScopeOf(owner)) return;
      setAudioState(owner.sessionId, current ? metaOf(current) : null);
    } catch {
      if (matchesScopeOf(owner)) setAudioState(owner.sessionId, null, true);
    }
  }

  // Stale-write guard for asynchronous storage work: true only while the same profile/job scope is mounted.
  function matchesScopeOf(owner: {profileId: string; jobId: string}) {
    return mounted.current && scopeIdentity.current === sessionScopeKey(owner.profileId, owner.jobId);
  }

  function audioEpoch(sessionId: string) {
    return audioInvalidation.current.get(sessionId) ?? 0;
  }

  function invalidateAudio(sessionId: string) {
    audioInvalidation.current.set(sessionId, audioEpoch(sessionId) + 1);
  }

  function sessionAcceptsDurableAudio(sessionId: string) {
    try {
      const stored = storedSession(sessionId);
      return Boolean(stored && !stored.stoppedAt && stored.audioPersistence === 'local');
    }
    catch { return false; }
  }

  function setAudioState(sessionId: string, meta: PrivateAudioMeta | null, unknown = false) {
    setSavedAudio(current => {
      const next = {...current};
      if (meta) next[sessionId] = meta; else delete next[sessionId];
      return next;
    });
    setUnknownAudio(current => {
      const next = {...current};
      if (unknown) next[sessionId] = true; else delete next[sessionId];
      return next;
    });
  }

  async function exportSavedAudio(session: MockInterviewSession) {
    const generation = transitionGeneration.current;
    const owner = {profileId, jobId, sessionId: session.id};
    let record: Awaited<ReturnType<PrivateAudioStore['get']>> = null;
    try { record = await privateAudio.get(owner); }
    catch (failure) { setError(failure instanceof Error ? failure.message : 'Saved audio could not be read.'); return; }
    if (!record || transitionGeneration.current !== generation || !matchesScopeOf(owner)) return;
    revokeExportObjectUrl();
    const blobUrl = URL.createObjectURL(record.blob);
    exportObjectUrl.current = blobUrl;
    const link = document.createElement('a');
    link.href = blobUrl; link.download = `mock-interview-audio-${session.startedAt.slice(0, 10)}.${record.mimeType.includes('ogg') ? 'ogg' : 'webm'}`;
    link.click();
    window.setTimeout(() => { if (exportObjectUrl.current === blobUrl) revokeExportObjectUrl(); }, 0);
  }

  function dropAudioClip(clip: OwnedAudioClip) {
    revokeExportObjectUrl();
    setRecordingBlob(current => current === clip ? null : current);
  }

  async function deleteSavedAudio(session: MockInterviewSession) {
    const owner = {profileId, jobId, sessionId: session.id};
    const shown = savedAudio[session.id];
    const clip = recordingBlob;
    invalidateAudio(session.id);
    try {
      // Delete exactly the clip the user saw; a newer or unknown copy is never removed by key.
      // Deletion is a consent boundary: it bumps the generation atomically and removes only the clip the user saw.
      await privateAudio.forget(owner, shown ? shown.version : null);
      const current = await privateAudio.get(owner);
      if (!matchesScopeOf(owner)) return;
      setAudioState(session.id, current ? metaOf(current) : null);
      // This tab's in-memory copy of the recording is deleted audio too.
      if (clip?.sessionId === session.id) {
        dropAudioClip(clip);
        if (!recording.current) clearRecordingNotice();
      }
      setError('');
    } catch (failure) { setError(failure instanceof Error ? failure.message : 'Saved audio could not be deleted.'); }
  }

  function updateResponse(session: MockInterviewSession, questionId: string, text: string) {
    const pending = new Map(unsavedChanges.current.get(session.id));
    pending.set(questionId, {questionId, text, updatedAt: new Date().toISOString()});
    const changes = [...pending.values()];
    try {
      setSessions(updateMockInterviewSession(profileId, jobId, session.id, changes, null, sessionStorage));
      clearSessionDrafts(session.id);
      unsavedChanges.current.delete(session.id);
      setError('');
    } catch (failure) {
      if (failure instanceof MockInterviewSessionClosed) { closeStaleSession(session.id, failure.reason); return; }
      // Keep the current draft in component memory so a transient storage error does not erase typing.
      unsavedChanges.current.set(session.id, pending);
      setSessions(current => current.map(item => item.id === session.id ? withResponseChanges(item, changes) : item));
      setError(failure instanceof Error ? failure.message : 'Could not save this response.');
    }
  }

  // The stored record plus this tab's unsaved answers; a stopped record takes no more of them.
  function withUnsavedChanges(stored: MockInterviewSession) {
    return stored.stoppedAt ? stored
      : withResponseChanges(stored, [...(unsavedChanges.current.get(stored.id)?.values() ?? [])]);
  }

  function evaluateLocalFeedback(shown: MockInterviewSession, evidence?: LocalInterviewTranscriptEvidence) {
    try {
      // Score the stored answers: feedback on a stale copy would replace newer feedback and be dropped on reload.
      const stored = storedSession(shown.id);
      if (!stored) { closeStaleSession(shown.id, 'missing'); return; }
      if (stored.stoppedAt && !shown.stoppedAt) { closeStaleSession(shown.id, 'stopped'); return; }
      const session = withUnsavedChanges(stored);
      const result = evaluateSessionInterviewFeedback(session, evidence);
      if (result.sessionId !== session.id || !result.sessionVersion) {
        throw new Error('This session cannot be evaluated because its identifiers are invalid.');
      }
      const entry: InterviewFeedbackHistoryEntry = {
        profileId, jobId, sessionId: session.id, sessionVersion: result.sessionVersion,
        rubricId: LOCAL_INTERVIEW_RUBRIC_ID, rubricVersion: LOCAL_INTERVIEW_RUBRIC_VERSION,
        sessionStartedAt: session.startedAt, retentionDays: session.retentionDays,
        recordedAt: new Date().toISOString(), result,
      };
      const saved = saveInterviewFeedbackEntry(entry, sessionStorage);
      if (!saved.some(row => row.sessionId === entry.sessionId && row.sessionVersion === entry.sessionVersion)) {
        throw new Error('Local interview feedback could not be verified after saving.');
      }
      setFeedbackHistory(saved);
      setSessions(current => current.map(item => item.id === session.id ? session : item));
      setError('');
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Could not save local interview feedback.');
    }
  }

  function removeLocalFeedback(session: MockInterviewSession) {
    try {
      setFeedbackHistory(deleteInterviewFeedbackEntry(profileId, jobId, session.id, sessionStorage));
      setError('');
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Could not delete local interview feedback.');
    }
  }

  function stopMockSession(session: MockInterviewSession) {
    if (recording.current?.request.sessionId === session.id) {
      setRecordingNotice('Stop audio recording first. Your text responses remain saved.', recording.current.request);
      return;
    }
    try {
      const changes = [...(unsavedChanges.current.get(session.id)?.values() ?? [])];
      setSessions(updateMockInterviewSession(profileId, jobId, session.id, changes, new Date().toISOString(), sessionStorage));
      clearSessionDrafts(session.id);
      unsavedChanges.current.delete(session.id);
      if (activeSessionIdRef.current === session.id || recordingRequest.current?.sessionId === session.id) advanceSessionIdentity(null);
      setActiveSessionId(null);
      setError('');
    } catch (failure) {
      if (failure instanceof MockInterviewSessionClosed) { closeStaleSession(session.id, failure.reason); return; }
      setError(failure instanceof Error ? failure.message : 'Could not stop and save the session.');
    }
  }

  function exportMockSession(session: MockInterviewSession) {
    // Export the stored record plus this tab's unsaved answers. Unreadable storage falls back to the on-screen copy.
    let exported = session;
    try {
      const stored = storedSession(session.id);
      if (!stored) { closeStaleSession(session.id, 'missing'); return; }
      exported = withUnsavedChanges(stored);
    } catch { /* Keep the on-screen copy so private text can still be recovered. */ }
    const blob = new Blob([JSON.stringify(exported, null, 2)], {type: 'application/json'});
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a'); link.href = url;
    link.download = mockInterviewExportFilename(session); link.click(); URL.revokeObjectURL(url);
  }

  async function startAudioRecording(requestedSessionId: string) {
    if (!mounted.current || activeSessionIdRef.current !== requestedSessionId
        || recording.current || recordingRequest.current) return;
    clearAudioClip();
    clearRecordingNotice();
    const request = currentRecordingIdentity(requestedSessionId);
    if (!request || !confirmSessionStillOpen(request)) return;
    const requestedSession = sessions.find(session => session.id === requestedSessionId);
    const durable = requestedSession?.audioPersistence === 'local'
      ? {retentionDays: requestedSession.retentionDays} : null;
    // Check durable storage before any permission request, so a fail-closed session never opens the microphone.
    if (durable && !privateAudio.available()) {
      setRecordingNotice('Durable local audio storage is unavailable, so no microphone access was requested. Your text responses remain saved.', request);
      return;
    }
    const mediaDevices = navigator.mediaDevices;
    if (!mediaDevices?.getUserMedia || typeof globalThis.MediaRecorder !== 'function') {
      if (matchesCurrentIdentity(request)) {
        setRecordingNotice('Audio recording is unavailable in this browser. Your text responses remain saved.', request);
      }
      return;
    }
    recordingRequest.current = request;
    setPendingRecording(request);
    // Consent boundary: capture the session generation now, before permission, so later deletion or opt-out supersedes this clip.
    let durableConsent: {retentionDays: number | null; generation: number} | null = null;
    if (durable) {
      try {
        durableConsent = {
          retentionDays: durable.retentionDays,
          generation: await privateAudio.generation({profileId, jobId, sessionId: request.sessionId}),
        };
      } catch {
        if (recordingRequest.current === request) recordingRequest.current = null;
        if (matchesCurrentIdentity(request)) {
          setPendingRecording(null);
          setRecordingNotice('Durable local audio storage could not confirm consent, so no microphone access was requested. Your text responses remain saved.', request);
        }
        return;
      }
      if (recordingRequest.current !== request || !matchesCurrentIdentity(request)) {
        if (recordingRequest.current === request) recordingRequest.current = null;
        return;
      }
      // Re-checked after the generation read: a session still stored here was not yet deleted when consent was taken.
      if (!confirmSessionStillOpen(request)) return;
    }
    let stream: MediaStream | null = null;
    try {
      // This is the only permission request, and it runs only from the explicit user action.
      const grantedStream = await mediaDevices.getUserMedia({audio: true, video: false});
      stream = grantedStream;
      if (recordingRequest.current !== request || !matchesCurrentIdentity(request)) {
        stopMediaTracks(grantedStream);
        if (recordingRequest.current === request) recordingRequest.current = null;
        return;
      }
      if (!confirmSessionStillOpen(request)) { stopMediaTracks(grantedStream); return; }
      const recorder = new MediaRecorder(grantedStream);
      const entry: ActiveAudioRecording = {request, recorder, stream: grantedStream, chunks: [], interrupted: false, durable: durableConsent};
      recording.current = entry;
      recorder.ondataavailable = event => {
        if (matchesCurrentIdentity(request) && recording.current === entry && event.data.size) entry.chunks.push(event.data);
      };
      recorder.onerror = () => {
        if (!matchesCurrentIdentity(request) || recording.current !== entry) return;
        entry.interrupted = true;
        if (recorder.state === 'recording') recorder.stop();
        setRecordingNotice(`Audio recording stopped unexpectedly. Text responses remain saved.${entry.durable ? ' Interrupted audio is not kept in this browser.' : ''}`, request);
      };
      recorder.onstop = () => {
        stopMediaTracks(grantedStream);
        if (!matchesCurrentIdentity(request) || recording.current !== entry) return;
        recording.current = null;
        setRecordingActive(false);
        const blob = entry.chunks.length ? new Blob(entry.chunks, {type: recorder.mimeType || 'audio/webm'}) : null;
        setRecordingBlob(blob ? {...request, blob, consentGeneration: entry.durable?.generation} : null);
        if (entry.interrupted) setRecordingNotice(blob
          ? `Audio stopped unexpectedly. Export the partial recording if you want it; text responses remain saved.${entry.durable ? ' Interrupted audio is not kept in this browser.' : ''}`
          : 'Audio stopped before any data was captured. Text responses remain saved.', request);
        else if (entry.durable && blob) {
          setRecordingNotice('Saving audio in this browser only…', request);
          void persistAudio(request, blob, blob.type || recorder.mimeType || 'audio/webm', entry.durable.retentionDays, entry.durable.generation);
        }
        else setRecordingNotice(blob
          ? 'Audio is ready for local export. It has not been uploaded or saved in interview history.'
          : 'No audio data was captured. Text responses remain saved.', request);
      };
      for (const track of grantedStream.getTracks()) track.addEventListener('ended', () => {
        if (!matchesCurrentIdentity(request) || recording.current !== entry) return;
        entry.interrupted = true;
        if (recorder.state === 'recording') recorder.stop();
      }, {once: true});
      recorder.start();
      recordingRequest.current = null;
      setPendingRecording(null);
      setRecordingActive(true);
      setRecordingNotice('Microphone recording is active. Stop it to review and export the audio locally.', request);
    } catch (failure) {
      if (stream) stopMediaTracks(stream);
      if (recording.current?.request === request) recording.current = null;
      if (recordingRequest.current !== request || !matchesCurrentIdentity(request)) {
        if (recordingRequest.current === request) recordingRequest.current = null;
        return;
      }
      recordingRequest.current = null;
      setPendingRecording(null);
      setRecordingActive(false);
      const denied = failure instanceof DOMException && ['NotAllowedError', 'PermissionDeniedError'].includes(failure.name);
      setRecordingNotice(denied
        ? 'Microphone permission was denied. No audio was recorded; text responses remain saved.'
        : `Audio recording could not start. No text responses were changed. ${failure instanceof Error ? failure.message : ''}`, request);
    }
  }

  function stopAudioRecording() {
    const active = recording.current;
    if (active && matchesCurrentIdentity(active.request) && active.recorder.state === 'recording') active.recorder.stop();
  }

  async function exportAudioRecording(session: MockInterviewSession) {
    const clip = recordingBlob;
    if (!clip || clip.sessionId !== session.id || !matchesCurrentIdentity(clip)) return;
    // Another tab raises no storage event when it deletes saved audio, so ask the store before exporting.
    if (clip.consentGeneration !== undefined) {
      let generation: number;
      try { generation = await privateAudio.generation({profileId, jobId, sessionId: session.id}); }
      catch { setError('Saved audio consent could not be checked, so the recording was not exported. Try again.'); return; }
      if (!matchesCurrentIdentity(clip)) return;
      if (generation !== clip.consentGeneration) {
        dropAudioClip(clip);
        setAudioState(session.id, null);
        setRecordingNotice('This recording was deleted, possibly in another tab, so it was not exported.', clip);
        return;
      }
    }
    revokeExportObjectUrl();
    const blobUrl = URL.createObjectURL(clip.blob);
    exportObjectUrl.current = blobUrl;
    const link = document.createElement('a');
    link.href = blobUrl; link.download = 'mock-interview-audio.webm'; link.click();
    window.setTimeout(() => { if (exportObjectUrl.current === blobUrl) revokeExportObjectUrl(); }, 0);
  }

  function removeMockSession(session: MockInterviewSession) {
    if (recording.current?.request.sessionId === session.id) {
      setRecordingNotice('Stop audio recording before deleting this session.', recording.current.request);
      return;
    }
    invalidateAudio(session.id);
    unsavedChanges.current.delete(session.id);
    clearSessionDrafts(session.id);
    let feedbackError = '';
    try {
      setSessions(deleteMockInterviewSession(profileId, jobId, session.id, sessionStorage));
    } catch (failure) { setError(failure instanceof Error ? failure.message : 'Could not delete the private session.'); return; }
    try {
      setFeedbackHistory(deleteInterviewFeedbackEntry(profileId, jobId, session.id, sessionStorage));
    } catch (failure) {
      feedbackError = failure instanceof Error ? failure.message : 'Could not delete local interview feedback.';
    }
    if (recordingRequest.current?.sessionId === session.id || recordingBlob?.sessionId === session.id
        || activeSessionIdRef.current === session.id) advanceSessionIdentity(null);
    if (activeSessionId === session.id) setActiveSessionId(null);
    setError(feedbackError ? `The session was deleted, but its local feedback history could not be removed: ${feedbackError}` : '');
    // Deleting the session also deletes its durable audio. In-flight writes for it become non-live and compensate by version.
    const owner = {profileId, jobId, sessionId: session.id};
    setAudioState(session.id, null);
    void privateAudio.forget(owner, null).catch(() => setError('The session was deleted, but its saved audio could not be removed. Try again.'));
  }

  async function openVersion(expected: InterviewPrepPack) {
    if (scope.current?.signal.aborted || creating) return;
    action.current?.abort();
    const controller = new AbortController(); action.current = controller;
    setError('');
    try {
      const pack = await withRequestDeadline(request => loadInterviewPrepPack(profileId, jobId, expected.pack_id, request),
        fetcher, { signal: controller.signal });
      if (!controller.signal.aborted && action.current === controller) setActivePack(confirmReadback(expected, pack));
    } catch (failure) {
      if (!controller.signal.aborted && action.current === controller) setError(failure instanceof Error ? failure.message : String(failure));
    }
  }

  async function createPack() {
    if (scope.current?.signal.aborted || creating) return;
    action.current?.abort();
    const controller = new AbortController(); action.current = controller;
    setCreating(true);
    setError('');
    try {
      const { saved, history } = await withRequestDeadline(async request => {
        const created = await createInterviewPrepPack(profileId, jobId, selectedStoryIds, request);
        // Confirm the immutable row through its exact-readback route before showing it as saved.
        const saved = confirmReadback(created, await loadInterviewPrepPack(profileId, jobId, created.pack_id, request));
        const history = await loadInterviewPrepPacks(profileId, jobId, request);
        confirmReadback(saved, history.find(row => row.pack_id === saved.pack_id));
        return { saved, history };
      }, fetcher, { signal: controller.signal });
      if (controller.signal.aborted || action.current !== controller) return;
      setActivePack(saved);
      setPacks(history);
      setSelectedStoryIds([]);
    } catch (failure) {
      if (!controller.signal.aborted && action.current === controller) setError(failure instanceof Error ? failure.message : String(failure));
    } finally {
      if (!controller.signal.aborted && action.current === controller) setCreating(false);
    }
  }

  function toggleStory(revisionId: string, checked: boolean) {
    setSelectedStoryIds(current => checked
      ? [...new Set([...current, revisionId])]
      : current.filter(id => id !== revisionId));
  }

  return <section aria-label="Interview preparation">
    <h2>Interview preparation</h2>
    <p>Review a saved prep pack grounded in approved career evidence. Prompts help you prepare; they do not write answers for you.</p>
    <section aria-label="Selected interview target">
      <h3>Selected job</h3>
      <p><strong>{jobTitle || 'Selected job'}</strong>{companyName ? ` · ${companyName}` : ''}</p>
      <p>Job ID: {jobId}</p>
    </section>

    <section aria-label="Create an interview prep pack">
      <h3>Create a version</h3>
      <p>No stories are selected automatically. Choose current approved story revisions to include; the pack will keep their source references.</p>
      {availableStories.length
        ? <fieldset disabled={creating || loading}>
          <legend>Approved story revisions</legend>
          {availableStories.map(story => <label key={story.revision_id}>
            <input type="checkbox" checked={selectedStoryIds.includes(story.revision_id)}
              onChange={event => toggleStory(story.revision_id, event.target.checked)} />
            {story.title} · revision {story.revision}
            <SourceRefs refs={story.source_refs} />
          </label>)}
        </fieldset>
        : <p>No approved interview-preparation story revisions are available. You can still create a pack from verified career facts.</p>}
      <button type="button" disabled={creating || loading} onClick={() => void createPack()}>
        {creating ? 'Saving prep pack…' : 'Create interview prep pack'}
      </button>
    </section>

    <section aria-label="Saved interview prep versions">
      <h3>Saved versions</h3>
      {loading && <p role="status">Loading saved prep packs…</p>}
      {!loading && !error && packs.length === 0 && <p>No interview prep packs have been saved for this job.</p>}
      {packs.length > 0 && <ul>{packs.map(pack => <li key={pack.pack_id}>
        <button type="button" aria-pressed={activePack?.pack_id === pack.pack_id}
          onClick={() => void openVersion(pack)}>
          Version {pack.pack_version} · {shortDate(pack.created_at)}
        </button>
      </li>)}</ul>}
    </section>

    {error && <p role="alert">Could not complete this interview preparation or private session action: {error}</p>}
    {activePack && <article aria-label={`Interview prep pack version ${activePack.pack_version}`}>
      <h3>Interview prep pack · Version {activePack.pack_version}</h3>
      <dl>
        <dt>Pack ID</dt><dd>{activePack.pack_id}</dd>
        <dt>Profile version</dt><dd>{activePack.profile_version}</dd>
        <dt>Job</dt><dd>{activePack.job_id} · fingerprint {activePack.job_fingerprint}</dd>
        <dt>Saved</dt><dd>{shortDate(activePack.created_at)}</dd>
      </dl>
      <section aria-label="Likely interview questions">
        <h4>Likely questions</h4>
        {activePack.questions.length
          ? <ol>{activePack.questions.map(question => <li key={question.id}>
            <p>{question.prompt}</p><SourceRefs refs={question.source_refs} />
          </li>)}</ol>
          : <p>No likely questions were produced from the current evidence.</p>}
      </section>
      <section aria-label="Fact-linked talking points">
        <h4>Fact-linked talking points</h4>
        {activePack.talking_points.length
          ? <ul>{activePack.talking_points.map((point, index) => <li key={`${index}-${point.text}`}>
            <p>{point.text}</p><SourceRefs refs={point.source_refs} />
          </li>)}</ul>
          : <p>No supported talking points are available.</p>}
      </section>
      <section aria-label="STAR prompts">
        <h4>STAR prompts</h4>
        {activePack.star_prompts.length
          ? <ol>{activePack.star_prompts.map((prompt, index) => <li key={`${index}-${prompt.question}`}>
            <p><strong>{prompt.question}</strong></p>
            <dl>
              <dt>Situation</dt><dd>{prompt.situation_prompt}</dd>
              <dt>Task</dt><dd>{prompt.task_prompt}</dd>
              <dt>Action</dt><dd>{prompt.action_prompt}</dd>
              <dt>Result</dt><dd>{prompt.result_prompt}</dd>
            </dl>
            <SourceRefs refs={prompt.source_refs} />
          </li>)}</ol>
          : <p>No story-based STAR prompts are available.</p>}
      </section>
      <section aria-label="Missing evidence">
        <h4>Missing evidence</h4>
        {activePack.missing_evidence.length
          ? <ul>{activePack.missing_evidence.map((item, index) => <li key={`${index}-${item.topic}`}>
            <strong>{item.topic}:</strong> {item.reason}
          </li>)}</ul>
          : <p>No missing evidence was reported for this pack.</p>}
      </section>
      <section aria-label="Deterministic export preview">
        <h4>Deterministic export preview</h4>
        <p>The export is the saved structured pack text. It contains no generated answers.</p>
        <pre>{activePack.export_text}</pre>
        <button type="button" onClick={() => downloadInterviewPrepExport(activePack)}>Download deterministic export</button>
      </section>
      <section aria-label="Private mock interview sessions">
        <h4>Private practice session</h4>
        <p>Text answers are stored only in this browser for this profile and job. They are not encrypted and anyone with access to this browser profile can read them. Audio is never requested unless you explicitly start it. By default captured audio stays in memory until you export it. Only a session you explicitly opt in to keeps audio in this browser, under that session's retention setting; audio is never uploaded or added to interview history. Deleting a recording removes its audio, but this browser keeps a profile, job and session reference and a consent generation for this site until you clear this site's browser data, so older tabs cannot restore deleted audio.</p>
        {!activeSessionId && <>
          <fieldset>
            <legend>Select questions</legend>
            {activePack.questions.map(question => <label key={question.id}>
              <input type="checkbox" checked={selectedQuestionIds.includes(question.id)}
                onChange={event => setSelectedQuestionIds(ids => event.target.checked ? [...new Set([...ids, question.id])] : ids.filter(id => id !== question.id))} />
              {question.prompt}
            </label>)}
          </fieldset>
          <label>
            <input type="checkbox" checked={audioOptIn} onChange={event => setAudioOptIn(event.target.checked)} />
            {' '}Keep audio recordings in this browser for this session (off by default; not uploaded)
          </label>
          <label>Keep sessions
            <select value={retentionDays ?? 'forever'} onChange={event => setRetentionDays(event.target.value === 'forever' ? null : Number(event.target.value))}>
              <option value="30">30 days</option><option value="90">90 days</option><option value="365">1 year</option><option value="forever">Until I delete them</option>
            </select>
          </label>
          <button type="button" disabled={!selectedQuestionIds.length} onClick={startMockSession}>{audioOptIn ? 'Start practice session with local audio' : 'Start text-only practice session'}</button>
        </>}
        <LocalFeedbackHistory sessions={sessions} entries={feedbackHistory} />
        {sessions.map(session => <article key={session.id} aria-label={`Practice session ${session.startedAt}`}>
          <h5>{shortDate(session.startedAt)} · prep version {session.packVersion}</h5>
          {session.stoppedAt ? <p>Stopped {shortDate(session.stoppedAt)}</p> : <p role="status">Session in progress · {Math.max(0, Math.floor((sessionClock - Date.parse(session.startedAt)) / 1000))} seconds</p>}
          {session.questions.map(question => {
            const response = session.responses.find(item => item.questionId === question.id);
            return <label key={question.id}>{question.prompt}
              <textarea readOnly={Boolean(session.stoppedAt)}
                value={responseDrafts[session.id]?.[question.id] ?? response?.text ?? ''}
                onChange={event => {
                  setResponseDraft(session.id, question.id, event.target.value);
                  updateResponse(session, question.id, event.target.value);
                }} />
              {response && <small>Saved {shortDate(response.updatedAt)}</small>}
            </label>;
          })}
          {!session.stoppedAt && <button type="button" onClick={() => stopMockSession(session)}>Stop practice session</button>}
          {!session.stoppedAt && session.id === activeSessionId && !recordingActive && <button type="button"
            disabled={Boolean(pendingRecording && matchesCurrentIdentity(pendingRecording))}
            onClick={() => void startAudioRecording(session.id)}>
            {pendingRecording && matchesCurrentIdentity(pendingRecording) ? 'Waiting for microphone permission…' : 'Request microphone and start audio recording'}
          </button>}
          {!session.stoppedAt && recording.current?.request.sessionId === session.id
            && matchesCurrentIdentity(recording.current.request) && <button type="button" onClick={stopAudioRecording}>Stop audio recording</button>}
          {recordingMessage && recordingMessageOwner.current && matchesCurrentIdentity(recordingMessageOwner.current)
            && recordingMessageOwner.current.sessionId === session.id && <p role="status">{recordingMessage}</p>}
          {recordingBlob && recordingBlob.sessionId === session.id && matchesCurrentIdentity(recordingBlob)
            && <button type="button" onClick={() => void exportAudioRecording(session)}>Export audio recording</button>}
          {session.audioPersistence === 'local' && savedAudio[session.id] && <>
            <p role="status">Saved audio in this browser · {kilobytes(savedAudio[session.id].bytes)} · saved {shortDate(savedAudio[session.id].savedAt)} · {savedAudio[session.id].expiresAt ? `kept until ${shortDate(savedAudio[session.id].expiresAt ?? '')}` : 'kept until you delete it'}</p>
            <button type="button" onClick={() => void exportSavedAudio(session)}>Export saved audio</button>
            <button type="button" onClick={() => void deleteSavedAudio(session)}>Delete saved audio</button>
          </>}
          {session.audioPersistence === 'local' && unknownAudio[session.id] && <>
            <p role="status">Saved audio state is unknown in this browser after a failed save. A copy may still be stored. Delete saved audio to clear it; text responses remain saved.</p>
            <button type="button" onClick={() => void deleteSavedAudio(session)}>Delete saved audio</button>
          </>}
          {session.audioPersistence === 'local' && !savedAudio[session.id] && !unknownAudio[session.id] && savingAudioSessionId !== session.id
            && !(recordingBlob && recordingBlob.sessionId === session.id)
            && <p role="status">No audio is saved in this browser for this session.</p>}
          <button type="button" onClick={() => exportMockSession(session)}>Export private session</button>
          <button type="button" onClick={() => removeMockSession(session)}>Delete session</button>
          <SessionFeedback session={session} entry={feedbackHistory.find(entry => entry.sessionId === session.id)}
            onEvaluate={evaluateLocalFeedback} onDelete={removeLocalFeedback}/>
        </article>)}
      </section>
    </article>}
  </section>;
}
