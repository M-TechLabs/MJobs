// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot} from 'react-dom/client';
import {fireEvent, getAllByRole, getByRole, queryByRole, waitFor} from '@testing-library/dom';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';
import {InterviewPreparation, type InterviewPrepPack} from './interview-preparation';
import {PrivateAudioSuperseded, type PrivateAudioRecord} from './private-audio-store';

const pack: InterviewPrepPack = {
  schema_version: 1, pack_id: 'pack-1', pack_version: 1, profile_id: 'profile', profile_version: 'v1',
  job_id: 'job', job_fingerprint: 'fingerprint', created_at: '2026-12-14T12:00:00Z',
  questions: [{id: 'q1', prompt: 'Describe a challenge.', source_refs: []}], talking_points: [], star_prompts: [],
  missing_evidence: [], selected_story_revision_ids: [], export_text: 'Practice prompt',
};
const fetcher = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => String(input).endsWith('/pack-1')
  ? Response.json(pack)
  : Response.json({schema_version: 1, profile_id: 'profile', job_id: 'job', packs: [pack]}));

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return {promise, resolve, reject};
}

function syntheticStream(trackCount = 1) {
  const tracks = Array.from({length: trackCount}, () => {
    const track = new EventTarget() as MediaStreamTrack;
    Object.assign(track, {stop: vi.fn()});
    return track;
  });
  return {stream: {getTracks: () => tracks} as unknown as MediaStream, track: tracks[0], tracks};
}

function installSyntheticRecorder() {
  const instances: Array<{stream: MediaStream; state: RecordingState; ondataavailable: ((event: BlobEvent) => void) | null; onerror: ((event: Event) => void) | null; onstop: (() => void) | null}> = [];
  class SyntheticRecorder extends EventTarget {
    state: RecordingState = 'inactive';
    mimeType = 'audio/webm';
    ondataavailable: ((event: BlobEvent) => void) | null = null;
    onerror: ((event: Event) => void) | null = null;
    onstop: (() => void) | null = null;
    constructor(readonly stream: MediaStream) { super(); instances.push(this); }
    start() { this.state = 'recording'; }
    stop() {
      this.ondataavailable?.({data: new Blob(['synthetic-only'], {type: this.mimeType})} as BlobEvent);
      this.state = 'inactive'; this.onstop?.();
    }
  }
  vi.stubGlobal('MediaRecorder', SyntheticRecorder);
  return instances;
}

function scopedFetcher(profileId: string, jobId: string, scopedPack: InterviewPrepPack) {
  return vi.fn(async (input: RequestInfo | URL) => String(input).endsWith(`/${scopedPack.pack_id}`)
    ? Response.json(scopedPack)
    : Response.json({schema_version: 1, profile_id: profileId, job_id: jobId, packs: [scopedPack]}));
}

async function startTextSession(container: HTMLElement) {
  await waitFor(() => getByRole(container, 'checkbox', {name: 'Describe a challenge.'}));
  await act(async () => fireEvent.click(getByRole(container, 'checkbox', {name: 'Describe a challenge.'})));
  await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Start text-only practice session'})));
  await waitFor(() => getByRole(container, 'textbox', {name: 'Describe a challenge.'}));
}

