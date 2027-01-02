import React from 'react';
import { AutomationGlobalSwitches } from './automation-global-switches';
import { Icon, type IconName } from './icons';
import { Dialog } from './ui/components';
import { useLocale } from './i18n/locale-context';

export type Tab = 'Dashboard'|'Jobs'|'Saved Searches'|'Companies'|'Applications'|'Review Queue'|'Documents'|'Automation'|'Sources'|'Analytics'|'Settings'|'Diagnostics'|'Pipeline'|'Profile'|'Career Stories'|'Contacts'|'Learning'|'AI Settings'|'Activity';

export const MAIN_TABS: Tab[] = [
  'Dashboard',
  'Jobs',
  'Saved Searches',
  'Companies',
  'Applications',
  'Review Queue',
  'Documents',
  'Automation',
  'Sources',
  'Analytics',
  'Settings',
  'Diagnostics',
];

export const WORKSPACE_TABS: Tab[] = [
  'Pipeline',
  'Profile',
  'Career Stories',
  'Contacts',
  'Learning',
  'AI Settings',
  'Activity',
];

// 'Settings' and 'AI Settings' are equivalent Settings destinations. Keep both
// route names and the AI Settings destination id (aliases/bookmarks), but render
// only the primary Settings destination in navigation chrome.
export const VISIBLE_WORKSPACE_TABS: Tab[] = WORKSPACE_TABS.filter(tab => tab !== 'AI Settings');

const NAVIGATION_SURFACES: Partial<Record<Tab, Tab>> = {
  'Saved Searches': 'Jobs',
  'Companies': 'Sources',
  'Settings': 'AI Settings',
};

const NAVIGATION_ANCHORS: Partial<Record<Tab, string>> = {
  'Dashboard': 'dashboard',
  'Saved Searches': 'saved-searches',
  'Companies': 'companies',
  'Documents': 'documents',
  'Automation': 'automation',
  'Sources': 'sources',
  'Analytics': 'analytics',
  'Diagnostics': 'diagnostics',
};

export function navigationSurface(tab: Tab): Tab {
  return NAVIGATION_SURFACES[tab] || tab;
}

export function navigationAnchor(tab: Tab): string | undefined {
  return NAVIGATION_ANCHORS[tab];
}

function visibleDestinationTab(tab: Tab): Tab {
  return tab === 'AI Settings' ? 'Settings' : tab;
}

function isCurrentDestination(tab: Tab, item: Tab): boolean {
  return item === 'Settings' ? tab === 'Settings' || tab === 'AI Settings' : tab === item;
}

