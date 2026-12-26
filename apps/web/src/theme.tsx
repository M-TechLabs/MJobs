import React, {useEffect, useRef, useState} from 'react';
import {flushSync} from 'react-dom';
import {Icon} from './icons';
import './shell.css';
import './short-height-focus';

export type ThemePreference = 'system' | 'light' | 'dark';
const THEME_KEY = 'mjobs-theme';

export function readThemePreference(storage: Pick<Storage, 'getItem'>): ThemePreference {
  try {
    const value = storage.getItem(THEME_KEY);
    return value === 'light' || value === 'dark' ? value : 'system';
  } catch {return 'system';}
}

export function saveThemePreference(storage: Pick<Storage, 'setItem'>, value: ThemePreference): boolean {
  try {storage.setItem(THEME_KEY, value); return true;} catch {return false;}
}

export function resolveTheme(preference: ThemePreference, systemDark: boolean): 'light' | 'dark' {
  return preference === 'system' ? (systemDark ? 'dark' : 'light') : preference;
}

function browserPreference(): ThemePreference {
  try {return readThemePreference(window.localStorage);} catch {return 'system';}
}

function applyTheme(preference: ThemePreference, systemDark: boolean) {
  const theme = resolveTheme(preference, systemDark);
  document.documentElement.dataset.theme = theme;
  document.documentElement.style.colorScheme = theme;
}

function revealFocusedTarget(target: Element) {
  if(typeof window==='undefined'||!target.isConnected||document.activeElement!==target)return;
  if(target.closest('.app-topbar, .mobile-bottom-nav'))return;
  const topbar=document.querySelector<HTMLElement>('.app-topbar');
  const nav=document.querySelector<HTMLElement>('.mobile-bottom-nav');
  const topbarStyle=topbar?getComputedStyle(topbar):null;
  const navVisible=Boolean(nav&&getComputedStyle(nav).display!=='none');
  const topInset=topbar&&topbarStyle&&(topbarStyle.position==='sticky'||topbarStyle.position==='fixed')
    ? Math.max(0,topbar.getBoundingClientRect().bottom):0;
  const bottomInset=nav&&navVisible?Math.max(0,window.innerHeight-nav.getBoundingClientRect().top):0;
  const rect=target.getBoundingClientRect();
  const margin=8;
  const topLimit=topInset+margin;
  const bottomLimit=window.innerHeight-bottomInset-margin;
  let delta=0;
  if(rect.top<topLimit)delta=rect.top-topLimit;
  else if(rect.bottom>bottomLimit)delta=rect.bottom-bottomLimit;
  if(Math.abs(delta)>=1)window.scrollBy({top:delta,left:0,behavior:'auto'});
}

/** Apply the saved appearance before React renders the workspace. */
export function initializeTheme() {
  applyTheme(browserPreference(), window.matchMedia('(prefers-color-scheme: dark)').matches);
}

export function ThemeControl({id='workspace-theme'}:{id?:string}={}) {
  const [preference, setPreference] = useState<ThemePreference>(browserPreference);
  const [saved, setSaved] = useState(true);
  useEffect(() => {
    const media = window.matchMedia('(prefers-color-scheme: dark)');
    const update = () => applyTheme(preference, media.matches);
    const synchronize = (event: StorageEvent) => {
      if (event.key === THEME_KEY || event.key === null) {
        setPreference(browserPreference());
        setSaved(true);
      }
    };
    update();
    media.addEventListener('change', update);
    window.addEventListener('storage', synchronize);
    return () => {
      media.removeEventListener('change', update);
      window.removeEventListener('storage', synchronize);
    };
  }, [preference]);
  return <div className="theme-control">
    <label htmlFor={id}>Appearance</label>
    <select id={id} value={preference} onChange={event => {
      const next = event.target.value as ThemePreference;
      setPreference(next);
      try {setSaved(saveThemePreference(window.localStorage, next));} catch {setSaved(false);}
    }}>
      <option value="system">System</option>
      <option value="light">Light</option>
      <option value="dark">Dark</option>
    </select>
    {!saved && <small role="status">Appearance applies for this visit. Browser storage is unavailable.</small>}
  </div>;
}

export function ResponsiveThemeControl({servicesStatus='checking'}:{servicesStatus?:string}) {
  const ready=servicesStatus==='ready';
  const serviceLabel=ready?'Local services ready':servicesStatus==='degraded'?'Local services degraded':servicesStatus==='unavailable'?'Local services unavailable':'Local services checking';
  const [open,setOpen]=useState(false);
  const utilitiesRef=useRef<HTMLDivElement>(null);
  const summaryRef=useRef<HTMLElement>(null);
  useEffect(()=>{
    if(!open)return;
    const closeOutside=(event:Event)=>{
      const node=utilitiesRef.current;
      if(!node||!(event.target instanceof Node)||node.contains(event.target))return;
      if(event.type==='focusin'&&event.target instanceof Element){
        flushSync(()=>setOpen(false));
        revealFocusedTarget(event.target);
      }else{
        setOpen(false);
      }
    };
    document.addEventListener('pointerdown',closeOutside);
    document.addEventListener('focusin',closeOutside);
    return ()=>{
      document.removeEventListener('pointerdown',closeOutside);
      document.removeEventListener('focusin',closeOutside);
    };
  },[open]);
  return <>
    <div className="desktop-appearance"><ThemeControl/></div>
    <div ref={utilitiesRef} className="mobile-utilities" data-open={open?'true':undefined}
      onKeyDown={event=>{
        if(event.key==='Escape'&&open){
          event.preventDefault();
          event.stopPropagation();
          setOpen(false);
          summaryRef.current?.focus();
        }
      }}>
      <details className="mobile-utilities-disclosure" open={open}>
        <summary ref={summaryRef} aria-label="Appearance and service status" aria-controls="workspace-theme-mobile-menu"
          onClick={event=>{event.preventDefault();setOpen(current=>!current);}}><Icon name="more"/></summary>
      </details>
      <div id="workspace-theme-mobile-menu" className="mobile-utilities-menu">
        <ThemeControl id="workspace-theme-mobile"/>
        <span className={`status mobile-service-state ${ready?'good':'warn'}`} role="status">{serviceLabel}</span>
      </div>
    </div>
  </>;
}
