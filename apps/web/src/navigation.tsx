import React from 'react';
import { AutomationGlobalSwitches } from './automation-global-switches';
import { Icon, type IconName } from './icons';
import { Dialog } from './ui/components';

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
  const schedulerLabel=schedulerReady===null?'Scheduler state unavailable':schedulerReady?'Scheduler ready':'Scheduler not ready';
  const submissionLabel=externalSubmissionEnabled===false?'OFF':externalSubmissionEnabled===true?'Enabled':'Unavailable';
  const dailyCount=dailySubmissionCount===null?'Unavailable':dailySubmissionCount;

  return <section id="automation" className="panel automation-screen" aria-label="Automation overview">
    <div className="toolbar">
      <div><h2>Automation overview</h2><p className="muted">Read-only status for schedules, queued work, and submission controls.</p></div>
      {onRefresh&&<button type="button" className="quiet" onClick={onRefresh}>Refresh automation status</button>}
    </div>
    <AutomationGlobalSwitches profileId={profileId} disabled={busy}/>
    <dl aria-label="Automation status and counts">
      <div><dt>Global automation state</dt><dd>{schedulerLabel}</dd></div>
      <div><dt>External application submission</dt><dd>{submissionLabel}</dd></div>
      <div><dt>Durable queue depth</dt><dd>{queueDepth
        ? `${queueDepth.total} (${queueDepth.queued} queued, ${queueDepth.running} running)`
        : 'Unavailable'}</dd></div>
      <div><dt>Pending applications</dt><dd>{pendingApplications===null?'Unavailable':pendingApplications}</dd></div>
      <div><dt>Daily submission count (rolling 24 hours, UTC)</dt><dd>{dailyCount}</dd></div>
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

    <section aria-label="Automation limits">
      <h3>Limits</h3>
      <dl>
        <div><dt>Hourly limit</dt><dd>{limits?.hourly??'Unavailable'}</dd></div>
        <div><dt>Daily limit</dt><dd>{limits?.daily??'Unavailable'}</dd></div>
        <div><dt>Per-company limit</dt><dd>{limits?.company??'Unavailable'}</dd></div>
      </dl>
    </section>

    <section aria-label="Automation rules">
      <h3>Automation rules</h3>
      <ul>
        <li>Scheduled discovery queues bounded local work and does not submit applications.</li>
        <li>Company discovery runs only for enabled, supported sources with current authorization.</li>
        <li>External submission is disabled; schedules cannot bypass user review or approved profile facts.</li>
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
  const workspaceTools = React.useRef<HTMLDetailsElement>(null);
  const [moreOpen,setMoreOpen]=React.useState(false);
  const moreButton=React.useRef<HTMLButtonElement>(null);
  const [mobile,setMobile]=React.useState(()=>typeof window!=='undefined'&&window.innerWidth<=780);
  React.useEffect(()=>{const update=()=>setMobile(window.innerWidth<=780);window.addEventListener('resize',update);return()=>window.removeEventListener('resize',update);},[]);
  React.useEffect(() => {
    // Reopen for a newly selected destination, but leave manual collapse alone
    // on unrelated rerenders (including profile or count refreshes).
    if (WORKSPACE_TABS.includes(tab) && workspaceTools.current) workspaceTools.current.open = true;
  }, [tab]);
  const icons:Record<Tab,IconName>={'Dashboard':'dashboard','Jobs':'jobs','Saved Searches':'saved','Companies':'companies','Applications':'applications','Review Queue':'review','Documents':'documents','Automation':'automation','Sources':'sources','Analytics':'analytics','Settings':'settings','Diagnostics':'diagnostics','Pipeline':'pipeline','Profile':'profile','Career Stories':'stories','Contacts':'contacts','Learning':'learning','AI Settings':'ai','Activity':'activity'};
  const descriptions:Record<Tab,string>={'Dashboard':'Daily overview','Jobs':'Browse and save roles','Saved Searches':'Opens Jobs saved-search view','Companies':'Company sources','Applications':'Track applications','Review Queue':'Items needing review','Documents':'Resume and work files','Automation':'Schedules and controls','Sources':'Discovery sources','Analytics':'Activity and outcomes','Settings':'Workspace preferences','Diagnostics':'Failures and recovery','Pipeline':'Opportunity stages','Profile':'Career facts and preferences','Career Stories':'Reusable experience stories','Contacts':'Professional network','Learning':'Skill and match insights','AI Settings':'Models and task controls','Activity':'Recent workspace events'};
  const countFor=(item:Tab)=>item==='Jobs'?jobsCount:item==='Applications'?applicationsCount:item==='Review Queue'?reviewQueueCount:0;
  const renderTab = (item: Tab) => <button
    key={item}
    type="button"
    data-navigation-destination={navigationSurface(item)}
    data-navigation-anchor={navigationAnchor(item)}
    aria-current={tab===item?'page':undefined}
    aria-label={countFor(item)>0?`${item} ${countFor(item)}`:item}
    onClick={()=>onNavigate(item, navigationAnchor(item))}
  >
    <Icon name={icons[item]}/><span className="nav-label">{item}</span>
    {countFor(item)>0&&<span className="nav-badge count-badge" aria-hidden="true">{countFor(item)}</span>}
  </button>;

  const currentInMore=!['Dashboard','Jobs','Applications','Review Queue'].includes(tab);
  const moreTabs:Tab[]=[...MAIN_TABS,...WORKSPACE_TABS].filter(item=>!['Dashboard','Jobs','Applications','Review Queue'].includes(item));
  const selectDestination=(item:Tab)=>{setMoreOpen(false);onNavigate(item,navigationAnchor(item));};
  return <>
  {!mobile&&<aside className="sidebar">
    <a className="brand" href="/">M<span>Jobs</span><small>CAREER LEDGER</small></a>
    <div className="workspace-name"><span>Local workspace</span><Icon name="chevron" size={15}/></div>
    <h2 className="nav-group-label">Daily work</h2>
    <nav aria-label="Main navigation">
      {MAIN_TABS.map(renderTab)}
    </nav>
    <details ref={workspaceTools} className="workspace-tools">
      <summary>Workspace tools</summary><nav aria-label="Workspace tools">{WORKSPACE_TABS.map(renderTab)}</nav>
    </details>
    <div className="side-note">
      <span className={`status ${servicesStatus==='ready'?'good':'warn'}`} role="status"><Icon name="service" size={14}/> {servicesStatus==='ready'?'Local services ready':servicesStatus==='degraded'?'Local services degraded':servicesStatus==='unavailable'?'Local services unavailable':'Local services checking'}</span>
      <p>Manual review only<br/>External submission OFF</p>
    </div>
  </aside>}
  {mobile&&<nav className="mobile-bottom-nav" aria-label="Daily work">
    {(['Dashboard','Jobs','Applications','Review Queue'] as Tab[]).map(renderTab)}
    <button ref={moreButton} type="button" aria-label={currentInMore?`More · ${tab}`:'More pages'} aria-expanded={moreOpen} aria-current={currentInMore?'page':undefined} onClick={()=>setMoreOpen(true)}><Icon name="more"/><span className="nav-label">{currentInMore?`More · ${tab}`:'More'}</span></button>
  </nav>}
  {mobile&&<Dialog open={moreOpen} title="More pages" onClose={()=>{setMoreOpen(false);moreButton.current?.focus();}}>
    <div className="more-sheet-list">{[['Daily work',['Dashboard','Jobs','Saved Searches','Companies','Applications','Review Queue'] as Tab[]],['Workspace',['Documents','Automation','Sources','Analytics','Settings','Diagnostics','Pipeline','Profile','Career Stories','Contacts','Learning','AI Settings','Activity'] as Tab[]]].map(([group,items])=><section key={group as string}><h3>{group as string}</h3>{(items as Tab[]).map(item=><button type="button" key={item} className="more-sheet-item" data-navigation-destination={navigationSurface(item)} data-navigation-anchor={navigationAnchor(item)} aria-current={tab===item?'page':undefined} onClick={()=>selectDestination(item)}><Icon name={icons[item]}/><span><strong>{item}</strong><small>{descriptions[item]}</small></span>{tab===item&&<span className="current-marker">Current page</span>}</button>)}</section>)}</div>
  </Dialog>}
  </>;
}
