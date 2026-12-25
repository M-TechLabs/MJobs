import React, { useEffect, useRef, useState } from 'react';

export type JobTaskHistoryEvent = {
  type: 'created' | 'edited' | 'snoozed' | 'completed' | 'cancelled';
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
  status: 'OPEN' | 'COMPLETED' | 'CANCELLED';
  snoozed_until: string | null;
  /** Explicit application link; null or absent for a job-only task. */
  application_id?: string | null;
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
  job_title?: string;
  company?: string;
  application_id?: string | null;
  application_state?: string | null;
  application_target?: string | null;
  /** A warning row: this job could not be read, so only job fields are present. */
  unavailable?: boolean;
};

export type JobTaskApplicationOption = {
  id: string;
  label: string;
};

export type Fold = 0 | 1;

export type JobTaskClient = {
  read(profileId: string, jobId: string): Promise<JobTask[]>;
  readReminders(profileId: string): Promise<JobTaskReminder[]>;
  scanReminders?(profileId: string): Promise<JobTaskReminder[]>;
  acknowledgeReminder(profileId: string, reminderId: string,
                      value: { request_id: string }): Promise<void>;
  create(profileId: string, jobId: string, value: {
    title: string; due_local: string; timezone: string; fold?: Fold;
    application_id?: string | null; request_id: string;
  }): Promise<JobTask>;
  edit(profileId: string, jobId: string, taskId: string, value: {
    title: string; due_local: string; timezone: string; fold?: Fold;
    application_id?: string | null; request_id: string;
  }): Promise<JobTask>;
  snooze(profileId: string, jobId: string, taskId: string, value: {
    until_local: string; timezone: string; fold?: Fold; request_id: string;
  }): Promise<JobTask>;
  cancel(profileId: string, jobId: string, taskId: string,
         value: { request_id: string }): Promise<JobTask>;
  complete(profileId: string, jobId: string, taskId: string,
           value: { request_id: string }): Promise<JobTask>;
};

function requestId(): string {
  return crypto.randomUUID();
}

function browserTimezone(): string {
  return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
}

const foldValue = (choice: string): { fold?: Fold } =>
  choice === '' ? {} : { fold: choice === '1' ? 1 : 0 };

/** Only needed for a wall-clock time that happens twice when clocks go back. */
function FoldChoice({ label, value, disabled, onChange }: {
  label: string; value: string; disabled: boolean; onChange(value: string): void;
}) {
  return <label>If this time occurs twice<select aria-label={label} value={value}
    disabled={disabled} onChange={event => onChange(event.target.value)}>
    <option value="">Not a repeated time</option>
    <option value="0">Earlier occurrence</option>
    <option value="1">Later occurrence</option>
  </select></label>;
}

function updateTask(tasks: JobTask[], value: JobTask): JobTask[] {
  return [...tasks.filter(task => task.id !== value.id), value]
    .sort((left, right) => left.due_at.localeCompare(right.due_at));
}

