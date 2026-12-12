// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';
import {OperationProgressConnected} from './operation-progress-connected';
import type {OperationProgressRecord} from './operation-progress';

const row = (state: string, id = 'operation-1'): OperationProgressRecord => ({
  operation_id: id, operation_type: 'DISCOVER', entity_id: 'profile-1', state,
});
let container: HTMLDivElement;
let root: Root;
let mounted = false;

type ProgressStreamStub = {
  onmessage: ((event: {data: string}) => void) | null;
  onerror: (() => void) | null;
  onopen: (() => void) | null;
  close: () => void;
};

async function render(profileId: string | null, request: (path: string) => Promise<{operations: OperationProgressRecord[]}>,
  streamFactory?: (path: string) => ProgressStreamStub) {
  await act(async () => root.render(<OperationProgressConnected profileId={profileId} request={request}
    streamFactory={streamFactory}/>));
}
async function flush() { await act(async () => { await Promise.resolve(); await Promise.resolve(); }); }
async function advance(milliseconds: number) { await act(async () => { await vi.advanceTimersByTimeAsync(milliseconds); }); }
async function clickRefresh() {
  const button = Array.from(container.querySelectorAll('button')).find(item => item.textContent === 'Refresh progress');
  expect(button).toBeDefined();
  await act(async () => button!.click());
}
async function unmount() {
  if (mounted) { await act(async () => root.unmount()); mounted = false; }
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
  mounted = true;
});
afterEach(async () => {
  await unmount();
  container.remove();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('connected saved operation progress', () => {
  it('applies server-sent progress without polling and closes the stream on unmount', async () => {
    const source: ProgressStreamStub = {onmessage: null, onerror: null, onopen: null, close: vi.fn()};
    const streamFactory = vi.fn(() => source);
    const request = vi.fn().mockResolvedValue({operations: []});
    await render('profile-1', request, streamFactory);

    expect(streamFactory).toHaveBeenCalledWith('/profiles/profile-1/operations/progress/events');
    expect(request).not.toHaveBeenCalled();
    await act(async () => source.onmessage?.({data: JSON.stringify({operations: [row('RUNNING')]})}));
    expect(container.textContent).toContain('In progress');
    await act(async () => source.onmessage?.({data: JSON.stringify({operations: [
      {...row('QUEUED', 'later'), operation_type:'PREPARE', job_id:'job-1', job_label:'Example Later role'},
    ]})}));
    expect(container.textContent).toContain('Example Later role');
    await advance(10000);
    expect(request).not.toHaveBeenCalled();

    await unmount();
    expect(source.close).toHaveBeenCalledOnce();
  });

  it('falls back to saved progress requests when the event stream fails', async () => {
    const source: ProgressStreamStub = {onmessage: null, onerror: null, onopen: null, close: vi.fn()};
    const streamFactory = vi.fn(() => source);
    const request = vi.fn().mockResolvedValue({operations: [row('COMPLETED')]});
    await render('profile-1', request, streamFactory);
    expect(streamFactory).toHaveBeenCalledWith('/profiles/profile-1/operations/progress/events');
    await act(async () => source.onerror?.());
    await flush();

    expect(request).toHaveBeenCalledTimes(1);
    expect(container.textContent).toContain('Completed');
    await advance(10000);
    expect(request).toHaveBeenCalledTimes(1);
    expect(container.textContent).not.toContain('could not be refreshed');
  });

  it('refreshes active work promptly and checks for new work slowly after a terminal result', async () => {
    const request = vi.fn()
      .mockResolvedValueOnce({operations: [row('RUNNING')]})
      .mockResolvedValueOnce({operations: [row('COMPLETED')]})
      .mockResolvedValueOnce({operations: [row('QUEUED', 'operation-2')]});
    await render('profile-1', request);
    await flush();
    expect(request).toHaveBeenCalledTimes(1);
    await advance(2000);
    expect(request).toHaveBeenCalledTimes(2);
    expect(container.textContent).toContain('Completed');
    await advance(29999);
    expect(request).toHaveBeenCalledTimes(2);
    await advance(1);
    expect(request).toHaveBeenCalledTimes(3);
    expect(container.textContent).toContain('Queued');
  });

  it('keeps saved cards visible while a background refresh is pending', async () => {
    let finishRefresh!: (result: {operations: OperationProgressRecord[]}) => void;
    const request = vi.fn()
      .mockResolvedValueOnce({operations: [row('RUNNING')]})
      .mockImplementationOnce(() => new Promise(resolve => { finishRefresh = resolve; }));
    await render('profile-1', request);
    await flush();
    expect(container.textContent).toContain('In progress');
    await advance(2000);
    expect(request).toHaveBeenCalledTimes(2);
    expect(container.textContent).toContain('In progress');
    expect(container.textContent).not.toContain('Loading operations');
    await act(async () => finishRefresh({operations: [row('COMPLETED')]}));
    expect(container.textContent).toContain('Completed');
  });

  it('keeps only one request in flight when manual refresh is clicked', async () => {
    let finish!: (result: {operations: OperationProgressRecord[]}) => void;
    const request = vi.fn(() => new Promise<{operations: OperationProgressRecord[]}>(resolve => { finish = resolve; }));
    await render('profile-1', request);
    expect(request).toHaveBeenCalledTimes(1);
    await clickRefresh();
    await advance(100);
    expect(request).toHaveBeenCalledTimes(1);
    await act(async () => finish({operations: [row('RUNNING')]}));
    await advance(100);
    expect(request).toHaveBeenCalledTimes(2);
  });

  it('ignores a prior profile response and unmount response', async () => {
    let finishOld!: (result: {operations: OperationProgressRecord[]}) => void;
    let finishUnmounted!: (result: {operations: OperationProgressRecord[]}) => void;
    const request = vi.fn((path: string) => path.includes('profile-1')
      ? new Promise<{operations: OperationProgressRecord[]}>(resolve => { finishOld = resolve; })
      : path.includes('profile-3')
        ? new Promise<{operations: OperationProgressRecord[]}>(resolve => { finishUnmounted = resolve; })
      : Promise.resolve({operations: [row('COMPLETED', 'operation-2')]}));
    await render('profile-1', request);
    await render('profile-2', request);
    await advance(100);
    await flush();
    await act(async () => finishOld({operations: [row('FAILED')]}));
    await advance(100);
    expect(container.textContent).toContain('Completed');
    expect(container.textContent).not.toContain('Failed');
    await render('profile-3', request);
    await advance(100);
    await unmount();
    await act(async () => finishUnmounted({operations: [row('FAILED', 'operation-3')]}));
  });

  it('loads a new profile while the old read is held, without restoring old cards', async () => {
    let finishOld!: (value: {operations: OperationProgressRecord[]}) => void;
    let finishNew!: (value: {operations: OperationProgressRecord[]}) => void;
    const request = vi.fn()
      .mockResolvedValueOnce({operations: [row('RUNNING', 'old-visible')]})
      .mockImplementationOnce(() => new Promise(resolve => { finishOld = resolve; }))
      .mockImplementationOnce(() => new Promise(resolve => { finishNew = resolve; }));
    await render('profile-1', request);
    await flush();
    expect(container.textContent).toContain('In progress');
    await clickRefresh();
    expect(request).toHaveBeenCalledTimes(2);
    await render('profile-2', request);
    expect(request).toHaveBeenCalledTimes(3);
    expect(container.textContent).not.toContain('In progress');
    await act(async () => finishNew({operations: [row('COMPLETED', 'new')]}));
    expect(container.textContent).toContain('Completed');
    await act(async () => finishOld({operations: [row('FAILED', 'old-late')]}));
    expect(container.textContent).toContain('Completed');
    expect(container.textContent).not.toContain('Failed');
  });

  it('backs off after failures and keeps raw errors out of the UI', async () => {
    const request = vi.fn().mockRejectedValueOnce(new Error('PRIVATE_PROVIDER_DETAIL'))
      .mockResolvedValueOnce({operations: [row('COMPLETED')]});
    await render('profile-1', request);
    await flush();
    expect(container.textContent).toContain('could not be loaded');
    expect(container.textContent).not.toContain('PRIVATE_PROVIDER_DETAIL');
    await advance(2000);
    expect(request).toHaveBeenCalledTimes(2);
    expect(container.textContent).toContain('Completed');
  });

  it('renders labels from refreshed snapshots and clears them on profile switch', async () => {
    const request = vi.fn().mockResolvedValueOnce({operations:[]})
      .mockResolvedValueOnce({operations:[{...row('QUEUED'),operation_type:'PREPARE',job_id:'job-1',job_label:'Example Systems Later role'}]})
      .mockResolvedValue({operations:[{...row('QUEUED'),operation_type:'PREPARE',entity_id:'profile-2'}]});
    await render('profile-1',request);
    await flush();
    expect(container.textContent).not.toContain('Later role');
    await clickRefresh();
    await flush();
    expect(container.textContent).toContain('Example Systems Later role');
    await render('profile-2',request);
    await flush();
    expect(container.textContent).toContain('Entity: Unavailable');
    expect(container.textContent).not.toContain('Later role');
  });
});
