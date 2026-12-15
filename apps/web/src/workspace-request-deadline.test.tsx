// @vitest-environment jsdom
import React, { act, type ReactElement, type ReactNode } from 'react';
import type { Root } from 'react-dom/client';
import { fireEvent, getByRole, queryByRole } from '@testing-library/dom';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';

// Capture only the entrypoint mount; render the real App and its real children.
const entrypoint = vi.hoisted(() => ({ element: undefined as ReactElement<{children: ReactNode}> | undefined }));
vi.mock('react-dom/client', async original => ({
  ...await original<typeof import('react-dom/client')>(),
  createRoot: () => ({ render(element: ReactElement<{children: ReactNode}>) { entrypoint.element = element; } }),
}));

const profile = { id: 'fixture', name: 'Synthetic profile', email: 'fixture@example.invalid',
  version: 'v1', facts: [], answers: [], contact: {}, preferences: {} };
const application = { id: 'app-a', profile_id: 'fixture', job_id: '', title: 'Synthetic role',
  company: 'Synthetic company', state: 'REVIEW_REQUIRED', target: 'UNKNOWN',
  fact_ids: [], trace: [], document_version: 1, profile_version: 'v1', answer_bank: [] };
const exportDocument = { id: 'answers-a', profile_id: 'fixture', application_id: 'app-a',
  kind: 'application-answer-export', version: 1, profile_version: 'v1', fact_ids: [],
  files: { txt: 'owned-answer-export.txt' }, sha256: {}, template: 'answer-export',
  created_at: null, generation_model: null, facts_used: [], missing_fact_ids: [] };

function fixtureResponse(path: string, populated: boolean): Response {
  const route = new URL(path, 'http://localhost').pathname;
  const bodies: Record<string, unknown> = {
    '/profiles': { profiles: populated ? [profile] : [] },
    '/applications': { applications: populated ? [application] : [] },
    '/sources': { sources: [] }, '/operations': { operations: [] },
    '/company-sources/view': { company_sources: [] }, '/company-discovery/requests': { requests: [] },
    '/search-skills': { skills: [] }, '/settings': { operation_mode: 'PERSONAL' },
    '/jobs': { jobs: [] }, '/search-profiles': { search_profiles: [] }, '/source-candidates': { candidates: [] },
    '/profiles/fixture': profile, '/profiles/fixture/resumes': { resumes: [] },
    '/profiles/fixture/ai-task-settings': { tasks: {}, fallback_capabilities: {} },
    '/profiles/fixture/ai-cost-plan/evaluations': { runs: [] },
    '/profiles/fixture/applications/app-a': application,
    '/profiles/fixture/applications/app-a/documents': { documents: [exportDocument] },
    '/profiles/fixture/applications/app-a/answers': { answers: [] },
    '/profiles/fixture/applications/app-a/tracking': { status: null, history: [], notes: [], external_reports: [] },
    '/profiles/fixture/applications/app-a/attempt-history': {
      profile_id: 'fixture', application_id: 'app-a', attempts: [], has_more: false },
    '/profiles/fixture/applications/app-a/email-status': { items: [] },
    '/readiness': { status: 'ready', checks: { api: true } },
  };
  return Object.hasOwn(bodies, route) ? Response.json(bodies[route])
    : Response.json({ detail: 'Synthetic optional data unavailable.' }, { status: 404 });
}

function stalled(phase: 'fetch' | 'body') {
  let resolve!: (response: Response) => void;
  let writer!: ReadableStreamDefaultController<Uint8Array>;
  const response = new Response(new ReadableStream<Uint8Array>({ start(controller) { writer = controller; } }), {
    headers: { 'Content-Type': 'text/plain' },
  });
  return {
    response,
    promise: phase === 'fetch' ? new Promise<Response>(done => { resolve = done; }) : Promise.resolve(response),
    finish(text: string) {
      if (phase === 'fetch') resolve(new Response(text));
      else { writer.enqueue(new TextEncoder().encode(text)); writer.close(); }
    },
  };
}