function JobTaskRow({ task, disabled, applicationOptions, linkedToThisApplication,
  onEdit, onSnooze, onComplete, onCancel }: {
  task: JobTask;
  disabled: boolean;
  applicationOptions?: JobTaskApplicationOption[];
  linkedToThisApplication?: boolean;
  onEdit(value: {
    title: string; due_local: string; timezone: string; fold?: Fold;
    application_id?: string | null;
  }): Promise<void>;
  onSnooze(value: { until_local: string; timezone: string; fold?: Fold }): Promise<void>;
  onComplete(): Promise<void>;
  onCancel(): Promise<void>;
}) {
  const [title, setTitle] = useState(task.title);
  const [dueLocal, setDueLocal] = useState(task.due_local);
  const [timezone, setTimezone] = useState(task.timezone);
  const [snoozeLocal, setSnoozeLocal] = useState('');
  const [dueFold, setDueFold] = useState('');
  const [snoozeFold, setSnoozeFold] = useState('');
  const [linkedApplication, setLinkedApplication] = useState(task.application_id ?? '');
  const closed = task.status !== 'OPEN';
  const linkOptions = applicationOptions
    ? [...applicationOptions.filter(option => option.id !== task.application_id),
       ...(task.application_id ? [{
         id: task.application_id,
         label: applicationOptions.find(option => option.id === task.application_id)?.label
           ?? 'Linked application',
       }] : [])]
    : undefined;
  const linkedLabel = task.application_id
    ? applicationOptions?.find(option => option.id === task.application_id)?.label
    : undefined;

  return <li data-task-id={task.id}>
    <form aria-label={`Edit ${task.title}`} onSubmit={event => {
      event.preventDefault();
      void onEdit({
        title, due_local: dueLocal, timezone, ...foldValue(dueFold),
        ...(applicationOptions ? { application_id: linkedApplication || null } : {}),
      });
    }}>
      <label>Task title<input aria-label={`Task title for ${task.title}`} maxLength={200}
        value={title} disabled={disabled || closed}
        onChange={event => setTitle(event.target.value)}/></label>
      <label>Due date and time<input aria-label={`Due date for ${task.title}`} type="datetime-local"
        value={dueLocal} disabled={disabled || closed}
        onChange={event => setDueLocal(event.target.value)}/></label>
      <label>IANA timezone<input aria-label={`Timezone for ${task.title}`} maxLength={128}
        value={timezone} disabled={disabled || closed}
        onChange={event => setTimezone(event.target.value)}/></label>
      <FoldChoice label={`Repeated time choice for ${task.title}`} value={dueFold}
        disabled={disabled || closed} onChange={setDueFold}/>
      {applicationOptions && <label>Linked application for {task.title}
        <select aria-label={`Linked application for ${task.title}`} value={linkedApplication}
          disabled={disabled || closed} onChange={event => setLinkedApplication(event.target.value)}>
          <option value="">Job only</option>
          {(linkOptions ?? []).map(option => <option key={option.id} value={option.id}>
            {option.label}
          </option>)}
        </select>
      </label>}
      <button type="submit" disabled={disabled || closed || !title.trim() || !dueLocal || !timezone.trim()}>
        Save task
      </button>
    </form>
    <p>Due {task.due_local} ({task.timezone}){task.snoozed_until ? ' · snoozed' : ''}</p>
    {task.application_id && (linkedToThisApplication
      ? <p data-application-id={task.application_id}>Linked to this application.</p>
      : <p data-application-id={task.application_id}>
        {linkedLabel ? `Linked to application: ${linkedLabel}` : 'Linked to an application.'}
      </p>)}
    <p>Status: {{ OPEN: 'Open', COMPLETED: 'Completed', CANCELLED: 'Cancelled' }[task.status]}</p>
    {task.completion_history.length > 0 && <ol aria-label={`Completion history for ${task.title}`}>
      {task.completion_history.map(item => <li key={item.sequence}>{item.timestamp}</li>)}
    </ol>}
    <h4>Task history</h4>
    <ol aria-label={`Task history for ${task.title}`}>
      {task.history.map(event => <li key={event.sequence}>
        {event.type}{event.until ? ` until ${event.until}` : ''} · {event.timestamp}
      </li>)}
    </ol>
    {!closed && <>
      <label>Snooze until<input aria-label={`Snooze ${task.title} until`} type="datetime-local"
        value={snoozeLocal} disabled={disabled}
        onChange={event => setSnoozeLocal(event.target.value)}/></label>
      <FoldChoice label={`Repeated snooze time choice for ${task.title}`} value={snoozeFold}
        disabled={disabled} onChange={setSnoozeFold}/>
      <button type="button" disabled={disabled || !snoozeLocal || !timezone.trim()}
        onClick={() => void onSnooze({ until_local: snoozeLocal, timezone, ...foldValue(snoozeFold) })}>Snooze task</button>
      <button type="button" disabled={disabled} onClick={() => void onComplete()}>
        Complete task
      </button>
      <button type="button" disabled={disabled} onClick={() => void onCancel()}>
        Cancel task
      </button>
    </>}
  </li>;
}

export function JobTasks({ profileId, jobId, client, applications }: {
  profileId: string;
  jobId: string;
  client: JobTaskClient;
  applications?: JobTaskApplicationOption[];
}) {
  const scopeKey = JSON.stringify([profileId, jobId]);
  return <JobTasksForScope key={scopeKey} profileId={profileId} jobId={jobId} client={client}
    applications={applications}/>;
}

/** Application-detail panel: shows and creates only tasks explicitly linked to this application. */
export function ApplicationJobTasks({ profileId, jobId, applicationId, client }: {
  profileId: string;
  jobId: string;
  applicationId: string;
  client: JobTaskClient;
}) {
  if (!jobId || !applicationId) {
    return <section aria-label="Application tasks">
      <h3>Tasks for this application</h3>
      <p>Save this application with a job before adding tasks.</p>
    </section>;
  }
  const scopeKey = JSON.stringify([profileId, jobId, applicationId]);
  return <JobTasksForScope key={scopeKey} profileId={profileId} jobId={jobId}
    applicationId={applicationId} client={client}/>;
}

