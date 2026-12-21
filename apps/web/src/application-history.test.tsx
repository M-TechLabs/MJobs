// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getByRole, queryByRole } from '@testing-library/dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  ApplicationHistory,
  ApplicationHistoryView,
  loadApplicationHistorySummary,
  parseApplicationHistoryPage,
  type ApplicationHistoryClient,
  type ApplicationHistoryPage,
  type ApplicationHistoryRow,
} from './application-history';

const row=(id:string,profileId='profile-a',status:string|null=null):ApplicationHistoryRow=>({
  id,profile_id:profileId,title:`Role ${id}`,company:`Employer ${id}`,state:'PREPARED',target:'MOCK',
  document_version:1,pipeline_status:status,pipeline_attribution:status?'USER_REPORTED':null,external_reports:[],
});
const page=(profileId:string,applications:ApplicationHistoryRow[],total=applications.length,
  cursor:string|null=null):ApplicationHistoryPage=>({profile_id:profileId,applications,total_count:total,
  limit:40,has_more:!!cursor,next_cursor:cursor});

let container:HTMLDivElement;
let root:Root;

beforeEach(()=>{
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT',true);
  container=document.createElement('div');document.body.append(container);root=createRoot(container);
});
afterEach(async()=>{
  await act(async()=>root.unmount());container.remove();vi.restoreAllMocks();
});

async function mount(profileId:string|null,client:ApplicationHistoryClient,onOpen=vi.fn()) {
  await act(async()=>root.render(<ApplicationHistory profileId={profileId} client={client} onOpenApplication={onOpen}/>));
  return onOpen;
}

