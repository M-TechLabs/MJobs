import { afterEach, describe, expect, it, vi } from 'vitest';
import { jobTasksClient } from './job-tasks-client';

function mockFetch(status: number, body: unknown) {
  const fetchMock = vi.fn(async () => new Response(JSON.stringify(body), {
    status, headers: { 'Content-Type': 'application/json' } }));
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

afterEach(() => vi.unstubAllGlobals());

describe('jobTasksClient', () => {
  it('encodes profile, job and task identifiers and posts exact bodies', async () => {
    const fetchMock = mockFetch(200, { id: 't' });
    await jobTasksClient.snooze('p/../x', 'job 1', 'task?', {
      until_local: '2999-01-01T09:00', timezone: 'UTC', request_id: 'r' });
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(String(url)).toContain('/profiles/p%2F..%2Fx/jobs/job%201/tasks/task%3F/snooze');
    expect(init.method).toBe('POST');
    expect(JSON.parse(String(init.body))).toEqual({
      until_local: '2999-01-01T09:00', timezone: 'UTC', request_id: 'r' });
  });

  it('reads with GET and never uses a submission route', async () => {
    const fetchMock = mockFetch(200, []);
    await jobTasksClient.read('p', 'j');
    await jobTasksClient.readReminders('p');
    for (const call of fetchMock.mock.calls as unknown as [string, RequestInit?][]) {
      expect(String(call[0])).not.toMatch(/submit|apply/i);
      expect(call[1]?.method ?? 'GET').toBe('GET');
    }
  });

  it('surfaces a 404 for a foreign profile or unauthorized job as an error', async () => {
    mockFetch(404, { detail: 'Job task resource not found' });
    await expect(jobTasksClient.read('foreign', 'job')).rejects.toThrow('Job task resource not found');
  });

  it('surfaces a 422 for malformed fields', async () => {
    mockFetch(422, { detail: 'Task request is invalid' });
    await expect(jobTasksClient.create('p', 'j', {
      title: '', due_local: 'bad', timezone: 'Mars/Base', request_id: 'r' })).rejects.toThrow('Task request is invalid');
  });

  it('sends explicit application links on create and edit without changing job-scoped routes', async () => {
    const fetchMock = mockFetch(200, { id: 't', application_id: 'app-1' });
    await jobTasksClient.create('p', 'j', {
      title: 'Linked task', due_local: '2999-01-01T09:00', timezone: 'UTC',
      application_id: 'app-1', request_id: 'create-linked' });
    await jobTasksClient.edit('p', 'j', 't', {
      title: 'Unlinked task', due_local: '2999-01-01T09:00', timezone: 'UTC',
      application_id: null, request_id: 'edit-unlinked' });
    const calls = fetchMock.mock.calls as unknown as [string, RequestInit][];
    expect(String(calls[0][0])).toContain('/profiles/p/jobs/j/tasks');
    expect(JSON.parse(String(calls[0][1].body))).toEqual({
      title: 'Linked task', due_local: '2999-01-01T09:00', timezone: 'UTC',
      application_id: 'app-1', request_id: 'create-linked' });
    expect(String(calls[1][0])).toContain('/profiles/p/jobs/j/tasks/t/edit');
    expect(JSON.parse(String(calls[1][1].body))).toEqual({
      title: 'Unlinked task', due_local: '2999-01-01T09:00', timezone: 'UTC',
      application_id: null, request_id: 'edit-unlinked' });
  });
});
