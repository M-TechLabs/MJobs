import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import {
  parsePipelineWorkbench,
  PipelineWorkbenchView,
  queuePipelinePreparation,
  requestIdForPipelinePreparation,
  pipelinePreparationNotice,
  queuePipelineScoring,
  pipelineScoringNotice,
  type PipelineWorkbenchResponse,
  type PipelineWorkbenchItem,
} from './pipeline-workbench';
import { Button } from './ui/components';

const item = (overrides:Partial<PipelineWorkbenchItem> = {}):PipelineWorkbenchItem => ({
  job_id:'private-job-a',title:'Systems Administrator',company:'Northwind Systems',score:91,
  application_id:null,stage:'READY_TO_PREPARE',blockers:[],can_prepare:true,
  fingerprint:'private-readiness-fingerprint',route_id:'private-route-a',
  next_action:'PREPARE',operation_id:null,...overrides,
});
const workbench:PipelineWorkbenchResponse = {
  scoring_operation:null,
  profile_id:'profile-a',profile_version:'private-profile-version',
  counts:{total:3,by_stage:{DISCOVERED:1,NEEDS_SCORING:0,NEEDS_REVIEW:1,READY_TO_PREPARE:1,PREPARING:0,PREPARED:0,TRACKING:0}},
  items:[
    item(),
    item({job_id:'private-job-b',title:'Cloud Administrator',company:'Acme',stage:'NEEDS_REVIEW',score:null,
      blockers:[{code:'ROUTE_REVIEW_REQUIRED',message:'Choose the application route that matches this posting.'}],can_prepare:false,
      fingerprint:null,route_id:null,next_action:'REVIEW_ROUTE'}),
    item({job_id:'private-job-c',title:'Network Engineer',company:'Example Co',stage:'DISCOVERED',score:null,
      blockers:[{code:'SCORE_MISSING',message:'This job needs a current profile score.'}],
      can_prepare:false,fingerprint:null,route_id:null,next_action:'REVIEW_MATCH'}),
  ],
};

type TestElement = React.ReactElement<{children?:React.ReactNode; [key:string]:any}>;
function findElement(node:React.ReactNode,predicate:(element:TestElement)=>boolean):TestElement|null {
  if(Array.isArray(node))for(const child of node){const found=findElement(child,predicate);if(found)return found;}
  if(!React.isValidElement(node))return null;
  const element=node as TestElement;
  if(predicate(element))return element;
  return findElement(element.props.action,predicate)||findElement(element.props.children,predicate);
}

function isButton(element:TestElement,label:string):boolean {
  return (element.type==='button'||element.type===Button)&&String(element.props.children||'').trim()===label;
}