function JobTasksForScope({ profileId, jobId, client, applicationId, applications }: {
  profileId: string;
  jobId: string;
  client: JobTaskClient;
  applicationId?: string;
  applications?: JobTaskApplicationOption[];
}) {
  const applicationMode = applicationId !== undefined;
  const active = useRef(true);
  const [tasks, setTasks] = useState<JobTask[]>([]);
  const [reminders, setReminders] = useState<JobTaskReminder[]>([]);
  const [title, setTitle] = useState('');
  const [dueLocal, setDueLocal] = useState('');
  const [timezone, setTimezone] = useState(browserTimezone);
  const [dueFold, setDueFold] = useState('');
  const [linkedApplication, setLinkedApplication] = useState('');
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
    setLinkedApplication('');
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
      if (active.current) setError('The task change could not be saved. Check the task and try again. A time that occurs twice needs the earlier or later choice.');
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
        title, due_local: dueLocal, timezone, ...foldValue(dueFold), request_id: requestId(),
        ...(applicationMode ? { application_id: applicationId }
          : applications ? { application_id: linkedApplication || null } : {}),
      });
      if (!active.current) return;
      setTasks(previous => updateTask(previous, created));
      await refreshReminders();
      if (active.current) {
        setTitle('');
        setDueLocal('');
        setDueFold('');
        setLinkedApplication('');
      }
    } catch {
      if (active.current) setError('The task could not be created. Check its title, due time, and timezone. A time that occurs twice needs the earlier or later choice.');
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

  const jobReminders = reminders.filter(reminder => reminder.job_id === jobId
    && !reminder.unavailable
    && (!applicationMode || reminder.application_id === applicationId));
  const visibleTasks = applicationMode
    ? tasks.filter(task => task.application_id === applicationId)
    : tasks;

  return <section aria-label={applicationMode ? 'Application tasks' : 'Job tasks'}>
    <h3>{applicationMode ? 'Tasks for this application' : 'Tasks and reminders'}</h3>
    <p>These reminders help you plan{applicationMode ? ' application follow-up' : ''}. Completing a task never submits an application.</p>
    <section aria-label="Due task reminders">
      {reminderError && <p role="alert">{reminderError}</p>}
      {client.scanReminders && <button type="button" disabled={busy}
        onClick={() => void scanReminders()}>Check due reminders</button>}
      {jobReminders.length > 0 && <ul aria-label={applicationMode
        ? 'Due reminders for this application' : 'Due reminders for this job'}>
        {jobReminders.map(reminder => <li key={reminder.reminder_id}>
          <strong>{reminder.title}</strong> · due {reminder.due_at}
          <button type="button" disabled={busy}
            onClick={() => void dismissReminder(reminder)}>
            Dismiss reminder for {reminder.title}
          </button>
        </li>)}
      </ul>}
    </section>
    <form aria-label={applicationMode ? 'Create application task' : 'Create task'}
      onSubmit={event => void create(event)}>
      <label>Task title<input aria-label="New task title" maxLength={200} value={title}
        disabled={busy} onChange={event => setTitle(event.target.value)}/></label>
      <label>Due date and time<input aria-label="New task due date" type="datetime-local"
        value={dueLocal} disabled={busy} onChange={event => setDueLocal(event.target.value)}/></label>
      <label>IANA timezone<input aria-label="New task timezone" maxLength={128}
        value={timezone} disabled={busy} onChange={event => setTimezone(event.target.value)}/></label>
      <FoldChoice label="New task repeated time choice" value={dueFold} disabled={busy}
        onChange={setDueFold}/>
      {!applicationMode && applications && applications.length > 0
        && <label>Linked application (optional)
          <select aria-label="New task linked application" value={linkedApplication}
            disabled={busy} onChange={event => setLinkedApplication(event.target.value)}>
            <option value="">Job only</option>
            {applications.map(option => <option key={option.id} value={option.id}>
              {option.label}
            </option>)}
          </select>
        </label>}
      {applicationMode && <p>New tasks are linked to this application.</p>}
      <button type="submit" disabled={busy || !title.trim() || !dueLocal || !timezone.trim()}>
        Add task
      </button>
    </form>
    {loading && <p role="status">{applicationMode ? 'Loading application tasks…' : 'Loading job tasks…'}</p>}
    {error && <p role="alert">{error}</p>}
    {!loading && !error && visibleTasks.length === 0 && <p>{applicationMode
      ? 'No tasks are linked to this application.' : 'No tasks are saved for this job.'}</p>}
    <ol aria-label={applicationMode ? 'Saved application tasks' : 'Saved job tasks'}>
      {visibleTasks.map(task => <JobTaskRow key={task.id} task={task} disabled={busy}
        applicationOptions={applicationMode ? undefined : applications}
        linkedToThisApplication={applicationMode}
        onEdit={value => perform(() => client.edit(profileId, jobId, task.id, {
          ...value, request_id: requestId(),
        }))}
        onSnooze={value => perform(() => client.snooze(profileId, jobId, task.id, {
          ...value, request_id: requestId(),
        }))}
        onCancel={() => perform(() => client.cancel(profileId, jobId, task.id,
          { request_id: requestId() }))}
        onComplete={() => perform(() => client.complete(profileId, jobId, task.id,
          { request_id: requestId() }))}/>) }
    </ol>
  </section>;
}
