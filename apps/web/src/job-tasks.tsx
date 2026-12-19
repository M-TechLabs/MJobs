import React, { useEffect, useRef, useState } from 'react';

export type JobTaskHistoryEvent = {
  type: 'created' | 'edited' | 'snoozed' | 'completed';
  timestamp: string;
  sequence: number;
  until?: string;
};

export type JobTask = {
  id: string;
  title: string;
  due_local: string;
  timezone: string;
  fold: number;
  due_at: string;
  status: 'OPEN' | 'COMPLETED';
  snoozed_until: string | null;
  history: JobTaskHistoryEvent[];
  completion_history: { timestamp: string; sequence: number }[];
};

export type JobTaskReminder = {
  reminder_id: string;
  task_id: string;
  profile_id: string;
  job_id: string;
  title: string;
  due_at: string;
  reminder_at: string;
  sequence: number;
};

export type JobTaskClient = {
  read(profileId: string, jobId: string): Promise<JobTask[]>;
  readReminders(profileId: string): Promise<JobTaskReminder[]>;
  scanReminders?(profileId: string): Promise<JobTaskReminder[]>;
  acknowledgeReminder(profileId: string, reminderId: string,
                      value: { request_id: string }): Promise<void>;
  create(profileId: string, jobId: string, value: {
    title: string; due_local: string; timezone: string; request_id: string;
  }): Promise<JobTask>;
  edit(profileId: string, jobId: string, taskId: string, value: {
    title: string; due_local: string; timezone: string; request_id: string;
  }): Promise<JobTask>;
  snooze(profileId: string, jobId: string, taskId: string, value: {
    until_local: string; timezone: string; request_id: string;
  }): Promise<JobTask>;
  complete(profileId: string, jobId: string, taskId: string,
           value: { request_id: string }): Promise<JobTask>;
};

function requestId(): string {
  return crypto.randomUUID();
}

function browserTimezone(): string {
  return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
}

function updateTask(tasks: JobTask[], value: JobTask): JobTask[] {
  return [...tasks.filter(task => task.id !== value.id), value]
    .sort((left, right) => left.due_at.localeCompare(right.due_at));
}

function JobTaskRow({ task, disabled, onEdit, onSnooze, onComplete }: {
  task: JobTask;
  disabled: boolean;
  onEdit(value: { title: string; due_local: string; timezone: string }): Promise<void>;
  onSnooze(value: { until_local: string; timezone: string }): Promise<void>;
  onComplete(): Promise<void>;
}) {
  const [title, setTitle] = useState(task.title);
  const [dueLocal, setDueLocal] = useState(task.due_local);
  const [timezone, setTimezone] = useState(task.timezone);
  const [snoozeLocal, setSnoozeLocal] = useState('');
  const completed = task.status === 'COMPLETED';

  return <li data-task-id={task.id}>
    <form aria-label={`Edit ${task.title}`} onSubmit={event => {
      event.preventDefault();
      void onEdit({ title, due_local: dueLocal, timezone });
    }}>
      <label>Task title<input aria-label={`Task title for ${task.title}`} maxLength={200}
        value={title} disabled={disabled || completed}
        onChange={event => setTitle(event.target.value)}/></label>
      <label>Due date and time<input aria-label={`Due date for ${task.title}`} type="datetime-local"
        value={dueLocal} disabled={disabled || completed}
        onChange={event => setDueLocal(event.target.value)}/></label>
      <label>IANA timezone<input aria-label={`Timezone for ${task.title}`} maxLength={128}
        value={timezone} disabled={disabled || completed}
        onChange={event => setTimezone(event.target.value)}/></label>
      <button type="submit" disabled={disabled || completed || !title.trim() || !dueLocal || !timezone.trim()}>
        Save task
      </button>
    </form>
    <p>Due {task.due_local} ({task.timezone}){task.snoozed_until ? ' · snoozed' : ''}</p>
    <p>Status: {completed ? 'Completed' : 'Open'}</p>
    {task.completion_history.length > 0 && <ol aria-label={`Completion history for ${task.title}`}>
      {task.completion_history.map(item => <li key={item.sequence}>{item.timestamp}</li>)}
    </ol>}
    <h4>Task history</h4>
    <ol aria-label={`Task history for ${task.title}`}>
      {task.history.map(event => <li key={event.sequence}>
        {event.type}{event.until ? ` until ${event.until}` : ''} · {event.timestamp}
      </li>)}
    </ol>
    {!completed && <>
      <label>Snooze until<input aria-label={`Snooze ${task.title} until`} type="datetime-local"
        value={snoozeLocal} disabled={disabled}
        onChange={event => setSnoozeLocal(event.target.value)}/></label>
      <button type="button" disabled={disabled || !snoozeLocal || !timezone.trim()}
        onClick={() => void onSnooze({ until_local: snoozeLocal, timezone })}>Snooze task</button>
      <button type="button" disabled={disabled} onClick={() => void onComplete()}>
        Complete task
      </button>
    </>}
  </li>;
}

export function JobTasks({ profileId, jobId, client }: {
  profileId: string;
  jobId: string;
  client: JobTaskClient;
}) {
  const scopeKey = JSON.stringify([profileId, jobId]);
  return <JobTasksForScope key={scopeKey} profileId={profileId} jobId={jobId} client={client}/>;
}

