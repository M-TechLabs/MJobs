// @vitest-environment jsdom
import React,{act} from 'react';
import {createRoot,type Root} from 'react-dom/client';
import {afterEach,beforeEach,describe,expect,it,vi} from 'vitest';
import {ProfileSectionRecommendationsConnected} from './profile-section-recommendations';
import type {ProfileSectionApiCall,ProfileSectionRecommendationRevision,ProfileSectionRecommendationsClient,ProfileSectionRecommendationsSnapshot} from './profile-section-recommendations-client';

const pendingRevision=(version:number,id:string,profileId='profile-1',profileVersion='profile-v1'):ProfileSectionRecommendationRevision=>{
  const recommendations=['headline','about','experience','skills'].map((section,index)=>({
    recommendation_id:`${section}-rec`,section:section as 'headline'|'about'|'experience'|'skills',
    before_text:`Before ${section}`,after_text:index===0?'Synthetic approved headline fact.':'',
    fact_ids:index===0?['fact-headline']:[],
    supporting_facts:index===0?[{fact_id:'fact-headline',text:'Synthetic approved headline fact.'}]:[],
    missing_evidence:index===0?[]:['NO_APPROVED_FACTS_FOR_SECTION'],
  }));
  return {id,profile_id:profileId,version,profile_version:profileVersion,goal_snapshot:['Systems Administrator'],
    recommendations,decisions:Object.fromEntries(recommendations.map(item=>[item.recommendation_id,
      {decision:'PENDING',edited_text:null}])),created_at:`2026-12-14T00:00:0${version}Z`};
};

let host:HTMLDivElement;
let root:Root|null;
let history:ProfileSectionRecommendationsSnapshot;
let client:ProfileSectionRecommendationsClient;

async function settle(){await act(async()=>{await Promise.resolve();await Promise.resolve();});}

async function setTextarea(field:HTMLTextAreaElement,value:string){
  const setter=Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value')?.set;
  await act(async()=>{setter?.call(field,value);field.dispatchEvent(new Event('input',{bubbles:true}));});
}

beforeEach(()=>{
  (globalThis as typeof globalThis&{IS_REACT_ACT_ENVIRONMENT?:boolean}).IS_REACT_ACT_ENVIRONMENT=true;
  vi.stubGlobal('crypto',{randomUUID:()=>`request-${Math.random()}`});
  history={profile_id:'profile-1',current:null,versions:[]};
  client={
    load:vi.fn(async()=>history),
    create:vi.fn(async(_profileId,input)=>{
      const row=pendingRevision(1,'revision-1');
      row.recommendations[0].before_text=input.sections[0].before_text;
      history={profile_id:'profile-1',current:row,versions:[row]};
      return row;
    }),
    saveDecisions:vi.fn(async(_profileId,input)=>{
      const previous=history.current!;
      const row=structuredClone(previous);row.id='revision-2';row.version=2;row.created_at='2026-12-14T00:00:02Z';
      for(const change of input.changes)row.decisions[change.recommendation_id]={
        decision:change.decision,edited_text:change.edited_text,
        ...(change.decision==='EDITED'?{edited_text_validation:'USER_AUTHORED_UNVALIDATED' as const}:{}),
      };
      history={profile_id:'profile-1',current:row,versions:[previous,row]};
      return row;
    }),
  };
  host=document.createElement('div');document.body.append(host);root=createRoot(host);
});

afterEach(async()=>{
  if(root)await act(async()=>root!.unmount());root=null;host.remove();vi.unstubAllGlobals();vi.restoreAllMocks();
});

function deferred<T>() {
  let resolve!:(value:T)=>void;let reject!:(reason?:unknown)=>void;
  const promise=new Promise<T>((accept,fail)=>{resolve=accept;reject=fail;});
  return {promise,resolve,reject};
}

function profileApi(versions:Record<string,string>= {}):ProfileSectionApiCall {
  return vi.fn(async <T,>(path:string):Promise<T>=>{
    const id=decodeURIComponent(path.slice('/profiles/'.length));
    return {id,version:versions[id]||'profile-v1',preferences:{desired_roles:['Systems Administrator']}} as T;
  }) as unknown as ProfileSectionApiCall;
}

async function renderProfile(id:string,api=profileApi()) {
  await act(async()=>root!.render(<ProfileSectionRecommendationsConnected profileId={id} api={api} client={client}/>));
  await settle();return api;
}

async function open(api:ProfileSectionApiCall=vi.fn(async <T,>(path:string):Promise<T>=>{
  if(path==='/profiles/profile-1')return {id:'profile-1',version:'profile-v1',preferences:{desired_roles:['Systems Administrator'],career_goals:'Lead a team'}} as T;
  throw new Error('unexpected API path');
}) as unknown as ProfileSectionApiCall){
  await act(async()=>root!.render(<ProfileSectionRecommendationsConnected profileId="profile-1" api={api} client={client}/>));
  await settle();return api;
}