beforeEach(() => vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true));
afterEach(() => { document.body.innerHTML = ''; localStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

describe('mock interview session UI', () => {
  it('starts, autosaves text, stops, and reloads a private selected-question session', async () => {
    const container = document.createElement('div'); document.body.append(container);
    let root = createRoot(container);
    const storage = localStorage;
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={storage} fetcher={fetcher}/>));
      await act(async () => fireEvent.click(getByRole(container, 'checkbox', {name: 'Describe a challenge.'})));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Start text-only practice session'})));
      const answer = await waitFor(() => getByRole(container, 'textbox', {name: 'Describe a challenge.'}) as HTMLTextAreaElement);
      await act(async () => fireEvent.change(answer, {target: {value: 'I resolved a deployment issue.'}}));
      let saved = JSON.parse(storage.getItem('mjobs.mock-interview.v1:profile:job') || '[]');
      expect(saved[0].responses[0].text).toBe('I resolved a deployment issue.');
      expect(saved[0].stoppedAt).toBeNull();
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Stop practice session'})));
      saved = JSON.parse(storage.getItem('mjobs.mock-interview.v1:profile:job') || '[]');
      expect(saved[0].stoppedAt).toEqual(expect.any(String));
      expect(container.textContent).toContain('Audio is never requested unless you explicitly start it');
      expect(fetcher.mock.calls.every(([, init]) => !init?.body)).toBe(true);
      await act(async () => root.unmount());
      root = createRoot(container);
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={storage} fetcher={fetcher}/>));
      expect((await waitFor(() => getByRole(container, 'textbox', {name: /^Describe a challenge\./})) as HTMLTextAreaElement).value)
        .toBe('I resolved a deployment issue.');
    } finally { if (root) await act(async () => root.unmount()); container.remove(); }
  });

  it('keeps the session visibly unstarted when local persistence fails', async () => {
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    const brokenStorage = {getItem: () => null, setItem: () => {throw new Error('quota exceeded');}, removeItem: () => undefined};
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={brokenStorage} fetcher={fetcher}/>));
      await act(async () => fireEvent.click(getByRole(container, 'checkbox', {name: 'Describe a challenge.'})));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Start text-only practice session'})));
      expect(getByRole(container, 'alert').textContent).toContain('quota exceeded');
      expect(container.textContent).not.toContain('Session in progress');
    } finally { await act(async () => root.unmount()); container.remove(); }
  });

  it('keeps an unsaved draft in memory and on screen after a later storage failure', async () => {
    let writeCount = 0;
    const failingStorage = {
      getItem: (key: string) => localStorage.getItem(key),
      setItem: (key: string, value: string) => {
        if (writeCount++ > 0) throw new Error('quota exceeded');
        localStorage.setItem(key, value);
      },
      removeItem: (key: string) => localStorage.removeItem(key),
    };
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={failingStorage} fetcher={fetcher}/>));
      await act(async () => fireEvent.click(getByRole(container, 'checkbox', {name: 'Describe a challenge.'})));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Start text-only practice session'})));
      const answer = getByRole(container, 'textbox', {name: 'Describe a challenge.'}) as HTMLTextAreaElement;
      await act(async () => fireEvent.change(answer, {target: {value: 'Keep this visible while storage is unavailable.'}}));
      expect(getByRole(container, 'alert').textContent).toContain('quota exceeded');
      expect(answer.value).toBe('Keep this visible while storage is unavailable.');
      expect(JSON.parse(localStorage.getItem('mjobs.mock-interview.v1:profile:job') || '[]')[0].responses).toEqual([]);
    } finally { await act(async () => root.unmount()); container.remove(); }
  });

  it('keeps saved text when microphone permission is denied', async () => {
    const original = navigator.mediaDevices;
    const getUserMedia = vi.fn().mockRejectedValue(new DOMException('denied', 'NotAllowedError'));
    vi.stubGlobal('MediaRecorder', class {});
    Object.defineProperty(navigator, 'mediaDevices', {configurable: true, value: {
      getUserMedia,
    }});
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={fetcher}/>));
      expect(getUserMedia).not.toHaveBeenCalled();
      await act(async () => fireEvent.click(getByRole(container, 'checkbox', {name: 'Describe a challenge.'})));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Start text-only practice session'})));
      await act(async () => fireEvent.change(getByRole(container, 'textbox', {name: 'Describe a challenge.'}), {target: {value: 'Text survives.'}}));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Request microphone and start audio recording'})));
      await waitFor(() => expect(getAllByRole(container, 'status').some(node => node.textContent?.includes('permission was denied'))).toBe(true));
      expect(getUserMedia).toHaveBeenCalledWith({audio: true, video: false});
      expect(JSON.parse(localStorage.getItem('mjobs.mock-interview.v1:profile:job') || '[]')[0].responses[0].text).toBe('Text survives.');
    } finally {
      await act(async () => root.unmount()); container.remove();
      Object.defineProperty(navigator, 'mediaDevices', {configurable: true, value: original});
    }
  });

  it('reports absent media APIs without requesting permission or altering text history', async () => {
    const original = navigator.mediaDevices;
    Object.defineProperty(navigator, 'mediaDevices', {configurable: true, value: undefined});
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={fetcher}/>));
      await act(async () => fireEvent.click(getByRole(container, 'checkbox', {name: 'Describe a challenge.'})));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Start text-only practice session'})));
      await act(async () => fireEvent.change(getByRole(container, 'textbox', {name: 'Describe a challenge.'}), {target: {value: 'Still saved.'}}));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Request microphone and start audio recording'})));
      expect(getAllByRole(container, 'status').some(node => node.textContent?.includes('unavailable in this browser'))).toBe(true);
      expect(JSON.parse(localStorage.getItem('mjobs.mock-interview.v1:profile:job') || '[]')[0].responses[0].text).toBe('Still saved.');
    } finally {
      await act(async () => root.unmount()); container.remove();
      Object.defineProperty(navigator, 'mediaDevices', {configurable: true, value: original});
    }
  });

  it('records synthetic audio only after opt-in and exposes a local export on stop', async () => {
    const original = navigator.mediaDevices;
    const track = new EventTarget() as MediaStreamTrack;
    Object.assign(track, {stop: vi.fn()});
    const stream = {getTracks: () => [track]} as unknown as MediaStream;
    const getUserMedia = vi.fn().mockResolvedValue(stream);
    Object.defineProperty(navigator, 'mediaDevices', {configurable: true, value: {getUserMedia}});
    class SyntheticRecorder extends EventTarget {
      state: RecordingState = 'inactive';
      mimeType = 'audio/webm';
      ondataavailable: ((event: BlobEvent) => void) | null = null;
      onerror: ((event: Event) => void) | null = null;
      onstop: (() => void) | null = null;
      start() { this.state = 'recording'; }
      stop() {
        this.ondataavailable?.({data: new Blob(['synthetic-only'], {type: this.mimeType})} as BlobEvent);
        this.state = 'inactive'; this.onstop?.();
      }
    }
    vi.stubGlobal('MediaRecorder', SyntheticRecorder);
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={fetcher}/>));
      expect(getUserMedia).not.toHaveBeenCalled();
      await act(async () => fireEvent.click(getByRole(container, 'checkbox', {name: 'Describe a challenge.'})));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Start text-only practice session'})));
      await act(async () => fireEvent.change(getByRole(container, 'textbox', {name: 'Describe a challenge.'}), {target: {value: 'Saved text.'}}));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Request microphone and start audio recording'})));
      await waitFor(() => expect(getAllByRole(container, 'status').some(node => node.textContent?.includes('Microphone recording is active'))).toBe(true));
      expect(getUserMedia).toHaveBeenCalledWith({audio: true, video: false});
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Stop audio recording'})));
      expect(getAllByRole(container, 'status').some(node => node.textContent?.includes('not been uploaded or saved in interview history'))).toBe(true);
      expect(getByRole(container, 'button', {name: 'Export audio recording'})).toBeTruthy();
      const saved = localStorage.getItem('mjobs.mock-interview.v1:profile:job') || '';
      expect(saved).toContain('Saved text.');
      expect(saved).not.toContain('synthetic-only');
    } finally {
      await act(async () => root.unmount()); container.remove();
      Object.defineProperty(navigator, 'mediaDevices', {configurable: true, value: original});
    }
  });

  it('retains a synthetic interrupted clip for explicit local export while preserving text', async () => {
    const original = navigator.mediaDevices;
    const track = new EventTarget() as MediaStreamTrack;
    Object.assign(track, {stop: vi.fn(), addEventListener: EventTarget.prototype.addEventListener});
    const stream = {getTracks: () => [track]} as unknown as MediaStream;
    Object.defineProperty(navigator, 'mediaDevices', {configurable: true, value: {getUserMedia: vi.fn().mockResolvedValue(stream)}});
    class SyntheticRecorder extends EventTarget {
      state: RecordingState = 'inactive';
      mimeType = 'audio/webm';
      ondataavailable: ((event: BlobEvent) => void) | null = null;
      onerror: ((event: Event) => void) | null = null;
      onstop: (() => void) | null = null;
      start() { this.state = 'recording'; }
      stop() {
        this.ondataavailable?.({data: new Blob(['synthetic-audio'], {type: this.mimeType})} as BlobEvent);
        this.state = 'inactive'; this.onstop?.();
      }
    }
    vi.stubGlobal('MediaRecorder', SyntheticRecorder);
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={fetcher}/>));
      await act(async () => fireEvent.click(getByRole(container, 'checkbox', {name: 'Describe a challenge.'})));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Start text-only practice session'})));
      await act(async () => fireEvent.change(getByRole(container, 'textbox', {name: 'Describe a challenge.'}), {target: {value: 'Text is durable.'}}));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Request microphone and start audio recording'})));
      await waitFor(() => expect(getAllByRole(container, 'status').some(node => node.textContent?.includes('Microphone recording is active'))).toBe(true));
      await act(async () => track.dispatchEvent(new Event('ended')));
      await waitFor(() => expect(getAllByRole(container, 'status').some(node => node.textContent?.includes('stopped unexpectedly'))).toBe(true));
      expect(getByRole(container, 'button', {name: 'Export audio recording'})).toBeTruthy();
      expect(JSON.parse(localStorage.getItem('mjobs.mock-interview.v1:profile:job') || '[]')[0].responses[0].text).toBe('Text is durable.');
    } finally {
      await act(async () => root.unmount()); container.remove();
      Object.defineProperty(navigator, 'mediaDevices', {configurable: true, value: original});
      vi.unstubAllGlobals();
    }
  });

  it('allows only one pending microphone grant after two synchronous clicks', async () => {
    const original = navigator.mediaDevices;
    const permission = deferred<MediaStream>();
    const {stream} = syntheticStream();
    const getUserMedia = vi.fn(() => permission.promise);
    Object.defineProperty(navigator, 'mediaDevices', {configurable: true, value: {getUserMedia}});
    const recorderInstances = installSyntheticRecorder();
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={fetcher}/>));
      await startTextSession(container);
      const start = getByRole(container, 'button', {name: 'Request microphone and start audio recording'});
      await act(async () => { fireEvent.click(start); fireEvent.click(start); });
      expect(getUserMedia).toHaveBeenCalledTimes(1);
      expect((getByRole(container, 'button', {name: 'Waiting for microphone permission…'}) as HTMLButtonElement).disabled).toBe(true);
      await act(async () => permission.resolve(stream));
      await waitFor(() => expect(getAllByRole(container, 'status').some(node => node.textContent?.includes('Microphone recording is active'))).toBe(true));
      expect(recorderInstances).toHaveLength(1);
      expect(recorderInstances[0].stream).toBe(stream);
    } finally {
      await act(async () => root.unmount()); container.remove();
      Object.defineProperty(navigator, 'mediaDevices', {configurable: true, value: original});
    }
  });

  it('switches scope while permission is pending, stops the stale grant, and records in the new scope', async () => {
    const original = navigator.mediaDevices;
    const firstPermission = deferred<MediaStream>();
    const secondPermission = deferred<MediaStream>();
    const stale = syntheticStream(2);
    const current = syntheticStream();
    const getUserMedia = vi.fn().mockImplementationOnce(() => firstPermission.promise)
      .mockImplementationOnce(() => secondPermission.promise);
    Object.defineProperty(navigator, 'mediaDevices', {configurable: true, value: {getUserMedia}});
    const recorderInstances = installSyntheticRecorder();
    const otherPack = {...pack, pack_id: 'pack-b', profile_id: 'profile-b', job_id: 'job-b'};
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={scopedFetcher('profile', 'job', pack)}/>));
      await startTextSession(container);
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Request microphone and start audio recording'})));

      await act(async () => root.render(<InterviewPreparation profileId="profile-b" jobId="job-b" packs={[otherPack]} sessionStorage={localStorage} fetcher={scopedFetcher('profile-b', 'job-b', otherPack)}/>));
      await startTextSession(container);
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Request microphone and start audio recording'})));
      expect(getUserMedia).toHaveBeenCalledTimes(2);
      await act(async () => secondPermission.resolve(current.stream));
      await waitFor(() => expect(getAllByRole(container, 'status').some(node => node.textContent?.includes('Microphone recording is active'))).toBe(true));

      await act(async () => firstPermission.resolve(stale.stream));
      stale.tracks.forEach(track => expect(track.stop).toHaveBeenCalledTimes(1));
      expect(current.track.stop).not.toHaveBeenCalled();
      expect(recorderInstances).toHaveLength(1);
      expect(recorderInstances[0].stream).toBe(current.stream);
      expect(getAllByRole(container, 'status').some(node => node.textContent?.includes('The session ended before microphone permission completed'))).toBe(false);
      expect(getByRole(container, 'button', {name: 'Stop audio recording'})).toBeTruthy();
    } finally {
      await act(async () => root.unmount()); container.remove();
      Object.defineProperty(navigator, 'mediaDevices', {configurable: true, value: original});
    }
  });

  it('stops a grant that arrives after component unmount without showing stale state', async () => {
    const original = navigator.mediaDevices;
    const permission = deferred<MediaStream>();
    const stale = syntheticStream();
    Object.defineProperty(navigator, 'mediaDevices', {configurable: true, value: {getUserMedia: vi.fn(() => permission.promise)}});
    installSyntheticRecorder();
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={fetcher}/>));
      await startTextSession(container);
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Request microphone and start audio recording'})));
      await act(async () => root.unmount());
      await act(async () => permission.resolve(stale.stream));
      expect(stale.track.stop).toHaveBeenCalledTimes(1);
      expect(container.textContent).toBe('');
    } finally {
      container.remove();
      Object.defineProperty(navigator, 'mediaDevices', {configurable: true, value: original});
    }
  });

  it('ignores a stale permission rejection while a new profile recording is active', async () => {
    const original = navigator.mediaDevices;
    const firstPermission = deferred<MediaStream>();
    const secondPermission = deferred<MediaStream>();
    const current = syntheticStream();
    const getUserMedia = vi.fn().mockImplementationOnce(() => firstPermission.promise)
      .mockImplementationOnce(() => secondPermission.promise);
    Object.defineProperty(navigator, 'mediaDevices', {configurable: true, value: {getUserMedia}});
    installSyntheticRecorder();
    const otherPack = {...pack, pack_id: 'pack-b', profile_id: 'profile-b', job_id: 'job-b'};
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={scopedFetcher('profile', 'job', pack)}/>));
      await startTextSession(container);
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Request microphone and start audio recording'})));

      await act(async () => root.render(<InterviewPreparation profileId="profile-b" jobId="job-b" packs={[otherPack]} sessionStorage={localStorage} fetcher={scopedFetcher('profile-b', 'job-b', otherPack)}/>));
      await startTextSession(container);
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Request microphone and start audio recording'})));
      await act(async () => secondPermission.resolve(current.stream));
      await waitFor(() => expect(getAllByRole(container, 'status').some(node => node.textContent?.includes('Microphone recording is active'))).toBe(true));

      await act(async () => firstPermission.reject(new DOMException('denied', 'NotAllowedError')));
      expect(getAllByRole(container, 'status').some(node => node.textContent?.includes('permission was denied'))).toBe(false);
      expect(getAllByRole(container, 'status').some(node => node.textContent?.includes('Microphone recording is active'))).toBe(true);
      expect(current.track.stop).not.toHaveBeenCalled();
      expect(getByRole(container, 'button', {name: 'Stop audio recording'})).toBeTruthy();
    } finally {
      await act(async () => root.unmount()); container.remove();
      Object.defineProperty(navigator, 'mediaDevices', {configurable: true, value: original});
    }
  });

  it('binds synthetic audio to one profile/job/session through A-B-A and deletion', async () => {
    const original = navigator.mediaDevices;
    const {stream, track} = syntheticStream();
    const getUserMedia = vi.fn().mockResolvedValue(stream);
    Object.defineProperty(navigator, 'mediaDevices', {configurable: true, value: {getUserMedia}});
    const recorderInstances = installSyntheticRecorder();
    const createObjectURL = vi.fn(() => 'blob:synthetic-interview');
    const revokeObjectURL = vi.fn();
    vi.stubGlobal('URL', Object.assign(class SyntheticURL extends URL {}, {createObjectURL, revokeObjectURL}) as typeof URL);
    const linkClick = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
    const otherPack = {...pack, pack_id: 'pack-b', profile_id: 'profile-b', job_id: 'job-b'};
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={scopedFetcher('profile', 'job', pack)}/>));
      await startTextSession(container);
      await act(async () => fireEvent.change(getByRole(container, 'textbox', {name: 'Describe a challenge.'}), {target: {value: 'Recovered after the profile round-trip.'}}));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Request microphone and start audio recording'})));
      await waitFor(() => expect(getAllByRole(container, 'status').some(node => node.textContent?.includes('Microphone recording is active'))).toBe(true));
      const lateData = recorderInstances[0].ondataavailable!;
      const lateStop = recorderInstances[0].onstop!;
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Stop audio recording'})));
      expect(getByRole(container, 'button', {name: 'Export audio recording'})).toBeTruthy();
      await act(async () => {
        fireEvent.click(getByRole(container, 'button', {name: 'Export audio recording'}));
        root.render(<InterviewPreparation profileId="profile-b" jobId="job-b" packs={[otherPack]} sessionStorage={localStorage} fetcher={scopedFetcher('profile-b', 'job-b', otherPack)}/>);
      });
      expect(linkClick).toHaveBeenCalledTimes(1);
      expect(revokeObjectURL).toHaveBeenCalledWith('blob:synthetic-interview');
      expect(track.stop).toHaveBeenCalled();
      expect(queryByRole(container, 'button', {name: 'Export audio recording'})).toBeNull();
      await act(async () => {
        lateData({data: new Blob(['late-synthetic'], {type: 'audio/webm'})} as BlobEvent);
        lateStop();
      });
      expect(queryByRole(container, 'button', {name: 'Export audio recording'})).toBeNull();

      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={scopedFetcher('profile', 'job', pack)}/>));
      const recoveredAnswer = await waitFor(() => getByRole(
        container, 'textbox', {name: /Describe a challenge\./},
      ) as HTMLTextAreaElement);
      expect(recoveredAnswer.value).toBe('Recovered after the profile round-trip.');
      expect(queryByRole(container, 'button', {name: 'Export audio recording'})).toBeNull();
      const historyKey = 'mjobs.mock-interview.v1:profile:job';
      expect(localStorage.getItem(historyKey)).not.toContain('late-synthetic');
      expect(localStorage.getItem(historyKey)).not.toContain('synthetic-only');
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Delete session'})));
      expect(localStorage.getItem(historyKey)).toBeNull();
    } finally {
      await act(async () => root.unmount()); container.remove();
      Object.defineProperty(navigator, 'mediaDevices', {configurable: true, value: original});
    }
  });

  it('stops a late grant from a replaced session without disturbing its successor text', async () => {
    const original = navigator.mediaDevices;
    const permission = deferred<MediaStream>();
    const stale = syntheticStream();
    const getUserMedia = vi.fn(() => permission.promise);
    Object.defineProperty(navigator, 'mediaDevices', {configurable: true, value: {getUserMedia}});
    const recorderInstances = installSyntheticRecorder();
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={fetcher}/>));
      await startTextSession(container);
      const predecessorText = 'Predecessor session text remains read only.';
      await act(async () => fireEvent.change(
        getByRole(container, 'textbox', {name: 'Describe a challenge.'}),
        {target: {value: predecessorText}},
      ));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Request microphone and start audio recording'})));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Stop practice session'})));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Start text-only practice session'})));
      const answer = getByRole(container, 'textbox', {name: 'Describe a challenge.'}) as HTMLTextAreaElement;
      await act(async () => fireEvent.change(answer, {target: {value: 'Successor session text remains available.'}}));
      await act(async () => permission.resolve(stale.stream));
      const sessions = getAllByRole(container, 'article', {name: /^Practice session /});
      expect(sessions).toHaveLength(2);
      const predecessor = sessions.find(session => session.textContent?.includes('Stopped '))!;
      const successor = sessions.find(session => session.textContent?.includes('Session in progress'))!;
      const predecessorAnswer = getByRole(predecessor, 'textbox', {name: /^Describe a challenge\./}) as HTMLTextAreaElement;
      expect(predecessorAnswer.readOnly).toBe(true);
      expect(predecessorAnswer.value).toBe(predecessorText);
      const successorAnswer = getByRole(successor, 'textbox', {name: /^Describe a challenge\./}) as HTMLTextAreaElement;
      expect(successorAnswer.readOnly).toBe(false);
      expect(successorAnswer.value).toBe('Successor session text remains available.');
      expect(stale.track.stop).toHaveBeenCalledTimes(1);
      expect(recorderInstances).toHaveLength(0);
      expect(getAllByRole(container, 'status').some(node => node.textContent?.includes('Microphone recording is active'))).toBe(false);
      expect(queryByRole(container, 'button', {name: 'Export audio recording'})).toBeNull();
      const saved = JSON.parse(localStorage.getItem('mjobs.mock-interview.v1:profile:job') || '[]');
      expect(saved).toHaveLength(2);
      expect(saved.find((session: {stoppedAt: string | null}) => session.stoppedAt === null).responses[0].text)
        .toBe('Successor session text remains available.');
    } finally {
      await act(async () => root.unmount()); container.remove();
      Object.defineProperty(navigator, 'mediaDevices', {configurable: true, value: original});
    }
  });
});

