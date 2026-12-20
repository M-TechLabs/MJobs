// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot} from 'react-dom/client';
import {fireEvent, within} from '@testing-library/dom';
import {afterEach,describe,expect,it,vi} from 'vitest';
import {Button,Dialog,EmptyState,EvidenceBlock,JobsEmptyActions,RecordCell,RecordRow,RecordTable,SafetyCallout,SkeletonRows,StatusChip} from './components';

describe('shared Career Ledger primitives',()=>{
 it('renders named semantic chips and evidence state',()=>{
   const host=document.createElement('div');document.body.append(host);const root=createRoot(host);
   act(()=>root.render(<><StatusChip icon="clock">Stale</StatusChip><StatusChip variant="attribute">Hybrid</StatusChip><StatusChip variant="grade" gradeLevel={1}>Needs work</StatusChip><StatusChip variant="grade" gradeLevel={2}>Good match</StatusChip><StatusChip variant="grade" gradeLevel={3}>Strong match</StatusChip><EvidenceBlock fact="Approved fact" requirement="Required skill" state="approved"/></>));
   expect(within(host).getByText('Stale')).toBeTruthy();expect(within(host).getByText('Hybrid')).toBeTruthy();expect(within(host).getByText('Good match')).toBeTruthy();expect(within(host).getByText('Approved')).toBeTruthy();
   expect(host.querySelectorAll('.grade-meter .is-filled')).toHaveLength(6);
   expect(host.querySelector('[aria-label="Grade level 1 of 3"]')?.querySelectorAll('.is-filled')).toHaveLength(1);
   expect(host.querySelector('[aria-label="Grade level 2 of 3"]')?.querySelectorAll('.is-filled')).toHaveLength(2);
   expect(host.querySelector('[aria-label="Grade level 3 of 3"]')?.querySelectorAll('.is-filled')).toHaveLength(3);
   act(()=>root.unmount());host.remove();
 });
 it('provides empty, loading, selected-row, record table and safety primitives',()=>{
   const host=document.createElement('div');document.body.append(host);const root=createRoot(host);
   act(()=>root.render(<><EmptyState title="No jobs yet" reason="Choose a source to collect local results."/><SkeletonRows count={2}/><RecordTable label="Jobs"><RecordRow selected><RecordCell>Example role</RecordCell><RecordCell>Python, SQL</RecordCell></RecordRow></RecordTable><SafetyCallout>Manual review only. External submission is off.</SafetyCallout><Button variant="quiet">Quiet action</Button></>));
   expect(within(host).getByRole('heading',{name:'No jobs yet'})).toBeTruthy();expect(within(host).getByRole('status',{name:'Loading records'})).toBeTruthy();expect(host.querySelector('.record-row.is-selected')).toBeTruthy();expect(within(host).getByText(/Manual review only/)).toBeTruthy();
   const table=within(host).getByRole('table',{name:'Jobs'});expect(within(table).getAllByRole('row')).toHaveLength(1);expect(within(table).getAllByRole('cell')).toHaveLength(2);expect(within(table).getByRole('row').getAttribute('aria-selected')).toBe('true');expect(within(host).getByRole('button',{name:'Quiet action'}).className).toContain('ui-button-quiet');
   act(()=>root.unmount());host.remove();
 });

 it('restores the safe Capture a job action and keeps source navigation available',()=>{
   const host=document.createElement('div');document.body.append(host);const root=createRoot(host);const manage=vi.fn(),capture=vi.fn();
   act(()=>root.render(<EmptyState title="No matching jobs yet" reason="Clear filters or capture a role." action={<JobsEmptyActions onManageSources={manage} onCaptureJob={capture}/>} />));
   fireEvent.click(within(host).getByRole('button',{name:'Capture a job'}));fireEvent.click(within(host).getByRole('button',{name:'Manage sources'}));
   expect(capture).toHaveBeenCalledOnce();expect(manage).toHaveBeenCalledOnce();
   act(()=>root.render(<EmptyState title="Filtered jobs" reason="Adjust filters." action={<JobsEmptyActions showManageSources={false} onManageSources={manage} onCaptureJob={capture}/>} />));
   expect(within(host).getByRole('button',{name:'Capture a job'})).toBeTruthy();expect(within(host).queryByRole('button',{name:'Manage sources'})).toBeNull();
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
