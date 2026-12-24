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
  binding: {
    document_id: 'doc-2', document_version: 2,
    reported_at: '2026-11-01T00:00:00.000000+00:00', applied_on: '2026-11-01',
  },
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

  it('reads nothing until asked and saves the chosen applied date after explicit confirmation', async () => {
    let saved: Record<string, unknown> | null = null;
    const request = vi.fn(async (_path: string, init?: RequestInit) => {
      if (init?.method === 'POST') { saved = posted(init); return {}; }
      return saved ? {
        ...bound,
        binding: {
          ...bound.binding,
          document_id: String(saved.document_id),
          reported_at: String(saved.reported_at),
          applied_on: String(saved.applied_on),
        },
      } : empty;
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
    await change('Date you applied or used this resume', '2026-11-01');
    expect(save.disabled).toBe(true);
    await act(async () => { fireEvent.click(getByRole(container, 'checkbox')); });
    await click('Save resume report');

    const post = request.mock.calls.find(call => call[1])!;
    expect(post[1]!.method).toBe('POST');
    expect(post[0]).toBe(`${path}/binding`);
    expect(posted(post[1])).toMatchObject({
      document_id: 'doc-2',
      applied_on: '2026-11-01',
      timezone_offset_minutes: expect.any(Number),
      reported_at: expect.any(String),
    });
    expect(posted(post[1]).reported_at).not.toBe('2026-11-01T00:00:00.000Z');
    expect(container.textContent).toContain('You reported using resume revision 2.');
    expect(container.textContent).toContain('Applied on 2026-11-01');
    expect(container.textContent).toContain('unknown, not negative');
  });

  it('reuses the request identifier when an unconfirmed outcome save is retried', async () => {
    let failures = 1;
    let events: Array<{ event_id: string; kind: string; observed_at: string }> = [];
    const request = vi.fn(async (_path: string, init?: RequestInit) => {
      if (!init) return { ...bound, events: [...events] };
      if (failures-- > 0) throw new Error('Connection lost.');
      const body = posted(init);
      events = [...events, { event_id: 'event-1', kind: body.kind, observed_at: body.observed_at }];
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

  it('corrects and retracts a saved resume report', async () => {
    let state: typeof empty | typeof bound = {
      ...bound, binding: { ...bound.binding },
    };
    const request = vi.fn(async (_path: string, init?: RequestInit) => {
      if (!init) return state;
      if (init.method === 'PATCH') {
        const body = posted(init);
        state = {
          ...bound,
          binding: {
            document_id: body.document_id,
            document_version: body.document_id === 'doc-1' ? 1 : 2,
            reported_at: state.binding!.reported_at,
            applied_on: body.applied_on,
          },
        };
        return state.binding;
      }
      if (init.method === 'DELETE') {
        state = { ...empty };
        return { retracted: true };
      }
      return {};
    });
    await open(request);
    await click('Correct resume report');
    await change('Resume you used', 'doc-1');
    await change('Date you applied or used this resume', '2026-11-05');
    await click('Save corrected resume report');
    const patch = request.mock.calls.find(call => call[1]?.method === 'PATCH')!;
    expect(patch[0]).toBe(`${path}/binding`);
    expect(posted(patch[1])).toMatchObject({
      document_id: 'doc-1', applied_on: '2026-11-05',
      timezone_offset_minutes: expect.any(Number),
    });
    expect(posted(patch[1])).not.toHaveProperty('reported_at');
    expect(container.textContent).toContain('Resume report corrected.');
    expect(container.textContent).toContain('Applied on 2026-11-05');
    expect(container.textContent).not.toContain('Applied on 2026-11-01');

    await click('Retract resume report');
    expect(container.textContent).toContain('also removes its reported outcomes');
    await click('Confirm retract resume report');
    const deletion = request.mock.calls.find(call => call[1]?.method === 'DELETE')!;
    expect(deletion[0]).toBe(`${path}/binding`);
    expect(container.textContent).toContain('Resume report retracted.');
    expect(queryByRole(container, 'button', { name: 'Correct resume report' })).toBeNull();
    expect(container.textContent).toContain('Choose a revision');
  });

  it('corrects and retracts a reported outcome', async () => {
    let events = [{
      event_id: 'event-1', kind: 'INTERVIEW',
      observed_at: '2026-11-03T10:00:00.000000+00:00',
    }];
    const request = vi.fn(async (requestPath: string, init?: RequestInit) => {
      if (!init) return { ...bound, events };
      const eventId = decodeURIComponent(requestPath.split('/').pop()!);
      if (init.method === 'PATCH') {
        const body = posted(init);
        events = events.map(item => item.event_id === eventId
          ? { ...item, kind: body.kind, observed_at: body.observed_at } : item);
        return events[0];
      }
      if (init.method === 'DELETE') {
        events = events.filter(item => item.event_id !== eventId);
        return { retracted: true };
      }
      return {};
    });
    await open(request);
    await click('Correct outcome');
    await change('Corrected outcome', 'OFFER');
    await change('Corrected observation time', '2026-11-05T12:15');
    await click('Save corrected outcome');
    const patch = request.mock.calls.find(call => call[1]?.method === 'PATCH')!;
    expect(patch[0]).toBe(`${path}/events/event-1`);
    expect(posted(patch[1])).toEqual({
      kind: 'OFFER', observed_at: new Date('2026-11-05T12:15').toISOString(),
    });
    expect(container.textContent).toContain('Outcome report corrected.');
    expect(container.textContent).toContain('Offer');

    await click('Retract outcome');
    await click('Confirm retract outcome');
    const deletion = request.mock.calls.find(call => call[1]?.method === 'DELETE')!;
    expect(deletion[0]).toBe(`${path}/events/event-1`);
    expect(container.textContent).toContain('Outcome report retracted.');
    expect(container.textContent).toContain('No outcomes reported yet.');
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
    await change('Date you applied or used this resume', '2026-11-01');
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

  it('retracts a saved report after an application becomes non-real without reading it', async () => {
    const request = vi.fn(async () => ({ retracted: true }));
    await act(async () => {
      root.render(<ResumeOutcomeRecorder profileId="p1" applicationId="a1" target="MOCK"
        documents={documents} request={request} />);
    });
    expect(request).not.toHaveBeenCalled();
    await click('Retract saved report');
    expect(request).not.toHaveBeenCalled();
    await click('Confirm retract saved report');
    expect(request).toHaveBeenCalledWith(`${path}/binding`, { method: 'DELETE' });
    expect(container.textContent).toContain('Resume report retracted.');
    expect(queryByRole(container, 'button', { name: 'Confirm retract saved report' })).toBeNull();
  });

  it('explains a service refusal for a non-real application', async () => {
    await open(async () => {
      throw Object.assign(new Error('refused'), { code: 'RESUME_OUTCOME_NOT_REAL' });
    });
    expect(getByRole(container, 'alert').textContent).toContain('only for real applications');
  });
});