let container: HTMLDivElement;
let root: Root;
let activeFetch: typeof fetch = async () => { throw new Error('Test transport not configured.'); };
const dispatchFetch: typeof fetch = (input, init) => activeFetch(input, init);
beforeAll(async () => {
  // Compile the full application outside the five-second behavioral cases and
  // fake clocks. Module-level clients retain this dispatcher, not an old case's transport.
  vi.stubGlobal('fetch', dispatchFetch);
  vi.stubGlobal('matchMedia', vi.fn(() => ({ matches: false, addEventListener() {}, removeEventListener() {} })));
  await import('./main');
}, 30_000);
beforeEach(async () => {
  vi.useFakeTimers();
  activeFetch = async () => { throw new Error('Test transport not configured.'); };
  vi.stubGlobal('fetch', dispatchFetch);
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('matchMedia', vi.fn(() => ({ matches: false, addEventListener() {}, removeEventListener() {} })));
  localStorage.clear();
  container = document.createElement('div');
  document.body.append(container);
  const actual = await vi.importActual<typeof import('react-dom/client')>('react-dom/client');
  root = actual.createRoot(container);
});
afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.clearAllTimers();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});
async function mount(populated = false) {
  if (populated) localStorage.setItem('mjobs-profile', 'fixture');
  await act(async () => root.render(entrypoint.element!.props.children));
}
async function advance(ms: number) { await act(async () => { await vi.advanceTimersByTimeAsync(ms); }); }
async function click(name: string) {
  await act(async () => { fireEvent.click(getByRole(container, 'button', { name })); });
}

describe.each(['fetch', 'body'] as const)('workspace readback stalled during %s', phase => {
  it('releases application loading when optional saved-answer text cannot finish', async () => {
    const pending = stalled(phase);
    const fetcher = vi.fn<typeof fetch>((url) => String(url).endsWith('/documents/answers-a/txt')
      ? pending.promise : Promise.resolve(fixtureResponse(String(url), true)));
    activeFetch = fetcher;
    await mount(true);
    await click('Applications 1');
    await click('Synthetic company Synthetic role');
    expect(getByRole(container, 'status', { name: 'Application loading' }).textContent).toContain('Loading the selected application');
    await advance(30_000);
    expect(queryByRole(container, 'status', { name: 'Application loading' })).toBeNull();
    const review = getByRole(container, 'region', { name: 'Application review' });
    expect(review.textContent).toContain('UNKNOWN — the saved answer export could not be read back.');
    expect(review.textContent).toContain('Synthetic role');
    const read = fetcher.mock.calls.find(([url]) => String(url).endsWith('/documents/answers-a/txt'));
    expect(read?.[1]?.signal?.aborted).toBe(true);
    pending.finish('SYNTHETIC_LATE_PRIVATE_ANSWER');
    await advance(0);
    expect(container.textContent).not.toContain('SYNTHETIC_LATE_PRIVATE_ANSWER');
    expect(fetcher.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0);
  });

  it('turns stalled readiness into unavailable without overlapping or permanently replacing the poll', async () => {
    const pending = stalled(phase);
    let healthy = false;
    let polls = 0;
    const fetcher = vi.fn<typeof fetch>((url) => {
      if (String(url) === '/readiness' && !healthy) {
        polls += 1;
        return polls === 1 ? pending.promise : new Promise<Response>(() => {});
      }
      return Promise.resolve(fixtureResponse(String(url), false));
    });
    activeFetch = fetcher;
    await mount();
    expect(container.textContent).toContain('Services checking');
    await advance(15_000);
    expect(fetcher.mock.calls.filter(([url]) => String(url) === '/readiness')).toHaveLength(1);
    await advance(15_000);
    expect(container.textContent).toContain('Services unavailable');
    healthy = true;
    pending.finish(JSON.stringify({ status: 'ready', checks: { api: true } }));
    await advance(0);
    // The late aborted response is never shown as fresh health evidence.
    expect(container.textContent).toContain('Services unavailable');
    await advance(30_000);
    expect(container.textContent).toContain('Services ready');
    expect(fetcher.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0);
  });
});