describe('connected profile section recommendations',()=>{
  it('creates an explicit selected-goal revision and confirms durable before/after evidence by readback',async()=>{
    const api=await open();
    const goal=Array.from(host.querySelectorAll('label')).find(label=>label.textContent?.includes('Systems Administrator'))!.querySelector('input')!;
    await act(async()=>{goal.click();});
    const headline=host.querySelector<HTMLTextAreaElement>('textarea[aria-label="Current Headline text"]')!;
    await setTextarea(headline,'Original synthetic headline');
    const generate=Array.from(host.querySelectorAll('button')).find(button=>button.textContent?.includes('Review profile sections'))!;
    await act(async()=>generate.click());await settle();

    expect(api).toHaveBeenCalledWith('/profiles/profile-1');
    expect(client.create).toHaveBeenCalledWith('profile-1',expect.objectContaining({
      expected_version:0,expected_profile_version:'profile-v1',selected_goals:['Systems Administrator'],
    }));
    expect(client.load).toHaveBeenCalledTimes(3);
    expect(host.textContent).toContain('Revision 1');
    expect(host.textContent).toContain('Original synthetic headline');
    expect(host.textContent).toContain('Headline · current text');
    expect(host.textContent).toContain('Synthetic approved headline fact.');
    expect(host.textContent).toContain('fact-headline');
    expect(host.textContent).toContain('NO_APPROVED_FACTS_FOR_SECTION');
    expect(host.textContent).toContain('never changes LinkedIn');
  });

  it('persists accepted decisions as a new revision and leaves the earlier revision in history',async()=>{
    history={profile_id:'profile-1',current:pendingRevision(1,'revision-1'),versions:[pendingRevision(1,'revision-1')]};
    await open();
    const accept=Array.from(host.querySelectorAll('button')).find(button=>button.textContent==='Accept suggestion')!;
    await act(async()=>accept.click());await settle();

    expect(client.saveDecisions).toHaveBeenCalledWith('profile-1',expect.objectContaining({
      expected_version:1,changes:[{recommendation_id:'headline-rec',decision:'ACCEPTED',edited_text:null}],
    }));
    expect(host.textContent).toContain('Revision 2');
    expect(host.textContent).toContain('1 decisions recorded');
    expect(host.textContent).toContain('Revision 1');
  });

  it('reloads a saved decision from durable history after reopening the reviewer',async()=>{
    history={profile_id:'profile-1',current:pendingRevision(1,'revision-1'),versions:[pendingRevision(1,'revision-1')]};
    await open();
    const reject=Array.from(host.querySelectorAll('button')).find(button=>button.textContent==='Reject suggestion')!;
    await act(async()=>reject.click());await settle();
    expect(host.textContent).toContain('Decision: REJECTED');

    await act(async()=>root!.unmount());
    root=createRoot(host);
    await act(async()=>root!.render(<ProfileSectionRecommendationsConnected profileId="profile-1" api={async <T,>(path:string):Promise<T>=>{
      if(path==='/profiles/profile-1')return {id:'profile-1',version:'profile-v1',preferences:{desired_roles:['Systems Administrator']}} as T;
      throw new Error('unexpected API path');
    }} client={client}/>));
    await settle();
    expect(client.load).toHaveBeenCalledTimes(3);
    expect(host.textContent).toContain('Decision: REJECTED');
    expect(host.textContent).toContain('Revision 1');
    expect(host.textContent).toContain('Revision 2');
  });

  it('rejects stale profile-version save responses and keeps the reload error visible',async()=>{
    await open();
    client.create=vi.fn(async()=>({...pendingRevision(1,'stale-revision'),profile_version:'older-profile-v0'}));
    const goal=Array.from(host.querySelectorAll('label')).find(label=>label.textContent?.includes('Systems Administrator'))!.querySelector('input')!;
    await act(async()=>goal.click());
    const generate=Array.from(host.querySelectorAll('button')).find(button=>button.textContent?.includes('Review profile sections'))!;
    await act(async()=>generate.click());await settle();
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('revision was not confirmed');
    expect(host.textContent).not.toContain('Recommendation revision 1');
  });

  it('records user-edited wording as unvalidated and never as verified profile content',async()=>{
    history={profile_id:'profile-1',current:pendingRevision(1,'revision-1'),versions:[pendingRevision(1,'revision-1')]};
    await open();
    const field=host.querySelector<HTMLTextAreaElement>('textarea[aria-label="Your edited Headline wording"]')!;
    await setTextarea(field,'My own synthetic edit');
    const button=Array.from(host.querySelectorAll('button')).find(item=>item.textContent==='Save edited wording')!;
    await act(async()=>button.click());await settle();

    expect(client.saveDecisions).toHaveBeenCalledWith('profile-1',expect.objectContaining({
      changes:[{recommendation_id:'headline-rec',decision:'EDITED',edited_text:'My own synthetic edit'}],
    }));
    expect(history.current?.decisions['headline-rec']).toMatchObject({
      decision:'EDITED',edited_text:'My own synthetic edit',edited_text_validation:'USER_AUTHORED_UNVALIDATED',
    });
    expect(host.textContent).toContain('unvalidated');
  });

  it('fails closed on cross-profile readback and displays a retry path',async()=>{
    const mismatched={...history,profile_id:'other-profile'};
    client.load=vi.fn(async()=>mismatched);
    await open();
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('could not be loaded');
    expect(Array.from(host.querySelectorAll('button')).some(button=>button.textContent==='Reload recommendations')).toBe(true);
    expect(host.textContent).not.toContain('Review profile sections');
  });

  it('ignores a late generation success across an A-B-A profile switch',async()=>{
    const create=deferred<ProfileSectionRecommendationRevision>();
    client.create=vi.fn(()=>create.promise);
    const load=vi.fn(async(profileId:string)=>{
      if(profileId==='profile-1'&&load.mock.calls.filter(call=>call[0]==='profile-1').length>1){
        const current=pendingRevision(1,'a-current','profile-1','profile-v2');
        return {profile_id:'profile-1',current,versions:[current]};
      }
      return {profile_id:profileId,current:null,versions:[]};
    });
    client.load=load;
    const api=profileApi({'profile-1':'profile-v1','profile-2':'profile-b-v1'});
    await renderProfile('profile-1',api);
    const goal=Array.from(host.querySelectorAll('label')).find(label=>label.textContent?.includes('Systems Administrator'))!.querySelector('input')!;
    await act(async()=>goal.click());
    const generate=Array.from(host.querySelectorAll('button')).find(button=>button.textContent?.includes('Review profile sections'))!;
    await act(async()=>generate.click());
    expect(client.create).toHaveBeenCalledWith('profile-1',expect.objectContaining({expected_profile_version:'profile-v1'}));

    await renderProfile('profile-2',api);
    await renderProfile('profile-1',api);
    expect(host.textContent).toContain('profile snapshot profile-v2');
    const callsBeforeResolve=load.mock.calls.length;
    await act(async()=>create.resolve(pendingRevision(1,'late-a','profile-1','profile-v1')));
    await settle();
    expect(load).toHaveBeenCalledTimes(callsBeforeResolve);
    expect(host.querySelector('[role="alert"]')).toBeNull();
    expect(host.textContent).toContain('profile snapshot profile-v2');
  });

  it('ignores a late decision rejection across an A-B-A profile switch',async()=>{
    const save=deferred<ProfileSectionRecommendationRevision>();
    const first=pendingRevision(1,'a-old');
    const current=pendingRevision(1,'a-current','profile-1','profile-v2');
    const load=vi.fn(async(profileId:string)=>profileId==='profile-2'
      ?{profile_id:profileId,current:null,versions:[]}
      :load.mock.calls.filter(call=>call[0]==='profile-1').length>1
        ?{profile_id:profileId,current,versions:[current]}:{profile_id:profileId,current:first,versions:[first]});
    client.load=load;
    client.saveDecisions=vi.fn(()=>save.promise);
    const api=profileApi({'profile-1':'profile-v1','profile-2':'profile-b-v1'});
    await renderProfile('profile-1',api);
    const accept=Array.from(host.querySelectorAll('button')).find(button=>button.textContent==='Accept suggestion')!;
    await act(async()=>accept.click());
    expect(client.saveDecisions).toHaveBeenCalledWith('profile-1',expect.objectContaining({expected_version:1}));
    await renderProfile('profile-2',api);await renderProfile('profile-1',api);
    const callsBeforeReject=load.mock.calls.length;
    await act(async()=>save.reject(new Error('synthetic stale failure')));await settle();
    expect(load).toHaveBeenCalledTimes(callsBeforeReject);
    expect(host.querySelector('[role="alert"]')).toBeNull();
    expect(host.textContent).toContain('profile snapshot profile-v2');
  });

  it('does not read back a generation that succeeds after unmount',async()=>{
    const create=deferred<ProfileSectionRecommendationRevision>();
    client.create=vi.fn(()=>create.promise);
    await open();
    const goal=Array.from(host.querySelectorAll('label')).find(label=>label.textContent?.includes('Systems Administrator'))!.querySelector('input')!;
    await act(async()=>goal.click());
    const generate=Array.from(host.querySelectorAll('button')).find(button=>button.textContent?.includes('Review profile sections'))!;
    await act(async()=>generate.click());
    const callsBeforeUnmount=vi.mocked(client.load).mock.calls.length;
    await act(async()=>{root!.unmount();root=null;});
    await act(async()=>create.resolve(pendingRevision(1,'late-unmount')));await settle();
    expect(client.load).toHaveBeenCalledTimes(callsBeforeUnmount);
  });

  it('does not reload or surface a decision rejection after unmount',async()=>{
    const save=deferred<ProfileSectionRecommendationRevision>();
    const row=pendingRevision(1,'revision-1');
    history={profile_id:'profile-1',current:row,versions:[row]};
    client.saveDecisions=vi.fn(()=>save.promise);
    await open();
    const accept=Array.from(host.querySelectorAll('button')).find(button=>button.textContent==='Accept suggestion')!;
    await act(async()=>accept.click());
    const callsBeforeUnmount=vi.mocked(client.load).mock.calls.length;
    await act(async()=>{root!.unmount();root=null;});
    await act(async()=>save.reject(new Error('synthetic unmounted failure')));await settle();
    expect(client.load).toHaveBeenCalledTimes(callsBeforeUnmount);
  });
});
