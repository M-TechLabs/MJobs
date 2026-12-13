// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';
import {OperationProgressConnected} from './operation-progress-connected';
import type {OperationProgressRecord} from './operation-progress';

const row = (state: string, id = 'operation-1'): OperationProgressRecord => ({
  operation_id: id, operation_type: 'DISCOVER', entity_id: 'profile-1', state,
});
const diagnosticChild=(state:string,extra:Record<string,unknown>={})=>({
  operation_id:'diagnostic-1',operation_type:'BROWSER_COLLECTION_DIAGNOSTIC',profile_id:'profile-1',
  parent_operation_id:'operation-1',state,...extra,
});
const diagnosticEnvelope=(diagnostics:unknown[],profileId='profile-1',parentOperationId='operation-1')=>({
  profile_id:profileId,parent_operation_id:parentOperationId,diagnostics,
});
const queueResponse={operation_id:'operation-task:diagnostic-1',parent_operation_id:'operation-1',parent_attempt_count:1,
  profile_id:'profile-1',source_id:'source-1',state:'QUEUED',max_pages:10,deduplicated:false};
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
  streamFactory?: (path: string) => ProgressStreamStub,
  diagnosticRequest?: (path:string,init?:RequestInit)=>Promise<unknown>) {
  await act(async () => root.render(<OperationProgressConnected profileId={profileId} request={request}
    streamFactory={streamFactory} diagnosticRequest={diagnosticRequest}/>));
}
async function flush() { await act(async () => { await Promise.resolve(); await Promise.resolve(); }); }
async function advance(milliseconds: number) { await act(async () => { await vi.advanceTimersByTimeAsync(milliseconds); }); }
async function clickRefresh() {
  const button = Array.from(container.querySelectorAll('button')).find(item => item.textContent === 'Refresh progress');
  expect(button).toBeDefined();
  await act(async () => button!.click());
}
async function clickText(text:string) {
  const button=Array.from(container.querySelectorAll('button')).find(item=>item.textContent===text);
  expect(button).toBeDefined();await act(async()=>button!.click());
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

  it('reads only on explicit click, posts only on Run, and reopens saved result on explicit refresh', async () => {
    const diagnosticPath='/profiles/profile-1/collections/operation-1/diagnostic-reruns';
    let finishPost!: (value:unknown)=>void;
    const diagnosticRequest=vi.fn()
      .mockResolvedValueOnce(diagnosticEnvelope([]))
      .mockImplementationOnce(()=>new Promise(resolve=>{finishPost=resolve;}))
      .mockResolvedValueOnce(diagnosticEnvelope([diagnosticChild('COMPLETED',{
        diagnostic_result:{stop_reason:'OUTPUT_EMPTY',counts:{items_observed:0,normalized_valid:0,rejected:0,quarantined:0}},
      })]));
    const request=vi.fn().mockResolvedValue({operations:[{...row('FAILED'),browser_diagnostic_available:true}]});
    await render('profile-1',request,undefined,diagnosticRequest);
    await flush();
    expect(diagnosticRequest).not.toHaveBeenCalled();
    await clickText('Browser diagnostic');
    await flush();
    expect(diagnosticRequest).toHaveBeenCalledTimes(1);
    expect(diagnosticRequest).toHaveBeenLastCalledWith(diagnosticPath);
    expect(container.textContent).toContain('does not establish correctness');
    expect(container.textContent).toContain('Run diagnostic');
    const runButton=Array.from(container.querySelectorAll('button')).find(item=>item.textContent==='Run diagnostic');
    expect(runButton).toBeDefined();
    await act(async()=>{runButton!.click();runButton!.click();});
    expect(diagnosticRequest).toHaveBeenCalledTimes(2);
    expect(diagnosticRequest).toHaveBeenLastCalledWith(diagnosticPath,{method:'POST'});
    await act(async()=>finishPost(queueResponse));
    expect(container.textContent).toContain('queued');
    expect(diagnosticRequest).toHaveBeenCalledTimes(2);
    await clickText('Refresh diagnostic');
    await flush();
    expect(diagnosticRequest).toHaveBeenCalledTimes(3);
    expect(container.textContent).toContain('finished');
    expect(container.textContent).toContain('Postings observed: 0');
    expect(container.textContent).toContain('Source returned no postings');
    await advance(60000);
    expect(diagnosticRequest).toHaveBeenCalledTimes(3);
  });

  it('encodes a contract-valid profile ID with spaces for diagnostic GET and explicit POST', async () => {
    const profileId='profile one';
    const diagnosticPath='/profiles/profile%20one/collections/operation-1/diagnostic-reruns';
    const diagnosticRequest=vi.fn()
      .mockResolvedValueOnce(diagnosticEnvelope([],profileId))
      .mockResolvedValueOnce({...queueResponse,profile_id:profileId});
    const progressRequest=vi.fn().mockResolvedValue({operations:[{
      ...row('FAILED'),entity_id:profileId,browser_diagnostic_available:true,
    }]});
    await render(profileId,progressRequest,undefined,diagnosticRequest);
    await flush();
    expect(progressRequest).toHaveBeenCalledWith('/profiles/profile%20one/operations/progress');
    await clickText('Browser diagnostic');
    await flush();
    expect(diagnosticRequest).toHaveBeenLastCalledWith(diagnosticPath);
    await clickText('Run diagnostic');
    await flush();
    expect(diagnosticRequest).toHaveBeenLastCalledWith(diagnosticPath,{method:'POST'});
    expect(diagnosticRequest).toHaveBeenCalledTimes(2);
  });

  it.each(['.','..','profile/name','profile\\name'])('does not request diagnostics for unsafe profile path %s', async profileId => {
    const diagnosticRequest=vi.fn();
    const progressRequest=vi.fn().mockResolvedValue({operations:[{
      ...row('FAILED'),entity_id:profileId,browser_diagnostic_available:true,
    }]});
    await render(profileId,progressRequest,undefined,diagnosticRequest);
    await flush();
    await clickText('Browser diagnostic');
    expect(diagnosticRequest).not.toHaveBeenCalled();
  });

  it('ignores a late diagnostic response after a profile switch', async () => {
    let finish!: (value:unknown)=>void;
    const diagnosticRequest=vi.fn(()=>new Promise(resolve=>{finish=resolve;}));
    const request=vi.fn((path:string)=>Promise.resolve({operations:[{...row('FAILED'),entity_id:path.includes('profile-1')?'profile-1':'profile-2',browser_diagnostic_available:true}]}));
    await render('profile-1',request,undefined,diagnosticRequest);
    await flush();
    await clickText('Browser diagnostic');
    await render('profile-2',request,undefined,diagnosticRequest);
    await flush();
    await act(async()=>finish(diagnosticEnvelope([diagnosticChild('FAILED',{operation_id:'leak'})])));
    expect(container.textContent).not.toContain('FAILED');
    expect(container.textContent).toContain('Browser diagnostic');
  });

  it('keeps conflict details private and renders only saved refusal codes', async () => {
    const diagnosticRequest=vi.fn()
      .mockResolvedValueOnce(diagnosticEnvelope([]))
      .mockRejectedValueOnce({detail:{code:'BROWSER_DIAGNOSTIC_REQUEST_CONFLICT',message:'PRIVATE DETAIL'}})
      .mockResolvedValueOnce(diagnosticEnvelope([diagnosticChild('BLOCKED',{refusal_reason:'SOURCE_CHANGED'})]));
    const request=vi.fn().mockResolvedValue({operations:[{...row('FAILED'),browser_diagnostic_available:true}]});
    await render('profile-1',request,undefined,diagnosticRequest);
    await flush();
    await clickText('Browser diagnostic');
    await flush();
    await clickText('Run diagnostic');
    await flush();
    expect(container.textContent).not.toContain('PRIVATE DETAIL');
    expect(container.textContent).not.toContain('BROWSER_DIAGNOSTIC_REQUEST_CONFLICT');
    await clickText('Refresh diagnostic');
    await flush();
    expect(container.textContent).toContain('blocked');
    expect(container.textContent).toContain('Source changed');
  });

  it.each([
    ['missing envelope', {diagnostics:[]}],
    ['foreign profile', diagnosticEnvelope([],'profile-other')],
    ['foreign parent', diagnosticEnvelope([],'profile-1','parent-other')],
    ['malformed diagnostics', diagnosticEnvelope('not-an-array' as unknown as unknown[])],
    ['foreign child scope', diagnosticEnvelope([diagnosticChild('QUEUED',{parent_operation_id:'parent-other'})])],
    ['wrong diagnostic kind', diagnosticEnvelope([diagnosticChild('QUEUED',{operation_type:'DISCOVER'})])],
  ])('does not offer Run for %s GET results', async (_name,value) => {
    const diagnosticRequest=vi.fn().mockResolvedValue(value);
    const request=vi.fn().mockResolvedValue({operations:[{...row('FAILED'),browser_diagnostic_available:true}]});
    await render('profile-1',request,undefined,diagnosticRequest);
    await flush();
    await clickText('Browser diagnostic');
    await flush();
    expect(container.textContent).toContain('status could not be confirmed');
    expect(container.textContent).not.toContain('Run diagnostic');
    expect(diagnosticRequest).toHaveBeenCalledTimes(1);
  });

  it('retains saved rows and hides Run when a scoped refresh fails', async () => {
    const diagnosticRequest=vi.fn().mockResolvedValueOnce(diagnosticEnvelope([diagnosticChild('QUEUED')]))
      .mockResolvedValueOnce(diagnosticEnvelope([],'profile-other'));
    const request=vi.fn().mockResolvedValue({operations:[{...row('FAILED'),browser_diagnostic_available:true}]});
    await render('profile-1',request,undefined,diagnosticRequest);
    await flush();
    await clickText('Browser diagnostic');
    await flush();
    expect(container.textContent).toContain('Diagnostic queued');
    await clickText('Refresh diagnostic');
    await flush();
    expect(container.textContent).toContain('Diagnostic queued');
    expect(container.textContent).toContain('status could not be confirmed');
    expect(container.textContent).not.toContain('Run diagnostic');
  });

  it('rejects incomplete POST responses without inventing a child state or id', async () => {
    const diagnosticRequest=vi.fn().mockResolvedValueOnce(diagnosticEnvelope([]))
      .mockResolvedValueOnce({operation_id:'diagnostic-1',profile_id:'profile-1',parent_operation_id:'operation-1'});
    const request=vi.fn().mockResolvedValue({operations:[{...row('FAILED'),browser_diagnostic_available:true}]});
    await render('profile-1',request,undefined,diagnosticRequest);
    await flush();
    await clickText('Browser diagnostic');
    await flush();
    await clickText('Run diagnostic');
    await flush();
    expect(container.textContent).toContain('status could not be confirmed');
    expect(container.textContent).not.toContain('Diagnostic queued');
    expect(container.textContent).not.toContain('Run diagnostic');
    expect(diagnosticRequest).toHaveBeenCalledTimes(2);
  });
});