it('retains non-success JSON readiness details and reads saved answers as plain text', async () => {
  const saved = 'Question: Why this role?\nAnswer: <b>Literal reviewed answer</b>';
  activeFetch = vi.fn<typeof fetch>((url) => {
    if (String(url) === '/readiness') return Promise.resolve(Response.json({
      status: 'degraded', checks: { api: true, redis: false },
    }, { status: 503 }));
    if (String(url).endsWith('/documents/answers-a/txt')) return Promise.resolve(new Response(saved, {
      headers: { 'Content-Type': 'text/plain; charset=utf-8' },
    }));
    return Promise.resolve(fixtureResponse(String(url), true));
  });
  await mount(true);
  expect(container.textContent).toContain('Services degraded');
  await click('Applications 1');
  await click('Synthetic company Synthetic role');
  const text = getByRole(container, 'region', { name: 'Application review' }).querySelector('pre');
  expect(text?.textContent).toBe(saved);
  expect(text?.querySelector('b')).toBeNull();
});

it('previews approved job facts read-only and prepares once with the current explicit scope', async () => {
  const approvedProfile={...profile,facts:[{fact_id:'fact-python',id:'fact-python',kind:'skill',text:'Python',source:'approved synthetic profile',verified:true,user_approved:true,confidence:100}]};
  const job={id:'job-1',company_id:'company-1',title:'Synthetic role',company:'Synthetic company',provider:'fixture',location:'Remote',remote_type:'REMOTE',description:'Build Python services.',skills:['Python'],alignment_fingerprint:'job-sha-1',cover_letter_preview_fingerprint:'letter-sha-1',application_url:'https://fixture.invalid/apply',match_score:90,posting_count:1,posting_sources:['fixture'],routes:[],postings:[],attributes:{fictional:true}};
  const requests:{path:string;method:string;body:Record<string,unknown>|null}[]=[];
  const preparedParams={profile_version:'v1',job_id:'job-1',tailor_resume:true,tailor_fact_ids:['fact-python']};
  activeFetch=vi.fn<typeof fetch>((input,init)=>{
    const url=new URL(String(input),'http://localhost');const path=url.pathname;const method=init?.method||'GET';
    let body:Record<string,unknown>|null=null;
    if(typeof init?.body==='string'){try{body=JSON.parse(init.body) as Record<string,unknown>;}catch{body=null;}}
    requests.push({path,method,body});
    if(path==='/jobs')return Promise.resolve(Response.json({jobs:[job],has_more:false}));
    if(path==='/jobs/job-1')return Promise.resolve(Response.json(job));
    if(path==='/jobs/job-1/routes')return Promise.resolve(Response.json({distinct_count:0,all_options:[]}));
    if(path==='/profiles/fixture')return Promise.resolve(Response.json(approvedProfile));
    if(path==='/profiles/fixture/jobs/job-1/resume-alignment-preview')return Promise.resolve(Response.json({
      profile_id:'fixture',profile_version:'v1',job_id:'job-1',job_fingerprint:'job-sha-1',
      selected_fact_ids:body?.selected_fact_ids||['fact-python'],selection_mode:body?.selected_fact_ids?'EXPLICIT_SELECTION':'ALL_ELIGIBLE',
      matches:{skills:[{term:'Python',fact_ids:['fact-python']}],responsibilities:[]},unmatched:{skills:[],responsibilities:[]},read_only:true,
    }));
    if(path==='/applications'&&method==='POST')return Promise.resolve(Response.json({operation_id:'prepare-1',application_id:'app-1',state:'QUEUED'}));
    if(path==='/operations/prepare-1')return Promise.resolve(Response.json({id:'prepare-1',kind:'PREPARE',state:'COMPLETED',params:preparedParams}));
    return Promise.resolve(fixtureResponse(String(input),true));
  });
  await mount(true);
  await act(async()=>{fireEvent.click(getByRole(getByRole(container,'navigation',{name:'Main navigation'}),'button',{name:/^Jobs/}));});
  await advance(250);
  await click('Synthetic company Synthetic role');
  const previewPath='/profiles/fixture/jobs/job-1/resume-alignment-preview';
  await advance(0);
  expect(requests.filter(request=>request.path===previewPath&&request.method==='POST')).toHaveLength(1);
  expect(requests.find(request=>request.path===previewPath)?.body).toEqual({
    expected_profile_version:'v1',expected_job_fingerprint:'job-sha-1',selected_fact_ids:null,
  });
  expect(requests.some(request=>request.path==='/applications'&&request.method==='POST'||request.path.includes('/documents')&&request.method!=='GET')).toBe(false);

  await act(async()=>{fireEvent.click(getByRole(container,'checkbox',{name:'Choose resume facts'}));});
  await advance(0);
  expect(requests.filter(request=>request.path===previewPath&&request.method==='POST').at(-1)?.body).toEqual({
    expected_profile_version:'v1',expected_job_fingerprint:'job-sha-1',selected_fact_ids:['fact-python'],
  });
  expect(queryByRole(container,'button',{name:'Prepare Application'})?.hasAttribute('disabled')).toBe(false);
  await click('Prepare Application');
  await advance(0);
  const prepareCalls=requests.filter(request=>request.path==='/applications'&&request.method==='POST');
  expect(prepareCalls).toHaveLength(1);
  expect(prepareCalls[0].body).toMatchObject({profile_id:'fixture',job_id:'job-1',tailor_resume:true,tailor_fact_ids:['fact-python'],expected_profile_version:'v1',expected_job_fingerprint:'job-sha-1'});
  expect(requests.filter(request=>request.path==='/operations/prepare-1')).toHaveLength(1);
  expect(requests.some(request=>request.path.includes('mock-run')&&request.method==='POST')).toBe(false);
});

