// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot} from 'react-dom/client';
import {fireEvent, within} from '@testing-library/dom';
import {afterEach,describe,expect,it,vi} from 'vitest';
import {Dialog,EmptyState,EvidenceBlock,RecordRow,RecordTable,SafetyCallout,SkeletonRows,StatusChip} from './components';

describe('shared Career Ledger primitives',()=>{
 it('renders named semantic chips and evidence state',()=>{
   const host=document.createElement('div');document.body.append(host);const root=createRoot(host);
   act(()=>root.render(<><StatusChip icon="clock">Stale</StatusChip><StatusChip variant="attribute">Hybrid</StatusChip><StatusChip variant="grade">Good match</StatusChip><EvidenceBlock fact="Approved fact" requirement="Required skill" state="approved"/></>));
   expect(within(host).getByText('Stale')).toBeTruthy();expect(within(host).getByText('Hybrid')).toBeTruthy();expect(within(host).getByText('Good match')).toBeTruthy();expect(within(host).getByText('Approved')).toBeTruthy();
   act(()=>root.unmount());host.remove();
 });
 it('provides empty, loading, selected-row, record table and safety primitives',()=>{
   const host=document.createElement('div');document.body.append(host);const root=createRoot(host);
   act(()=>root.render(<><EmptyState title="No jobs yet" reason="Choose a source to collect local results."/><SkeletonRows count={2}/><RecordTable label="Jobs"><RecordRow selected>Example role</RecordRow></RecordTable><SafetyCallout>Manual review only. External submission is off.</SafetyCallout></>));
   expect(within(host).getByRole('heading',{name:'No jobs yet'})).toBeTruthy();expect(within(host).getByRole('status',{name:'Loading records'})).toBeTruthy();expect(host.querySelector('.record-row.is-selected')).toBeTruthy();expect(within(host).getByText(/Manual review only/)).toBeTruthy();
   act(()=>root.unmount());host.remove();
 });
 it('traps focus, closes with Escape, and returns focus to the opener',()=>{
   const host=document.createElement('div');document.body.append(host);const root=createRoot(host);const close=vi.fn();
   act(()=>root.render(<><button type="button">Open sheet</button><Dialog open={false} title="More pages" onClose={close}><button type="button">Activity</button></Dialog></>));
   const opener=within(host).getByRole('button',{name:'Open sheet'});opener.focus();act(()=>root.render(<><button type="button">Open sheet</button><Dialog open title="More pages" onClose={close}><button type="button">Activity</button></Dialog></>));
   const dialog=within(host).getByRole('dialog',{name:'More pages'}),closeButton=within(dialog).getByRole('button',{name:'Close'}),last=within(dialog).getByRole('button',{name:'Activity'});
   expect(document.activeElement).toBe(closeButton);last.focus();fireEvent.keyDown(dialog,{key:'Tab'});expect(document.activeElement).toBe(closeButton);closeButton.focus();fireEvent.keyDown(dialog,{key:'Tab',shiftKey:true});expect(document.activeElement).toBe(last);fireEvent.keyDown(dialog,{key:'Escape'});expect(close).toHaveBeenCalled();
   act(()=>root.render(<><button type="button">Open sheet</button><Dialog open={false} title="More pages" onClose={close}><button type="button">Activity</button></Dialog></>));expect(document.activeElement).toBe(opener);
   act(()=>root.unmount());host.remove();
 });
});
