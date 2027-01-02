import React, { useId, useRef, useState } from 'react';
import { Icon } from './icons';

export type FirstRunWizardStep = {
  id: string;
  label: string;
  description: string;
  complete: boolean;
  action: 'navigate' | 'acknowledge' | 'search';
  actionLabel: string;
  skipLabel?: string;
};

export type FirstRunWizardProps = {
  /** Start collapsed as a compact summary on task-first screens such as Jobs. */
  compact?: boolean;
  route?: string;
  dashboard?: boolean;
  profileId: string;
  steps: FirstRunWizardStep[];
  sources: Array<{ id: string; name: string; provider: string }>;
  searches: Array<{ id: string; name: string }>;
  selectedSourceId: string;
  selectedSearchId: string;
  canRunSearch: boolean;
  busy: boolean;
  onNavigate: (stepId: string) => void;
  onAcknowledge: (stepId: string) => void;
  onSelectSource: (sourceId: string) => void;
  onSelectSearch: (searchId: string) => void;
  onRunSearch: () => void;
};

export function FirstRunWizard({
  compact = false,
  route,
  dashboard = false,
  profileId,
  steps,
  sources,
  searches,
  selectedSourceId,
  selectedSearchId,
  canRunSearch,
  busy,
  onNavigate,
  onAcknowledge,
  onSelectSource,
  onSelectSearch,
  onRunSearch,
}: FirstRunWizardProps) {
  const storageKey = `mjobs-first-run-wizard-hidden:${profileId || 'new-profile'}`;
  const [hidden, setHidden] = useState(() => localStorage.getItem(storageKey) === '1');
  // Navigation reuses this profile-keyed wizard. Only deferral is shared across tabs.
  const [expansion, setExpansion] = useState<Record<string, boolean>>({});
  const scope = dashboard ? 'dashboard' : `${compact ? 'task' : 'guided'}:${route ?? ''}`;
  const expanded = expansion[scope] ?? (!dashboard && !compact);
  function setExpanded(value: boolean) {
    setExpansion(current => ({ ...current, [scope]: value }));
  }
  const setupContentId = useId();
  const listRef = useRef<HTMLOListElement>(null);
  const summaryContinueRef = useRef<HTMLButtonElement>(null);
  const resumeRef = useRef<HTMLButtonElement>(null);
  const completed = steps.filter(step => step.complete).length;
  const nextStep = steps.find(step => !step.complete);

  function openSetup() {
    setExpanded(true);
    const focus = () => {
      const next = listRef.current?.querySelector<HTMLElement>('[data-step-incomplete="true"]');
      const target = next ?? summaryContinueRef.current ?? listRef.current?.querySelector('strong');
      target?.focus();
      if (!dashboard && target) {
        const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ||
          document.documentElement.matches('[data-motion="reduced"], [data-reduced-motion="true"]');
        target.scrollIntoView?.({ behavior: reduced ? 'instant' : 'smooth', block: 'nearest' });
      }
    };
    if (typeof requestAnimationFrame === 'function') requestAnimationFrame(focus);
    else focus();
  }
  function hideSetup() {
    localStorage.setItem(storageKey,'1');
    setExpansion({});
    setHidden(true);
    if(typeof requestAnimationFrame==='function')requestAnimationFrame(()=>resumeRef.current?.focus());
  }
  function collapseSetup() {
    setExpanded(false);
    if(typeof requestAnimationFrame==='function')requestAnimationFrame(()=>summaryContinueRef.current?.focus());
  }

  if (hidden) return <button ref={resumeRef} type="button" className="quiet" onClick={() => {
    localStorage.removeItem(storageKey);
    setHidden(false);
    openSetup();
  }}>Resume first-run setup ({completed}/{steps.length})</button>;

  return <section className={`setup-strip${expanded?' is-expanded':''}`} aria-label="First-run setup">
    {dashboard && <button type="button" ref={summaryContinueRef} className="dashboard-setup-toggle"
      aria-expanded={expanded} aria-controls={expanded ? setupContentId : undefined} onClick={expanded ? collapseSetup : openSetup}>
      <strong>Setup {completed}/{steps.length}</strong>
      <span className="setup-progress" aria-hidden="true">
        <span style={{ width: `${steps.length ? completed / steps.length * 100 : 0}%` }}/>
      </span>
      <span>{nextStep ? `Next: ${nextStep.label}` : 'Setup complete'}</span>
      <Icon name="chevron"/>
    </button>}
    {!dashboard&&!expanded&&<div className="setup-summary"><div className="setup-summary-copy"><span className="setup-kicker">Setup</span><strong aria-label={`${completed} of ${steps.length} steps complete`}>{completed}/{steps.length}</strong><div><p>Next: {nextStep?.label||'Setup complete'}</p><div className="setup-progress" role="progressbar" aria-label="First-run setup progress" aria-valuemin={0} aria-valuemax={steps.length} aria-valuenow={completed}><span style={{width:`${steps.length?completed/steps.length*100:0}%`}}/></div></div></div><div className="setup-actions"><button ref={summaryContinueRef} type="button" className="primary" onClick={openSetup}>Continue setup</button><button type="button" className="quiet" onClick={hideSetup}>Set up later</button></div></div>}
    {expanded&&<>
    <div className="toolbar">
      <div>
        <h2>First-run setup</h2>
        <p>{completed} of {steps.length} steps complete. Progress follows saved product data and setup choices saved in this browser for this profile.</p>
      </div>
      <button type="button" className="quiet" onClick={hideSetup}>Set up later</button>
    </div>
    <p className="safety"><Icon name="shield"/><span><strong>Manual review only.</strong> External submission stays off. MJobs will not submit applications for you.</span></p>
    <ol ref={listRef} id={dashboard ? setupContentId : undefined} aria-label="First-run steps">
      {/* The ordered list conveys step order to assistive tech; keep the printed number visual-only. */}
      {steps.map((step,index) => <li key={step.id}>
        <div>
          <strong tabIndex={-1} data-step-incomplete={!step.complete?'true':undefined}><span aria-hidden="true">{index + 1}. </span>{step.label}</strong>
          <p>{step.description}</p>
          <span className={'status ' + (step.complete ? 'good' : 'warn')}>
            {step.complete ? 'Complete' : 'Needs attention'}
          </span>
        </div>
        <div>
          {step.action === 'navigate' && <button type="button" disabled={busy} onClick={() => onNavigate(step.id)}>{step.actionLabel}</button>}
          {step.action === 'acknowledge' && !step.complete && <button type="button" disabled={busy} onClick={() => onAcknowledge(step.id)}>{step.actionLabel}</button>}
          {step.skipLabel && !step.complete && <button type="button" className="quiet" disabled={busy} onClick={() => onAcknowledge(step.id)}>{step.skipLabel}</button>}
          {step.action === 'search' && <>
            <label htmlFor="first-run-search-profile">First-run saved search profile</label>
            <select id="first-run-search-profile" value={selectedSearchId} onChange={event => onSelectSearch(event.target.value)} disabled={busy || !searches.length}>
                <option value="">Choose an enabled saved search</option>
                {searches.map(search => <option key={search.id} value={search.id}>{search.name}</option>)}
            </select>
            <label htmlFor="first-run-source">Enabled source for this search</label>
            <select id="first-run-source" value={selectedSourceId} onChange={event => onSelectSource(event.target.value)} disabled={busy || !sources.length}>
                <option value="">Choose an enabled source</option>
                {sources.map(source => <option key={source.id} value={source.id}>{source.name} ({source.provider})</option>)}
            </select>
            <button type="button" disabled={busy || !canRunSearch || !selectedSourceId || !selectedSearchId} onClick={onRunSearch}>{step.actionLabel}</button>
          </>}
        </div>
      </li>)}
    </ol>
    <button type="button" className="quiet setup-collapse" onClick={collapseSetup}>Collapse setup</button>
    </>}
  </section>;
}