type AudioScope = {profileId: string; jobId: string; sessionId: string};
function memoryAudioStore(options: {available?: boolean; putGate?: Promise<void>; putError?: Error} = {}) {
  const rows = new Map<string, PrivateAudioRecord>();
  const boundaries = new Map<string, number>();
  const restored: string[] = [];
  const control: {readback?: 'mismatch' | 'error'; beforeReadback?: () => void; gateNextGet?: Promise<void>;
    gateFaultedRead?: Promise<void>; gateCompensate?: Promise<void>; compensateFails?: boolean} = {};
  // A readback fault applies only to the read that follows a put, never to the pre-save snapshot read.
  let pendingFault: 'mismatch' | 'error' | undefined;
  const keyOf = (scope: AudioScope) => JSON.stringify([scope.profileId, scope.jobId, scope.sessionId]);
  const boundaryOf = (scope: AudioScope) => JSON.stringify(['boundary', scope.profileId, scope.jobId, scope.sessionId]);
  const generationOf = (scope: AudioScope) => boundaries.get(boundaryOf(scope)) ?? 0;
  return {
    rows,
    restored,
    control,
    available: vi.fn(() => options.available ?? true),
    generation: vi.fn(async (scope: AudioScope) => generationOf(scope)),
    // Like IndexedDB, a write is applied when issued; the gate only delays its reported completion.
    put: vi.fn(async (record: PrivateAudioRecord, generation: number) => {
      if (options.putError) throw options.putError;
      if (generationOf(record) !== generation) throw new PrivateAudioSuperseded();
      rows.set(keyOf(record), record);
      pendingFault = control.readback;
      await options.putGate;
    }),
    get: vi.fn(async (scope: AudioScope) => {
      if (control.gateNextGet) { const gate = control.gateNextGet; control.gateNextGet = undefined; await gate; }
      const row = rows.get(keyOf(scope)) ?? null;
      const fault = pendingFault;
      pendingFault = undefined;
      if (fault && control.gateFaultedRead) await control.gateFaultedRead;
      if (fault) control.beforeReadback?.();
      if (fault === 'error') throw new Error('readback unavailable');
      if (fault === 'mismatch' && row) return {...row, bytes: row.bytes + 1};
      return row;
    }),
    forget: vi.fn(async (scope: AudioScope, expectedVersion: string | null) => {
      const current = rows.get(keyOf(scope));
      const generation = generationOf(scope);
      if (expectedVersion !== null && current && current.version !== expectedVersion) return {removed: false, generation};
      if (current) rows.delete(keyOf(scope));
      boundaries.set(boundaryOf(scope), generation + 1);
      return {removed: Boolean(current), generation: generation + 1};
    }),
    compensate: vi.fn(async (scope: AudioScope, expectedVersion: string, previous: PrivateAudioRecord | null, generation: number) => {
      if (control.gateCompensate) { const gate = control.gateCompensate; control.gateCompensate = undefined; await gate; }
      if (control.compensateFails) throw new Error('compensation unavailable');
      const current = rows.get(keyOf(scope));
      if (!current || current.version !== expectedVersion) return 'skipped';
      // Mirrors the store: restore only while the generation that authorized the prior clip is still current.
      if (previous && generationOf(scope) === generation) { rows.set(keyOf(scope), previous); restored.push(previous.version); return 'restored'; }
      rows.delete(keyOf(scope));
      return 'removed';
    }),
    reconcile: vi.fn(async (profileId: string, jobId: string, kept: ReadonlySet<string>, now: number) =>
      [...rows.values()].filter(row => row.profileId === profileId && row.jobId === jobId && kept.has(row.sessionId)
        && (row.expiresAt === null || Date.parse(row.expiresAt) > now))
        .map(({blob: _blob, ...meta}) => meta)),
  };
}

