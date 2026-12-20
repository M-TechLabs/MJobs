import React, {useEffect, useState} from 'react';
import {Button, Dialog, EmptyState, ErrorState, EvidenceBlock, Field, LedgerSection, PageHeader, RecordCell, RecordHeader, RecordRow, RecordTable, SafetyCallout, SkeletonRows, SplitView, StatusChip} from '../ui/components';

/*
 * Career Ledger design-system reference (#1808).
 * A development-only page (apps/web/design-system.html) that renders every shared token,
 * component and state with fictional records. It is not part of the production build and
 * has no API access, so it cannot change product behaviour.
 */

export type ShowcaseTheme = 'light' | 'dark';

export function themeFromSearch(search: string): ShowcaseTheme {
  return new URLSearchParams(search).get('theme') === 'dark' ? 'dark' : 'light';
}

const colourTokens: [string, string][] = [
  ['color-bg', 'Canvas'],
  ['color-surface', 'Work surface'],
  ['color-surface-raised', 'Raised surface, skeletons'],
  ['color-rail', 'Navigation rail'],
  ['color-text', 'Body text'],
  ['color-muted', 'Secondary text'],
  ['color-border', 'Rules between records'],
  ['color-border-control', 'Control borders'],
  ['color-primary', 'Primary action'],
  ['color-selection', 'Selected record'],
  ['color-link', 'Links only'],
  ['color-focus', 'Focus ring'],
  ['color-success-bg', 'Current, approved'],
  ['color-warning-bg', 'Stale, needs attention'],
  ['color-danger-bg', 'Degraded, error'],
  ['color-info-bg', 'Information'],
];

const typeScale: [string, string][] = [
  ['type-page', 'Page title'],
  ['type-detail-heading', 'Detail heading'],
  ['type-section', 'Section heading'],
  ['type-detail', 'Detail text'],
  ['type-body', 'Body text for records and descriptions'],
  ['type-sm', 'Labels and controls'],
  ['type-xs', 'Hints, column headers and timestamps'],
];

const spacing = ['space-1', 'space-2', 'space-3', 'space-4', 'space-6', 'space-8', 'space-12'];
const radii: [string, string][] = [['radius-row', 'Rows and chips'], ['radius-group', 'Groups and sheets'], ['radius-control', 'Controls'], ['radius-pill', 'Count badges']];

type FictionalJob = {id: string; title: string; company: string; grade: 1 | 2 | 3; gradeLabel: string; pay: string; source: string; freshness: 'current' | 'stale'};
const jobs: FictionalJob[] = [
  {id: 'northstar', title: 'Senior Data Analyst', company: 'Northstar Metrics', grade: 3, gradeLabel: 'Strong match', pay: '$95,000 to $110,000', source: 'Manual capture, 2 hours ago', freshness: 'current'},
  {id: 'cedar', title: 'Platform Engineer', company: 'Cedar Labs', grade: 2, gradeLabel: 'Good match', pay: '$120,000 to $140,000', source: 'Fictional board, yesterday', freshness: 'current'},
  {id: 'fieldnote', title: 'Technical Writer', company: 'Fieldnote Studio', grade: 1, gradeLabel: 'Needs work', pay: 'Pay not listed', source: 'Fictional board, 9 days ago', freshness: 'stale'},
];

function Specimen({title, children}: {title: string; children: React.ReactNode}) {
  return <div className="ds-specimen"><h3>{title}</h3>{children}</div>;
}

function JobRecords({label, selectedId}: {label: string; selectedId?: string}) {
  return <RecordTable label={label}>
    <RecordHeader columns={['Role and company', 'Match', 'Pay', 'Source']}/>
    {jobs.map(job => <RecordRow key={job.id} selected={job.id === selectedId}>
      <RecordCell><span className="ds-record-title"><strong>{job.title}</strong><span>{job.company}</span></span></RecordCell>
      <RecordCell><StatusChip variant="grade" gradeLevel={job.grade}>{job.gradeLabel}</StatusChip></RecordCell>
      <RecordCell><span className="num">{job.pay}</span></RecordCell>
      <RecordCell>{job.freshness === 'stale' ? <StatusChip variant="stale" icon="clock">Stale</StatusChip> : null}<span className="ds-muted">{job.source}</span></RecordCell>
    </RecordRow>)}
  </RecordTable>;
}

