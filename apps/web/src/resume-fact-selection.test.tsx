import React from 'react';
import {act} from 'react';
import {createRoot} from 'react-dom/client';
import {JSDOM} from 'jsdom';
import {beforeEach,describe,expect,it,vi} from 'vitest';
import {api} from './api';
import {REWRITABLE_RESUME_FACT_KINDS,resumeFactRewriteLabel,ResumeFactSelection} from './resume-fact-selection';

vi.mock('./api',()=>({
  api:vi.fn(),
  eligible:(fact:{verified:boolean;user_approved:boolean;confidence:number;source:string;text:string})=>
    fact.verified&&fact.user_approved&&fact.confidence>=80&&!!fact.source.trim()&&!!fact.text.trim(),
}));
const dom=new JSDOM('<!doctype html><html><body></body></html>');
vi.stubGlobal('window',dom.window);vi.stubGlobal('document',dom.window.document);
vi.stubGlobal('navigator',dom.window.navigator);vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT',true);

const approved={fact_id:'fact-1',kind:'skill',text:'Python',source:'approved profile',verified:true,user_approved:true,confidence:100};
const profile={version:'profile-v1',facts:[approved]};
function alignment(jobId='job-1'){
  return {profile_id:'profile-1',profile_version:'profile-v1',job_id:jobId,job_fingerprint:`${jobId}-sha`,selected_fact_ids:['fact-1'],selection_mode:'ALL_ELIGIBLE',matches:{skills:[{term:'Python',fact_ids:['fact-1']}],responsibilities:[]},unmatched:{skills:[],responsibilities:[]},read_only:true};
}
const props={profileId:'profile-1',jobId:'job-1',jobFingerprint:'job-1-sha',disabled:false,choice:null,onChange:vi.fn(),onPreviewReady:vi.fn()};
async function flush(){await act(async()=>{await new Promise(resolve=>setTimeout(resolve,0));});}
function mount(node:React.ReactNode){
  const container=document.createElement('div');document.body.append(container);
  const root=createRoot(container);act(()=>root.render(node));
  return {container,rerender:(next:React.ReactNode)=>act(()=>root.render(next)),unmount:()=>{act(()=>root.unmount());container.remove();}};
}

describe('resume fact rewrite kinds',()=>{
  it('offers the reviewed rewrite flow for approved experience facts',()=>{
    expect(REWRITABLE_RESUME_FACT_KINDS).toContain('experience');
    expect(resumeFactRewriteLabel('experience')).toBe('experience');
  });
});

