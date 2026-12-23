// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot} from 'react-dom/client';
import {fireEvent, getByRole, waitFor} from '@testing-library/dom';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';
import {InterviewPreparation, type InterviewPrepPack} from './interview-preparation';

const pack: InterviewPrepPack = {
  schema_version: 1, pack_id: 'pack-1', pack_version: 1, profile_id: 'profile', profile_version: 'v1',
  job_id: 'job', job_fingerprint: 'fingerprint', created_at: '2026-12-18T12:00:00Z',
  questions: [{id: 'q1', prompt: 'Describe a migration challenge.', source_refs: []}],
  talking_points: [], star_prompts: [], missing_evidence: [], selected_story_revision_ids: [],
  export_text: 'Practice prompt',
};
const fetcher = vi.fn(async (input: RequestInfo | URL) => String(input).endsWith('/pack-1')
  ? Response.json(pack)
  : Response.json({schema_version: 1, profile_id: 'profile', job_id: 'job', packs: [pack]}));
const sessionsKey = 'mjobs.mock-interview.v1:profile:job';
const feedbackKey = 'mjobs.mock-interview-feedback.v1:profile:job';

async function startSession(container: HTMLElement) {
  await waitFor(() => getByRole(container, 'checkbox', {name: 'Describe a migration challenge.'}));
  await act(async () => fireEvent.click(getByRole(container, 'checkbox', {name: 'Describe a migration challenge.'})));
  await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Start text-only practice session'})));
  await waitFor(() => getByRole(container, 'textbox', {name: 'Describe a migration challenge.'}));
}

async function answerAndStop(container: HTMLElement, text: string) {
  await act(async () => fireEvent.change(getByRole(container, 'textbox', {name: 'Describe a migration challenge.'}), {target: {value: text}}));
  await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Stop practice session'})));
}