function stubMicrophone(grant: boolean) {
  const original = navigator.mediaDevices;
  const {stream} = syntheticStream();
  const getUserMedia = grant
    ? vi.fn().mockResolvedValue(stream)
    : vi.fn().mockRejectedValue(new DOMException('denied', 'NotAllowedError'));
  Object.defineProperty(navigator, 'mediaDevices', {configurable: true, value: {getUserMedia}});
  const recorders = installSyntheticRecorder();
  return {getUserMedia, recorders, restore: () => Object.defineProperty(navigator, 'mediaDevices', {configurable: true, value: original})};
}

async function startDurableSession(container: HTMLElement) {
  await waitFor(() => getByRole(container, 'checkbox', {name: 'Describe a challenge.'}));
  await act(async () => fireEvent.click(getByRole(container, 'checkbox', {name: 'Describe a challenge.'})));
  await act(async () => fireEvent.click(getByRole(container, 'checkbox', {name: /Keep audio recordings in this browser/})));
  await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Start practice session with local audio'})));
  await waitFor(() => getByRole(container, 'textbox', {name: 'Describe a challenge.'}));
}

function statusText(container: HTMLElement) {
  return Array.from(container.querySelectorAll('[role="status"]'), node => node.textContent ?? '');
}

describe('durable private audio (synthetic media only)', () => {
  const key = 'mjobs.mock-interview.v1:profile:job';

  it('keeps audio volatile by default and never touches durable storage', async () => {
    const mic = stubMicrophone(true);
    const store = memoryAudioStore();
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} privateAudio={store} fetcher={fetcher}/>));
      expect(getByRole(container, 'checkbox', {name: /Keep audio recordings in this browser/}) as HTMLInputElement).toBeTruthy();
      expect((getByRole(container, 'checkbox', {name: /Keep audio recordings in this browser/}) as HTMLInputElement).checked).toBe(false);
      await startTextSession(container);
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Request microphone and start audio recording'})));
      await waitFor(() => expect(statusText(container).some(text => text.includes('Microphone recording is active'))).toBe(true));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Stop audio recording'})));
      expect(statusText(container).some(text => text.includes('not been uploaded or saved in interview history'))).toBe(true);
      expect(store.put).not.toHaveBeenCalled();
      expect(store.reconcile).toHaveBeenCalled();
      expect(statusText(container).some(text => text.includes('Saved audio in this browser'))).toBe(false);
    } finally {
      await act(async () => root.unmount()); container.remove(); mic.restore();
    }
  });

  it('stores opted-in audio durably, verifies it on reopen, and exports it from the private store', async () => {
    const mic = stubMicrophone(true);
    const store = memoryAudioStore();
    const createObjectURL = vi.fn(() => 'blob:durable-interview');
    const originalCreate = Object.getOwnPropertyDescriptor(URL, 'createObjectURL');
    const originalRevoke = Object.getOwnPropertyDescriptor(URL, 'revokeObjectURL');
    Object.defineProperty(URL, 'createObjectURL', {configurable: true, value: createObjectURL});
    Object.defineProperty(URL, 'revokeObjectURL', {configurable: true, value: vi.fn()});
    const linkClick = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
    const container = document.createElement('div'); document.body.append(container);
    let root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} privateAudio={store} fetcher={fetcher}/>));
      await startDurableSession(container);
      await act(async () => fireEvent.change(getByRole(container, 'textbox', {name: /Describe a challenge\./}), {target: {value: 'Durable text answer.'}}));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Request microphone and start audio recording'})));
      await waitFor(() => expect(statusText(container).some(text => text.includes('Microphone recording is active'))).toBe(true));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Stop audio recording'})));
      await waitFor(() => expect(statusText(container).some(text => text.includes('Audio saved in this browser only'))).toBe(true));
      expect(store.put).toHaveBeenCalledWith(expect.objectContaining({
        profileId: 'profile', jobId: 'job', mimeType: 'audio/webm', bytes: 'synthetic-only'.length, expiresAt: expect.any(String),
      }), expect.any(Number));
      const sessionId = JSON.parse(localStorage.getItem(key) ?? '[]')[0].id as string;
      expect(store.put.mock.calls[0][0].sessionId).toBe(sessionId);
      expect(localStorage.getItem(key)).not.toContain('synthetic-only');

      // Reopen: the stored clip is re-verified from the private store, not from component memory.
      await act(async () => root.unmount());
      root = createRoot(container);
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} privateAudio={store} fetcher={fetcher}/>));
      await waitFor(() => expect(statusText(container).some(text => text.includes('Saved audio in this browser'))).toBe(true));
      expect(store.reconcile).toHaveBeenLastCalledWith('profile', 'job', new Set([sessionId]), expect.any(Number));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Export saved audio'})));
      await waitFor(() => expect(createObjectURL).toHaveBeenCalledTimes(1));
      expect(linkClick).toHaveBeenCalledTimes(1);
    } finally {
      await act(async () => root.unmount()); container.remove(); mic.restore(); linkClick.mockRestore();
      if (originalCreate) Object.defineProperty(URL, 'createObjectURL', originalCreate);
      if (originalRevoke) Object.defineProperty(URL, 'revokeObjectURL', originalRevoke);
    }
  });

  it('fails closed before any microphone request when durable storage is unavailable', async () => {
    const mic = stubMicrophone(true);
    const store = memoryAudioStore({available: false});
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} privateAudio={store} fetcher={fetcher}/>));
      await waitFor(() => getByRole(container, 'checkbox', {name: 'Describe a challenge.'}));
      await act(async () => fireEvent.click(getByRole(container, 'checkbox', {name: 'Describe a challenge.'})));
      await act(async () => fireEvent.click(getByRole(container, 'checkbox', {name: /Keep audio recordings in this browser/})));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Start practice session with local audio'})));
      expect(getByRole(container, 'alert').textContent).toContain('Durable local audio storage is unavailable');
      expect(localStorage.getItem(key)).toBeNull();
      expect(mic.getUserMedia).not.toHaveBeenCalled();
    } finally {
      await act(async () => root.unmount()); container.remove(); mic.restore();
    }
  });

  it('keeps typed text and reports no saved audio when the durable write fails', async () => {
    const mic = stubMicrophone(true);
    const store = memoryAudioStore({putError: new Error('quota exceeded')});
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} privateAudio={store} fetcher={fetcher}/>));
      await startDurableSession(container);
      await act(async () => fireEvent.change(getByRole(container, 'textbox', {name: /Describe a challenge\./}), {target: {value: 'Typed before a failed save.'}}));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Request microphone and start audio recording'})));
      await waitFor(() => expect(statusText(container).some(text => text.includes('Microphone recording is active'))).toBe(true));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Stop audio recording'})));
      await waitFor(() => expect(statusText(container).some(text => text.includes('could not be saved in this browser'))).toBe(true));
      expect(statusText(container).some(text => text.includes('Saved audio in this browser'))).toBe(false);
      expect(getByRole(container, 'textbox', {name: /Describe a challenge\./}) as HTMLTextAreaElement).toBeTruthy();
      expect(localStorage.getItem(key)).toContain('Typed before a failed save.');
      expect(getByRole(container, 'button', {name: 'Export audio recording'})).toBeTruthy();
    } finally {
      await act(async () => root.unmount()); container.remove(); mic.restore();
    }
  });

  it('reports no record and keeps text when microphone permission is denied for a durable session', async () => {
    const mic = stubMicrophone(false);
    const store = memoryAudioStore();
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} privateAudio={store} fetcher={fetcher}/>));
      await startDurableSession(container);
      await act(async () => fireEvent.change(getByRole(container, 'textbox', {name: /Describe a challenge\./}), {target: {value: 'Kept after denial.'}}));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Request microphone and start audio recording'})));
      await waitFor(() => expect(statusText(container).some(text => text.includes('Microphone permission was denied'))).toBe(true));
      expect(store.put).not.toHaveBeenCalled();
      expect(statusText(container).some(text => text.includes('No audio is saved in this browser for this session.'))).toBe(true);
      expect(localStorage.getItem(key)).toContain('Kept after denial.');
    } finally {
      await act(async () => root.unmount()); container.remove(); mic.restore();
    }
  });

  it('deleting a session while its durable write is pending leaves no clip behind', async () => {
    const mic = stubMicrophone(true);
    const gate = deferred<void>();
    const store = memoryAudioStore({putGate: gate.promise});
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} privateAudio={store} fetcher={fetcher}/>));
      await startDurableSession(container);
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Request microphone and start audio recording'})));
      await waitFor(() => expect(statusText(container).some(text => text.includes('Microphone recording is active'))).toBe(true));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Stop audio recording'})));
      expect(store.put).toHaveBeenCalledTimes(1);
      expect(store.rows.size).toBe(1);
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Delete session'})));
      expect(store.forget).toHaveBeenCalledTimes(1);
      await act(async () => gate.resolve());
      await waitFor(() => expect(statusText(container).some(text => text.includes('Audio saved in this browser only'))).toBe(false));
      expect(store.rows.size).toBe(0);
      expect(localStorage.getItem(key)).toBeNull();
    } finally {
      await act(async () => root.unmount()); container.remove(); mic.restore();
    }
  });

  it('removes a write that completes after a profile switch and never shows it in the new scope', async () => {
    const mic = stubMicrophone(true);
    const gate = deferred<void>();
    const store = memoryAudioStore({putGate: gate.promise});
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    const otherPack = {...pack, pack_id: 'pack-b', profile_id: 'profile-b', job_id: 'job-b'};
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} privateAudio={store} fetcher={scopedFetcher('profile', 'job', pack)}/>));
      await startDurableSession(container);
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Request microphone and start audio recording'})));
      await waitFor(() => expect(statusText(container).some(text => text.includes('Microphone recording is active'))).toBe(true));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Stop audio recording'})));
      await act(async () => root.render(<InterviewPreparation profileId="profile-b" jobId="job-b" packs={[otherPack]} sessionStorage={localStorage} privateAudio={store} fetcher={scopedFetcher('profile-b', 'job-b', otherPack)}/>));
      await act(async () => gate.resolve());
      await waitFor(() => expect(store.compensate).toHaveBeenCalledWith(expect.objectContaining({profileId: 'profile', jobId: 'job'}), expect.any(String), null, expect.any(Number)));
      expect(store.rows.size).toBe(0);
      expect(statusText(container).some(text => text.includes('Saved audio in this browser'))).toBe(false);
    } finally {
      await act(async () => root.unmount()); container.remove(); mic.restore();
    }
  });
});