describe('default tailoring alignment preview',()=>{
  beforeEach(()=>{vi.clearAllMocks();});

  it('automatically previews all approved facts read-only without preparing documents or queueing work',async()=>{
    vi.mocked(api).mockImplementation(async(path,options)=>{
      if(path==='/profiles/profile-1')return profile as never;
      if(path==='/profiles/profile-1/jobs/job-1/resume-alignment-preview')return alignment() as never;
      throw new Error(`Unexpected request ${path} ${options?.method||'GET'}`);
    });
    const view=mount(<ResumeFactSelection {...props}/>);
    await flush();await flush();
    expect(view.container.textContent).toContain('Read-only preview for this saved job and profile version.');
    expect(view.container.textContent).toContain('All eligible approved facts are in the default resume selection.');
    expect(api).toHaveBeenCalledTimes(2);
    expect(api).toHaveBeenLastCalledWith('/profiles/profile-1/jobs/job-1/resume-alignment-preview',expect.objectContaining({
      method:'POST',body:JSON.stringify({expected_profile_version:'profile-v1',expected_job_fingerprint:'job-1-sha',selected_fact_ids:null}),
    }));
    expect(api).not.toHaveBeenCalledWith('/applications',expect.anything());
    expect(api).not.toHaveBeenCalledWith(expect.stringContaining('/documents'),expect.anything());
    expect(props.onPreviewReady).toHaveBeenCalledWith({profileId:'profile-1',jobId:'job-1',profileVersion:'profile-v1',jobFingerprint:'job-1-sha'});
    view.unmount();
  });

  it('ignores a late preview after the job scope changes',async()=>{
    let resolveOld!:(value:ReturnType<typeof alignment>)=>void;
    const oldPreview=new Promise<ReturnType<typeof alignment>>(resolve=>{resolveOld=resolve;});
    vi.mocked(api).mockImplementation(async(path)=>{
      if(path==='/profiles/profile-1')return profile as never;
      if(path==='/profiles/profile-1/jobs/job-1/resume-alignment-preview')return oldPreview as never;
      if(path==='/profiles/profile-1/jobs/job-2/resume-alignment-preview')return alignment('job-2') as never;
      throw new Error(`Unexpected request ${path}`);
    });
    const view=mount(<ResumeFactSelection {...props}/>);
    for(let attempt=0;attempt<5&&!vi.mocked(api).mock.calls.some(([path])=>path==='/profiles/profile-1/jobs/job-1/resume-alignment-preview');attempt++)await flush();
    expect(api).toHaveBeenCalledWith('/profiles/profile-1/jobs/job-1/resume-alignment-preview',expect.anything());
    view.rerender(<ResumeFactSelection {...props} jobId="job-2" jobFingerprint="job-2-sha"/>);
    await flush();await flush();
    expect(view.container.textContent).toContain('Read-only preview for this saved job and profile version.');
    await act(async()=>{resolveOld(alignment());await oldPreview;});
    await flush();
    expect(props.onPreviewReady).toHaveBeenCalledWith({profileId:'profile-1',jobId:'job-2',profileVersion:'profile-v1',jobFingerprint:'job-2-sha'});
    expect(props.onPreviewReady).not.toHaveBeenCalledWith({profileId:'profile-1',jobId:'job-1',profileVersion:'profile-v1',jobFingerprint:'job-1-sha'});
    expect(view.container.textContent).toContain('Python');
    view.unmount();
  });

  it('binds an explicit approved-fact selection to its own read-only preview',async()=>{
    vi.mocked(api).mockImplementation(async(path,options)=>{
      if(path==='/profiles/profile-1')return profile as never;
      if(path==='/profiles/profile-1/jobs/job-1/resume-alignment-preview'){
        const body=JSON.parse(String(options?.body)) as {expected_profile_version:string;expected_job_fingerprint:string;selected_fact_ids:string[]|null};
        return {...alignment(),selection_mode:body.selected_fact_ids?'EXPLICIT_SELECTION':'ALL_ELIGIBLE',selected_fact_ids:body.selected_fact_ids||['fact-1']} as never;
      }
      throw new Error(`Unexpected request ${path}`);
    });
    const view=mount(<ResumeFactSelection {...props}/>);
    await flush();await flush();
    const chooser=view.container.querySelector('input[type="checkbox"]');
    expect(chooser).toBeTruthy();
    await act(async()=>{(chooser as HTMLInputElement).click();});
    const selection=vi.mocked(props.onChange).mock.calls.at(-1)?.[0];
    view.rerender(<ResumeFactSelection {...props} choice={selection as never}/>);
    await flush();await flush();
    const previews=vi.mocked(api).mock.calls.filter(([path])=>path==='/profiles/profile-1/jobs/job-1/resume-alignment-preview');
    expect(JSON.parse(String(previews.at(-1)?.[1]?.body))).toEqual({
      expected_profile_version:'profile-v1',expected_job_fingerprint:'job-1-sha',selected_fact_ids:['fact-1'],
    });
    expect(props.onChange).toHaveBeenCalledWith({profileId:'profile-1',jobId:'job-1',version:'profile-v1',ids:['fact-1'],rewrites:[]});
    expect(props.onPreviewReady).toHaveBeenCalledWith({profileId:'profile-1',jobId:'job-1',profileVersion:'profile-v1',jobFingerprint:'job-1-sha'});
    view.unmount();
  });
});