it('refuses Prepare when the preview profile version is stale against the mounted profile', async () => {
  let jobOpened=false;
  const job={id:'job-1',company_id:'company-1',title:'Synthetic role',company:'Synthetic company',provider:'fixture',location:'Remote',remote_type:'REMOTE',description:'Build Python services.',skills:['Python'],alignment_fingerprint:'job-sha-1',application_url:'https://fixture.invalid/apply',match_score:90,posting_count:1,posting_sources:['fixture'],routes:[],postings:[],attributes:{fictional:true}};
  const requests:{path:string;method:string;body:Record<string,unknown>|null}[]=[];
  activeFetch=vi.fn<typeof fetch>((input,init)=>{
    const url=new URL(String(input),'http://localhost');const path=url.pathname;const method=init?.method||'GET';
    const body=typeof init?.body==='string'?JSON.parse(init.body) as Record<string,unknown>:null;
    requests.push({path,method,body});
    if(path==='/jobs')return Promise.resolve(Response.json({jobs:[job],has_more:false}));
    if(path==='/jobs/job-1'){jobOpened=true;return Promise.resolve(Response.json(job));}
    if(path==='/jobs/job-1/routes')return Promise.resolve(Response.json({distinct_count:0,all_options:[]}));
    if(path==='/profiles/fixture')return Promise.resolve(Response.json(jobOpened?{...profile,version:'v2',facts:[{fact_id:'fact-python',id:'fact-python',kind:'skill',text:'Python',source:'approved',verified:true,user_approved:true,confidence:100}]}:{...profile,facts:[{fact_id:'fact-python',id:'fact-python',kind:'skill',text:'Python',source:'approved',verified:true,user_approved:true,confidence:100}]}));
    if(path==='/profiles/fixture/jobs/job-1/resume-alignment-preview')return Promise.resolve(Response.json({profile_id:'fixture',profile_version:'v2',job_id:'job-1',job_fingerprint:'job-sha-1',selected_fact_ids:['fact-python'],selection_mode:'ALL_ELIGIBLE',matches:{skills:[],responsibilities:[]},unmatched:{skills:[],responsibilities:[]},read_only:true}));
    return Promise.resolve(fixtureResponse(String(input),true));
  });
  await mount(true);
  await act(async()=>{fireEvent.click(getByRole(getByRole(container,'navigation',{name:'Main navigation'}),'button',{name:/^Jobs/}));});
  await advance(250);await click('Synthetic company Synthetic role');await advance(0);
  expect(requests.some(request=>request.path==='/profiles/fixture/jobs/job-1/resume-alignment-preview')).toBe(true);
  expect(getByRole(container,'button',{name:'Prepare Application'}).hasAttribute('disabled')).toBe(true);
  expect(requests.some(request=>request.path==='/applications'&&request.method==='POST')).toBe(false);
});

