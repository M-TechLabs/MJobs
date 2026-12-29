// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';
import type {GeneratedDocument} from './document-history';

const {apiMock}=vi.hoisted(()=>({apiMock:vi.fn()}));
vi.mock('./api',()=>({
  api:apiMock,
  resumeMediaType:(filename:string)=>filename.endsWith('.txt')?'text/plain':'application/octet-stream',
}));

import {DocumentLibrary} from './document-library';

const storedResume={
  id:'revision-1',revision_id:'revision-1',profile_id:'profile-1',series_id:'series-resume',
  document_kind:'TAILORED_RESUME',label:'Platform resume',filename:'resume.txt',version:1,
  format:'txt',sha256:'a'.repeat(64),version_created_at:'2026-12-01T12:00:00Z',
};
const generatedDocument={
  id:'generated-1',application_id:'application-1',profile_id:'profile-1',kind:'resume',version:1,
  profile_version:'profile-version-1',fact_ids:[],files:{txt:'resume.txt'},sha256:{txt:'b'.repeat(64)},
  template:'test',created_at:'2026-12-01T12:00:00Z',generation_model:'test',facts_used:[],missing_fact_ids:[],
} as unknown as GeneratedDocument&{application_id:string;job_title:string;company:string};
const library={uploaded:[storedResume],generated:[{
  ...generatedDocument,job_title:'Systems Administrator',company:'Example Corp',
}]};

let host:HTMLDivElement;
let root:Root;
let apiResponse:unknown;

async function settle() {
  await act(async()=>{await Promise.resolve();await Promise.resolve();});
}

beforeEach(()=>{
  (globalThis as typeof globalThis&{IS_REACT_ACT_ENVIRONMENT?:boolean}).IS_REACT_ACT_ENVIRONMENT=true;
  apiResponse=library;
  apiMock.mockReset().mockImplementation(async(path:string,init?:RequestInit)=>
    init?.method==='POST'?{}:path.endsWith('/resumes')?{resumes:[]}:apiResponse);
  host=document.createElement('div');
  document.body.append(host);
  root=createRoot(host);
});

afterEach(async()=>{
  await act(async()=>root.unmount());
  host.remove();
  vi.restoreAllMocks();
});

async function openLibrary(onEditApplication=vi.fn()) {
  const action=async(_label:string,run:()=>Promise<void>)=>run();
  await act(async()=>root.render(<DocumentLibrary profileId="profile-1" saved baseResumes={[]}
    busy={false} action={action} onBaseStored={async()=>undefined}
    onEditApplication={onEditApplication}/>));
  await settle();
  return onEditApplication;
}

describe('document library management actions',()=>{
  it('uploads an edited resume as a new version in the same collection',async()=>{
    await openLibrary();
    const revise=Array.from(host.querySelectorAll('button')).find(button=>button.textContent?.includes('Upload revised version'));
    expect(revise).toBeTruthy();
    expect(revise?.getAttribute('aria-label')).toBe('Upload revised version of Platform resume version 1');
    const input=host.querySelector<HTMLInputElement>('input[type="file"]')!;
    const click=vi.spyOn(input,'click');
    await act(async()=>revise!.click());
    expect(host.querySelector<HTMLSelectElement>('select[aria-label="Document type"]')?.value).toBe('TAILORED_RESUME');
    expect(host.querySelector<HTMLSelectElement>('select[aria-label="Document collection"]')?.value).toBe('series-resume');
    expect(click).toHaveBeenCalledOnce();

    const revised=new File(['edited resume'], 'resume-edited.txt', {type:'text/plain'});
    Object.defineProperty(input,'files',{configurable:true,value:[revised]});
    await act(async()=>input.dispatchEvent(new Event('change',{bubbles:true})));
    const store=Array.from(host.querySelectorAll('button')).find(button=>button.textContent?.includes('Store document'))!;
    await act(async()=>store.click());
    expect(apiMock).toHaveBeenCalledWith('/profiles/profile-1/document-library',expect.objectContaining({
      method:'POST',body:revised,headers:expect.objectContaining({
        'X-Document-Kind':'TAILORED_RESUME','X-Document-Series':'series-resume',
      }),
    }));
  });

  it('opens the saved application for a generated application document',async()=>{
    const onEditApplication=vi.fn();
    await openLibrary(onEditApplication);
    const open=host.querySelector<HTMLButtonElement>('button[aria-label="Open saved application for Systems Administrator at Example Corp"]');
    expect(open?.textContent).toBe('Open saved application');
    await act(async()=>open!.click());
    expect(onEditApplication).toHaveBeenCalledExactlyOnceWith('application-1');
  });
});