function prefersReducedMotion(): boolean {
  return typeof window !== 'undefined'
    && typeof window.matchMedia === 'function'
    && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

export function focusMainContent(anchor?: string): void {
  if (typeof document === 'undefined') return;
  const main = document.getElementById('main-content');
  if (!(main instanceof HTMLElement)) return;
  if (!anchor && typeof main.scrollIntoView === 'function') {
    main.scrollIntoView({ behavior: prefersReducedMotion() ? 'auto' : 'smooth', block: 'start' });
  }
  main.focus({ preventScroll: true });
}

export function tabTitle(tab: Tab): string {
  if(tab==='Dashboard')return 'Your opportunities at a glance.';
  if(tab==='Jobs')return 'Find your next opportunity.';
  if(tab==='Saved Searches')return 'Manage reusable job searches.';
  if(tab==='Companies')return 'Explore company sources.';
  if(tab==='Applications')return 'Track application progress.';
  if(tab==='Review Queue')return 'Review application blockers.';
  if(tab==='Documents')return 'Review and manage your saved documents.';
  if(tab==='Automation')return 'See automation at a glance.';
  if(tab==='Sources')return 'Choose where to look.';
  if(tab==='Analytics')return 'Understand your activity and outcomes.';
  if(tab==='Settings')return 'Configure workspace settings.';
  if(tab==='Diagnostics')return 'Review recorded failures and recovery options.';
  if(tab==='Pipeline')return 'Move opportunities forward.';
  if(tab==='Profile')return 'Your experience, in your words.';
  if(tab==='Career Stories')return 'Build reusable career stories.';
  if(tab==='Contacts')return 'Manage your professional contacts.';
  if(tab==='Learning')return 'Understand your matches.';
  if(tab==='AI Settings')return 'Choose models by task.';
  return 'See what is happening.';
}

export type AutomationQueueDepth = {queued:number;running:number;total:number};
export type AutomationScreenProps = {
  profileId: string;
  busy?: boolean;
  schedulerReady: boolean | null;
  queueDepth: AutomationQueueDepth | null;
  pendingApplications: number | null;
  dailySubmissionCount: number | null;
  countScope: 'selected profile' | 'whole workspace';
  externalSubmissionEnabled: boolean | null;
  limits: {hourly:number;daily:number;company:number} | null;
  sourceSchedules: Array<{
    id:string; name:string; enabled:boolean; intervalSeconds:number | null; status:string;
  }>;
  savedSearchSchedules: Array<{
    id:string; name:string; enabled:boolean; intervalSeconds:number | null;
  }>;
  companySchedules: Array<{
    id:string; companyName:string; enabled:boolean; intervalSeconds:number | null;
    status:string; nextDue:string | null;
  }>;
  companySchedulesPagination?: {
    pageRowCount: number;
    totalCount: number | null;
    pageNumber: number;
    hasMore: boolean;
    loading: boolean;
    busy?: boolean;
    pageError?: string;
    canRetryPage?: boolean;
    retryPageLabel?: string;
    onPreviousPage?: () => void;
    onNextPage?: () => void;
    onRetryPage?: () => void;
  };
  onRefresh?: () => void;
};

function scheduleInterval(seconds:number | null):string {
  if(seconds===null||!Number.isSafeInteger(seconds)||seconds<=0)return 'Interval unavailable';
  if(seconds%86400===0)return `Every ${seconds/86400} day${seconds===86400?'':'s'}`;
  if(seconds%3600===0)return `Every ${seconds/3600} hour${seconds===3600?'':'s'}`;
  if(seconds%60===0)return `Every ${seconds/60} minute${seconds===60?'':'s'}`;
  return `Every ${seconds} seconds`;
}

function nextDueLabel(value:string | null):string {
  if(!value)return 'Next check not scheduled';
  const parsed=new Date(value);
  return Number.isNaN(parsed.getTime())?'Next check unavailable':`Next check ${parsed.toLocaleString()}`;
}

export function AutomationScreen({
  profileId, busy = false, schedulerReady, queueDepth, pendingApplications, dailySubmissionCount, countScope, externalSubmissionEnabled,
  limits, sourceSchedules, savedSearchSchedules, companySchedules, companySchedulesPagination, onRefresh,
}:AutomationScreenProps) {
  const { t } = useLocale();
  const copy = t.automation;
  const schedulerLabel=schedulerReady===null?copy.schedulerUnavailable:schedulerReady?copy.schedulerReady:copy.schedulerNotReady;
  const submissionLabel=externalSubmissionEnabled===false?copy.off:externalSubmissionEnabled===true?copy.enabled:copy.unavailable;
  const dailyCount=dailySubmissionCount===null?copy.unavailable:dailySubmissionCount;

  return <section id="automation" className="panel automation-screen" aria-label={copy.title}>
    <div className="toolbar">
      <div><h2>{copy.title}</h2><p className="muted">{copy.legacyDescription}</p></div>
      {onRefresh&&<button type="button" className="quiet" onClick={onRefresh}>{copy.refreshStatus}</button>}
    </div>
    <AutomationGlobalSwitches profileId={profileId} disabled={busy}/>
    <dl aria-label={copy.statusCountsAria}>
      <div><dt>{copy.globalState}</dt><dd>{schedulerLabel}</dd></div>
      <div><dt>{copy.externalSubmission}</dt><dd>{submissionLabel}</dd></div>
      <div><dt>{copy.queueDepth}</dt><dd>{queueDepth
        ? `${queueDepth.total} (${queueDepth.queued} queued, ${queueDepth.running} running)`
        : copy.unavailable}</dd></div>
      <div><dt>{copy.pendingApplications}</dt><dd>{pendingApplications===null?copy.unavailable:pendingApplications}</dd></div>
      <div><dt>{copy.dailySubmissionCount}</dt><dd>{dailyCount}</dd></div>
    </dl>
    <p className="muted">Queue depth, pending applications, and daily submission count cover the {countScope}.</p>
    <p className="muted">Daily count includes only real submissions with a confirmed receipt. Mock and user-reported applications are excluded; unavailable means the saved evidence could not establish an exact count.</p>

    <section aria-label="Source schedule">
      <h3>Source schedule</h3>
      {sourceSchedules.length===0?<p>No scheduled sources are available.</p>:<ul>
        {sourceSchedules.map(schedule=><li key={schedule.id}>
          <strong>{schedule.name}</strong> · {schedule.enabled?'Enabled':'Paused'} · {schedule.status} · {scheduleInterval(schedule.intervalSeconds)}
        </li>)}
      </ul>}
      <h4>Saved search cadence</h4>
      {savedSearchSchedules.length===0?<p>No saved search schedules are available.</p>:<ul>
        {savedSearchSchedules.map(schedule=><li key={schedule.id}>
          <strong>{schedule.name}</strong> · {schedule.enabled?'Enabled':'Paused'} · {scheduleInterval(schedule.intervalSeconds)}
        </li>)}
      </ul>}
    </section>

    <section aria-label="Company discovery schedule">
      <h3>Company discovery schedule</h3>
      {companySchedulesPagination&&<p className="muted" role="status">Showing schedules from Page {companySchedulesPagination.pageNumber} ({companySchedulesPagination.pageRowCount} of {typeof companySchedulesPagination.totalCount==='number'?companySchedulesPagination.totalCount:companySchedulesPagination.pageRowCount} total enrolled company sources).</p>}
      {companySchedules.length===0?<p>{companySchedulesPagination&&typeof companySchedulesPagination.totalCount==='number'&&(companySchedulesPagination.totalCount>companySchedulesPagination.pageRowCount||companySchedulesPagination.pageNumber>1||companySchedulesPagination.hasMore)
        ?`No company discovery schedules are configured on this page (${companySchedulesPagination.totalCount} total enrolled company sources).`
        :'No company discovery schedules are configured.'}</p>:<ul>
        {companySchedules.map(schedule=><li key={schedule.id}>
          <strong>{schedule.companyName}</strong> · {schedule.enabled?'Enabled':'Paused'} · {schedule.status} · {scheduleInterval(schedule.intervalSeconds)} · {nextDueLabel(schedule.nextDue)}
        </li>)}
      </ul>}
      {companySchedulesPagination&&(companySchedulesPagination.pageNumber>1||companySchedulesPagination.hasMore||companySchedulesPagination.loading||companySchedulesPagination.pageError||(typeof companySchedulesPagination.totalCount==='number'&&companySchedulesPagination.totalCount>companySchedulesPagination.pageRowCount))&&(
        <div className="toolbar" role="region" aria-label="Company schedule pagination">
          {companySchedulesPagination.pageError&&<div role="alert" className="alert"><strong>Could not load company sources page</strong><p>{companySchedulesPagination.pageError}</p></div>}
          {companySchedulesPagination.loading&&<p role="status" aria-live="polite">Loading company sources page…</p>}
          {companySchedulesPagination.pageNumber>1&&companySchedulesPagination.onPreviousPage&&<button type="button" disabled={Boolean(companySchedulesPagination.busy||companySchedulesPagination.loading)} onClick={companySchedulesPagination.onPreviousPage}>Previous</button>}
          <p role="status" aria-live="polite">Page {companySchedulesPagination.pageNumber} · showing {companySchedulesPagination.pageRowCount}{typeof companySchedulesPagination.totalCount==='number'?` of ${companySchedulesPagination.totalCount}`:''} sources</p>
          {companySchedulesPagination.canRetryPage&&companySchedulesPagination.onRetryPage&&<button type="button" disabled={Boolean(companySchedulesPagination.busy||companySchedulesPagination.loading)} onClick={companySchedulesPagination.onRetryPage}>{companySchedulesPagination.retryPageLabel||'Retry page'}</button>}
          {companySchedulesPagination.hasMore&&companySchedulesPagination.onNextPage&&<button type="button" disabled={Boolean(companySchedulesPagination.busy||companySchedulesPagination.loading)} onClick={companySchedulesPagination.onNextPage}>{companySchedulesPagination.loading?'Loading…':'Next'}</button>}
        </div>
      )}
    </section>

    <section aria-label={copy.limits}>
      <h3>{copy.limits}</h3>
      <dl>
        <div><dt>{copy.hourlyLimit}</dt><dd>{limits?.hourly??copy.unavailable}</dd></div>
        <div><dt>{copy.dailyLimit}</dt><dd>{limits?.daily??copy.unavailable}</dd></div>
        <div><dt>{copy.perCompanyLimit}</dt><dd>{limits?.company??copy.unavailable}</dd></div>
      </dl>
    </section>

    <section aria-label={copy.rules}>
      <h3>{copy.rules}</h3>
      <ul>
        <li>{copy.rule1}</li>
        <li>{copy.rule2}</li>
        <li>{copy.rule3}</li>
      </ul>
    </section>
  </section>;
}

export type FirstRunNavigationTarget = {
  tab: Tab;
  anchor: string;
};

const FIRST_RUN_NAVIGATION: Record<string, FirstRunNavigationTarget> = {
  'create-profile':{tab:'Profile',anchor:'create-profile'},
  'upload-resume':{tab:'Profile',anchor:'upload-resume'},
  'review-extracted-facts':{tab:'Profile',anchor:'review-extracted-facts'},
  'configure-desired-jobs':{tab:'Sources',anchor:'configure-desired-jobs'},
  'configure-location':{tab:'Profile',anchor:'configure-location'},
  'configure-application-preferences':{tab:'Profile',anchor:'configure-application-preferences'},
  'configure-ai':{tab:'AI Settings',anchor:''},
  'enable-sources':{tab:'Sources',anchor:'enable-sources'},
};

export function firstRunNavigationTarget(stepId: string): FirstRunNavigationTarget | undefined {
  return FIRST_RUN_NAVIGATION[stepId];
}

type MainNavigationProps = {
  tab: Tab;
  jobsCount: number;
  applicationsCount: number;
  reviewQueueCount: number;
  servicesStatus?: string;
  onNavigate: (tab: Tab, anchor?: string) => void;
};

export function MainNavigation({
  tab,
  jobsCount,
  applicationsCount,
  reviewQueueCount,
  servicesStatus='checking',
  onNavigate,
}: MainNavigationProps) {
  const { t } = useLocale();
  const nav = t.nav;
  const common = t.common;
  const workspaceTools = React.useRef<HTMLDetailsElement>(null);
  const [moreOpen,setMoreOpen]=React.useState(false);
  const moreButton=React.useRef<HTMLButtonElement>(null);
  const pendingFocus=React.useRef<{anchor:string|undefined}|null>(null);
  const [mobile,setMobile]=React.useState(()=>typeof window!=='undefined'&&window.innerWidth<=780);
  React.useEffect(()=>{const update=()=>setMobile(window.innerWidth<=780);window.addEventListener('resize',update);return()=>window.removeEventListener('resize',update);},[]);
  React.useEffect(() => {
    // Reopen for a newly selected destination, but leave manual collapse alone
    // on unrelated rerenders (including profile or count refreshes).
    if (WORKSPACE_TABS.includes(tab) && workspaceTools.current) workspaceTools.current.open = true;
  }, [tab]);
  React.useEffect(() => {
    const pending = pendingFocus.current;
    if (!pending || moreOpen) return;
    pendingFocus.current = null;
    focusMainContent(pending.anchor);
  }, [moreOpen, tab]);
  const icons:Record<Tab,IconName>={'Dashboard':'dashboard','Jobs':'jobs','Saved Searches':'saved','Companies':'companies','Applications':'applications','Review Queue':'review','Documents':'documents','Automation':'automation','Sources':'sources','Analytics':'analytics','Settings':'settings','Diagnostics':'diagnostics','Pipeline':'pipeline','Profile':'profile','Career Stories':'stories','Contacts':'contacts','Learning':'learning','AI Settings':'ai','Activity':'activity'};
  const countFor=(item:Tab)=>item==='Jobs'?jobsCount:item==='Applications'?applicationsCount:item==='Review Queue'?reviewQueueCount:0;
  const labelFor=(item:Tab)=>nav.tabs[item] ?? item;
  const renderTab = (item: Tab) => <button
    key={item}
    type="button"
    data-navigation-destination={navigationSurface(item)}
    data-navigation-anchor={navigationAnchor(item)}
    aria-current={isCurrentDestination(tab,item)?'page':undefined}
    aria-label={countFor(item)>0?`${labelFor(item)} ${countFor(item)}`:labelFor(item)}
    onClick={()=>{const anchor=navigationAnchor(item);onNavigate(item, anchor);focusMainContent(anchor);}}
  >
    <Icon name={icons[item]}/><span className="nav-label">{labelFor(item)}</span>
    {countFor(item)>0&&<span className="nav-badge count-badge" aria-hidden="true">{countFor(item)}</span>}
  </button>;

  const currentLabelTab=visibleDestinationTab(tab);
  const currentInMore=!['Dashboard','Jobs','Applications','Review Queue'].includes(currentLabelTab);
  const moreTabs:Tab[]=[...MAIN_TABS,...WORKSPACE_TABS].filter(item=>!['Dashboard','Jobs','Applications','Review Queue'].includes(item));
  const selectDestination=(item:Tab)=>{
    const anchor=navigationAnchor(item);
    pendingFocus.current={anchor};
    setMoreOpen(false);
    onNavigate(item,anchor);
  };
  const serviceLabel = servicesStatus==='ready'
    ? common.localServicesReady
    : servicesStatus==='degraded'
      ? common.localServicesDegraded
      : servicesStatus==='unavailable'
        ? common.localServicesUnavailable
        : common.localServicesChecking;
  return <>
  {!mobile&&<aside className="sidebar">
    <a className="brand" href="/">M<span>Jobs</span><small>{nav.brandSubtitle}</small></a>
    <div className="workspace-name"><span>{nav.localWorkspace}</span><Icon name="chevron" size={15}/></div>
    <h2 className="nav-group-label">{nav.dailyWork}</h2>
    <nav aria-label={nav.mainNavigation}>
      {MAIN_TABS.map(renderTab)}
    </nav>
    <details ref={workspaceTools} className="workspace-tools">
      <summary>{nav.workspaceTools}</summary><nav aria-label={nav.workspaceTools}>{VISIBLE_WORKSPACE_TABS.map(renderTab)}</nav>
    </details>
    <div className="side-note">
      <span className={`status ${servicesStatus==='ready'?'good':'warn'}`} role="status"><Icon name="service" size={14}/> {serviceLabel}</span>
      <p>{common.manualReviewOnly}<br/>{common.externalSubmissionOff}</p>
    </div>
  </aside>}
  {mobile&&<nav className="mobile-bottom-nav" aria-label={nav.dailyWork}>
    {(['Dashboard','Jobs','Applications','Review Queue'] as Tab[]).map(renderTab)}
    <button ref={moreButton} type="button" aria-label={currentInMore?`${nav.more} · ${labelFor(currentLabelTab)}`:nav.morePages} aria-expanded={moreOpen} aria-current={currentInMore?'page':undefined} onClick={()=>setMoreOpen(true)}><Icon name="more"/><span className="nav-label">{currentInMore?`${nav.more} · ${labelFor(currentLabelTab)}`:nav.more}</span></button>
  </nav>}
  {mobile&&<Dialog open={moreOpen} title={nav.morePages} onClose={()=>{setMoreOpen(false);moreButton.current?.focus();}}>
    <div className="more-sheet-list">{[[nav.dailyWork,['Dashboard','Jobs','Saved Searches','Companies','Applications','Review Queue'] as Tab[]],[nav.workspace,['Documents','Automation','Sources','Analytics','Settings','Diagnostics','Pipeline','Profile','Career Stories','Contacts','Learning','Activity'] as Tab[]]].map(([group,items])=><section key={group as string}><h3>{group as string}</h3>{(items as Tab[]).map(item=><button type="button" key={item} className="more-sheet-item" data-navigation-destination={navigationSurface(item)} data-navigation-anchor={navigationAnchor(item)} aria-current={isCurrentDestination(tab,item)?'page':undefined} onClick={()=>selectDestination(item)}><Icon name={icons[item]}/><span><strong>{labelFor(item)}</strong><small>{nav.descriptions[item]}</small></span>{isCurrentDestination(tab,item)&&<span className="current-marker">{nav.currentPage}</span>}</button>)}</section>)}</div>
  </Dialog>}
  </>;
}
