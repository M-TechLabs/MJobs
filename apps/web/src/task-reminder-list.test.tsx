// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getByRole, queryByRole, waitFor } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { TaskReminderList } from './task-reminder-list';
import type { JobTaskReminder } from './job-tasks';

const reminder: JobTaskReminder = {
  reminder_id: 'r1', task_id: 't1', profile_id: 'fixture', job_id: 'job-9', title: 'Follow up',
  due_at: '2026-12-16T16:30:00+00:00', reminder_at: '2026-12-16T16:30:00+00:00', sequence: 1,
  job_title: 'Engineer', company: 'Example',
};

describe('profile task reminder list', () => {
  let container: HTMLDivElement;
  let root: Root;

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

  it('lists reminders with their job, opens it and dismisses', async () => {
    const onOpenJob = vi.fn();
    const client = {
      readReminders: vi.fn().mockResolvedValue([reminder]),
      acknowledgeReminder: vi.fn().mockResolvedValue(undefined),
    };
    await act(async () => root.render(
      <TaskReminderList profileId="fixture" client={client} onOpenJob={onOpenJob}/>));
    await waitFor(() => expect(container.textContent).toContain('Engineer at Example'));
    await act(async () => { fireEvent.click(getByRole(container, 'button', { name: 'Open job for Follow up' })); });
    expect(onOpenJob).toHaveBeenCalledWith('job-9');
    await act(async () => { fireEvent.click(getByRole(container, 'button', { name: 'Dismiss reminder for Follow up' })); });
    expect(client.acknowledgeReminder).toHaveBeenCalledWith('fixture', 'r1', expect.anything());
    expect(container.textContent).toContain('No task reminders are due.');
  });

  it('shows an unreadable job as a warning row beside readable reminders', async () => {
    const warning = { unavailable: true, reminder_id: 'unavailable:job-2', job_id: 'job-2',
      job_title: 'Analyst', company: 'Stale Co' } as JobTaskReminder;
    const client = {
      readReminders: vi.fn().mockResolvedValue([reminder, warning]),
      acknowledgeReminder: vi.fn(),
    };
    await act(async () => root.render(
      <TaskReminderList profileId="fixture" client={client} onOpenJob={vi.fn()}/>));
    await waitFor(() => expect(container.querySelectorAll('li')).toHaveLength(2));
    expect(container.textContent).toContain('Follow up');
    expect(container.textContent).toContain('Warning: reminders for Analyst at Stale Co could not');
    expect(container.textContent).not.toContain('Dismiss reminder for undefined');
  });

  it('explains how to recover when the list is unavailable', async () => {
    const client = {
      readReminders: vi.fn().mockRejectedValue(new Error('404')),
      acknowledgeReminder: vi.fn(),
    };
    await act(async () => root.render(
      <TaskReminderList profileId="fixture" client={client} onOpenJob={vi.fn()}/>));
    await waitFor(() => expect(container.textContent).toContain('could not be loaded'));
    expect(container.textContent).not.toContain('No task reminders are due.');
  });

  it('shows explicit application context and opens the linked application when wired', async () => {
    const linked = { ...reminder, application_id: 'app-1',
      application_state: 'DRAFT', application_target: 'MOCK' };
    const client = {
      readReminders: vi.fn().mockResolvedValue([linked]),
      acknowledgeReminder: vi.fn().mockResolvedValue(undefined),
    };
    const onOpenJob = vi.fn();
    const onOpenApplication = vi.fn();
    await act(async () => root.render(
      <TaskReminderList profileId="fixture" client={client} onOpenJob={onOpenJob}
        onOpenApplication={onOpenApplication}/>));
    await waitFor(() => expect(container.textContent).toContain('Application-linked task'));
    expect(container.textContent).toContain('application state DRAFT');
    expect(container.querySelector('[data-application-id="app-1"]')).toBeTruthy();
    fireEvent.click(getByRole(container, 'button', { name: 'Open application for Follow up' }));
    expect(onOpenApplication).toHaveBeenCalledWith('app-1', 'job-9');
    fireEvent.click(getByRole(container, 'button', { name: 'Open job for Follow up' }));
    expect(onOpenJob).toHaveBeenCalledWith('job-9');

    await act(async () => root.unmount());
    root = createRoot(container);
    await act(async () => root.render(
      <TaskReminderList profileId="fixture" client={client} onOpenJob={onOpenJob}/>));
    await waitFor(() => expect(container.textContent).toContain('Application-linked task'));
    expect(queryByRole(container, 'button', { name: 'Open application for Follow up' })).toBeNull();
  });
});
