import React, { useEffect, useState } from 'react';
import type { JobTaskClient, JobTaskReminder } from './job-tasks';

type Client = Pick<JobTaskClient, 'readReminders' | 'scanReminders' | 'acknowledgeReminder'>;

const UNAVAILABLE = 'Task reminders could not be loaded. Try checking again.';

/** Every pending reminder for one profile. Mount with a key per profile. */
export function TaskReminderList({ profileId, client, onOpenJob, onOpenApplication }: {
  profileId: string;
  client: Client;
  onOpenJob(jobId: string): void;
  onOpenApplication?(applicationId: string, jobId: string): void;
}) {
  const [reminders, setReminders] = useState<JobTaskReminder[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function run(action: () => Promise<JobTaskReminder[]>, failure: string) {
    setBusy(true);
    setError(null);
    try {
      setReminders(await action());
    } catch {
      setError(failure);
    } finally {
      setBusy(false);
    }
  }

  useEffect(() => {
    void run(() => client.readReminders(profileId), UNAVAILABLE);
  }, [client, profileId]);

  return <section className="panel" aria-label="All task reminders">
    <h2>Task reminders</h2>
    {error && <p role="status">{error}</p>}
    {reminders?.length === 0 && <p>No task reminders are due.</p>}
    {reminders && reminders.length > 0 && <ul aria-label="Due reminders for this profile">
      {reminders.map(reminder => reminder.unavailable ? <li key={reminder.reminder_id}>
        <strong>Warning:</strong> reminders for {reminder.job_title
          ? `${reminder.job_title} at ${reminder.company}` : `job ${reminder.job_id}`} could not
        be read and are not shown. Refresh matches, then check again.
        <button type="button" onClick={() => onOpenJob(reminder.job_id)}>
          Open job {reminder.job_title ?? reminder.job_id}
        </button>
      </li> : <li key={reminder.reminder_id}>
        <strong>{reminder.title}</strong> · {reminder.job_title} at {reminder.company} · due {reminder.due_at}
        {reminder.application_id && <p data-application-id={reminder.application_id}>
          Application-linked task{reminder.application_state
            ? ` · application state ${reminder.application_state}` : ''}.
        </p>}
        <button type="button" onClick={() => onOpenJob(reminder.job_id)}>
          Open job for {reminder.title}
        </button>
        {reminder.application_id && onOpenApplication && <button type="button"
          onClick={() => onOpenApplication(reminder.application_id!, reminder.job_id)}>
          Open application for {reminder.title}
        </button>}
        <button type="button" disabled={busy} onClick={() => void run(async () => {
          await client.acknowledgeReminder(profileId, reminder.reminder_id,
            { request_id: crypto.randomUUID() });
          return reminders.filter(item => item.reminder_id !== reminder.reminder_id);
        }, 'The reminder could not be dismissed.')}>
          Dismiss reminder for {reminder.title}
        </button>
      </li>)}
    </ul>}
    <button type="button" disabled={busy} onClick={() => void run(
      () => client.scanReminders ? client.scanReminders(profileId) : client.readReminders(profileId),
      UNAVAILABLE)}>Check all reminders</button>
  </section>;
}