function JobTasksForScope({ profileId, jobId, client }: {
  profileId: string;
  jobId: string;
  client: JobTaskClient;
}) {
  const active = useRef(true);
  const [tasks, setTasks] = useState<JobTask[]>([]);
  const [reminders, setReminders] = useState<JobTaskReminder[]>([]);
  const [title, setTitle] = useState('');
  const [dueLocal, setDueLocal] = useState('');
  const [timezone, setTimezone] = useState(browserTimezone);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [reminderError, setReminderError] = useState<string | null>(null);

  useEffect(() => {
    active.current = true;
    return () => { active.current = false; };
  }, []);

  useEffect(() => {
    let current = true;
    setLoading(true);
    setTasks([]);
    setReminders([]);
    setTitle('');
    setDueLocal('');
    setTimezone(browserTimezone());
    setBusy(false);
    setError(null);
    setReminderError(null);
    void client.read(profileId, jobId).then(value => {
      if (current && active.current) setTasks(value);
    }).catch(() => {
      if (current && active.current) setError('Tasks could not be loaded.');
    }).finally(() => {
      if (current && active.current) setLoading(false);
    });
    void client.readReminders(profileId).then(value => {
      if (current && active.current) {
        setReminders(value);
        setReminderError(null);
      }
    }).catch(() => {
      if (current && active.current) setReminderError('Due reminders could not be loaded.');
    });
    return () => { current = false; };
  }, [client, profileId, jobId]);

  async function refreshReminders() {
    try {
      const value = await client.readReminders(profileId);
      if (active.current) {
        setReminders(value);
        setReminderError(null);
      }
    } catch {
      if (active.current) setReminderError('Due reminders could not be refreshed.');
    }
  }

  async function scanReminders() {
    if (!client.scanReminders) return;
    setBusy(true);
    setReminderError(null);
    try {
      const value = await client.scanReminders(profileId);
      if (active.current) setReminders(value);
    } catch {
      if (active.current) setReminderError('Due reminders could not be checked.');
    } finally {
      if (active.current) setBusy(false);
    }
  }

  async function perform(action: () => Promise<JobTask>) {
    setBusy(true);
    setError(null);
    try {
      const updated = await action();
      if (!active.current) return;
      setTasks(previous => updateTask(previous, updated));
      await refreshReminders();
    } catch {
      if (active.current) setError('The task change could not be saved. Check the task and try again.');
    } finally {
      if (active.current) setBusy(false);
    }
  }

  async function create(event: React.FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const created = await client.create(profileId, jobId, {
        title, due_local: dueLocal, timezone, request_id: requestId(),
      });
      if (!active.current) return;
      setTasks(previous => updateTask(previous, created));
      await refreshReminders();
      if (active.current) {
        setTitle('');
        setDueLocal('');
      }
    } catch {
      if (active.current) setError('The task could not be created. Check its title, due time, and timezone.');
    } finally {
      if (active.current) setBusy(false);
    }
  }

  async function dismissReminder(reminder: JobTaskReminder) {
    setBusy(true);
    setReminderError(null);
    try {
      await client.acknowledgeReminder(profileId, reminder.reminder_id,
        { request_id: requestId() });
      if (!active.current) return;
      setReminders(previous => previous.filter(item => item.reminder_id !== reminder.reminder_id));
    } catch {
      if (active.current) setReminderError('The reminder could not be dismissed.');
    } finally {
      if (active.current) setBusy(false);
    }
  }

  const jobReminders = reminders.filter(reminder => reminder.job_id === jobId);

  return <section aria-label="Job tasks">
    <h3>Tasks and reminders</h3>
    <p>These reminders help you plan. Completing a task never submits an application.</p>
    <section aria-label="Due task reminders">
      {reminderError && <p role="alert">{reminderError}</p>}
      {client.scanReminders && <button type="button" disabled={busy}
        onClick={() => void scanReminders()}>Check due reminders</button>}
      {jobReminders.length > 0 && <ul aria-label="Due reminders for this job">
        {jobReminders.map(reminder => <li key={reminder.reminder_id}>
          <strong>{reminder.title}</strong> · due {reminder.due_at}
          <button type="button" disabled={busy}
            onClick={() => void dismissReminder(reminder)}>
            Dismiss reminder for {reminder.title}
          </button>
        </li>)}
      </ul>}
    </section>
    <form aria-label="Create task" onSubmit={event => void create(event)}>
      <label>Task title<input aria-label="New task title" maxLength={200} value={title}
        disabled={busy} onChange={event => setTitle(event.target.value)}/></label>
      <label>Due date and time<input aria-label="New task due date" type="datetime-local"
        value={dueLocal} disabled={busy} onChange={event => setDueLocal(event.target.value)}/></label>
      <label>IANA timezone<input aria-label="New task timezone" maxLength={128}
        value={timezone} disabled={busy} onChange={event => setTimezone(event.target.value)}/></label>
      <button type="submit" disabled={busy || !title.trim() || !dueLocal || !timezone.trim()}>
        Add task
      </button>
    </form>
    {loading && <p role="status">Loading job tasks…</p>}
    {error && <p role="alert">{error}</p>}
    {!loading && !error && tasks.length === 0 && <p>No tasks are saved for this job.</p>}
    <ol aria-label="Saved job tasks">
      {tasks.map(task => <JobTaskRow key={task.id} task={task} disabled={busy}
        onEdit={value => perform(() => client.edit(profileId, jobId, task.id, {
          ...value, request_id: requestId(),
        }))}
        onSnooze={value => perform(() => client.snooze(profileId, jobId, task.id, {
          ...value, request_id: requestId(),
        }))}
        onComplete={() => perform(() => client.complete(profileId, jobId, task.id,
          { request_id: requestId() }))}/>) }
    </ol>
  </section>;
}