beforeEach(() => vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true));
afterEach(() => { document.body.innerHTML = ''; localStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

describe('mounted local interview feedback', () => {
  it('evaluates a saved session, persists linked observations, and deletes them with the session', async () => {
    const container = document.createElement('div'); document.body.append(container);
    let root = createRoot(container);
    const answer = 'I led the migration because outages mattered.';
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={fetcher}/>));
      await startSession(container);
      const evaluate = getByRole(container, 'button', {name: 'Evaluate local feedback'}) as HTMLButtonElement;
      expect(evaluate.disabled).toBe(true);
      await answerAndStop(container, answer);
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Evaluate local feedback'})));
      const feedbackText = container.textContent ?? '';
      expect(feedbackText).toContain('structure:answer-1 lexical evidence');
      expect(feedbackText).toContain('relevance:answer-1 lexical evidence');
      expect(feedbackText).toContain('pace unavailable');
      expect(feedbackText).toContain('filler unavailable');
      expect(feedbackText).toContain('Complete, non-overlapping segment timing is unavailable.');
      expect(feedbackText).toContain('rubric mj-local-practice version 1');
      expect(feedbackText).toContain('Evidence segments: response:q1 → Describe a migration challenge.');
      const stored = localStorage.getItem(feedbackKey) ?? '';
      expect(stored).toContain('mj-local-practice');
      expect(stored).not.toContain(answer);
      expect(localStorage.getItem(sessionsKey)).toContain(answer);
      await act(async () => root.unmount());
      root = createRoot(container);
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={fetcher}/>));
      await waitFor(() => expect(container.textContent).toContain('structure:answer-1 lexical evidence'));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Delete local feedback'})));
      expect(container.textContent).not.toContain('structure:answer-1 lexical evidence');
      expect(localStorage.getItem(feedbackKey)).toBeNull();
      expect(localStorage.getItem(sessionsKey)).toContain(answer);
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Evaluate local feedback'})));
      expect(localStorage.getItem(feedbackKey)).not.toBeNull();
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Delete session'})));
      expect(localStorage.getItem(sessionsKey)).toBeNull();
      expect(localStorage.getItem(feedbackKey)).toBeNull();
    } finally { if (root) await act(async () => root.unmount()); container.remove(); }
  });

  it('invalidates stale feedback after a response edit and prunes it on reload', async () => {
    const container = document.createElement('div'); document.body.append(container);
    let root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={fetcher}/>));
      await startSession(container);
      await act(async () => fireEvent.change(getByRole(container, 'textbox', {name: 'Describe a migration challenge.'}), {target: {value: 'I led the migration because outages mattered.'}}));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Evaluate local feedback'})));
      expect(container.textContent).toContain('structure:answer-1 lexical evidence');
      const savedAnswer = container.querySelector('article[aria-label^="Practice session"] textarea');
      expect(savedAnswer).not.toBeNull();
      await act(async () => fireEvent.change(savedAnswer as HTMLTextAreaElement, {target: {value: 'I built the migration because outages mattered.'}}));
      expect(container.textContent).not.toContain('structure:answer-1 lexical evidence');
      expect(container.textContent).toContain('No saved local feedback matches this session version.');
      await act(async () => root.unmount());
      root = createRoot(container);
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={fetcher}/>));
      await waitFor(() => expect(container.textContent).toContain('I built the migration because outages mattered.'));
      expect(container.textContent).not.toContain('structure:answer-1 lexical evidence');
      expect(localStorage.getItem(feedbackKey)).toBeNull();
    } finally { if (root) await act(async () => root.unmount()); container.remove(); }
  });

  it('saves response-linked timed delivery evidence across reload and deletes it with the session', async () => {
    const container = document.createElement('div'); document.body.append(container);
    let root = createRoot(container);
    const answer = 'Um, I led the migration because outages mattered.';
    const webVtt = `WEBVTT\n\n00:00:00.000 --> 00:00:12.000\n${answer}`;
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={fetcher}/>));
      await startSession(container);
      await answerAndStop(container, answer);
      await act(async () => fireEvent.change(getByRole(container, 'textbox', {name: 'Optional timed transcript (WebVTT)'}), {target: {value: webVtt}}));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Evaluate local feedback'})));
      expect(container.textContent).toContain('pace 40 WORDS_PER_MINUTE');
      expect(container.textContent).toContain('filler 1 COUNT');
      expect(container.textContent).toContain('segments response:q1');
      expect(container.textContent).toContain('timings response:q1 0-12000ms');
      expect(localStorage.getItem(feedbackKey)).not.toContain(answer);
      await act(async () => root.unmount());
      root = createRoot(container);
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={fetcher}/>));
      await waitFor(() => expect(container.textContent).toContain('pace 40 WORDS_PER_MINUTE'));
      expect(container.textContent).toContain('timings response:q1 0-12000ms');
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Delete session'})));
      expect(localStorage.getItem(sessionsKey)).toBeNull();
      expect(localStorage.getItem(feedbackKey)).toBeNull();
    } finally { if (root) await act(async () => root.unmount()); container.remove(); }
  });

  it('keeps local rubric observations and gates low-quality timed transcript metrics', async () => {
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    const answer = 'I led the migration because outages mattered.';
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={fetcher}/>));
      await startSession(container);
      await answerAndStop(container, answer);
      const transcript = getByRole(container, 'textbox', {name: 'Optional timed transcript (WebVTT)'});
      await act(async () => fireEvent.change(transcript, {target: {value: `WEBVTT\n\n00:00:00.000 --> 00:00:12.000\n${answer}`}}));
      await act(async () => fireEvent.change(getByRole(container, 'combobox', {name: 'Transcript quality'}), {target: {value: 'LOW'}}));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Evaluate local feedback'})));
      expect(container.textContent).toContain('pace unavailable — Transcript quality is not marked high.');
      expect(container.textContent).toContain('structure:answer-1 lexical evidence observed');
      expect(container.textContent).not.toContain('pace 40 WORDS_PER_MINUTE');
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Delete session'})));
      expect(localStorage.getItem(sessionsKey)).toBeNull();
      expect(localStorage.getItem(feedbackKey)).toBeNull();
    } finally { await act(async () => root.unmount()); container.remove(); }
  });

  it('does not save high-quality transcript feedback when cue text does not match the saved response', async () => {
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={fetcher}/>));
      await startSession(container);
      await answerAndStop(container, 'I led the migration because outages mattered.');
      await act(async () => fireEvent.change(getByRole(container, 'textbox', {name: 'Optional timed transcript (WebVTT)'}), {target: {value: 'WEBVTT\n\n00:00:00.000 --> 00:00:12.000\nA different answer.'}}));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Evaluate local feedback'})));
      expect(getByRole(container, 'alert').textContent).toContain('cue text must exactly match each saved response');
      expect(localStorage.getItem(feedbackKey)).toBeNull();
      expect(localStorage.getItem(sessionsKey)).toContain('I led the migration because outages mattered.');
    } finally { await act(async () => root.unmount()); container.remove(); }
  });

  it('keeps saved session text and reports when feedback storage fails', async () => {
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    const answer = 'I led the migration because outages mattered.';
    const sessionStorage = {
      getItem: (key: string) => localStorage.getItem(key),
      setItem: (key: string, value: string) => {
        if (key.startsWith('mjobs.mock-interview-feedback.v1')) throw new Error('feedback quota exceeded');
        localStorage.setItem(key, value);
      },
      removeItem: (key: string) => localStorage.removeItem(key),
    };
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={sessionStorage} fetcher={fetcher}/>));
      await startSession(container);
      await answerAndStop(container, answer);
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Evaluate local feedback'})));
      expect(getByRole(container, 'alert').textContent).toContain('feedback quota exceeded');
      expect(container.textContent).not.toContain('structure:answer-1 lexical evidence');
      expect(localStorage.getItem(sessionsKey)).toContain(answer);
    } finally { await act(async () => root.unmount()); container.remove(); }
  });

  it('keeps saved sessions readable when stored feedback is corrupt, clears it, and recovers on evaluation', async () => {
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    const answer = 'I led the migration because outages mattered.';
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={fetcher}/>));
      await startSession(container);
      await answerAndStop(container, answer);
      localStorage.setItem(feedbackKey, '{');
      await act(async () => root.unmount());
      const reloaded = createRoot(container);
      await act(async () => reloaded.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={fetcher}/>));
      await waitFor(() => expect(getByRole(container, 'alert').textContent).toContain('Saved interview feedback could not be read.'));
      expect(localStorage.getItem(feedbackKey)).toBeNull();
      expect((container.querySelector('article[aria-label^="Practice session"] textarea') as HTMLTextAreaElement).value).toBe(answer);
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Evaluate local feedback'})));
      expect(container.textContent).toContain('structure:answer-1 lexical evidence');
      expect(container.querySelector('[role="alert"]')).toBeNull();
      expect(localStorage.getItem(feedbackKey)).not.toBeNull();
      await act(async () => reloaded.unmount());
    } finally { container.remove(); }
  });

  it('clears invalid stored feedback on load and deletes the session cleanly', async () => {
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    const answer = 'I led the migration because outages mattered.';
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={fetcher}/>));
      await startSession(container);
      await answerAndStop(container, answer);
      localStorage.setItem(feedbackKey, JSON.stringify([{profileId: 'other'}]));
      await act(async () => root.unmount());
      const reloaded = createRoot(container);
      await act(async () => reloaded.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={fetcher}/>));
      await waitFor(() => expect(getByRole(container, 'alert').textContent).toContain('Saved interview feedback has invalid or mismatched data.'));
      expect(localStorage.getItem(feedbackKey)).toBeNull();
      expect((container.querySelector('article[aria-label^="Practice session"] textarea') as HTMLTextAreaElement).value).toBe(answer);
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Delete session'})));
      expect(localStorage.getItem(sessionsKey)).toBeNull();
      expect(localStorage.getItem(feedbackKey)).toBeNull();
      expect(container.textContent).not.toContain('Saved interview feedback has invalid or mismatched data.');
      expect(container.textContent).not.toContain('local feedback history could not be removed');
      await act(async () => reloaded.unmount());
    } finally { container.remove(); }
  });

  it('clears corrupt stored feedback during feedback deletion and session-deletion cleanup', async () => {
    const container = document.createElement('div'); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={fetcher}/>));
      await startSession(container);
      await answerAndStop(container, 'I led the migration because outages mattered.');
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Evaluate local feedback'})));
      expect(localStorage.getItem(feedbackKey)).not.toBeNull();
      localStorage.setItem(feedbackKey, '{');
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Delete local feedback'})));
      expect(localStorage.getItem(feedbackKey)).toBeNull();
      expect(container.textContent).not.toContain('structure:answer-1 lexical evidence');
      expect(container.querySelector('[role="alert"]')).toBeNull();
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Evaluate local feedback'})));
      expect(localStorage.getItem(feedbackKey)).not.toBeNull();
      localStorage.setItem(feedbackKey, '{');
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Delete session'})));
      expect(localStorage.getItem(sessionsKey)).toBeNull();
      expect(localStorage.getItem(feedbackKey)).toBeNull();
      expect(container.textContent).not.toContain('local feedback history could not be removed');
      expect(container.textContent).not.toContain('Saved interview feedback');
    } finally { await act(async () => root.unmount()); container.remove(); }
  });

  it('tracks longitudinal feedback across sessions, resets quality on clear, and propagates deletions', async () => {
    const container = document.createElement('div'); document.body.append(container);
    let root = createRoot(container);
    const firstAnswer = 'I led the migration because outages mattered.';
    const secondAnswer = 'Um, I led the migration because outages mattered.';
    const webVtt = `WEBVTT\n\n00:00:00.000 --> 00:00:12.000\n${secondAnswer}`;
    try {
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={fetcher}/>));
      // Session 1: untimed typed response.
      await startSession(container);
      await answerAndStop(container, firstAnswer);
      const firstCard = () => Array.from(container.querySelectorAll('article[aria-label^="Practice session"]'))
        .find(el => (el.querySelector('textarea') as HTMLTextAreaElement | null)?.value === firstAnswer) as HTMLElement;
      await act(async () => fireEvent.click(getByRole(firstCard(), 'button', {name: 'Evaluate local feedback'})));

      // Session 2: verify clearing transcript resets quality back to HIGH.
      const checkbox = getByRole(container, 'checkbox', {name: 'Describe a migration challenge.'}) as HTMLInputElement;
      if (!checkbox.checked) await act(async () => fireEvent.click(checkbox));
      await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Start text-only practice session'})));
      const active2 = await waitFor(() => {
        const card = Array.from(container.querySelectorAll('article[aria-label^="Practice session"]'))
          .find(el => el.textContent?.includes('Session in progress')) as HTMLElement | undefined;
        if (!card) throw new Error('active session not found');
        return card;
      });
      await act(async () => fireEvent.change(getByRole(active2, 'textbox', {name: 'Describe a migration challenge.'}), {target: {value: secondAnswer}}));
      await act(async () => fireEvent.click(getByRole(active2, 'button', {name: 'Stop practice session'})));
      const secondCard = () => Array.from(container.querySelectorAll('article[aria-label^="Practice session"]'))
        .find(el => (el.querySelector('textarea') as HTMLTextAreaElement | null)?.value === secondAnswer) as HTMLElement;
      const transcriptBox = () => getByRole(secondCard(), 'textbox', {name: 'Optional timed transcript (WebVTT)'});
      await act(async () => fireEvent.change(transcriptBox(), {target: {value: webVtt}}));
      await act(async () => fireEvent.change(getByRole(secondCard(), 'combobox', {name: 'Transcript quality'}), {target: {value: 'LOW'}}));
      await act(async () => fireEvent.click(getByRole(secondCard(), 'button', {name: 'Clear transcript text'})));
      await act(async () => fireEvent.change(transcriptBox(), {target: {value: webVtt}}));
      expect((getByRole(secondCard(), 'combobox', {name: 'Transcript quality'}) as HTMLSelectElement).value).toBe('HIGH');
      await act(async () => fireEvent.click(getByRole(secondCard(), 'button', {name: 'Evaluate local feedback'})));

      const history = () => getByRole(container, 'region', {name: 'Local interview feedback history'});
      expect(history().querySelectorAll('li')).toHaveLength(2);
      expect(history().textContent).toContain('Pace: 40 WPM');
      expect(history().textContent).toContain('Filler: 1');
      expect(history().textContent).toContain('Pace: unavailable');
      expect(history().textContent).toContain('Complete, non-overlapping segment timing is unavailable.');
      expect(history().textContent).toContain('rubric mj-local-practice v1');
      expect(history().textContent).not.toContain(firstAnswer);
      expect(history().textContent).not.toContain(secondAnswer);

      // Reload restores longitudinal history from localStorage.
      await act(async () => root.unmount());
      root = createRoot(container);
      await act(async () => root.render(<InterviewPreparation profileId="profile" jobId="job" packs={[pack]} sessionStorage={localStorage} fetcher={fetcher}/>));
      await waitFor(() => expect(history().querySelectorAll('li')).toHaveLength(2));

      // Deleting session 1 removes only session 1 from longitudinal history.
      await act(async () => fireEvent.click(getByRole(firstCard(), 'button', {name: 'Delete session'})));
      expect(history().querySelectorAll('li')).toHaveLength(1);
      expect(history().textContent).toContain('Pace: 40 WPM');
      expect(history().textContent).not.toContain('Complete, non-overlapping segment timing is unavailable.');

      // Deleting local feedback from session 2 removes the history panel while keeping the session text.
      await act(async () => fireEvent.click(getByRole(secondCard(), 'button', {name: 'Delete local feedback'})));
      expect(container.querySelector('section[aria-label="Local interview feedback history"]')).toBeNull();
      expect((secondCard().querySelector('textarea') as HTMLTextAreaElement).value).toBe(secondAnswer);
    } finally { if (root) await act(async () => root.unmount()); container.remove(); }
  });
});