it('keeps an explicit OFF fallback when default preview has no facts and is unavailable', async () => {
  const job={id:'job-1',company_id:'company-1',title:'Synthetic role',company:'Synthetic company',provider:'fixture',location:'Remote',remote_type:'REMOTE',description:'Build Python services.',skills:['Python'],alignment_fingerprint:'job-sha-1',application_url:'https://fixture.invalid/apply',match_score:90,posting_count:1,posting_sources:['fixture'],routes:[],postings:[],attributes:{fictional:true}};
  const requests:{path:string;method:string;body:Record<string,unknown>|null}[]=[];
  activeFetch=vi.fn<typeof fetch>((input,init)=>{
    const url=new URL(String(input),'http://localhost');const path=url.pathname;const method=init?.method||'GET';
    const body=typeof init?.body==='string'?JSON.parse(init.body) as Record<string,unknown>:null;
    requests.push({path,method,body});
    if(path==='/jobs')return Promise.resolve(Response.json({jobs:[job],has_more:false}));
    if(path==='/jobs/job-1')return Promise.resolve(Response.json(job));
    if(path==='/jobs/job-1/routes')return Promise.resolve(Response.json({distinct_count:0,all_options:[]}));
    if(path==='/profiles/fixture')return Promise.resolve(Response.json({...profile,facts:[]}));
    if(path==='/profiles/fixture/jobs/job-1/resume-alignment-preview')return Promise.resolve(Response.json({detail:'Preview unavailable.'},{status:503}));
    if(path==='/applications'&&method==='POST')return Promise.resolve(Response.json({operation_id:'prepare-off',application_id:'app-off',state:'QUEUED'}));
    if(path==='/operations/prepare-off')return Promise.resolve(Response.json({id:'prepare-off',kind:'PREPARE',state:'COMPLETED',params:{tailor_resume:false}}));
    return Promise.resolve(fixtureResponse(String(input),true));
  });
  await mount(true);
  await act(async()=>{fireEvent.click(getByRole(getByRole(container,'navigation',{name:'Main navigation'}),'button',{name:/^Jobs/}));});
  await advance(250);await click('Synthetic company Synthetic role');await advance(0);
  expect(container.textContent).toContain('Preview unavailable.');
  expect(requests.some(request=>request.path==='/applications'&&request.method==='POST')).toBe(false);
  const tailoring=getByRole(container,'checkbox',{name:/Order approved skills for this job/});
  expect((tailoring as HTMLInputElement).checked).toBe(true);
  await act(async()=>{fireEvent.click(tailoring);});
  expect(getByRole(container,'button',{name:'Prepare Application'}).hasAttribute('disabled')).toBe(false);
  await click('Prepare Application');await advance(0);
  const prepared=requests.filter(request=>request.path==='/applications'&&request.method==='POST');
  expect(prepared).toHaveLength(1);
  expect(prepared[0].body).toMatchObject({profile_id:'fixture',job_id:'job-1',tailor_resume:false});
  expect(prepared[0].body).not.toHaveProperty('tailor_fact_ids');
});