describe('bounded application history',()=>{
  it('pages only the selected profile and presents stages as page-local',async()=>{
    const client:ApplicationHistoryClient={
      load:vi.fn(async(_profileId, _limit,cursor)=>cursor
        ?page('profile-a',[row('app-3','profile-a','APPLIED')],3)
        :page('profile-a',[row('app-1','profile-a','READY'),row('app-2')],3,'cursor-page-2')),
      summary:vi.fn(),
    };
    const onOpen=vi.fn();
    await mount('profile-a',client,onOpen);
    expect(getByRole(container,'region',{name:'Application history'}).textContent)
      .toContain('Page 1 · showing 2 of 3 applications');
    expect(getByRole(container,'region',{name:'Ready on this page'}).textContent).toContain('1 on this page');
    expect(getByRole(container,'region',{name:'Not tracked on this page'}).textContent).toContain('1 on this page');
    await act(async()=>fireEvent.click(getByRole(container,'button',{name:'Next applications'})));
    expect(client.load).toHaveBeenLastCalledWith('profile-a',40,'cursor-page-2');
    expect(getByRole(container,'region',{name:'Application history'}).textContent)
      .toContain('Page 2 · showing 1 of 3 applications');
    expect(queryByRole(container,'region',{name:'Ready on this page'})).toBeNull();
    const openButton=getByRole(container,'button',{name:'Open application: Employer app-3 — Role app-3'});
    expect(openButton.textContent).toBe('Open application');
    await act(async()=>fireEvent.click(openButton));
    expect(onOpen).toHaveBeenCalledWith('app-3',row('app-3','profile-a','APPLIED'));
    await act(async()=>fireEvent.click(getByRole(container,'button',{name:'Previous applications'})));
    expect(client.load).toHaveBeenLastCalledWith('profile-a',40,null);
    expect(getByRole(container,'region',{name:'Application history'}).textContent).toContain('Page 1');
  });

  it('discards a late prior-profile page response',async()=>{
    let releaseA!:(value:unknown)=>void;
    const client:ApplicationHistoryClient={
      load:vi.fn((profileId)=>profileId==='profile-a'
        ?new Promise(resolve=>{releaseA=resolve;})
        :Promise.resolve(page('profile-b',[row('only-b','profile-b')]))),
      summary:vi.fn(),
    };
    await act(async()=>root.render(<ApplicationHistory profileId="profile-a" client={client} onOpenApplication={vi.fn()}/>));
    await act(async()=>root.render(<ApplicationHistory profileId="profile-b" client={client} onOpenApplication={vi.fn()}/>));
    await act(async()=>{releaseA(page('profile-a',[row('stale-a')]))});
    expect(container.textContent).toContain('Employer only-b');
    expect(container.textContent).not.toContain('Employer stale-a');
  });

  it('rejects scope mismatch and supports targeted old-row restoration summaries',async()=>{
    expect(()=>parseApplicationHistoryPage(page('profile-b',[row('foreign','profile-b')]),'profile-a'))
      .toThrow('APPLICATION_HISTORY_SCOPE_MISMATCH');
    const client:ApplicationHistoryClient={load:vi.fn(),summary:vi.fn(async()=>({
      profile_id:'profile-a',application:row('old-app'),
    }))};
    await expect(loadApplicationHistorySummary(client,'profile-a','old-app')).resolves.toMatchObject({
      id:'old-app',profile_id:'profile-a',title:'Role old-app',company:'Employer old-app',
    });
    expect(client.summary).toHaveBeenCalledWith('profile-a','old-app');
    const foreignClient:ApplicationHistoryClient={...client,summary:vi.fn(async()=>({
      profile_id:'profile-b',application:row('foreign','profile-b'),
    }))};
    await expect(loadApplicationHistorySummary(foreignClient,'profile-a','foreign'))
      .rejects.toThrow('APPLICATION_HISTORY_SCOPE_MISMATCH');
  });

  it('renders Career Ledger loading, error, empty, and record-table states',async()=>{
    await act(async()=>root.render(<ApplicationHistoryView profileId="profile-a" page={null} pageNumber={1}
      loading={true} error={null} onRefresh={vi.fn()} onNext={vi.fn()} onPrevious={vi.fn()} onOpenApplication={vi.fn()}/>));
    expect(container.querySelector('.skeleton-rows')).not.toBeNull();
    expect(container.querySelector('h1')).toBeNull();

    await act(async()=>root.render(<ApplicationHistoryView profileId="profile-a" page={null} pageNumber={1}
      loading={false} error="Temporary read failure" onRefresh={vi.fn()} onNext={vi.fn()} onPrevious={vi.fn()} onRetry={vi.fn()} onOpenApplication={vi.fn()}/>));
    expect(getByRole(container,'alert').textContent).toContain('Temporary read failure');
    expect(getByRole(container,'button',{name:'Retry history'})).not.toBeNull();

    const onRefresh=vi.fn();
    await act(async()=>root.render(<ApplicationHistoryView profileId="profile-a" page={page('profile-a',[row('app-refresh')])} pageNumber={1}
      loading={false} error="Temporary refresh failure" onRefresh={onRefresh} onNext={vi.fn()} onPrevious={vi.fn()} onOpenApplication={vi.fn()}/>));
    expect(container.textContent).toContain('Use Refresh history to load the latest logged applications.');
    await act(async()=>fireEvent.click(getByRole(container,'button',{name:'Refresh history'})));
    expect(onRefresh).toHaveBeenCalledOnce();

    await act(async()=>root.render(<ApplicationHistoryView profileId="profile-a" page={page('profile-a',[])} pageNumber={1}
      loading={false} error={null} onRefresh={vi.fn()} onNext={vi.fn()} onPrevious={vi.fn()} onOpenApplication={vi.fn()}/>));
    expect(container.querySelector('.empty-state')).not.toBeNull();

    await act(async()=>root.render(<ApplicationHistoryView profileId="profile-a" page={page('profile-a',[row('app-1','profile-a','INTERVIEW')])} pageNumber={1}
      loading={false} error={null} onRefresh={vi.fn()} onNext={vi.fn()} onPrevious={vi.fn()} onOpenApplication={vi.fn()}/>));
    expect(container.querySelector('.record-table')).not.toBeNull();
    expect(container.querySelector('.status-chip-current')).not.toBeNull();
  });
});