describe('durable audio readback failures and interruption (synthetic media only)', () => {
  const key = 'mjobs.mock-interview.v1:profile:job';

  async function recordOnce(container: HTMLElement) {
    await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Request microphone and start audio recording'})));
    await waitFor(() => expect(statusText(container).some(text => text.includes('Microphone recording is active'))).toBe(true));
    await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Stop audio recording'})));
  }

  it.each(['mismatch', 'error'] as const)('removes a committed clip whose readback is %s, shows no saved clip, and recovers on a later save', async mode => {
    const mic = stubMicrophone(true);
    const store = memoryAudioStore();
    const container = document.createElement('div'); document.body.append(container);
    let root = createRoot(container);
    const render = () => act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} privateAudio={store} fetcher={fetcher}/>));
    try {
      await render();
      await startDurableSession(container);
      store.control.readback = mode;
      await recordOnce(container);
      await waitFor(() => expect(statusText(container).some(text => text.includes('could not be saved in this browser'))).toBe(true));
      // Causal: the committed row written by put was removed after the failed verification.
      expect(store.put).toHaveBeenCalledTimes(1);
      expect(store.compensate).toHaveBeenCalledWith(expect.objectContaining({profileId: 'profile', jobId: 'job'}), expect.any(String), null, expect.any(Number));
      expect(store.rows.size).toBe(0);
      expect(statusText(container).some(text => text.includes('Saved audio in this browser'))).toBe(false);

      // After reopen, the failed save is absent: no saved-clip status and no export control.
      await act(async () => root.unmount());
      root = createRoot(container);
      await render();
      await waitFor(() => expect(statusText(container).some(text => text.includes('No audio is saved in this browser for this session.'))).toBe(true));
      expect(queryByRole(container, 'button', {name: 'Export saved audio'})).toBeNull();

      // A later successful save for the same session replaces the state and is verified on reopen.
      store.control.readback = undefined;
      await recordOnce(container);
      await waitFor(() => expect(statusText(container).some(text => text.includes('Audio saved in this browser only'))).toBe(true));
      expect(store.rows.size).toBe(1);
      await act(async () => root.unmount());
      root = createRoot(container);
      await render();
      await waitFor(() => expect(statusText(container).some(text => text.includes('Saved audio in this browser'))).toBe(true));
    } finally {
      await act(async () => root.unmount()); container.remove(); mic.restore();
    }
  });

  it('cleans up an interrupted durable clip: no write, no stored record, and text preserved', async () => {
    const mic = stubMicrophone(true);
    const store = memoryAudioStore();
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} privateAudio={store} fetcher={fetcher}/>));
      await startDurableSession(container);
      await act(async () => fireEvent.change(getByRole(container, 'textbox', {name: /Describe a challenge\./}), {target: {value: 'Text before interruption.'}}));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Request microphone and start audio recording'})));
      await waitFor(() => expect(statusText(container).some(text => text.includes('Microphone recording is active'))).toBe(true));
      const instance = mic.recorders[0];
      await act(async () => instance.onerror?.(new Event('error')));
      await waitFor(() => expect(statusText(container).some(text => text.includes('Interrupted audio is not kept in this browser'))).toBe(true));
      expect(store.put).not.toHaveBeenCalled();
      expect(store.rows.size).toBe(0);
      expect(localStorage.getItem(key)).toContain('Text before interruption.');
      expect(statusText(container).some(text => text.includes('Saved audio in this browser'))).toBe(false);
    } finally {
      await act(async () => root.unmount()); container.remove(); mic.restore();
    }
  });
});