describe('PipelineWorkbenchView',()=>{
  it('labels scoring as profile-wide and blocks preparation while scoring is active',()=>{
    const response={...workbench,scoring_operation:{operation_id:'private-score-op',state:'RUNNING' as const}};
    const tree=PipelineWorkbenchView({profileId:'profile-a',workbench:response,loading:false,error:false,
      onRetry:vi.fn(),onPrepare:vi.fn(),onRefreshScores:vi.fn()});
    const refresh=findElement(tree,element=>isButton(element,'Refresh all scores for this profile'));
    const prepare=findElement(tree,element=>isButton(element,'Prepare application documents'));
    expect(refresh?.props.disabled).toBe(true);
    expect(prepare?.props.disabled).toBe(true);
    const html=renderToStaticMarkup(tree);
    expect(html).toContain('No new source collection or employer submission');
    expect(html).not.toContain('private-score-op');
  });

  it('queues only the requested profile and stable request identity, rejecting malformed acknowledgements',async()=>{
    const send=vi.fn(async()=>({operation_id:'operation-1',state:'QUEUED'}));
    await expect(queuePipelineScoring('profile-a','request-1',send)).resolves.toEqual({operation_id:'operation-1',state:'QUEUED'});
    expect(send).toHaveBeenCalledExactlyOnceWith({profile_id:'profile-a',request_id:'request-1'});
    for(const response of [{operation_id:'',state:'QUEUED'},{operation_id:'x',state:'SUBMITTED'},null]) {
      await expect(queuePipelineScoring('profile-a','request-1',async()=>response)).rejects.toThrow('PIPELINE_SCORING_ACK_INVALID');
    }
  });

  it('validates persisted score states and uses fixed terminal copy',()=>{
    for(const state of ['QUEUED','RUNNING','COMPLETED','FAILED','CANCELLED','BLOCKED'] as const){
      expect(parsePipelineWorkbench({...workbench,scoring_operation:{operation_id:'op',state}},'profile-a').scoring_operation?.state).toBe(state);
      expect(pipelineScoringNotice(state)).not.toContain('submitted');
    }
    expect(()=>parsePipelineWorkbench({...workbench,scoring_operation:{operation_id:'op',state:'UNKNOWN'}},'profile-a')).toThrow();
    expect(()=>parsePipelineWorkbench({...workbench,scoring_operation:{operation_id:5,state:'RUNNING'}},'profile-a')).toThrow();
    expect(()=>parsePipelineWorkbench({...workbench,scoring_operation:undefined},'profile-a')).toThrow();
  });
  it('groups readiness stages and shows safe blockers and unknown scores distinctly',()=>{
    const html=renderToStaticMarkup(<PipelineWorkbenchView profileId="profile-a" workbench={workbench}
      loading={false} error={false} onRetry={vi.fn()} onPrepare={vi.fn()} onOpenApplication={vi.fn()}/>);
    for(const text of ['3 jobs in this profile','Newly discovered','Needs review','Ready to prepare',
      'Systems Administrator','Northwind Systems','91','Unknown score — not treated as zero',
      'Choose the application route that matches this posting.','This job needs a current profile score.',
      'Queue acceptance is not employer submission']) expect(html).toContain(text);
    for(const privateValue of ['private-job-a','private-job-b','private-profile-version','private-readiness-fingerprint','private-route-a']) {
      expect(html).not.toContain(privateValue);
    }
  });

  it('distinguishes complete profile totals from the bounded readiness page',()=>{
    const capped:PipelineWorkbenchResponse={...workbench,
      items:[workbench.items[0]],counts:{total:201,by_stage:{READY_TO_PREPARE:1}},
    };
    const parsed=parsePipelineWorkbench(capped,'profile-a');
    expect(parsed.counts.total).toBe(201);
    const html=renderToStaticMarkup(<PipelineWorkbenchView profileId="profile-a" workbench={parsed}
      loading={false} error={false} onRetry={vi.fn()} onPrepare={vi.fn()}/>);
    expect(html).toContain('201 jobs in this profile');
    expect(html).toContain('Showing 1 of 201 jobs; readiness counts cover only displayed jobs');
    expect(html).toContain('Ready to prepare: 1');
    expect(html).not.toContain('Newly discovered:');
    expect(html).toContain('aria-label="Group by readiness"');
    expect(html).toContain('Group by readiness');
    expect(()=>parsePipelineWorkbench({...capped,counts:{total:0,by_stage:{READY_TO_PREPARE:1}}},'profile-a'))
      .toThrow('PIPELINE_RESPONSE_INVALID');
    expect(()=>parsePipelineWorkbench({...capped,counts:{total:201,by_stage:{READY_TO_PREPARE:2}}},'profile-a'))
      .toThrow('PIPELINE_RESPONSE_INVALID');
  });

  it('shows a closed-job blocker without offering preparation and preserves application access',async()=>{
    const message='This job is marked closed, filled, expired, or removed.';
    for(const stage of ['NEEDS_REVIEW','PREPARED','TRACKING'] as const) {
      const applicationId=stage==='NEEDS_REVIEW'?null:'private-closed-application';
      const closed=item({stage,can_prepare:false,application_id:applicationId,
        blockers:[{code:'JOB_CLOSED',message}],next_action:applicationId?'OPEN_APPLICATION':'REVIEW_MATCH'});
      const response=parsePipelineWorkbench({...workbench,items:[closed],
        counts:{total:1,by_stage:{[stage]:1}}},'profile-a');
      const onOpenApplication=vi.fn();
      const tree=PipelineWorkbenchView({profileId:'profile-a',workbench:response,loading:false,error:false,
        onRetry:vi.fn(),onPrepare:vi.fn(),onOpenApplication});
      const html=renderToStaticMarkup(tree);
      expect(html).toContain(message);
      expect(findElement(tree,element=>isButton(element,'Prepare application documents'))).toBeNull();
      const open=findElement(tree,element=>isButton(element,'Open existing application'));
      if(applicationId) {
        expect(open).not.toBeNull();
        open?.props.onClick();
        expect(onOpenApplication).toHaveBeenCalledExactlyOnceWith(applicationId);
      } else expect(open).toBeNull();
      const client={prepare:vi.fn()};
      await expect(queuePipelinePreparation(client,'profile-a',response.profile_version,
        response.items[0],'closed-request')).rejects.toThrow('PIPELINE_ITEM_NOT_READY');
      expect(client.prepare).not.toHaveBeenCalled();
    }
  });

  it('opens an existing application only through the supplied callback',()=>{
    const onOpenApplication=vi.fn();
    const ready=workbench.items[0];
    const response={...workbench,items:[{...ready,application_id:'private-app-1'}]};
    const tree=PipelineWorkbenchView({profileId:'profile-a',workbench:response,loading:false,error:false,
      onRetry:vi.fn(),onPrepare:vi.fn(),onOpenApplication});
    const openButton=findElement(tree,element=>isButton(element,'Open existing application'));
    expect(openButton).not.toBeNull();
    openButton?.props.onClick();
    expect(onOpenApplication).toHaveBeenCalledExactlyOnceWith('private-app-1');
  });

  it('shows safe load, scope, empty, and queued states without claiming submission',()=>{
    const render=(props:Partial<React.ComponentProps<typeof PipelineWorkbenchView>>) => renderToStaticMarkup(
      <PipelineWorkbenchView profileId="profile-a" workbench={null} loading={false} error={false}
        onRetry={vi.fn()} onPrepare={vi.fn()} onOpenApplication={vi.fn()} {...props}/>);
    expect(render({loading:true})).toContain('Loading pipeline readiness');
    expect(render({loading:true})).toContain('skeleton-rows');
    expect(render({error:true})).toContain('role="alert"');
    expect(render({error:true})).toContain('error-state');
    expect(render({error:true})).not.toContain('secret backend error');
    expect(render({profileId:null})).toContain('Select a profile to view its pipeline');
    expect(render({workbench:{...workbench,profile_id:'profile-b'}})).toContain('does not match the selected profile');
    expect(render({workbench:{...workbench,items:[],counts:{total:0,by_stage:{}}}})).toContain('No jobs are available in this profile’s pipeline yet');
    expect(render({workbench:{...workbench,items:[],counts:{total:0,by_stage:{}}}})).toContain('empty-state');
    expect(render({workbench,stageFilter:'PREPARED'})).toContain('No jobs match this readiness group');
    expect(render({workbench,notice:'Preparation queued. It has not been submitted.'})).toContain('Preparation queued. It has not been submitted.');
  });

  it('renders Career Ledger 3-step grade chip with the required score form and preserves li.fact rows',()=>{
    const html=renderToStaticMarkup(<PipelineWorkbenchView profileId="profile-a" workbench={workbench}
      loading={false} error={false} onRetry={vi.fn()} onPrepare={vi.fn()} onOpenApplication={vi.fn()}/>);
    expect(html).toContain('class="grade-meter"');
    expect(html).toContain('aria-label="Grade level 3 of 3"');
    expect(html).toContain('91/100 — Excellent Match');
    expect(html).not.toContain('Strong match');
    expect(html).not.toContain('91%');
    expect(html).toContain('class="fact pipeline-record-row"');
    expect(html).not.toContain('<h1');
  });

  it('derives the grade level from the same score band shown to the user',()=>{
    const cases=[
      {score:49.4,label:'49.4/100 — Weak Match',level:1},
      {score:50,label:'50/100 — Weak Match',level:2},
      {score:74.96,label:'74.9/100 — Possible Match',level:2},
      {score:75,label:'75/100 — Strong Match',level:3},
    ] as const;
    for(const testCase of cases) {
      const html=renderToStaticMarkup(<PipelineWorkbenchView profileId="profile-a"
        workbench={{...workbench,items:[item({score:testCase.score})]}}
        loading={false} error={false} onRetry={vi.fn()} onPrepare={vi.fn()}/>);
      expect(html).toContain(testCase.label);
      expect(html).toContain(`aria-label="Grade level ${testCase.level} of 3"`);
    }
  });

  it('requires profile version, readiness fingerprint, and an explicit prepare-ready item',async()=>{
    const client={prepare:vi.fn(async()=>({request_id:'request-1',job_id:'private-job-a',operation_id:'private-operation-1',state:'QUEUED',next_action:'REFRESH_WORKBENCH'}))};
    const acknowledgement=await queuePipelinePreparation(client,'profile-a',workbench.profile_version,item(), 'request-1');
    expect(acknowledgement.state).toBe('QUEUED');
    expect(client.prepare).toHaveBeenCalledExactlyOnceWith('profile-a','private-job-a',{
      request_id:'request-1',expected_profile_version:'private-profile-version',fingerprint:'private-readiness-fingerprint',
    });
    await expect(queuePipelinePreparation(client,'profile-a',workbench.profile_version,
      item({can_prepare:false}), 'request-2')).rejects.toThrow('PIPELINE_ITEM_NOT_READY');
    await expect(queuePipelinePreparation(client,'profile-a',workbench.profile_version,
      item({stage:'NEEDS_REVIEW'}), 'request-stage-mismatch')).rejects.toThrow('PIPELINE_ITEM_NOT_READY');
    const invalidClient={prepare:vi.fn(async()=>({state:'SUBMITTED'}))};
    await expect(queuePipelinePreparation(invalidClient,'profile-a',workbench.profile_version,
      item(), 'request-3')).rejects.toThrow('PIPELINE_QUEUE_ACK_INVALID');
  });

  it('keeps an ambiguous retry on its request id and accepts a durable terminal replay',async()=>{
    const requestIds=new Map<string,string>();
    const createId=vi.fn(()=> 'request-retry-1');
    const first=requestIdForPipelinePreparation(requestIds,'profile-a','private-job-a',createId);
    const ambiguousClient={prepare:vi.fn(async()=>{throw new Error('network disconnected after request dispatch');})};
    await expect(queuePipelinePreparation(ambiguousClient,'profile-a',workbench.profile_version,item(),first)).rejects.toThrow();
    const retry=requestIdForPipelinePreparation(requestIds,'profile-a','private-job-a',createId);
    expect(retry).toBe(first);
    expect(createId).toHaveBeenCalledTimes(1);
    const client={prepare:vi.fn(async()=>({request_id:first,job_id:'private-job-a',operation_id:'private-operation-1',state:'COMPLETED',next_action:'REFRESH_WORKBENCH'}))};
    const replay=await queuePipelinePreparation(client,'profile-a',workbench.profile_version,item(),first);
    expect(replay.state).toBe('COMPLETED');
    expect(replay.operation_id).toBe('private-operation-1');
    expect(pipelinePreparationNotice(replay.state)).toBe('Preparation completed. No employer submission was made.');
    expect(pipelinePreparationNotice('QUEUED')).toBe('Preparation queued. It has not been submitted.');
    const malformed={prepare:vi.fn(async()=>({request_id:first,job_id:'private-job-a',state:'COMPLETED',next_action:'REFRESH_WORKBENCH'}))};
    await expect(queuePipelinePreparation(malformed,'profile-a',workbench.profile_version,item(),first)).rejects.toThrow('PIPELINE_QUEUE_ACK_INVALID');
  });

  it('validates the selected profile and only permits known stages and bounded fields',()=>{
    expect(parsePipelineWorkbench(workbench,'profile-a').items).toHaveLength(3);
    expect(()=>parsePipelineWorkbench({...workbench,profile_id:'profile-b'},'profile-a')).toThrow('PIPELINE_SCOPE_MISMATCH');
    expect(()=>parsePipelineWorkbench({...workbench,items:[item({stage:'SUBMITTED' as never})]},'profile-a')).toThrow('PIPELINE_RESPONSE_INVALID');
    expect(()=>parsePipelineWorkbench({...workbench,items:[item({blockers:[{code:'UNKNOWN',message:'private raw error'}]})]},'profile-a')).toThrow('PIPELINE_RESPONSE_INVALID');
  });

  it('exposes readiness stage counts as keyboard-operable filters and announces filtered scope',()=>{
    const onStageFilter=vi.fn();
    const elementText=(element:TestElement)=>React.Children.toArray(element.props.children)
      .map(child=>typeof child==='string'||typeof child==='number'?String(child):'').join('').trim();
    const tree=PipelineWorkbenchView({profileId:'profile-a',workbench,loading:false,error:false,
      onRetry:vi.fn(),onPrepare:vi.fn(),onRefreshScores:vi.fn(),onStageFilter});
    const readyFilter=findElement(tree,element=>element.type==='button'&&
      element.props.className?.includes('pipeline-stage-count-item')&&elementText(element)==='Ready to prepare: 1');
    expect(readyFilter).not.toBeNull();
    expect(readyFilter?.props['aria-pressed']).toBe(false);
    readyFilter?.props.onClick();
    expect(onStageFilter).toHaveBeenCalledExactlyOnceWith('READY_TO_PREPARE');
    const allHtml=renderToStaticMarkup(tree);
    expect(allHtml).toContain('role="group"');
    expect(allHtml).toContain('aria-label="Filter by readiness stage"');
    expect(allHtml).toContain('aria-label="Group by readiness"');
    expect(allHtml).toContain('Ready to prepare: 1');
    expect(allHtml).not.toContain('pipeline-filter-status');
    const activeTree=PipelineWorkbenchView({profileId:'profile-a',workbench,loading:false,error:false,
      onRetry:vi.fn(),onPrepare:vi.fn(),onRefreshScores:vi.fn(),onStageFilter,
      stageFilter:'READY_TO_PREPARE'});
    const active=findElement(activeTree,element=>element.type==='button'&&
      element.props.className?.includes('pipeline-stage-count-item')&&elementText(element)==='Ready to prepare: 1');
    expect(active?.props['aria-pressed']).toBe(true);
    active?.props.onClick();
    expect(onStageFilter).toHaveBeenLastCalledWith('ALL');
    const activeHtml=renderToStaticMarkup(activeTree);
    expect(activeHtml).toContain('pipeline-filter-status');
    expect(activeHtml).toContain('Showing 1 of 3 displayed jobs in Ready to prepare.');
  });

  it('keeps readiness diagnostics on demand while preserving blocker truth in native details',()=>{
    const diagnosticWorkbench:PipelineWorkbenchResponse={...workbench,items:[
      item({job_id:'private-closed-job',title:'Technical Writer',company:'Fieldnote Studio',stage:'NEEDS_REVIEW',
        score:64,blockers:[
          {code:'JOB_CLOSED',message:'This job is marked closed, filled, expired, or removed.'},
          {code:'ROUTE_REVIEW_REQUIRED',message:'Choose the application route that matches this posting.'},
        ],can_prepare:false,fingerprint:null,route_id:null,next_action:'REVIEW_ROUTE'}),
      workbench.items[1],
      workbench.items[2],
    ],counts:{total:3,by_stage:{NEEDS_REVIEW:2,DISCOVERED:1}}};
    const tree=PipelineWorkbenchView({profileId:'profile-a',workbench:diagnosticWorkbench,loading:false,error:false,
      onRetry:vi.fn(),onPrepare:vi.fn(),onOpenApplication:vi.fn(),onRefreshScores:vi.fn()});
    const html=renderToStaticMarkup(tree);
    expect(html).toContain('<details class="pipeline-diagnostics">');
    expect(html).toContain('<summary>');
    expect(html).not.toContain('<details class="pipeline-diagnostics" open');
    expect(html).toContain('Readiness details');
    expect(html).toContain('1 reason');
    expect(html).toContain('2 reasons');
    expect(html).toContain('for Technical Writer');
    expect(html).toContain('aria-label="Readiness reasons for Cloud Administrator"');
    expect(html).toContain('Choose the application route that matches this posting.');
    expect(html).toContain('This job needs a current profile score.');
    expect(html).toContain('This job is marked closed, filled, expired, or removed.');
    expect(html).toContain('Unknown score — not treated as zero');
    expect(html).toContain('Queue acceptance is not employer submission or confirmation.');
    expect(html).toContain('No new source collection or employer submission.');
    const passed=renderToStaticMarkup(<PipelineWorkbenchView profileId="profile-a"
      workbench={{...workbench,items:[item()],counts:{total:1,by_stage:{READY_TO_PREPARE:1}}}}
      loading={false} error={false} onRetry={vi.fn()} onPrepare={vi.fn()}/>);
    expect(passed).toContain('Readiness checks passed for the current profile version.');
    expect(passed).not.toContain('<details class="pipeline-diagnostics">');
  });

  it('preserves failed, blocked, cancelled and no-submission truth labels',()=>{
    for(const state of ['QUEUED','RUNNING','COMPLETED','FAILED','BLOCKED','CANCELLED','DEAD_LETTERED','DISCARDED'] as const){
      const notice=pipelinePreparationNotice(state);
      expect(notice.includes('No employer submission was made.')||notice.includes('It has not been submitted.')).toBe(true);
    }
    expect(pipelinePreparationNotice('FAILED')).toContain('Preparation failed.');
    expect(pipelinePreparationNotice('BLOCKED')).toContain('Preparation is blocked.');
    expect(pipelineScoringNotice('FAILED')).toContain('Score refresh did not complete.');
    expect(pipelineScoringNotice('CANCELLED')).toContain('Score refresh did not complete.');
    const failedHtml=renderToStaticMarkup(<PipelineWorkbenchView profileId="profile-a"
      workbench={{...workbench,scoring_operation:{operation_id:'op',state:'FAILED'}}}
      loading={false} error={false} onRetry={vi.fn()} onPrepare={vi.fn()}/>);
    expect(failedHtml).toContain('Score refresh did not complete. Review readiness, then refresh scores again when ready.');
    expect(failedHtml).toContain('Queue acceptance is not employer submission or confirmation.');
  });
});
