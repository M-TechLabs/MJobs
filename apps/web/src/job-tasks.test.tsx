// @vitest-environment jsdom
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import { fireEvent, getByLabelText, getByRole, queryByLabelText, queryByRole, waitFor } from '@testing-library/dom';
import {
  ApplicationJobTasks,
  JobTasks,
  type JobTask,
  type JobTaskClient,
  type JobTaskReminder,
} from './job-tasks';

const task: JobTask = {
  id: 'task-1', title: 'Prepare interview notes', due_local: '2026-12-16T10:30',
  timezone: 'America/Chicago', fold: 0, due_at: '2026-12-16T16:30:00+00:00',
  status: 'OPEN', snoozed_until: null, application_id: null,
  history: [{ type: 'created', timestamp: '2026-12-14T12:00:00+00:00', sequence: 1 }],
  completion_history: [],
};

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}

describe('job tasks component', () => {
  it('shows explicit due timezone and states that tasks never submit applications', () => {
    const client: JobTaskClient = {
      read: vi.fn().mockResolvedValue([task]),
      readReminders: vi.fn().mockResolvedValue([]),
      acknowledgeReminder: vi.fn().mockResolvedValue(undefined),
      create: vi.fn(), edit: vi.fn(), snooze: vi.fn(), complete: vi.fn(), cancel: vi.fn(),
    };
    const html = renderToStaticMarkup(<JobTasks profileId="fixture" jobId="job-1" client={client}/>);
    expect(html).toContain('Tasks and reminders');
    expect(html).toContain('Completing a task never submits an application.');
    expect(html).toContain('IANA timezone');
    expect(html).toContain('type="datetime-local"');
  });

  it('renders an explicit application-link field and a dedicated application task panel', () => {
    const client: JobTaskClient = {
      read: vi.fn().mockResolvedValue([task]),
      readReminders: vi.fn().mockResolvedValue([]),
      acknowledgeReminder: vi.fn().mockResolvedValue(undefined),
      create: vi.fn(), edit: vi.fn(), snooze: vi.fn(), complete: vi.fn(), cancel: vi.fn(),
    };
    const jobHtml = renderToStaticMarkup(<JobTasks profileId="fixture" jobId="job-1"
      client={client} applications={[{ id: 'app-1', label: 'Synthetic application' }]}/>);
    expect(jobHtml).toContain('New task linked application');
    expect(jobHtml).toContain('Job only');
    expect(jobHtml).toContain('Synthetic application');

    const panelHtml = renderToStaticMarkup(<ApplicationJobTasks profileId="fixture"
      jobId="job-1" applicationId="app-1" client={client}/>);
    expect(panelHtml).toContain('Application tasks');
    expect(panelHtml).toContain('Tasks for this application');
    expect(panelHtml).toContain('New tasks are linked to this application.');
    expect(panelHtml).toContain('Completing a task never submits an application.');

    const missingJobHtml = renderToStaticMarkup(<ApplicationJobTasks profileId="fixture"
      jobId="" applicationId="app-1" client={client}/>);
    expect(missingJobHtml).toContain('Save this application with a job before adding tasks.');
  });

  describe('connected task lifecycle', () => {
    let container: HTMLDivElement;
    let root: Root;
    let client: JobTaskClient;
    let saved: JobTask[];
    let reminders: JobTaskReminder[];

    function fixtureReminder(): JobTaskReminder {
      const reminder = reminders.find(item => item.reminder_id === 'reminder-1');
      if (!reminder) throw new Error('Synthetic reminder fixture is missing');
      return reminder;
    }

    let browserZone: ReturnType<typeof vi.spyOn>;

    beforeEach(() => {
      vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
      // The component defaults to the browser time zone; pin it so the test is host-independent.
      browserZone = vi.spyOn(Intl.DateTimeFormat.prototype, 'resolvedOptions')
        .mockReturnValue({ timeZone: 'America/Chicago' } as Intl.ResolvedDateTimeFormatOptions);
      saved = [{ ...task, history: [...task.history], completion_history: [] }];
      reminders = [{ reminder_id: 'reminder-1', task_id: 'task-1', profile_id: 'fixture',
        job_id: 'job-1', title: task.title, due_at: task.due_at, reminder_at: task.due_at,
        sequence: 1 }];
      client = {
        read: vi.fn(async () => saved),
        readReminders: vi.fn(async () => reminders),
        scanReminders: vi.fn(async () => reminders),
        acknowledgeReminder: vi.fn(async (_profile: string, reminderId: string) => {
          reminders = reminders.filter(item => item.reminder_id !== reminderId);
        }),
        create: vi.fn(async (_profile: string, _job: string,
          value: Parameters<JobTaskClient['create']>[2]) => {
          const created: JobTask = { ...task, id: 'task-2', title: value.title,
            due_local: value.due_local, timezone: value.timezone,
            application_id: value.application_id ?? null,
            history: [{ type: 'created', timestamp: '2026-12-14T12:01:00+00:00', sequence: 1 }],
            completion_history: [] };
          saved = [...saved, created]; return created;
        }),
        edit: vi.fn(async (_profile: string, _job: string, _id: string,
          value: Parameters<JobTaskClient['edit']>[3]) => {
          const updated = { ...saved[0], ...value, id: 'task-1', due_at: '2026-12-16T17:00:00+00:00',
            history: [...saved[0].history, { type: 'edited' as const, timestamp: '2026-12-14T12:02:00+00:00', sequence: 2 }] };
          saved = saved.map(item => item.id === updated.id ? updated : item); return updated;
        }),
        snooze: vi.fn(async (_profile: string, _job: string, _id: string,
          value: Parameters<JobTaskClient['snooze']>[3]) => {
          const updated = { ...saved[0], snoozed_until: '2026-12-17T16:00:00+00:00',
            history: [...saved[0].history, { type: 'snoozed' as const, until: value.until_local,
              timestamp: '2026-12-14T12:03:00+00:00', sequence: 3 }] };
          saved = saved.map(item => item.id === updated.id ? updated : item); return updated;
        }),
        cancel: vi.fn(),
        complete: vi.fn(async (_profile: string, _job: string, _id: string,
          _value: Parameters<JobTaskClient['complete']>[3]) => {
          const updated = { ...saved[0], status: 'COMPLETED' as const,
            completion_history: [{ timestamp: '2026-12-14T12:04:00+00:00', sequence: 4 }],
            history: [...saved[0].history, { type: 'completed' as const,
              timestamp: '2026-12-14T12:04:00+00:00', sequence: 4 }] };
          saved = saved.map(item => item.id === updated.id ? updated : item); return updated;
        }),
      };
      container = document.createElement('div');
      document.body.appendChild(container);
      root = createRoot(container);
    });

    afterEach(async () => {
      await act(async () => { root.unmount(); });
      container.remove();
      browserZone.mockRestore();
      vi.unstubAllGlobals();
    });

    async function render(profileId = 'fixture', jobId = 'job-1') {
      await act(async () => { root.render(<JobTasks profileId={profileId} jobId={jobId} client={client}/>); });
      await waitFor(() => expect(client.read).toHaveBeenCalledWith(profileId, jobId));
      await waitFor(() => expect(queryByRole(container, 'status')).toBeNull());
      if (jobId === 'job-1') {
        await waitFor(() => expect(getByRole(container, 'list', { name: 'Due reminders for this job' })).toBeTruthy());
      }
    }

    async function renderApplication(profileId = 'fixture', jobId = 'job-1',
                                     applicationId = 'app-1') {
      await act(async () => {
        root.render(<ApplicationJobTasks profileId={profileId} jobId={jobId}
          applicationId={applicationId} client={client}/>);
      });
      await waitFor(() => expect(client.read).toHaveBeenCalledWith(profileId, jobId));
      await waitFor(() => expect(queryByRole(container, 'status')).toBeNull());
    }

    it('isolates deferred same-job scan and acknowledgement across profile changes', async () => {
      const otherTask = { ...task, id: 'other-profile-task', title: 'Other profile task' };
      const currentReminder = fixtureReminder();
      const otherReminder = { ...currentReminder, reminder_id: 'other-profile-reminder',
        task_id: otherTask.id, profile_id: 'other-profile', title: otherTask.title };
      vi.mocked(client.read).mockImplementation(async profileId =>
        profileId === 'fixture' ? [task] : [otherTask]);
      vi.mocked(client.readReminders).mockImplementation(async profileId =>
        profileId === 'fixture' ? [currentReminder] : [otherReminder]);
      await render();

      const oldAck = deferred<void>();
      vi.mocked(client.acknowledgeReminder).mockReturnValueOnce(oldAck.promise);
      fireEvent.click(getByRole(container, 'button', { name: 'Dismiss reminder for Prepare interview notes' }));
      await waitFor(() => expect(client.acknowledgeReminder).toHaveBeenCalled());

      await render('other-profile', 'job-1');
      expect(container.textContent).toContain('Other profile task');
      expect(container.textContent).not.toContain('Prepare interview notes');
      expect((getByRole(container, 'button', { name: 'Check due reminders' }) as HTMLButtonElement).disabled).toBe(false);
      expect((getByLabelText(container, 'New task title') as HTMLInputElement).value).toBe('');
      await act(async () => { oldAck.reject(new Error('stale acknowledgement')); });
      expect(queryByRole(container, 'alert')).toBeNull();
      expect(container.textContent).toContain('Other profile task');

      const oldScan = deferred<JobTaskReminder[]>();
      const scanReminders = client.scanReminders;
      if (!scanReminders) throw new Error('Synthetic reminder scan callback is missing');
      vi.mocked(scanReminders).mockReturnValueOnce(oldScan.promise);
      fireEvent.click(getByRole(container, 'button', { name: 'Check due reminders' }));
      await waitFor(() => expect(scanReminders).toHaveBeenCalledWith('other-profile'));
      await render('fixture', 'job-1');
      await act(async () => { oldScan.resolve([]); });
      expect(container.textContent).toContain('Prepare interview notes');
      expect(container.textContent).not.toContain('Other profile task');
    });

    it('ignores a deferred different-job read and mutation after the job changes', async () => {
      const oldRead = deferred<JobTask[]>();
      const oldReminders = deferred<JobTaskReminder[]>();
      const currentReminder = fixtureReminder();
      const jobTwoTask = { ...task, id: 'job-two-task', title: 'Job two task' };
      const jobThreeTask = { ...task, id: 'job-three-task', title: 'Job three task' };
      vi.mocked(client.read).mockImplementation((_profileId, jobId) =>
        jobId === 'job-1' ? oldRead.promise : Promise.resolve(
          jobId === 'job-2' ? [jobTwoTask] : [jobThreeTask]));
      vi.mocked(client.readReminders).mockImplementationOnce(() => oldReminders.promise);

      await act(async () => { root.render(<JobTasks profileId="fixture" jobId="job-1" client={client}/>); });
      await waitFor(() => expect(client.read).toHaveBeenCalledWith('fixture', 'job-1'));
      await render('fixture', 'job-2');
      expect((getByLabelText(container, 'Task title for Job two task') as HTMLInputElement).value)
        .toBe('Job two task');
      await act(async () => {
        oldRead.reject(new Error('stale job read'));
        oldReminders.resolve([{ ...currentReminder, title: 'Stale job reminder' }]);
      });
      expect((getByLabelText(container, 'Task title for Job two task') as HTMLInputElement).value)
        .toBe('Job two task');
      expect(container.textContent).not.toContain('Stale job reminder');
      expect(queryByRole(container, 'alert')).toBeNull();

      const oldCreate = deferred<JobTask>();
      vi.mocked(client.create).mockReturnValueOnce(oldCreate.promise);
      fireEvent.change(getByRole(container, 'textbox', { name: 'New task title' }),
        { target: { value: 'Late job two task' } });
      fireEvent.change(getByLabelText(container, 'New task due date'),
        { target: { value: '2026-12-18T09:00' } });
      fireEvent.click(getByRole(container, 'button', { name: 'Add task' }));
      await waitFor(() => expect(client.create).toHaveBeenCalled());
      await render('fixture', 'job-3');
      expect((getByLabelText(container, 'Task title for Job three task') as HTMLInputElement).value)
        .toBe('Job three task');
      expect((getByLabelText(container, 'New task title') as HTMLInputElement).value).toBe('');
      expect((getByLabelText(container, 'New task due date') as HTMLInputElement).value).toBe('');
      expect((getByRole(container, 'button', { name: 'Check due reminders' }) as HTMLButtonElement).disabled).toBe(false);
      await act(async () => { oldCreate.resolve({ ...task, id: 'late-job-two-task', title: 'Late job two task' }); });
      expect((getByLabelText(container, 'Task title for Job three task') as HTMLInputElement).value)
        .toBe('Job three task');
      expect(queryByLabelText(container, 'Task title for Late job two task')).toBeNull();
      expect(queryByRole(container, 'alert')).toBeNull();
    });

    it('creates, edits, snoozes, completes and retains completion history', async () => {
      await render();
      const dismiss = getByRole(container, 'button', { name: 'Dismiss reminder for Prepare interview notes' }) as HTMLButtonElement;
      await waitFor(() => expect(dismiss.disabled).toBe(false));
      fireEvent.click(dismiss);
      await waitFor(() => expect(client.acknowledgeReminder).toHaveBeenCalledWith(
        'fixture', 'reminder-1', { request_id: expect.any(String) }));
      await waitFor(() => expect(queryByRole(container, 'button', {
        name: 'Dismiss reminder for Prepare interview notes',
      })).toBeNull());

      const newTitle = getByLabelText(container, 'New task title') as HTMLInputElement;
      const newDue = getByLabelText(container, 'New task due date') as HTMLInputElement;
      await waitFor(() => {
        expect(newTitle.disabled).toBe(false);
        expect(newDue.disabled).toBe(false);
      });
      fireEvent.change(newTitle,
        { target: { value: 'Review the role' } });
      fireEvent.change(newDue,
        { target: { value: '2026-12-18T09:00' } });
      await waitFor(() => expect((getByRole(container, 'button', { name: 'Add task' }) as HTMLButtonElement).disabled).toBe(false));
      fireEvent.click(getByRole(container, 'button', { name: 'Add task' }));
      await waitFor(() => expect(client.create).toHaveBeenCalledWith('fixture', 'job-1',
        expect.objectContaining({ title: 'Review the role', due_local: '2026-12-18T09:00',
          timezone: 'America/Chicago', request_id: expect.any(String) })));
      await waitFor(() => expect((getByLabelText(container,
        'Task title for Review the role') as HTMLInputElement).value).toBe('Review the role'));

      const firstTask = container.querySelector<HTMLElement>('[data-task-id="task-1"]');
      if (!firstTask) throw new Error('Synthetic task row was not rendered after create');
      const editableTitle = getByLabelText(firstTask, 'Task title for Prepare interview notes') as HTMLInputElement;
      await waitFor(() => expect(editableTitle.disabled).toBe(false));
      fireEvent.change(editableTitle,
        { target: { value: 'Review interview topics' } });
      await waitFor(() => expect((getByRole(firstTask, 'button', { name: 'Save task' }) as HTMLButtonElement).disabled).toBe(false));
      fireEvent.click(getByRole(firstTask, 'button', { name: 'Save task' }));
      await waitFor(() => expect(client.edit).toHaveBeenCalledWith('fixture', 'job-1', 'task-1',
        expect.objectContaining({ title: 'Review interview topics', request_id: expect.any(String) })));
      await waitFor(() => expect((getByLabelText(firstTask,
        'Task title for Review interview topics') as HTMLInputElement).value).toBe('Review interview topics'));

      const snoozeUntil = getByLabelText(firstTask,
        'Snooze Review interview topics until') as HTMLInputElement;
      await waitFor(() => expect(snoozeUntil.disabled).toBe(false));
      fireEvent.change(snoozeUntil,
        { target: { value: '2026-12-17T10:00' } });
      await waitFor(() => expect((getByRole(firstTask, 'button', { name: 'Snooze task' }) as HTMLButtonElement).disabled).toBe(false));
      fireEvent.click(getByRole(firstTask, 'button', { name: 'Snooze task' }));
      await waitFor(() => expect(client.snooze).toHaveBeenCalledWith('fixture', 'job-1', 'task-1',
        expect.objectContaining({ until_local: '2026-12-17T10:00', timezone: 'America/Chicago' })));
      await waitFor(() => expect(firstTask.textContent).toContain('snoozed'));

      await waitFor(() => expect((getByRole(firstTask, 'button', { name: 'Complete task' }) as HTMLButtonElement).disabled).toBe(false));
      fireEvent.click(getByRole(firstTask, 'button', { name: 'Complete task' }));
      await waitFor(() => expect(client.complete).toHaveBeenCalledWith('fixture', 'job-1', 'task-1',
        { request_id: expect.any(String) }));
      await waitFor(() => expect(getByRole(firstTask, 'list', {
        name: 'Completion history for Review interview topics',
      })).toBeTruthy());
      expect(queryByRole(firstTask, 'button', { name: 'Complete task' })).toBeNull();
    });

    it('shows read and write errors without changing the saved state', async () => {
      vi.mocked(client.read).mockRejectedValueOnce(new Error('private database detail'));
      await render();
      await waitFor(() => expect(getByRole(container, 'alert').textContent).toContain('could not be loaded'));
      expect(container.textContent).not.toContain('private database detail');

      vi.mocked(client.read).mockResolvedValueOnce(saved);
      await act(async () => { root.render(null); });
      await act(async () => { root.render(<JobTasks profileId="fixture" jobId="job-1" client={client}/>); });
      await waitFor(() => expect(getByRole(container, 'button', { name: 'Add task' })).toBeTruthy());
      vi.mocked(client.create).mockRejectedValueOnce(new Error('private write detail'));
      fireEvent.change(getByRole(container, 'textbox', { name: 'New task title' }),
        { target: { value: 'Fail safely' } });
      fireEvent.change(getByLabelText(container, 'New task due date'),
        { target: { value: '2026-12-18T09:00' } });
      fireEvent.click(getByRole(container, 'button', { name: 'Add task' }));
      await waitFor(() => expect(getByRole(container, 'alert').textContent).toContain('could not be created'));
      expect(container.textContent).not.toContain('private write detail');
      expect(container.textContent).toContain('Prepare interview notes');
    });

    it('keeps a reminder visible when acknowledgement fails', async () => {
      vi.mocked(client.acknowledgeReminder).mockRejectedValueOnce(new Error('private ack detail'));
      await render();
      fireEvent.click(getByRole(container, 'button', { name: 'Dismiss reminder for Prepare interview notes' }));
      await waitFor(() => expect(getByRole(container, 'alert').textContent).toContain('could not be dismissed'));
      expect(container.textContent).toContain('Prepare interview notes');
      expect(container.textContent).not.toContain('private ack detail');
    });

    it('links new and edited job tasks to an explicitly chosen application', async () => {
      await act(async () => {
        root.render(<JobTasks profileId="fixture" jobId="job-1" client={client}
          applications={[{ id: 'app-1', label: 'Synthetic application' }]}/>);
      });
      await waitFor(() => expect(client.read).toHaveBeenCalledWith('fixture', 'job-1'));
      await waitFor(() => expect(queryByRole(container, 'status')).toBeNull());
      const linkSelect = getByLabelText(container, 'New task linked application') as HTMLSelectElement;
      expect(linkSelect.value).toBe('');
      fireEvent.change(linkSelect, { target: { value: 'app-1' } });
      fireEvent.change(getByRole(container, 'textbox', { name: 'New task title' }),
        { target: { value: 'Send application follow-up' } });
      fireEvent.change(getByLabelText(container, 'New task due date'),
        { target: { value: '2026-12-18T09:00' } });
      fireEvent.click(getByRole(container, 'button', { name: 'Add task' }));
      await waitFor(() => expect(client.create).toHaveBeenCalledWith('fixture', 'job-1',
        expect.objectContaining({ title: 'Send application follow-up',
          application_id: 'app-1', request_id: expect.any(String) })));
      await waitFor(() => expect(getByLabelText(container,
        'Task title for Send application follow-up')).toBeTruthy());

      fireEvent.change(getByRole(container, 'textbox', { name: 'New task title' }),
        { target: { value: 'Job-only follow-up' } });
      fireEvent.change(getByLabelText(container, 'New task due date'),
        { target: { value: '2026-12-19T09:00' } });
      await waitFor(() => expect((getByRole(container, 'button', { name: 'Add task' }) as HTMLButtonElement).disabled).toBe(false));
      fireEvent.click(getByRole(container, 'button', { name: 'Add task' }));
      await waitFor(() => expect(client.create).toHaveBeenLastCalledWith('fixture', 'job-1',
        expect.objectContaining({ application_id: null })));
    });

    it('shows application links on job tasks and lets an edit change the link', async () => {
      saved = [{ ...task, application_id: 'app-1' }];
      vi.mocked(client.edit).mockImplementation(async (_profile, _job, _id, value) => {
        const updated: JobTask = { ...saved[0], ...value, id: 'task-1',
          application_id: value.application_id ?? null };
        saved = [updated];
        return updated;
      });
      await act(async () => {
        root.render(<JobTasks profileId="fixture" jobId="job-1" client={client}
          applications={[{ id: 'app-1', label: 'Synthetic application' }]}/>);
      });
      await waitFor(() => expect(client.read).toHaveBeenCalledWith('fixture', 'job-1'));
      await waitFor(() => expect(container.textContent).toContain(
        'Linked to application: Synthetic application'));
      const row = container.querySelector<HTMLElement>('[data-task-id="task-1"]');
      if (!row) throw new Error('Synthetic task row was not rendered');
      const linkSelect = getByLabelText(row,
        'Linked application for Prepare interview notes') as HTMLSelectElement;
      expect(linkSelect.value).toBe('app-1');
      fireEvent.change(linkSelect, { target: { value: '' } });
      fireEvent.click(getByRole(row, 'button', { name: 'Save task' }));
      await waitFor(() => expect(client.edit).toHaveBeenCalledWith('fixture', 'job-1', 'task-1',
        expect.objectContaining({ application_id: null })));
      await waitFor(() => expect(container.textContent).not.toContain('Linked to application'));

      saved = [{ ...task, application_id: 'app-unknown' }];
      vi.mocked(client.read).mockResolvedValue([{ ...task, application_id: 'app-unknown' }]);
      await render('other', 'job-1');
      expect(container.textContent).toContain('Linked to an application.');
      expect(queryByLabelText(container, 'New task linked application')).toBeNull();
    });

    it('shows only application-linked tasks and reminders in the application panel and creates linked tasks', async () => {
      const linked = { ...task, id: 'task-linked', title: 'Linked follow-up',
        application_id: 'app-1' };
      const otherApp = { ...task, id: 'task-other-app', title: 'Other application task',
        application_id: 'app-2' };
      const jobOnly = { ...task, id: 'task-job-only', title: 'Job-only task',
        application_id: null };
      saved = [linked, otherApp, jobOnly];
      reminders = [
        { reminder_id: 'reminder-linked', task_id: linked.id, profile_id: 'fixture',
          job_id: 'job-1', title: linked.title, due_at: task.due_at,
          reminder_at: task.due_at, sequence: 1, application_id: 'app-1' },
        { reminder_id: 'reminder-job-only', task_id: jobOnly.id, profile_id: 'fixture',
          job_id: 'job-1', title: jobOnly.title, due_at: task.due_at,
          reminder_at: task.due_at, sequence: 1, application_id: null },
        { reminder_id: 'reminder-other-app', task_id: otherApp.id, profile_id: 'fixture',
          job_id: 'job-1', title: otherApp.title, due_at: task.due_at,
          reminder_at: task.due_at, sequence: 1, application_id: 'app-2' },
      ];
      await renderApplication();
      expect(container.textContent).toContain('Linked follow-up');
      expect(container.textContent).toContain('Linked to this application.');
      expect(container.textContent).not.toContain('Job-only task');
      expect(container.textContent).not.toContain('Other application task');
      expect(getByRole(container, 'list', { name: 'Due reminders for this application' })
        .textContent).toContain('Linked follow-up');
      expect(container.textContent).not.toContain('Job-only task');
      expect(container.textContent).not.toContain('Other application task');

      fireEvent.change(getByRole(container, 'textbox', { name: 'New task title' }),
        { target: { value: 'Application interview prep' } });
      fireEvent.change(getByLabelText(container, 'New task due date'),
        { target: { value: '2026-12-18T09:00' } });
      await waitFor(() => expect((getByRole(container, 'button', { name: 'Add task' }) as HTMLButtonElement).disabled).toBe(false));
      fireEvent.click(getByRole(container, 'button', { name: 'Add task' }));
      await waitFor(() => expect(client.create).toHaveBeenCalledWith('fixture', 'job-1',
        expect.objectContaining({ title: 'Application interview prep',
          application_id: 'app-1', request_id: expect.any(String) })));
      await waitFor(() => expect((getByLabelText(container,
        'Task title for Application interview prep') as HTMLInputElement).value)
        .toBe('Application interview prep'));

      const linkedRow = container.querySelector<HTMLElement>('[data-task-id="task-linked"]');
      if (!linkedRow) throw new Error('Synthetic linked task row was not rendered');
      fireEvent.change(getByLabelText(linkedRow, 'Task title for Linked follow-up'),
        { target: { value: 'Updated linked follow-up' } });
      fireEvent.click(getByRole(linkedRow, 'button', { name: 'Save task' }));
      await waitFor(() => expect(client.edit).toHaveBeenCalledWith('fixture', 'job-1',
        'task-linked', expect.objectContaining({ title: 'Updated linked follow-up' })));
      const editCall = vi.mocked(client.edit).mock.calls.at(-1);
      expect(editCall?.[3]).not.toHaveProperty('application_id');

      const dismiss = getByRole(container, 'button',
        { name: 'Dismiss reminder for Linked follow-up' }) as HTMLButtonElement;
      await waitFor(() => expect(dismiss.disabled).toBe(false));
      fireEvent.click(dismiss);
      await waitFor(() => expect(client.acknowledgeReminder).toHaveBeenCalledWith(
        'fixture', 'reminder-linked', { request_id: expect.any(String) }));

      await renderApplication('fixture', 'job-1', 'app-2');
      expect(container.textContent).toContain('Other application task');
      expect(container.textContent).not.toContain('Linked follow-up');
      expect((getByLabelText(container, 'New task title') as HTMLInputElement).value).toBe('');
    });
  });
});
