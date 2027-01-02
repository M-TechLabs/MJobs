// @vitest-environment jsdom
import React,{act} from 'react';
import {createRoot} from 'react-dom/client';
import {fireEvent,within} from '@testing-library/dom';
import {expect,it,vi} from 'vitest';
import {MainNavigation,MAIN_TABS,VISIBLE_WORKSPACE_TABS,navigationAnchor,type Tab} from './navigation';

const allTabs=[...MAIN_TABS,...VISIBLE_WORKSPACE_TABS];
it('keeps all 18 visible destinations reachable from the desktop rail and mobile More sheet',()=>{
 const previousWidth=window.innerWidth;Object.defineProperty(window,'innerWidth',{configurable:true,value:1024});
 const host=document.createElement('div');document.body.append(host);const root=createRoot(host);const navigate=vi.fn();
 act(()=>root.render(<MainNavigation tab="Sources" jobsCount={6} applicationsCount={4} reviewQueueCount={2} onNavigate={navigate}/>));
 const desktop=host.querySelector('.sidebar') as HTMLElement;
 act(()=>fireEvent.click(desktop.querySelector('.workspace-tools summary')!));
 expect(within(desktop).getAllByRole('button')).toHaveLength(18);
 for(const tab of allTabs)expect(within(desktop).getByRole('button',{name:new RegExp(`^${tab}(?: \\d+)?$`)})).toBeTruthy();
 expect(within(desktop).queryByRole('button',{name:/^AI Settings/})).toBeNull();
 Object.defineProperty(window,'innerWidth',{configurable:true,value:390});act(()=>window.dispatchEvent(new Event('resize')));
 const bottom=host.querySelector('.mobile-bottom-nav') as HTMLElement;
 for(const label of ['Dashboard','Jobs','Applications','Review queue'])expect(within(bottom).getByRole('button',{name:new RegExp(label,'i')})).toBeTruthy();
 const more=within(bottom).getByRole('button',{name:'More · Sources'});expect(more.getAttribute('aria-current')).toBe('page');act(()=>fireEvent.click(more));
 const dialog=within(host).getByRole('dialog',{name:'More pages'}) as HTMLElement;
 for(const tab of allTabs)expect([...dialog.querySelectorAll<HTMLButtonElement>('.more-sheet-item')].find(button=>button.querySelector('strong')?.textContent===tab)).toBeTruthy();
 expect([...dialog.querySelectorAll<HTMLButtonElement>('.more-sheet-item strong')].filter(strong=>strong.textContent==='Settings')).toHaveLength(1);
 expect([...dialog.querySelectorAll<HTMLButtonElement>('.more-sheet-item strong')].some(strong=>strong.textContent==='AI Settings')).toBe(false);
 expect(within(dialog).getByText('Current page')).toBeTruthy();
 const destinations=[...dialog.querySelectorAll<HTMLButtonElement>('[data-navigation-destination]')];expect(destinations).toHaveLength(18);
 for(const tab of allTabs){const button=[...dialog.querySelectorAll<HTMLButtonElement>('.more-sheet-item')].find(item=>item.querySelector('strong')?.textContent===tab)!;act(()=>fireEvent.click(button));expect(navigate).toHaveBeenLastCalledWith(tab as Tab,navigationAnchor(tab as Tab));act(()=>fireEvent.click(more));}
 act(()=>root.unmount());host.remove();Object.defineProperty(window,'innerWidth',{configurable:true,value:previousWidth});
});

it('positions badges separately and marks the active bottom destination',()=>{
 const previousWidth=window.innerWidth;Object.defineProperty(window,'innerWidth',{configurable:true,value:390});
 const host=document.createElement('div');document.body.append(host);const root=createRoot(host);
 act(()=>root.render(<MainNavigation tab="Jobs" jobsCount={6} applicationsCount={4} reviewQueueCount={2} onNavigate={()=>{}}/>));
 const bottom=host.querySelector('.mobile-bottom-nav') as HTMLElement;
 expect(within(bottom).getByRole('button',{name:/^Jobs/}).getAttribute('aria-current')).toBe('page');
 expect(within(bottom).getByRole('button',{name:/^Applications/}).getAttribute('aria-current')).toBeNull();
 expect(bottom.querySelectorAll('.nav-badge')).toHaveLength(3);
 expect(bottom.querySelector('.nav-badge')?.textContent).toBe('6');
 act(()=>root.unmount());host.remove();Object.defineProperty(window,'innerWidth',{configurable:true,value:previousWidth});
});

it('traps More sheet focus, closes on Escape, and returns focus to the active More trigger',()=>{
 const previousWidth=window.innerWidth;Object.defineProperty(window,'innerWidth',{configurable:true,value:390});
 const host=document.createElement('div');document.body.append(host);const root=createRoot(host);
 act(()=>root.render(<MainNavigation tab="Sources" jobsCount={0} applicationsCount={0} reviewQueueCount={0} onNavigate={()=>{}}/>));
 const trigger=host.querySelector('.mobile-bottom-nav button[aria-label="More · Sources"]') as HTMLButtonElement;trigger.focus();act(()=>fireEvent.click(trigger));
 const dialog=within(host).getByRole('dialog',{name:'More pages'}) as HTMLElement;const close=within(dialog).getByRole('button',{name:'Close'});const last=[...dialog.querySelectorAll<HTMLButtonElement>('.more-sheet-item')].at(-1)!;
 expect(dialog.querySelector('.current-marker')?.textContent).toBe('Current page');expect(document.activeElement).toBe(close);
 last.focus();act(()=>fireEvent.keyDown(dialog,{key:'Tab'}));expect(document.activeElement).toBe(close);
 act(()=>fireEvent.keyDown(dialog,{key:'Escape'}));expect(host.querySelector('dialog')?.hasAttribute('open')).toBe(false);expect(document.activeElement).toBe(trigger);
 act(()=>root.unmount());host.remove();Object.defineProperty(window,'innerWidth',{configurable:true,value:previousWidth});
});
