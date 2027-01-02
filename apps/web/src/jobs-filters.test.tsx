// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { fireEvent, within } from '@testing-library/dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { JobsFiltersBar, type ActiveJobFilter } from './jobs-filters';
import { JobSourceFilter } from './job-source-filter';
import { SalarySearchControls } from './salary-search-controls';

function stubMatchMedia(mobile: boolean) {
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches: query.includes('max-width: 780px') ? mobile : false,
    media: query,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  }));
}

function immediateFrameStub() {
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
    callback(0);
    return 0;
  });
  vi.stubGlobal('cancelAnimationFrame', () => undefined);
}

function primaryProps() {
  return {
    advancedCount: 2,
    totalActiveCount: 3,
    savedSearchControl: <label>Saved search<select defaultValue=""><option value="">All jobs</option></select></label>,
    searchControl: <label>Search jobs<input type="search"/></label>,
    remoteControl: <label>Work location<select defaultValue=""><option value="">All</option></select></label>,
    sortControl: <label>Sort<select defaultValue="score"><option value="score">Score</option></select></label>,
    advancedFilters: <label>ATS<select defaultValue=""><option value="">All ATS</option></select></label>,
    visibilityControls: <label><input type="checkbox"/> Show hidden</label>,
    onClearFilters: vi.fn(),
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('JobsFiltersBar progressive disclosure', () => {
  it('keeps only primary search controls at rest on desktop and opens advanced filters on demand', () => {
    stubMatchMedia(false);
    immediateFrameStub();
    const props = primaryProps();
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);

    act(() => root.render(<JobsFiltersBar {...props}/>));

    // Essentials stay visible; advanced filters start closed.
    expect(within(host).getByLabelText('Saved search')).toBeTruthy();
    expect(within(host).getByLabelText('Search jobs')).toBeTruthy();
    expect(within(host).getByLabelText('Work location')).toBeTruthy();
    expect(within(host).getByLabelText('Sort')).toBeTruthy();
    expect(within(host).getByLabelText('Show hidden')).toBeTruthy();
    const openTrigger = within(host).getByRole('button', { name: 'Filters (2)' });
    expect(openTrigger.getAttribute('aria-expanded')).toBe('false');
    expect(openTrigger.hasAttribute('aria-controls')).toBe(false);
    expect(within(host).queryByLabelText('ATS')).toBeNull();

    // Opening reveals the grouped filters and reflects accurate expanded state.
    act(() => { fireEvent.click(openTrigger); });
    const hideTrigger = within(host).getByRole('button', { name: 'Hide filters (2)' });
    expect(hideTrigger.getAttribute('aria-expanded')).toBe('true');
    const region = within(host).getByRole('region', { name: 'Additional job filters' });
    const controls = hideTrigger.getAttribute('aria-controls');
    expect(controls).toBe(region.id);
    expect(document.getElementById(controls!)).toBe(region);
    expect(within(host).getByLabelText('ATS')).toBeTruthy();

    // Collapsing while focus is inside returns focus to the disclosure button.
    const ats = within(host).getByLabelText('ATS');
    ats.focus();
    act(() => { fireEvent.click(hideTrigger); });
    expect((document.activeElement as HTMLElement)?.getAttribute('aria-expanded')).toBe('false');
    expect((document.activeElement as HTMLElement)?.hasAttribute('aria-controls')).toBe(false);
    expect(within(host).queryByRole('region', { name: 'Additional job filters' })).toBeNull();
    expect(within(host).queryByLabelText('ATS')).toBeNull();

    act(() => { fireEvent.click(within(host).getByRole('button', { name: 'Clear filters' })); });
    expect(props.onClearFilters).toHaveBeenCalledOnce();

    act(() => root.unmount());
    host.remove();
  });

  it('shows meaningful active-filter chips and clears a single filter without clearing the rest', () => {
    stubMatchMedia(false);
    immediateFrameStub();
    const searchRemove = vi.fn();
    const locationRemove = vi.fn();
    const filters: ActiveJobFilter[] = [
      { key: 'q', label: 'Search: “designer”', onRemove: searchRemove },
      { key: 'remote', label: 'Work location: Remote', onRemove: locationRemove },
    ];
    const props = primaryProps();
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);

    act(() => root.render(<JobsFiltersBar {...props} activeFilters={filters}/>));

    const group = within(host).getByRole('group', { name: 'Active job filters' });
    expect(group.textContent).toContain('2 active filters');
    const removeSearch = within(group).getByRole('button', { name: 'Remove filter: Search: “designer”' });
    const removeLocation = within(group).getByRole('button', { name: 'Remove filter: Work location: Remote' });
    expect(removeLocation).toBeTruthy();

    act(() => { fireEvent.click(removeSearch); });
    expect(searchRemove).toHaveBeenCalledOnce();
    expect(locationRemove).not.toHaveBeenCalled();

    act(() => root.unmount());
    host.remove();
  });

  it('uses one Filters (n) dialog trigger on mobile with active chips at rest, supports Clear/Show results, and returns focus on Escape', () => {
    stubMatchMedia(true);
    immediateFrameStub();
    const onClear = vi.fn();
    const props = primaryProps();
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);

    act(() => root.render(<JobsFiltersBar
      {...props}
      onClearFilters={onClear}
      activeFilters={[{ key: 'q', label: 'Search: “designer”', onRemove: vi.fn() }]}
    />));

    // Search and the active chip stay visible; advanced controls live in the sheet.
    expect(within(host).getByLabelText('Search jobs')).toBeTruthy();
    expect(within(host).getByRole('button', { name: 'Remove filter: Search: “designer”' })).toBeTruthy();
    const trigger = within(host).getByRole('button', { name: 'Filters (3)' });
    expect(within(host).queryByLabelText('Saved search')).toBeNull();
    trigger.focus();

    act(() => { fireEvent.click(trigger); });
    const dialog = within(host).getByRole('dialog', { name: 'Filters' });
    expect(within(dialog).getByLabelText('Saved search')).toBeTruthy();
    expect(within(dialog).getByLabelText('ATS')).toBeTruthy();
    expect(within(dialog).getByLabelText('Show hidden')).toBeTruthy();

    act(() => { fireEvent.click(within(dialog).getByRole('button', { name: 'Clear filters' })); });
    expect(onClear).toHaveBeenCalledOnce();

    act(() => { fireEvent.keyDown(dialog, { key: 'Escape' }); });
    expect(document.activeElement).toBe(trigger);

    act(() => { fireEvent.click(trigger); });
    const reopened = within(host).getByRole('dialog', { name: 'Filters' });
    act(() => { fireEvent.click(within(reopened).getByRole('button', { name: 'Show results' })); });
    expect(document.activeElement).toBe(trigger);

    act(() => root.unmount());
    host.remove();
  });

  it('groups the mobile advanced filters into accessible disclosures that expose active state', () => {
    stubMatchMedia(true);
    immediateFrameStub();
    const props = primaryProps();
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);

    act(() => root.render(<JobsFiltersBar
      {...props}
      activeFilters={[{ key: 'title', label: 'Job title: Python', onRemove: vi.fn() }]}
      advancedGroups={[
        { key: 'role', label: 'Role', activeCount: 1, fields: <div className="jobs-filter-group-fields"><label>Job title<input type="search"/></label></div> },
        { key: 'match', label: 'Match, pay and employment', activeCount: 0, fields: <div className="jobs-filter-group-fields"><label>Experience level<select defaultValue=""><option value="">All</option></select></label></div> },
        { key: 'posting', label: 'Posting and application state', activeCount: 0, fields: <div className="jobs-filter-group-fields"><label>ATS<select defaultValue=""><option value="">All ATS</option></select></label></div> },
      ]}
    />));

    act(() => { fireEvent.click(within(host).getByRole('button', { name: 'Filters (3)' })); });
    const dialog = within(host).getByRole('dialog', { name: 'Filters' });
    const groups = within(dialog).getByRole('group', { name: 'Advanced job filters' });
    const details = Array.from(groups.querySelectorAll('details'));
    expect(details.map(group => group.querySelector('summary')?.textContent)).toEqual([
      'Role1 active',
      'Match, pay and employment',
      'Posting and application state',
    ]);
    // Saved search, location, and sort stay visible above the disclosures.
    expect(within(dialog).getByLabelText('Saved search')).toBeTruthy();
    expect(within(dialog).getByLabelText('Work location')).toBeTruthy();
    expect(within(dialog).getByLabelText('Sort')).toBeTruthy();
    // Groups with active filters open by default; closed groups still render their summary.
    expect(details[0].hasAttribute('open')).toBe(true);
    expect(details[1].hasAttribute('open')).toBe(false);
    expect(details[2].hasAttribute('open')).toBe(false);
    expect(within(dialog).getByText('1 active')).toBeTruthy();

    act(() => root.unmount());
    host.remove();
  });

  it('seeds mobile sheet groups on open and preserves disclosure state and input focus while editing', () => {
    stubMatchMedia(true);
    immediateFrameStub();
    const base = primaryProps();
    function StatefulSheet() {
      const [title, setTitle] = React.useState('Python');
      const [score, setScore] = React.useState('');
      const groups = [
        { key: 'role', label: 'Role', activeCount: title ? 1 : 0, fields: <div className="jobs-filter-group-fields"><label>Job title<input type="search" value={title} onChange={event => setTitle(event.target.value)}/></label></div> },
        { key: 'match', label: 'Match, pay and employment', activeCount: score ? 1 : 0, fields: <div className="jobs-filter-group-fields"><label>Minimum match score (%)<input type="number" value={score} onChange={event => setScore(event.target.value)}/></label></div> },
        { key: 'posting', label: 'Posting and application state', activeCount: 0, fields: <div className="jobs-filter-group-fields"><label>ATS<select defaultValue=""><option value="">All ATS</option></select></label></div> },
      ];
      return <JobsFiltersBar
        {...base}
        advancedCount={(title ? 1 : 0) + (score ? 1 : 0)}
        totalActiveCount={(title ? 1 : 0) + (score ? 1 : 0)}
        activeFilters={title ? [{ key: 'title', label: `Job title: ${title}`, onRemove: () => setTitle('') }] : []}
        advancedGroups={groups}
      />;
    }
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    const openSheet = () => {
      act(() => { fireEvent.click(within(host).getByRole('button', { name: /^Filters(?: \(\d+\))?$/ })); });
      return within(host).getByRole('dialog', { name: 'Filters' });
    };
    const closeSheet = (dialog: HTMLElement) => {
      act(() => { fireEvent.click(within(dialog).getByRole('button', { name: 'Show results' })); });
    };

    act(() => root.render(<StatefulSheet/>));
    let dialog = openSheet();
    let groups = Array.from(dialog.querySelectorAll<HTMLDetailsElement>('details.jobs-filter-sheet-group'));
    // An already-active role group seeds open; inactive groups seed closed.
    expect(groups.map(group => group.open)).toEqual([true, false, false]);
    let titleInput = within(dialog).getByLabelText('Job title');
    titleInput.focus();
    expect(document.activeElement).toBe(titleInput);

    // Clearing the only Role title must not collapse the disclosure or drop focus.
    act(() => { fireEvent.change(titleInput, { target: { value: '' } }); });
    groups = Array.from(dialog.querySelectorAll<HTMLDetailsElement>('details.jobs-filter-sheet-group'));
    expect(groups[0].open).toBe(true);
    expect(document.activeElement).toBe(titleInput);
    expect(groups[0].querySelector('summary')?.textContent).not.toContain('active');

    // Typing the replacement lands in the same still-focused input.
    act(() => { fireEvent.change(titleInput, { target: { value: 'Designer' } }); });
    expect(groups[0].open).toBe(true);
    expect((titleInput as HTMLInputElement).value).toBe('Designer');
    expect(document.activeElement).toBe(titleInput);
    expect(groups[0].querySelector('summary')?.textContent).toContain('1 active');

    // Manually opened groups also keep their state while their values change.
    const matchGroup = groups[1];
    act(() => {
      matchGroup.open = true;
      fireEvent(matchGroup, new Event('toggle', { bubbles: true }));
    });
    const scoreInput = within(dialog).getByLabelText('Minimum match score (%)');
    scoreInput.focus();
    act(() => { fireEvent.change(scoreInput, { target: { value: '70' } }); });
    expect(matchGroup.open).toBe(true);
    expect(document.activeElement).toBe(scoreInput);
    act(() => { fireEvent.change(scoreInput, { target: { value: '' } }); });
    expect(matchGroup.open).toBe(true);
    expect(document.activeElement).toBe(scoreInput);

    // Manual close survives later re-renders caused by editing another group.
    act(() => { fireEvent.change(scoreInput, { target: { value: '70' } }); });
    act(() => {
      matchGroup.open = false;
      fireEvent(matchGroup, new Event('toggle', { bubbles: true }));
    });
    act(() => { fireEvent.change(titleInput, { target: { value: 'Engineer' } }); });
    expect(matchGroup.open).toBe(false);
    expect(matchGroup.querySelector('summary')?.textContent).toContain('1 active');

    // Reopening the sheet seeds from active filters again.
    closeSheet(dialog);
    dialog = openSheet();
    groups = Array.from(dialog.querySelectorAll<HTMLDetailsElement>('details.jobs-filter-sheet-group'));
    expect(groups.map(group => group.open)).toEqual([true, true, false]);
    expect((within(dialog).getByLabelText('Job title') as HTMLInputElement).value).toBe('Engineer');

    // Clearing the last active filter while open keeps the group open and focused.
    titleInput = within(dialog).getByLabelText('Job title');
    titleInput.focus();
    act(() => { fireEvent.change(titleInput, { target: { value: '' } }); });
    expect(groups[0].open).toBe(true);
    expect(document.activeElement).toBe(titleInput);
    const scoreAgain = within(dialog).getByLabelText('Minimum match score (%)');
    scoreAgain.focus();
    act(() => { fireEvent.change(scoreAgain, { target: { value: '' } }); });
    expect(groups[1].open).toBe(true);
    expect(document.activeElement).toBe(scoreAgain);

    // With no active filters left, the next open seeds all groups closed.
    closeSheet(dialog);
    dialog = openSheet();
    groups = Array.from(dialog.querySelectorAll<HTMLDetailsElement>('details.jobs-filter-sheet-group'));
    expect(groups.map(group => group.open)).toEqual([false, false, false]);

    act(() => root.unmount());
    host.remove();
  });

  it('shows filter validation next to desktop filters and clears it when recovery succeeds', () => {
    stubMatchMedia(false);
    immediateFrameStub();
    const props = primaryProps();
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);

    act(() => root.render(<JobsFiltersBar {...props} validationError="Minimum USD salary cannot exceed maximum for the selected pay period"/>));
    const alert = within(host).getByRole('alert');
    expect(alert.textContent).toContain('Check these filters');
    expect(alert.textContent).toContain('Minimum USD salary cannot exceed maximum for the selected pay period');
    expect(alert.closest('.jobs-filters-shell')).toBeTruthy();

    act(() => root.render(<JobsFiltersBar {...props} validationError=""/>));
    expect(within(host).queryByRole('alert')).toBeNull();

    act(() => root.unmount());
    host.remove();
  });

  it('shows filter validation inside the open mobile sheet and on the filter deck after closing it', () => {
    stubMatchMedia(true);
    immediateFrameStub();
    const props = primaryProps();
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);

    act(() => root.render(<JobsFiltersBar {...props} validationError="Custom date filtering requires ordered ISO-8601 UTC bounds"/>));
    expect(within(host).getByRole('alert').closest('dialog')).toBeNull();

    act(() => { fireEvent.click(within(host).getByRole('button', { name: 'Filters (3)' })); });
    const dialog = within(host).getByRole('dialog', { name: 'Filters' });
    const sheetAlert = within(dialog).getByRole('alert');
    expect(sheetAlert.textContent).toContain('Custom date filtering requires ordered ISO-8601 UTC bounds');
    expect(sheetAlert.parentElement?.className).toContain('jobs-filters-sheet-body');
    expect(within(host).getAllByRole('alert')).toHaveLength(1);

    act(() => { fireEvent.click(within(dialog).getByRole('button', { name: 'Show results' })); });
    expect(within(host).getByRole('alert').closest('dialog')).toBeNull();

    act(() => root.render(<JobsFiltersBar {...props} validationError=""/>));
    expect(within(host).queryByRole('alert')).toBeNull();

    act(() => root.unmount());
    host.remove();
  });

  it('associates validation with the failing native filter control and clears it on recovery', () => {
    stubMatchMedia(false);
    immediateFrameStub();
    const props = primaryProps();
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    const advancedFilters = <label>Minimum match score (%)<input aria-label="Minimum match score (%)" type="number" min="0" max="100" step="1" defaultValue="150"/></label>;
    const renderWith = (validationError: string) => act(() => root.render(
      <JobsFiltersBar {...props} advancedFilters={advancedFilters} validationError={validationError}/>));

    renderWith('Request rejected (422). Check the fields and try again.');
    act(() => { fireEvent.click(within(host).getByRole('button', { name: 'Filters (2)' })); });
    const input = within(host).getByLabelText('Minimum match score (%)') as HTMLInputElement;
    const alert = within(host).getByRole('alert');
    expect(alert.id).toBeTruthy();
    expect(input.getAttribute('aria-invalid')).toBe('true');
    expect(input.getAttribute('aria-describedby')?.split(/\s+/)).toContain(alert.id);
    expect(within(host).getByLabelText('Search jobs').hasAttribute('aria-invalid')).toBe(false);

    renderWith('');
    expect(within(host).queryByRole('alert')).toBeNull();
    expect(input.hasAttribute('aria-invalid')).toBe(false);
    expect(input.hasAttribute('aria-describedby')).toBe(false);

    act(() => root.unmount());
    host.remove();
  });

  it('associates combined salary validation without disturbing the Jobs source hint association', () => {
    stubMatchMedia(false);
    immediateFrameStub();
    const props = primaryProps();
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    const advancedFilters = <>
      <SalarySearchControls min="90000" max="10000" period="YEAR" policy="DEFAULT" disabled={false}
        onMinChange={() => {}} onMaxChange={() => {}} onPeriodChange={() => {}} onPolicyChange={() => {}}/>
      <JobSourceFilter value="" disabled={false} onChange={() => {}} sources={[
        { id: 'source-a', name: 'Alpha', provider: 'greenhouse', tenant: 'fixture' },
      ]}/>
    </>;

    act(() => root.render(<JobsFiltersBar {...props} advancedFilters={advancedFilters}
      validationError="Minimum USD salary cannot exceed maximum for the selected pay period"/>));
    act(() => { fireEvent.click(within(host).getByRole('button', { name: 'Filters (2)' })); });
    const alert = within(host).getByRole('alert');
    const min = within(host).getByLabelText('Minimum annual salary (USD)');
    const max = within(host).getByLabelText('Maximum annual salary (USD)');
    expect(min.getAttribute('aria-invalid')).toBe('true');
    expect(max.getAttribute('aria-invalid')).toBe('true');
    expect(min.getAttribute('aria-describedby')?.split(/\s+/)).toContain(alert.id);
    expect(max.getAttribute('aria-describedby')?.split(/\s+/)).toContain(alert.id);
    const source = within(host).getByLabelText('Job source');
    expect(source.hasAttribute('aria-invalid')).toBe(false);
    const hintIds = source.getAttribute('aria-describedby')?.split(/\s+/) ?? [];
    expect(hintIds).toHaveLength(1);
    expect(hintIds).not.toContain(alert.id);
    expect(document.getElementById(hintIds[0])?.textContent).toContain(
      'Filters saved jobs by their recorded collection source');

    act(() => root.unmount());
    host.remove();
  });

  it('associates mobile sheet validation while preserving an existing describedby hint', () => {
    stubMatchMedia(true);
    immediateFrameStub();
    const props = primaryProps();
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    const advancedFilters = <label>Minimum match score (%)<input aria-label="Minimum match score (%)" type="number"
      min="0" max="100" step="1" defaultValue="150" aria-describedby="existing-score-hint"/></label>;
    act(() => root.render(<JobsFiltersBar {...props} advancedFilters={advancedFilters}
      validationError="Request rejected (422). Check the fields and try again."/>));
    act(() => { fireEvent.click(within(host).getByRole('button', { name: 'Filters (3)' })); });
    const dialog = within(host).getByRole('dialog', { name: 'Filters' });
    const input = within(dialog).getByLabelText('Minimum match score (%)');
    const alert = within(dialog).getByRole('alert');
    const describedBy = input.getAttribute('aria-describedby')?.split(/\s+/) ?? [];
    expect(describedBy).toEqual(expect.arrayContaining(['existing-score-hint', alert.id]));
    expect(input.getAttribute('aria-invalid')).toBe('true');

    act(() => root.render(<JobsFiltersBar {...props} advancedFilters={advancedFilters} validationError=""/>));
    const validInput = within(dialog).getByLabelText('Minimum match score (%)');
    expect(validInput.hasAttribute('aria-invalid')).toBe(false);
    expect(validInput.getAttribute('aria-describedby')).toBe('existing-score-hint');

    act(() => root.unmount());
    host.remove();
  });
});
