// @vitest-environment jsdom
import React, {act} from 'react';
import {createRoot} from 'react-dom/client';
import {fireEvent, within} from '@testing-library/dom';
import {afterEach,describe,expect,it,vi} from 'vitest';
import {Button,Dialog,EmptyState,ErrorState,EvidenceBlock,Field,JobsEmptyActions,LedgerSection,PageHeader,RecordCell,RecordHeader,RecordRow,RecordTable,SafetyCallout,SkeletonRows,SplitView,StatusChip} from './components';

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
   const table=within(host).getByRole('table',{name:'Jobs'});expect(within(table).getAllByRole('row')).toHaveLength(1);expect(within(table).getAllByRole('cell')).toHaveLength(2);expect(within(table).getByRole('row').getAttribute('aria-selected')).toBeNull();expect(within(table).getByRole('row').getAttribute('aria-current')).toBe('true');expect(within(host).getByRole('button',{name:'Quiet action'}).className).toContain('ui-button-quiet');
   act(()=>root.unmount());host.remove();
 });

 it('restores the safe Capture a job action, supports optional Clear filters, and keeps source navigation available',()=>{
   const host=document.createElement('div');document.body.append(host);const root=createRoot(host);const manage=vi.fn(),capture=vi.fn(),clear=vi.fn();
   act(()=>root.render(<EmptyState ariaLabel="Empty jobs for Saved" title="No matching jobs yet" reason="Clear filters or capture a role." action={<JobsEmptyActions onManageSources={manage} onCaptureJob={capture} onClearFilters={clear}/>} />));
   expect(within(host).getByRole('region',{name:'Empty jobs for Saved'})).toBeTruthy();
   fireEvent.click(within(host).getByRole('button',{name:'Clear filters'}));fireEvent.click(within(host).getByRole('button',{name:'Capture a job'}));fireEvent.click(within(host).getByRole('button',{name:'Manage sources'}));
   expect(clear).toHaveBeenCalledOnce();expect(capture).toHaveBeenCalledOnce();expect(manage).toHaveBeenCalledOnce();
   act(()=>root.render(<EmptyState title="Filtered jobs" reason="Adjust filters." action={<JobsEmptyActions showManageSources={false} onManageSources={manage} onCaptureJob={capture}/>} />));
   expect(within(host).queryByRole('button',{name:'Clear filters'})).toBeNull();expect(within(host).getByRole('button',{name:'Capture a job'})).toBeTruthy();expect(within(host).queryByRole('button',{name:'Manage sources'})).toBeNull();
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

 it('wires field labels, hints and errors to the control without replacing its own description',()=>{
   const host=document.createElement('div');document.body.append(host);const root=createRoot(host);
   act(()=>root.render(<><p id="external-note">Saved locally.</p><Field id="search-name" label="Search name" hint="Shown in the Jobs saved-search view." error="Enter a name to save this search."><input aria-describedby="external-note"/></Field><Field id="search-place" label="Location"><input/></Field></>));
   const invalid=within(host).getByLabelText('Search name');
   expect(invalid.getAttribute('aria-invalid')).toBe('true');
   expect(invalid.getAttribute('aria-describedby')).toBe('external-note search-name-hint search-name-error');
   expect(host.querySelector('#search-name-error')?.textContent).toBe('Enter a name to save this search.');
   const valid=within(host).getByLabelText('Location');
   expect(valid.hasAttribute('aria-invalid')).toBe(false);expect(valid.hasAttribute('aria-describedby')).toBe(false);
   act(()=>root.unmount());host.remove();
 });
 it('announces errors with the problem, the recovery and a retry action',()=>{
   const host=document.createElement('div');document.body.append(host);const root=createRoot(host);const retry=vi.fn();
   act(()=>root.render(<ErrorState title="Could not load jobs" problem="The local API did not respond." recovery="Check Local services, then try again." action={<Button onClick={retry}>Try again</Button>}/>));
   const alert=within(host).getByRole('alert');
   expect(within(alert).getByRole('heading',{name:'Could not load jobs'})).toBeTruthy();
   expect(within(alert).getByText('Check Local services, then try again.')).toBeTruthy();
   fireEvent.click(within(alert).getByRole('button',{name:'Try again'}));expect(retry).toHaveBeenCalledOnce();
   act(()=>root.unmount());host.remove();
 });
 it('names ruled sections, record column headers and the list/detail regions',()=>{
   const host=document.createElement('div');document.body.append(host);const root=createRoot(host);
   act(()=>root.render(<LedgerSection title="Recent source activity" description="Newest first." action={<Button size="small">Refresh</Button>}><SplitView detailLabel="Job detail" list={<RecordTable label="Jobs"><RecordHeader columns={['Role','Grade','Pay','Source']}/><RecordRow tabIndex={0}><RecordCell>Example role</RecordCell><RecordCell>Good</RecordCell><RecordCell>Unavailable</RecordCell><RecordCell>Fixture board</RecordCell></RecordRow></RecordTable>} detail={<p>Example detail</p>}/></LedgerSection>));
   expect(within(host).getByRole('region',{name:'Recent source activity'})).toBeTruthy();
   const table=within(host).getByRole('table',{name:'Jobs'});
   expect(within(table).getAllByRole('columnheader').map(cell=>cell.textContent)).toEqual(['Role','Grade','Pay','Source']);
   expect(within(table).getAllByRole('row')).toHaveLength(2);
   const detail=within(host).getByRole('region',{name:'Job detail'});expect(detail.getAttribute('tabindex')).toBe('-1');
   act(()=>root.unmount());host.remove();
 });
 it('supports heading level 1 (default) and 2 on PageHeader for semantic outlines',()=>{
   const host=document.createElement('div');document.body.append(host);const root=createRoot(host);
   act(()=>root.render(<><PageHeader title="Top page" description="Primary heading."/><PageHeader headingLevel={2} title="Dashboard overview" description="Secondary heading."/></>));
   expect(within(host).getByRole('heading',{level:1,name:'Top page'})).toBeTruthy();
   expect(within(host).getByRole('heading',{level:2,name:'Dashboard overview'})).toBeTruthy();
   act(()=>root.unmount());host.remove();
 });
});