export function DesignSystemShowcase({initialTheme = 'light'}: {initialTheme?: ShowcaseTheme}) {
  const [theme, setTheme] = useState<ShowcaseTheme>(initialTheme);
  const [dialogOpen, setDialogOpen] = useState(false);
  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    document.documentElement.style.colorScheme = theme;
  }, [theme]);

  const themeSwitch = <div className="ds-theme-switch" role="group" aria-label="Theme">
    {(['light', 'dark'] as const).map(value => <button key={value} type="button" aria-pressed={theme === value} onClick={() => setTheme(value)}>{value === 'light' ? 'Light' : 'Dark'}</button>)}
  </div>;

  return <main className="ds-page" id="main-content" tabIndex={-1}>
    <PageHeader title="Career Ledger design system" description="Shared tokens, components and states for every MJobs screen. Every record on this page is fictional." action={themeSwitch}/>

    <LedgerSection title="Colour" description="Use semantic tokens only. Teal marks the primary action, the selected record and verified provenance. Blue is for links.">
      <ul className="ds-swatches">
        {colourTokens.map(([token, role]) => <li key={token}><span className="ds-swatch" style={{background: `var(--${token})`}}/><code>--{token}</code><span className="ds-muted">{role}</span></li>)}
      </ul>
    </LedgerSection>

    <LedgerSection title="Type scale" description="One system UI family. 12px is the floor, and every label is sentence case.">
      <ul className="ds-type">
        {typeScale.map(([token, sample]) => <li key={token}><code>--{token}</code><span style={{fontSize: `var(--${token})`}}>{sample}</span></li>)}
      </ul>
    </LedgerSection>

    <LedgerSection title="Spacing, radius and elevation" description="8 to 12px inside controls, 16 to 24px inside a group and 32px between sections. Only overlays get a shadow.">
      <div className="ds-specimen-grid">
        <Specimen title="Spacing">
          <ul className="ds-spacing">{spacing.map(token => <li key={token}><code>--{token}</code><span style={{width: `var(--${token})`}}/></li>)}</ul>
        </Specimen>
        <Specimen title="Radius">
          <ul className="ds-radius">{radii.map(([token, use]) => <li key={token}><span style={{borderRadius: `var(--${token})`}}/><code>--{token}</code><span className="ds-muted">{use}</span></li>)}</ul>
        </Specimen>
        <Specimen title="Elevation">
          <div className="ds-elevation"><code>--elevation-overlay</code><span className="ds-muted">Menus, sheets and dialogs</span></div>
        </Specimen>
      </div>
    </LedgerSection>

    <LedgerSection title="Buttons" description="One primary action per view. Loading and disabled buttons keep readable text and a visible border.">
      <div className="ds-row">
        <Button variant="primary">Save search</Button>
        <Button>Open job</Button>
        <Button variant="quiet">Clear filters</Button>
        <Button variant="danger">Delete draft</Button>
        <Button size="small">Edit</Button>
        <Button variant="primary" loading>Saving search</Button>
        <Button disabled>Export report</Button>
      </div>
    </LedgerSection>

    <LedgerSection title="Inputs" description="Field wires the label, hint and error to the control. Errors carry an icon and text, never colour alone.">
      <div className="ds-fields">
        <Field id="ds-search-name" label="Search name" hint="Shown in Saved Searches and on the dashboard."><input defaultValue="Remote data roles"/></Field>
        <Field id="ds-minimum-pay" label="Minimum pay" error="Enter a whole number, such as 85000."><input defaultValue="85k"/></Field>
        <Field id="ds-arrangement" label="Work arrangement"><select defaultValue="remote"><option value="remote">Remote</option><option value="hybrid">Hybrid</option><option value="onsite">On-site</option></select></Field>
        <Field id="ds-profile" label="Active profile" hint="Profiles are switched from the top bar."><input defaultValue="Morgan Example" disabled/></Field>
      </div>
    </LedgerSection>

    <LedgerSection title="Records and chips" description="One record grammar for jobs, applications, documents, the review queue and activity. The selected record gets a full tint, outline and check marker.">
      <JobRecords label="Fictional jobs" selectedId="northstar"/>
      <div className="ds-row ds-chips">
        <StatusChip icon="check">Current</StatusChip>
        <StatusChip variant="stale" icon="clock">Stale</StatusChip>
        <StatusChip variant="degraded" icon="warning">Degraded</StatusChip>
        <StatusChip variant="attribute">Hybrid</StatusChip>
        <StatusChip variant="safety" icon="shield">Manual review only</StatusChip>
      </div>
      <div className="ds-specimen-grid ds-two">
        <Specimen title="Evidence"><EvidenceBlock fact="Built Python data-quality checks for a reporting workflow" requirement="Experience with Python and SQL" state="approved"/></Specimen>
        <Specimen title="Safety"><SafetyCallout><strong>Manual review only.</strong> External submission stays off. MJobs will not submit applications for you.</SafetyCallout></Specimen>
      </div>
    </LedgerSection>

    <LedgerSection title="List and detail" description="Side by side from 1100px. The detail is a named region with its own scroll, and it stacks below the list on smaller screens.">
      <SplitView detailLabel="Selected job" list={<JobRecords label="Jobs in this search" selectedId="cedar"/>} detail={<div className="ds-detail">
        <h3>Platform Engineer</h3>
        <p className="ds-muted">Cedar Labs, Remote (US)</p>
        <div className="ds-row"><StatusChip variant="grade" gradeLevel={2}>Good match</StatusChip><StatusChip variant="attribute">Remote</StatusChip></div>
        <p>Fictional role. Maintain Python services and the data workflows that feed internal reporting, and write clear handoffs for teammates.</p>
        <EvidenceBlock fact="Maintained Python services for an analytics team" requirement="Python service ownership"/>
      </div>}/>
    </LedgerSection>

    <div id="states">
      <LedgerSection title="Empty, loading and error states" description="Every list has all three. Empty gives one factual reason and one safe next action. Loading uses neutral rows, not a spinner. Errors name the problem and the recovery.">
        <div className="ds-specimen-grid">
          <Specimen title="Empty"><EmptyState title="No saved searches yet" reason="Save a search from Jobs to run it again later. No source has run for this profile." action={<Button variant="primary">Open jobs</Button>}/></Specimen>
          <Specimen title="Loading"><SkeletonRows count={4}/></Specimen>
          <Specimen title="Error"><ErrorState title="Jobs could not load" problem="The local MJobs service did not respond within 10 seconds." recovery="Check that the service is running, then retry. Your saved data is unchanged." action={<Button>Retry</Button>}/></Specimen>
        </div>
      </LedgerSection>
    </div>

    <LedgerSection title="Dialogs and sheets" description="A native dialog with a focus trap, Escape to close and focus return. It becomes a bottom sheet at 780px and below." action={<Button onClick={() => setDialogOpen(true)}>Open dialog</Button>}>
      <Dialog open={dialogOpen} title="Hide this job?" onClose={() => setDialogOpen(false)}>
        <p>Platform Engineer at Cedar Labs moves to Hidden. You can show it again from the Jobs filters.</p>
        <div className="ds-row ds-dialog-actions"><Button variant="primary" onClick={() => setDialogOpen(false)}>Hide job</Button><Button onClick={() => setDialogOpen(false)}>Cancel</Button></div>
      </Dialog>
    </LedgerSection>
  </main>;
}
