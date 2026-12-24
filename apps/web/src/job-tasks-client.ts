import { api } from './api';
import type { JobTask, JobTaskClient, JobTaskReminder } from './job-tasks';

const post = <T,>(path: string, value: unknown) =>
  api<T>(path, { method: 'POST', body: JSON.stringify(value) });

const jobBase = (profileId: string, jobId: string) =>
  `/profiles/${encodeURIComponent(profileId)}/jobs/${encodeURIComponent(jobId)}/tasks`;
const remindersBase = (profileId: string) =>
  `/profiles/${encodeURIComponent(profileId)}/task-reminders`;

/** Local-only, profile-scoped job-task client; every call is bound to the given profile and job. */
export const jobTasksClient: JobTaskClient = {
  read: (profileId, jobId) => api<JobTask[]>(jobBase(profileId, jobId)),
  readReminders: profileId => api<JobTaskReminder[]>(remindersBase(profileId)),
  scanReminders: profileId => post<JobTaskReminder[]>(`${remindersBase(profileId)}/scan`, {}),
  acknowledgeReminder: async (profileId, reminderId, value) => {
    await post(`${remindersBase(profileId)}/${encodeURIComponent(reminderId)}/ack`, value);
  },
  create: (profileId, jobId, value) => post<JobTask>(jobBase(profileId, jobId), value),
  edit: (profileId, jobId, taskId, value) =>
    post<JobTask>(`${jobBase(profileId, jobId)}/${encodeURIComponent(taskId)}/edit`, value),
  snooze: (profileId, jobId, taskId, value) =>
    post<JobTask>(`${jobBase(profileId, jobId)}/${encodeURIComponent(taskId)}/snooze`, value),
  cancel: (profileId, jobId, taskId, value) =>
    post<JobTask>(`${jobBase(profileId, jobId)}/${encodeURIComponent(taskId)}/cancel`, value),
  complete: (profileId, jobId, taskId, value) =>
    post<JobTask>(`${jobBase(profileId, jobId)}/${encodeURIComponent(taskId)}/complete`, value),
};
