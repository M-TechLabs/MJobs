// @vitest-environment jsdom
import React from 'react';
import {act} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {createRoot} from 'react-dom/client';
import {fireEvent} from '@testing-library/dom';
import {describe, expect, it, vi} from 'vitest';
import {readThemePreference, resolveTheme, saveThemePreference, ResponsiveThemeControl, ThemeControl} from './theme';
import {JSDOM} from 'jsdom';

describe('workspace appearance', () => {
  it('follows the system until a valid explicit preference is saved', () => {
    for (const value of [null, '', 'invalid', '<script>', 'DARK']) {
      expect(readThemePreference({getItem: () => value})).toBe('system');
    }
    for (const value of ['light', 'dark', 'system'] as const) {
      expect(readThemePreference({getItem: () => value})).toBe(value);
    }
    expect(resolveTheme('system', true)).toBe('dark');
    expect(resolveTheme('system', false)).toBe('light');
    expect(resolveTheme('light', true)).toBe('light');
    expect(resolveTheme('dark', false)).toBe('dark');
  });

  it('handles denied reads and writes without breaking appearance controls', () => {
    expect(readThemePreference({getItem: () => {throw new Error('denied');}})).toBe('system');
    expect(saveThemePreference({setItem: () => {throw new Error('quota');}}, 'dark')).toBe(false);
    const saved: string[] = [];
    expect(saveThemePreference({setItem: (key, value) => saved.push(key, value)}, 'dark')).toBe(true);
    expect(saved).toEqual(['mjobs-theme', 'dark']);
  });

  it('renders a labeled native keyboard control without requiring browser globals', () => {
    const html = renderToStaticMarkup(<ThemeControl/>);
    expect(html).toContain('Appearance');
    expect(html).toContain('System');
    expect(html).toContain('Light');
    expect(html).toContain('Dark');
    expect(html).toContain('for="workspace-theme"');
    expect(html).toContain('<select id="workspace-theme"');
  });

  it('renders uniquely labeled desktop and mobile Appearance controls for their responsive viewports', () => {
    const document=new JSDOM(renderToStaticMarkup(<ResponsiveThemeControl servicesStatus="ready"/>)).window.document;
    const selects=document.querySelectorAll('select[id^="workspace-theme"]');
    expect(selects).toHaveLength(2);
    expect(document.querySelectorAll('label[for="workspace-theme"]')).toHaveLength(1);
    expect(document.querySelectorAll('label[for="workspace-theme-mobile"]')).toHaveLength(1);
    expect([...document.querySelectorAll('label')].map(label=>label.textContent)).toContain('Appearance');
    expect(document.querySelector('.desktop-appearance select#workspace-theme')).toBeTruthy();
    expect(document.querySelector('.mobile-utilities select#workspace-theme-mobile')).toBeTruthy();
    expect(document.querySelector('.mobile-service-state')?.textContent).toContain('Local services ready');
  });

  it('marks degraded local services as a warning with truthful status text', () => {
    const document=new JSDOM(renderToStaticMarkup(<ResponsiveThemeControl servicesStatus="degraded"/>)).window.document;
    const state=document.querySelector('.mobile-service-state');
    expect(state?.textContent).toBe('Local services degraded');
    expect(state?.classList.contains('warn')).toBe(true);
    expect(state?.classList.contains('good')).toBe(false);
  });

  it('opens and closes the mobile appearance disclosure with Escape and keeps its menu associated', () => {
    const originalMatchMedia=window.matchMedia;
    Object.defineProperty(window,'matchMedia',{configurable:true,writable:true,value:()=>({
      matches:false,media:'',addEventListener(){},removeEventListener(){},
    })});
    const host=document.createElement('div');document.body.append(host);
    const root=createRoot(host);
    act(()=>root.render(<ResponsiveThemeControl servicesStatus="ready"/>));
    const wrapper=host.querySelector('.mobile-utilities') as HTMLElement;
    const details=host.querySelector('.mobile-utilities-disclosure') as HTMLDetailsElement;
    const summary=host.querySelector('summary') as HTMLElement;
    const menu=host.querySelector('.mobile-utilities-menu') as HTMLElement;
    const select=host.querySelector('#workspace-theme-mobile') as HTMLSelectElement;
    expect(summary.getAttribute('aria-controls')).toBe(menu.id);
    expect(menu.contains(select)).toBe(true);
    expect(menu.textContent).toContain('Local services ready');
    expect(wrapper.getAttribute('data-open')).toBeNull();
    expect(details.open).toBe(false);

    summary.focus();
    act(()=>fireEvent.click(summary));
    expect(wrapper.getAttribute('data-open')).toBe('true');
    expect(details.open).toBe(true);
    expect(document.activeElement).toBe(summary);

    act(()=>fireEvent.keyDown(select,{key:'Escape'}));
    expect(wrapper.getAttribute('data-open')).toBeNull();
    expect(details.open).toBe(false);
    expect(document.activeElement).toBe(summary);

    act(()=>root.unmount());host.remove();
    Object.defineProperty(window,'matchMedia',{configurable:true,writable:true,value:originalMatchMedia});
  });

  it('closes the open mobile appearance menu when focus or a pointer leaves it', () => {
    const originalMatchMedia=window.matchMedia;
    Object.defineProperty(window,'matchMedia',{configurable:true,writable:true,value:()=>({
      matches:false,media:'',addEventListener(){},removeEventListener(){},
    })});
    const host=document.createElement('div');document.body.append(host);
    const outside=document.createElement('button');outside.textContent='Outside target';document.body.append(outside);
    const root=createRoot(host);
    act(()=>root.render(<ResponsiveThemeControl servicesStatus="ready"/>));
    const wrapper=host.querySelector('.mobile-utilities') as HTMLElement;
    const summary=host.querySelector('summary') as HTMLElement;
    const select=host.querySelector('#workspace-theme-mobile') as HTMLSelectElement;
    act(()=>fireEvent.click(summary));
    expect(wrapper.getAttribute('data-open')).toBe('true');
    select.focus();
    expect(wrapper.getAttribute('data-open')).toBe('true');
    act(()=>fireEvent.focusIn(outside));
    expect(wrapper.getAttribute('data-open')).toBeNull();

    act(()=>fireEvent.click(summary));
    expect(wrapper.getAttribute('data-open')).toBe('true');
    act(()=>fireEvent.pointerDown(outside));
    expect(wrapper.getAttribute('data-open')).toBeNull();

    act(()=>root.unmount());host.remove();outside.remove();
    Object.defineProperty(window,'matchMedia',{configurable:true,writable:true,value:originalMatchMedia});
  });

  it('scrolls a focused target clear of the sticky top bar after the mobile menu collapses', () => {
    const originalMatchMedia=window.matchMedia;
    const originalScrollBy=window.scrollBy;
    const originalInnerHeight=Object.getOwnPropertyDescriptor(window,'innerHeight');
    const scrollBy=vi.fn();
    Object.defineProperty(window,'matchMedia',{configurable:true,writable:true,value:()=>({
      matches:false,media:'',addEventListener(){},removeEventListener(){},
    })});
    Object.defineProperty(window,'scrollBy',{configurable:true,writable:true,value:scrollBy});
    Object.defineProperty(window,'innerHeight',{configurable:true,writable:true,value:720});
    const host=document.createElement('div');host.className='app-topbar';host.style.position='sticky';
    document.body.append(host);
    const target=document.createElement('button');target.textContent='Resume first-run setup';
    document.body.append(target);
    const topbarRect={top:0,bottom:282,left:0,right:390,width:390,height:282,x:0,y:0,toJSON(){}};
    const targetRect={top:146,bottom:190,left:16,right:226,width:210,height:44,x:16,y:146,toJSON(){}};
    host.getBoundingClientRect=()=>topbarRect as DOMRect;
    target.getBoundingClientRect=()=>targetRect as DOMRect;
    const root=createRoot(host);
    act(()=>root.render(<ResponsiveThemeControl servicesStatus="ready"/>));
    const wrapper=host.querySelector('.mobile-utilities') as HTMLElement;
    const summary=host.querySelector('summary') as HTMLElement;
    summary.focus();
    act(()=>fireEvent.click(summary));
    expect(wrapper.getAttribute('data-open')).toBe('true');
    act(()=>{target.focus();fireEvent.focusIn(target);});
    expect(wrapper.getAttribute('data-open')).toBeNull();
    expect(document.activeElement).toBe(target);
    expect(scrollBy).toHaveBeenCalledWith({top:-144,left:0,behavior:'auto'});

    act(()=>root.unmount());host.remove();target.remove();
    Object.defineProperty(window,'matchMedia',{configurable:true,writable:true,value:originalMatchMedia});
    Object.defineProperty(window,'scrollBy',{configurable:true,writable:true,value:originalScrollBy});
    if(originalInnerHeight)Object.defineProperty(window,'innerHeight',originalInnerHeight);
  });
});