describe('failed readback compensation is version-bound (synthetic media only)', () => {
  const key = 'mjobs.mock-interview.v1:profile:job';
  const scopeKey = (sessionId: string) => JSON.stringify(['profile', 'job', sessionId]);

  async function recordOnce(container: HTMLElement) {
    await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Request microphone and start audio recording'})));
    await waitFor(() => expect(statusText(container).some(text => text.includes('Microphone recording is active'))).toBe(true));
    await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Stop audio recording'})));
  }

  it('keeps the prior accepted clip when a replacement readback fails', async () => {
    const mic = stubMicrophone(true);
    const store = memoryAudioStore();
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} privateAudio={store} fetcher={fetcher}/>));
      await startDurableSession(container);
      await recordOnce(container);
      await waitFor(() => expect(statusText(container).some(text => text.includes('Audio saved in this browser only'))).toBe(true));
      const sessionId = JSON.parse(localStorage.getItem(key) ?? '[]')[0].id as string;
      const priorVersion = store.rows.get(scopeKey(sessionId))?.version;
      expect(priorVersion).toBeTruthy();

      store.control.readback = 'mismatch';
      await recordOnce(container);
      await waitFor(() => expect(store.compensate).toHaveBeenCalled());
      expect(store.rows.get(scopeKey(sessionId))?.version).toBe(priorVersion);
      expect(statusText(container).some(text => text.includes('Saved audio in this browser'))).toBe(true);
    } finally {
      await act(async () => root.unmount()); container.remove(); mic.restore();
    }
  });

  it('does not erase a newer overlapping save when an older readback fails', async () => {
    const mic = stubMicrophone(true);
    const store = memoryAudioStore();
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} privateAudio={store} fetcher={fetcher}/>));
      await startDurableSession(container);
      const sessionId = JSON.parse(localStorage.getItem(key) ?? '[]')[0].id as string;
      store.control.readback = 'mismatch';
      // While the older write's readback is pending, a newer save for the same scope lands.
      const newer = {profileId: 'profile', jobId: 'job', sessionId, blob: new Blob(['newer synthetic clip'], {type: 'audio/webm'}),
        mimeType: 'audio/webm', bytes: 'newer synthetic clip'.length, savedAt: '2026-12-14T23:00:00.000Z',
        expiresAt: null, version: 'newer-version'};
      store.control.beforeReadback = () => { store.rows.set(scopeKey(sessionId), newer); };
      await recordOnce(container);
      await waitFor(() => expect(store.compensate).toHaveBeenCalled());
      expect(store.rows.get(scopeKey(sessionId))?.version).toBe('newer-version');
    } finally {
      await act(async () => root.unmount()); container.remove(); mic.restore();
    }
  });

  it('does not revive a prior clip after the session is deleted during a failed readback', async () => {
    const mic = stubMicrophone(true);
    const store = memoryAudioStore();
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} privateAudio={store} fetcher={fetcher}/>));
      await startDurableSession(container);
      await recordOnce(container);
      await waitFor(() => expect(statusText(container).some(text => text.includes('Audio saved in this browser only'))).toBe(true));
      const sessionId = JSON.parse(localStorage.getItem(key) ?? '[]')[0].id as string;
      store.control.readback = 'mismatch';
      store.control.beforeReadback = () => { store.rows.delete(scopeKey(sessionId)); };
      await recordOnce(container);
      await waitFor(() => expect(store.compensate).toHaveBeenCalled());
      expect(store.rows.get(scopeKey(sessionId))).toBeUndefined();
      expect(statusText(container).some(text => text.includes('Saved audio in this browser'))).toBe(false);
    } finally {
      await act(async () => root.unmount()); container.remove(); mic.restore();
    }
  });
});

describe('review repairs: live binding and unknown state (synthetic media only)', () => {
  const key = 'mjobs.mock-interview.v1:profile:job';

  async function recordOnce(container: HTMLElement) {
    await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Request microphone and start audio recording'})));
    await waitFor(() => expect(statusText(container).some(text => text.includes('Microphone recording is active'))).toBe(true));
    await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Stop audio recording'})));
  }

  it('does not write a clip after the session is deleted during the snapshot read', async () => {
    const mic = stubMicrophone(true);
    const store = memoryAudioStore();
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} privateAudio={store} fetcher={fetcher}/>));
      await startDurableSession(container);
      const gate = deferred<void>();
      store.control.gateNextGet = gate.promise;
      await recordOnce(container);
      await waitFor(() => expect(store.get).toHaveBeenCalled());
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Delete session'})));
      await act(async () => gate.resolve());
      await act(async () => { await new Promise(resolve => setTimeout(resolve, 20)); });
      expect(store.put).not.toHaveBeenCalled();
      expect(store.rows.size).toBe(0);
      expect(localStorage.getItem(key)).toBeNull();
    } finally {
      await act(async () => root.unmount()); container.remove(); mic.restore();
    }
  });

  it('deleting saved audio during an unverified replacement leaves neither clip behind', async () => {
    const mic = stubMicrophone(true);
    const store = memoryAudioStore();
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} privateAudio={store} fetcher={fetcher}/>));
      await startDurableSession(container);
      await recordOnce(container);
      await waitFor(() => expect(statusText(container).some(text => text.includes('Audio saved in this browser only'))).toBe(true));
      const gate = deferred<void>();
      store.control.readback = 'mismatch';
      store.control.gateFaultedRead = gate.promise;
      await recordOnce(container);
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Delete saved audio'})));
      await act(async () => gate.resolve());
      await waitFor(() => expect(store.compensate).toHaveBeenCalled());
      await act(async () => { await new Promise(resolve => setTimeout(resolve, 20)); });
      expect(store.rows.size).toBe(0);
      expect(statusText(container).some(text => text.includes('Saved audio in this browser'))).toBe(false);
    } finally {
      await act(async () => root.unmount()); container.remove(); mic.restore();
    }
  });

  it('shows unknown saved-audio state when the replacement cannot be verified or compensated', async () => {
    const mic = stubMicrophone(true);
    const store = memoryAudioStore();
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} privateAudio={store} fetcher={fetcher}/>));
      await startDurableSession(container);
      await recordOnce(container);
      await waitFor(() => expect(statusText(container).some(text => text.includes('Audio saved in this browser only'))).toBe(true));
      store.control.readback = 'mismatch';
      store.control.compensateFails = true;
      await recordOnce(container);
      await waitFor(() => expect(statusText(container).some(text => text.includes('Saved audio state is unknown'))).toBe(true));
      expect(statusText(container).some(text => text.includes('Saved audio in this browser ·'))).toBe(false);
      expect(getByRole(container, 'button', {name: 'Delete saved audio'})).toBeTruthy();
    } finally {
      await act(async () => root.unmount()); container.remove(); mic.restore();
    }
  });
});

describe('consent boundary and stale compensation (synthetic media only)', () => {
  const key = 'mjobs.mock-interview.v1:profile:job';
  const scopeKey = (sessionId: string) => JSON.stringify(['profile', 'job', sessionId]);

  async function recordOnce(container: HTMLElement) {
    await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Request microphone and start audio recording'})));
    await waitFor(() => expect(statusText(container).some(text => text.includes('Microphone recording is active'))).toBe(true));
    await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Stop audio recording'})));
  }

  it('a deletion that commits before a stale restore is never followed by a restored prior clip', async () => {
    const mic = stubMicrophone(true);
    const store = memoryAudioStore();
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} privateAudio={store} fetcher={fetcher}/>));
      await startDurableSession(container);
      await recordOnce(container);
      await waitFor(() => expect(statusText(container).some(text => text.includes('Audio saved in this browser only'))).toBe(true));
      const sessionId = JSON.parse(localStorage.getItem(key) ?? '[]')[0].id as string;
      const gate = deferred<void>();
      store.control.readback = 'mismatch';
      store.control.gateCompensate = gate.promise;
      await recordOnce(container);
      await waitFor(() => expect(store.compensate).toHaveBeenCalled());
      // The deletion's transaction commits first; the restoring transaction is still waiting to run.
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Delete session'})));
      expect(store.forget).toHaveBeenCalledWith(expect.objectContaining({sessionId}), null);
      await act(async () => gate.resolve());
      await act(async () => { await new Promise(resolve => setTimeout(resolve, 20)); });
      expect(store.restored).toEqual([]);
      expect(store.rows.get(scopeKey(sessionId))).toBeUndefined();
      expect(statusText(container).some(text => text.includes('Saved audio in this browser'))).toBe(false);
    } finally {
      await act(async () => root.unmount()); container.remove(); mic.restore();
    }
  });

  it('a still-authorized newer clip survives a stale compensation for an older failed write', async () => {
    const mic = stubMicrophone(true);
    const store = memoryAudioStore();
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} privateAudio={store} fetcher={fetcher}/>));
      await startDurableSession(container);
      await recordOnce(container);
      await waitFor(() => expect(statusText(container).some(text => text.includes('Audio saved in this browser only'))).toBe(true));
      const sessionId = JSON.parse(localStorage.getItem(key) ?? '[]')[0].id as string;
      const gate = deferred<void>();
      store.control.readback = 'mismatch';
      store.control.gateCompensate = gate.promise;
      await recordOnce(container);
      await waitFor(() => expect(store.compensate).toHaveBeenCalled());
      // A newer clip is authorized under the same generation while the stale compensation waits.
      const newer = {profileId: 'profile', jobId: 'job', sessionId, blob: new Blob(['newer synthetic clip'], {type: 'audio/webm'}),
        mimeType: 'audio/webm', bytes: 'newer synthetic clip'.length, savedAt: '2026-12-14T23:30:00.000Z', expiresAt: null, version: 'newer-authorized'};
      store.rows.set(scopeKey(sessionId), newer);
      await act(async () => gate.resolve());
      await waitFor(() => expect(statusText(container).some(text => text.includes('Saved audio in this browser'))).toBe(true));
      expect(store.rows.get(scopeKey(sessionId))?.version).toBe('newer-authorized');
      expect(store.restored).toEqual([]);
    } finally {
      await act(async () => root.unmount()); container.remove(); mic.restore();
    }
  });
});

