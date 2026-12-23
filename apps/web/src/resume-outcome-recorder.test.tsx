// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { fireEvent, getByLabelText, getByRole, queryByRole } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { GeneratedDocument } from './document-history';
import { ResumeOutcomeRecorder } from './resume-outcome-recorder';

const resume = (id: string, version: number, extra: Partial<GeneratedDocument> = {}) => ({
  id, version, kind: 'resume', profile_id: 'p1', application_id: 'a1', created_at: null, ...extra,
}) as GeneratedDocument;

const documents = [
  resume('doc-1', 1),
  resume('doc-2', 2),
  resume('foreign', 9, { profile_id: 'p2' }),
  resume('letter', 8, { kind: 'cover-letter' }),
];

const path = '/profiles/p1/applications/a1/resume-outcomes';
const empty = { profile_id: 'p1', application_id: 'a1', binding: null, events: [] };
const bound = {
  ...empty,
  binding: { document_id: 'doc-2', document_version: 2, reported_at: '2026-11-01T10:00:00+00:00' },
};

describe('resume outcome recorder', () => {
  let root: ReturnType<typeof createRoot>;
  let container: HTMLDivElement;

  beforeEach(() => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    container = document.createElement('div');
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });

  async function open(request: (path: string, init?: RequestInit) => Promise<unknown>) {
    await act(async () => {
      root.render(<ResumeOutcomeRecorder profileId="p1" applicationId="a1" target="REAL"
        documents={documents} request={request} />);
    });
    await click('Show resume and outcome reports');
  }

  async function click(name: string) {
    await act(async () => { fireEvent.click(getByRole(container, 'button', { name })); });
  }

  async function change(label: string, value: string) {
    await act(async () => { fireEvent.change(getByLabelText(container, label), { target: { value } }); });
  }

  const posted = (init?: RequestInit) => JSON.parse(String(init?.body));

  it('reads nothing until asked and saves a resume only after explicit confirmation', async () => {
    let saved = false;
    const request = vi.fn(async (_path: string, init?: RequestInit) => {
      if (init) { saved = true; return {}; }
      return saved ? bound : empty;
    });
    await act(async () => {
      root.render(<ResumeOutcomeRecorder profileId="p1" applicationId="a1" target="REAL"
        documents={documents} request={request} />);
    });
    expect(request).not.toHaveBeenCalled();
    await click('Show resume and outcome reports');

    const select = getByLabelText(container, 'Resume you used') as HTMLSelectElement;
    expect([...select.options].map(option => option.value)).toEqual(['', 'doc-2', 'doc-1']);
    await change('Resume you used', 'doc-2');
    const save = getByRole(container, 'button', { name: 'Save resume report' }) as HTMLButtonElement;
    expect(save.disabled).toBe(true);
    await act(async () => { fireEvent.click(getByRole(container, 'checkbox')); });
    await click('Save resume report');

    const post = request.mock.calls.find(call => call[1])!;
    expect(post[0]).toBe(`${path}/binding`);
    expect(posted(post[1]).document_id).toBe('doc-2');
    expect(container.textContent).toContain('You reported using resume revision 2.');
    expect(container.textContent).toContain('unknown, not negative');
  });

  it('reuses the request identifier when an unconfirmed outcome save is retried', async () => {
    let failures = 1;
    const events: Array<{ kind: string; observed_at: string }> = [];
    const request = vi.fn(async (_path: string, init?: RequestInit) => {
      if (!init) return { ...bound, events: [...events] };
      if (failures-- > 0) throw new Error('Connection lost.');
      events.push(posted(init));
      return {};
    });
    await open(request);
    await change('What happened', 'INTERVIEW');
    await change('When it happened', '2026-11-03T09:30');
    await click('Save outcome report');
    expect(getByRole(container, 'alert').textContent).toBe('Connection lost.');
    await click('Save outcome report');

    const posts = request.mock.calls.filter(call => call[1]);
    expect(posts).toHaveLength(2);
    expect(posts[0][0]).toBe(`${path}/events`);
    expect(posts[1][1]!.body).toBe(posts[0][1]!.body);
    expect(posted(posts[0][1]).observed_at).toBe(new Date('2026-11-03T09:30').toISOString());
    expect(getByRole(container, 'list', { name: 'Reported outcomes' }).textContent).toContain('Interview');
  });

  it('refuses to show reports belonging to another application', async () => {
    await open(async () => ({ ...bound, application_id: 'a2' }));
    expect(getByRole(container, 'alert').textContent).toContain('did not match');
    expect(container.textContent).not.toContain('resume revision 2');
    expect(queryByRole(container, 'button', { name: 'Save outcome report' })).toBeNull();
  });

  it('explains a conflicting report and reads back what is already saved', async () => {
    let conflicted = false;
    await open(async (_path, init) => {
      if (!init) return conflicted ? bound : empty;
      conflicted = true;
      throw Object.assign(new Error('rejected'), { code: 'RESUME_OUTCOME_CONFLICT' });
    });
    await change('Resume you used', 'doc-1');
    await act(async () => { fireEvent.click(getByRole(container, 'checkbox')); });
    await click('Save resume report');
    expect(getByRole(container, 'alert').textContent).toContain('already saved');
    expect(container.textContent).toContain('You reported using resume revision 2.');
  });
  it('renders no reads or saves for a practice or external application', async () => {
    const request = vi.fn(async () => empty);
    await act(async () => {
      root.render(<ResumeOutcomeRecorder profileId="p1" applicationId="a1" target="MOCK"
        documents={documents} request={request} />);
    });
    expect(container.textContent).toContain('only for real applications');
    expect(queryByRole(container, 'button', { name: 'Show resume and outcome reports' })).toBeNull();
    expect(queryByRole(container, 'button', { name: 'Save outcome report' })).toBeNull();
    expect(request).not.toHaveBeenCalled();
  });

  it('explains a service refusal for a non-real application', async () => {
    await open(async () => {
      throw Object.assign(new Error('refused'), { code: 'RESUME_OUTCOME_NOT_REAL' });
    });
    expect(getByRole(container, 'alert').textContent).toContain('only for real applications');
  });
});