describe('a stale second tab never writes over the stored record (synthetic media only)', () => {
  const key = 'mjobs.mock-interview.v1:profile:job';
  const stored = () => JSON.parse(localStorage.getItem(key) ?? '[]') as Array<{
    stoppedAt: string | null; responses: Array<{questionId: string; text: string}>;
  }>;
  const twoQuestions: InterviewPrepPack = {...pack, questions: [
    ...pack.questions, {id: 'q2', prompt: 'Describe a decision.', source_refs: []},
  ]};

  /** Two independent mounts over one localStorage, like two tabs; the second loads after the first has started a session. */
  async function openTwoTabs(
    options: {pack?: InterviewPrepPack; store?: ReturnType<typeof memoryAudioStore>; durable?: boolean} = {},
  ) {
    const scoped = options.pack ?? pack;
    const scopedPacks = scopedFetcher('profile', 'job', scoped);
    const mounts = [0, 1].map(() => {
      const container = document.createElement('div'); document.body.append(container);
      return {container, root: createRoot(container)};
    });
    const render = (index: number) => act(async () => mounts[index].root.render(<InterviewPreparation profileId="profile"
      jobId="job" packs={[scoped]} sessionStorage={localStorage} privateAudio={options.store} fetcher={scopedPacks}/>));
    await render(0);
    await waitFor(() => getByRole(mounts[0].container, 'checkbox', {name: 'Describe a challenge.'}));
    for (const question of scoped.questions) {
      await act(async () => fireEvent.click(getByRole(mounts[0].container, 'checkbox', {name: question.prompt})));
    }
    if (options.durable) {
      await act(async () => fireEvent.click(getByRole(mounts[0].container, 'checkbox', {name: /Keep audio recordings/})));
    }
    await act(async () => fireEvent.click(getByRole(mounts[0].container, 'button', {name: /^Start .*practice session/})));
    await render(1);
    await waitFor(() => getByRole(mounts[1].container, 'textbox', {name: 'Describe a challenge.'}));
    return {
      first: mounts[0].container,
      second: mounts[1].container,
      async close() {
        for (const {root, container} of mounts.splice(0)) { await act(async () => root.unmount()); container.remove(); }
      },
    };
  }

  const click = (container: HTMLElement, name: string) =>
    act(async () => fireEvent.click(getByRole(container, 'button', {name})));
  const answer = (container: HTMLElement, prompt: string, value: string) =>
    act(async () => fireEvent.change(getByRole(container, 'textbox', {name: new RegExp(`^${prompt}`)}), {target: {value}}));
  const alertText = (container: HTMLElement) => queryByRole(container, 'alert')?.textContent ?? '';
  const broadcastSessions = () => act(async () => {
    window.dispatchEvent(new StorageEvent('storage', {
      key, newValue: localStorage.getItem(key), storageArea: localStorage,
    }));
  });
  const answerBox = (container: HTMLElement) =>
    getByRole(container, 'textbox', {name: /^Describe a challenge\./}) as HTMLTextAreaElement;

  it.each(['typing', 'stopping'] as const)('%s in a tab does not restore a session deleted in another tab', async action => {
    const tabs = await openTwoTabs();
    try {
      await click(tabs.first, 'Delete session');
      expect(stored()).toEqual([]);
      if (action === 'typing') await answer(tabs.second, 'Describe a challenge.', 'Typed after deletion.');
      else await click(tabs.second, 'Stop practice session');
      expect(stored()).toEqual([]);
      expect(alertText(tabs.second)).toContain('deleted or has expired');
      expect(queryByRole(tabs.second, 'article', {name: /^Practice session /})).toBeNull();
    } finally { await tabs.close(); }
  });

  it('typing in a stale tab does not reopen or change a session stopped elsewhere', async () => {
    const tabs = await openTwoTabs();
    try {
      await answer(tabs.first, 'Describe a challenge.', 'Final answer.');
      await click(tabs.first, 'Stop practice session');
      const stoppedAt = stored()[0].stoppedAt;
      await answer(tabs.second, 'Describe a challenge.', 'Late stale edit.');
      expect(stored()[0].stoppedAt).toBe(stoppedAt);
      expect(stored()[0].responses.map(item => item.text)).toEqual(['Final answer.']);
      expect(alertText(tabs.second)).toContain('already stopped');
      const kept = getByRole(tabs.second, 'textbox', {name: /^Describe a challenge\./}) as HTMLTextAreaElement;
      expect(kept.readOnly).toBe(true);
      expect(kept.value).toBe('Late stale edit.');
    } finally { await tabs.close(); }
  });

  it('keeps an answer saved by another tab when this tab saves a different question', async () => {
    const tabs = await openTwoTabs({pack: twoQuestions});
    try {
      await answer(tabs.first, 'Describe a challenge.', 'From the first tab.');
      await answer(tabs.second, 'Describe a decision.', 'From the second tab.');
      expect(stored()[0].responses.map(item => item.text).sort())
        .toEqual(['From the first tab.', 'From the second tab.']);
    } finally { await tabs.close(); }
  });

  it('exports the stored record, including another tab\'s answer, and never a session deleted elsewhere', async () => {
    const exported: Blob[] = [];
    const originalCreate = Object.getOwnPropertyDescriptor(URL, 'createObjectURL');
    const originalRevoke = Object.getOwnPropertyDescriptor(URL, 'revokeObjectURL');
    Object.defineProperty(URL, 'createObjectURL', {configurable: true, value: (blob: Blob) => { exported.push(blob); return 'blob:text'; }});
    Object.defineProperty(URL, 'revokeObjectURL', {configurable: true, value: vi.fn()});
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
    const tabs = await openTwoTabs();
    try {
      await answer(tabs.first, 'Describe a challenge.', 'Saved by the first tab.');
      await click(tabs.second, 'Export private session');
      expect(exported).toHaveLength(1);
      // jsdom's Blob has no text(), so read it through FileReader.
      const json = await new Promise<string>(resolve => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result));
        reader.readAsText(exported[0]);
      });
      expect(json).toContain('Saved by the first tab.');
      await click(tabs.first, 'Delete session');
      await click(tabs.second, 'Export private session');
      expect(exported).toHaveLength(1);
      expect(alertText(tabs.second)).toContain('deleted or has expired');
    } finally {
      await tabs.close();
      if (originalCreate) Object.defineProperty(URL, 'createObjectURL', originalCreate);
      if (originalRevoke) Object.defineProperty(URL, 'revokeObjectURL', originalRevoke);
    }
  });

  it('never requests the microphone for a session deleted in another tab', async () => {
    const mic = stubMicrophone(true);
    const tabs = await openTwoTabs();
    try {
      await click(tabs.first, 'Delete session');
      await click(tabs.second, 'Request microphone and start audio recording');
      expect(mic.getUserMedia).not.toHaveBeenCalled();
      expect(mic.recorders).toHaveLength(0);
      expect(alertText(tabs.second)).toContain('deleted or has expired');
    } finally { await tabs.close(); mic.restore(); }
  });

  it('does not store a clip for a session deleted in another tab while recording', async () => {
    const mic = stubMicrophone(true);
    const store = memoryAudioStore();
    const tabs = await openTwoTabs({store, durable: true});
    try {
      await click(tabs.second, 'Request microphone and start audio recording');
      await waitFor(() => expect(mic.recorders).toHaveLength(1));
      await click(tabs.first, 'Delete session');
      await click(tabs.second, 'Stop audio recording');
      await waitFor(() => expect(alertText(tabs.second)).toContain('deleted or has expired'));
      expect(store.put).not.toHaveBeenCalled();
      expect(store.rows.size).toBe(0);
      expect(statusText(tabs.second).some(text => text.includes('Saving audio'))).toBe(false);
    } finally { await tabs.close(); mic.restore(); }
  });

  it('evaluates the stored answers in a stale tab, so the feedback survives a restart', async () => {
    const tabs = await openTwoTabs();
    const restarted = document.createElement('div'); document.body.append(restarted);
    const root = createRoot(restarted);
    try {
      await answer(tabs.second, 'Describe a challenge.', 'Older answer.');
      await answer(tabs.first, 'Describe a challenge.', 'Newer answer from the first tab.');
      await click(tabs.first, 'Evaluate local feedback');
      await click(tabs.second, 'Evaluate local feedback');
      expect(answerBox(tabs.second).value).toBe('Newer answer from the first tab.');
      await tabs.close();
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]}
        sessionStorage={localStorage} fetcher={scopedFetcher('profile', 'job', pack)}/>));
      await waitFor(() => getByRole(restarted, 'button', {name: 'Delete local feedback'}));
      expect((getByRole(restarted, 'textbox', {name: /^Describe a challenge\./}) as HTMLTextAreaElement).value).toBe('Newer answer from the first tab.');
    } finally { await tabs.close(); await act(async () => root.unmount()); restarted.remove(); }
  });

  it('closes a stale tab instead of evaluating over a session stopped elsewhere', async () => {
    const tabs = await openTwoTabs();
    try {
      await answer(tabs.second, 'Describe a challenge.', 'Draft.');
      await answer(tabs.first, 'Describe a challenge.', 'Final answer.');
      await click(tabs.first, 'Stop practice session');
      await click(tabs.second, 'Evaluate local feedback');
      expect(alertText(tabs.second)).toContain('already stopped');
      expect(queryByRole(tabs.second, 'button', {name: 'Stop practice session'})).toBeNull();
      expect(localStorage.getItem('mjobs.mock-interview-feedback.v1:profile:job')).toBeNull();
      await click(tabs.second, 'Evaluate local feedback');
      expect(getByRole(tabs.second, 'button', {name: 'Delete local feedback'})).toBeTruthy();
    } finally { await tabs.close(); }
  });

  it('refreshes another tab from live storage events without a reload', async () => {
    const tabs = await openTwoTabs();
    try {
      await answer(tabs.first, 'Describe a challenge.', 'Newest answer from the first tab.');
      expect(answerBox(tabs.second).value).toBe('');
      await broadcastSessions();
      expect(answerBox(tabs.second).value).toBe('Newest answer from the first tab.');
      await click(tabs.first, 'Stop practice session');
      await broadcastSessions();
      expect(answerBox(tabs.second).readOnly).toBe(true);
      expect(answerBox(tabs.second).value).toBe('Newest answer from the first tab.');
      expect(alertText(tabs.second)).toContain('already stopped');
      await click(tabs.first, 'Delete session');
      await broadcastSessions();
      expect(queryByRole(tabs.second, 'article', {name: /^Practice session /})).toBeNull();
      expect(localStorage.getItem(key)).toBeNull();
    } finally { await tabs.close(); }
  });

  it.each(['stop', 'delete'] as const)('stops a live microphone when another tab %ss the session', async action => {
    const mic = stubMicrophone(true);
    const store = memoryAudioStore();
    const tabs = await openTwoTabs({store, durable: true});
    try {
      await click(tabs.second, 'Request microphone and start audio recording');
      await waitFor(() => expect(mic.recorders).toHaveLength(1));
      expect(statusText(tabs.second).some(text => text.includes('Microphone recording is active'))).toBe(true);
      await click(tabs.first, action === 'stop' ? 'Stop practice session' : 'Delete session');
      await broadcastSessions();
      const recorder = mic.recorders[0];
      expect(recorder.state).not.toBe('recording');
      expect((recorder.stream.getTracks()[0].stop as ReturnType<typeof vi.fn>)).toHaveBeenCalled();
      expect(statusText(tabs.second).some(text => text.includes('Microphone recording is active'))).toBe(false);
      expect(statusText(tabs.second).some(text => text.includes('Saving audio'))).toBe(false);
      expect(queryByRole(tabs.second, 'button', {name: 'Export audio recording'})).toBeNull();
      expect(alertText(tabs.second)).toContain(action === 'stop' ? 'already stopped' : 'deleted or has expired');
      expect(alertText(tabs.second)).toContain('The recording in this tab was stopped and not kept.');
      expect(store.put).not.toHaveBeenCalled();
      expect(store.rows.size).toBe(0);
    } finally { await tabs.close(); mic.restore(); }
  });

  it.each(['the recording tab', 'another tab'] as const)('never exports audio deleted in %s from the recording tab memory', async deletedIn => {
    const mic = stubMicrophone(true);
    const store = memoryAudioStore();
    const createObjectURL = vi.fn(() => 'blob:deleted-interview-audio');
    const originalCreate = Object.getOwnPropertyDescriptor(URL, 'createObjectURL');
    const originalRevoke = Object.getOwnPropertyDescriptor(URL, 'revokeObjectURL');
    Object.defineProperty(URL, 'createObjectURL', {configurable: true, value: createObjectURL});
    Object.defineProperty(URL, 'revokeObjectURL', {configurable: true, value: vi.fn()});
    const linkClick = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
    const tabs = await openTwoTabs({store, durable: true});
    try {
      await click(tabs.second, 'Request microphone and start audio recording');
      await waitFor(() => expect(mic.recorders).toHaveLength(1));
      await click(tabs.second, 'Stop audio recording');
      await waitFor(() => expect(statusText(tabs.second).some(text => text.includes('Audio saved in this browser only'))).toBe(true));
      if (deletedIn === 'another tab') {
        await broadcastSessions();
        await waitFor(() => getByRole(tabs.first, 'button', {name: 'Delete saved audio'}));
        await click(tabs.first, 'Delete saved audio');
        // Deleting saved audio raises no storage event, so the recording tab still offers its clip until used.
        await click(tabs.second, 'Export audio recording');
        await waitFor(() => expect(statusText(tabs.second).some(text => text.includes('was deleted, possibly in another tab'))).toBe(true));
      } else {
        await click(tabs.second, 'Delete saved audio');
      }
      await waitFor(() => expect(queryByRole(tabs.second, 'button', {name: 'Export audio recording'})).toBeNull());
      expect(statusText(tabs.second).some(text => text.includes('Audio saved in this browser only'))).toBe(false);
      expect(createObjectURL).not.toHaveBeenCalled();
      expect(linkClick).not.toHaveBeenCalled();
      expect(store.rows.size).toBe(0);
    } finally {
      await tabs.close(); mic.restore(); linkClick.mockRestore();
      if (originalCreate) Object.defineProperty(URL, 'createObjectURL', originalCreate); else delete (URL as {createObjectURL?: unknown}).createObjectURL;
      if (originalRevoke) Object.defineProperty(URL, 'revokeObjectURL', originalRevoke); else delete (URL as {revokeObjectURL?: unknown}).revokeObjectURL;
    }
  });

  it('does not store a durable clip finished after another tab stopped the session', async () => {
    const mic = stubMicrophone(true);
    const store = memoryAudioStore();
    const tabs = await openTwoTabs({store, durable: true});
    try {
      await click(tabs.second, 'Request microphone and start audio recording');
      await waitFor(() => expect(mic.recorders).toHaveLength(1));
      await click(tabs.first, 'Stop practice session');
      await click(tabs.second, 'Stop audio recording');
      await waitFor(() => expect(alertText(tabs.second)).toContain('already stopped'));
      expect(store.put).not.toHaveBeenCalled();
      expect(store.rows.size).toBe(0);
      expect(statusText(tabs.second).some(text => text.includes('Audio saved in this browser'))).toBe(false);
      expect(queryByRole(tabs.second, 'button', {name: 'Export audio recording'})).toBeNull();
    } finally { await tabs.close(); mic.restore(); }
  });

  it('removes a durable clip whose save was pending when another tab stopped the session', async () => {
    const mic = stubMicrophone(true);
    const gate = deferred<void>();
    const store = memoryAudioStore({putGate: gate.promise});
    const tabs = await openTwoTabs({store, durable: true});
    try {
      await click(tabs.second, 'Request microphone and start audio recording');
      await waitFor(() => expect(mic.recorders).toHaveLength(1));
      await click(tabs.second, 'Stop audio recording');
      expect(store.put).toHaveBeenCalledTimes(1);
      expect(store.rows.size).toBe(1);
      await click(tabs.first, 'Stop practice session');
      await act(async () => gate.resolve());
      await waitFor(() => expect(alertText(tabs.second)).toContain('already stopped'));
      expect(store.rows.size).toBe(0);
      expect(statusText(tabs.second).some(text => text.includes('Audio saved in this browser'))).toBe(false);
    } finally { await tabs.close(); mic.restore(); }
  });
});
