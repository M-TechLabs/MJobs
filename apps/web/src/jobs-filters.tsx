import React, { useEffect, useId, useRef, useState } from 'react';
import { Icon } from './icons';
import { Button, Dialog } from './ui/components';

function useIsMobileViewport(breakpoint = 780): boolean {
  const [mobile, setMobile] = useState(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false;
    return window.matchMedia(`(max-width: ${breakpoint}px)`).matches;
  });

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
    const media = window.matchMedia(`(max-width: ${breakpoint}px)`);
    const update = () => setMobile(media.matches);
    update();
    if (typeof media.addEventListener === 'function') {
      media.addEventListener('change', update);
      return () => media.removeEventListener('change', update);
    }
    return undefined;
  }, [breakpoint]);

  return mobile;
}

export type ActiveJobFilter = {
  key: string;
  /** Plain-language filter summary shown in the active-filters row. */
  label: string;
  /** Clear only this filter. */
  onRemove: () => void;
};

export type AdvancedJobFilterGroup = {
  key: string;
  label: string;
  /** Number of active filters inside this group; active groups open by default. */
  activeCount: number;
  fields: React.ReactNode;
};

export type JobsFiltersBarProps = {
  /** Number of active advanced filters (including visibility options). */
  advancedCount: number;
  /** Number of all active filters (including primary controls) for mobile badge & Clear action. */
  totalActiveCount: number;
  /** Every active filter, rendered as a removable summary chip at rest. */
  activeFilters?: readonly ActiveJobFilter[];
  /** Primary control slots. Search is visually first. */
  savedSearchControl: React.ReactNode;
  searchControl: React.ReactNode;
  remoteControl: React.ReactNode;
  sortControl: React.ReactNode;
  /** All secondary/advanced filters (location text, salary, score, experience, ATS, etc.). */
  advancedFilters: React.ReactNode;
  /** Optional grouped advanced filters used for accessible mobile disclosures. */
  advancedGroups?: readonly AdvancedJobFilterGroup[];
  /** Visibility toggles (show dismissed, show blacklisted). */
  visibilityControls: React.ReactNode;
  /** Reset all filters, saved search selection, and sort to defaults. */
  onClearFilters: () => void;
  /** Validation message for the current filter input, shown near the filters or inside the mobile sheet. */
  validationError?: string;
};

export function JobsFiltersBar({
  advancedCount,
  totalActiveCount,
  activeFilters = [],
  savedSearchControl,
  searchControl,
  remoteControl,
  sortControl,
  advancedFilters,
  advancedGroups = [],
  visibilityControls,
  onClearFilters,
  validationError = '',
}: JobsFiltersBarProps) {
  const isMobile = useIsMobileViewport(780);
  // At rest only roles and search are exposed; all advanced filters stay one
  // deliberate, labeled step away on both desktop and mobile.
  const [desktopOpen, setDesktopOpen] = useState(false);
  const [sheetOpen, setSheetOpen] = useState(false);
  const [openSheetGroups, setOpenSheetGroups] = useState<Record<string, boolean>>({});
  const panelId = useId();
  const validationAlertId = useId();
  const rootRef = useRef<HTMLDivElement>(null);
  const validationBanner = validationError
    ? <div id={validationAlertId} role="alert" className="alert jobs-filter-error">
        <strong>Check these filters</strong>
        <p>{validationError}</p>
      </div>
    : null;

  // Associate only the active 422 validation alert with the failing filter
  // control(s), while preserving any existing hint ids.
  useEffect(() => {
    const root = rootRef.current;
    if (!root || !validationError) return undefined;
    const failing = new Set<HTMLElement>();
    for (const control of Array.from(root.querySelectorAll<HTMLElement>('input, select, textarea'))) {
      if ((control instanceof HTMLInputElement || control instanceof HTMLSelectElement || control instanceof HTMLTextAreaElement)
          && control.willValidate && !control.checkValidity()) {
        failing.add(control);
      }
    }
    const message = validationError.toLowerCase();
    if (message.includes('salary')) {
      const min = root.querySelector<HTMLInputElement>('input[aria-label^="Minimum "][aria-label$="salary (USD)"]');
      const max = root.querySelector<HTMLInputElement>('input[aria-label^="Maximum "][aria-label$="salary (USD)"]');
      const minValue = min?.value.trim() ?? '';
      const maxValue = max?.value.trim() ?? '';
      if (min && max && minValue && maxValue
          && Number.isFinite(Number(minValue)) && Number.isFinite(Number(maxValue))
          && Number(minValue) > Number(maxValue)) {
        failing.add(min);
        failing.add(max);
      } else if (min || max) {
        if (min) failing.add(min);
        if (max) failing.add(max);
      }
    }
    if (message.includes('date')) {
      const start = root.querySelector<HTMLInputElement>('input[aria-label="Posted after (UTC)"]');
      const end = root.querySelector<HTMLInputElement>('input[aria-label="Posted before (UTC)"]');
      if (start && end && start.value && end.value && start.value >= end.value) {
        failing.add(start);
        failing.add(end);
      } else {
        if (start) failing.add(start);
        if (end) failing.add(end);
      }
    }
    const touched: Array<{ control: HTMLElement; invalid: string | null; describedBy: string | null }> = [];
    for (const control of failing) {
      const invalid = control.getAttribute('aria-invalid');
      const describedBy = control.getAttribute('aria-describedby');
      touched.push({ control, invalid, describedBy });
      control.setAttribute('aria-invalid', 'true');
      const ids = `${describedBy || ''} ${validationAlertId}`.split(/\s+/).filter(Boolean);
      control.setAttribute('aria-describedby', Array.from(new Set(ids)).join(' '));
    }
    return () => {
      for (const { control, invalid, describedBy } of touched) {
        if (invalid === null) control.removeAttribute('aria-invalid');
        else control.setAttribute('aria-invalid', invalid);
        if (describedBy === null) control.removeAttribute('aria-describedby');
        else control.setAttribute('aria-describedby', describedBy);
      }
    };
  }, [validationError, validationAlertId, desktopOpen, sheetOpen]);

  const focusDesktopFiltersButton = () => {
    rootRef.current?.querySelector<HTMLButtonElement>('.jobs-filters-trigger')?.focus();
  };

  function toggleDesktopFilters() {
    const panel = rootRef.current?.querySelector('.jobs-filters-advanced');
    const closingWithFocusInside = desktopOpen && Boolean(panel && panel.contains(document.activeElement));
    setDesktopOpen(open => !open);
    if (closingWithFocusInside && typeof requestAnimationFrame === 'function') {
      requestAnimationFrame(focusDesktopFiltersButton);
    } else if (closingWithFocusInside) {
      focusDesktopFiltersButton();
    }
  }

  function clearFilters(scope: 'desktop' | 'mobile') {
    onClearFilters();
    const focusAfter = () => {
      const root = rootRef.current;
      if (!root) return;
      const target = scope === 'mobile'
        ? root.querySelector<HTMLElement>('.jobs-filters-sheet-footer .ui-button-primary')
        : root.querySelector<HTMLElement>('.jobs-filter-search input');
      target?.focus();
    };
    if (typeof requestAnimationFrame === 'function') requestAnimationFrame(focusAfter);
    else focusAfter();
  }

  function removeFilter(filter: ActiveJobFilter, index: number) {
    filter.onRemove();
    const focusAfter = () => {
      const chips = rootRef.current?.querySelectorAll<HTMLButtonElement>('.jobs-active-filter-chip');
      if (chips && chips.length) {
        chips[Math.min(index, chips.length - 1)]?.focus();
      } else {
        focusDesktopFiltersButton();
      }
    };
    if (typeof requestAnimationFrame === 'function') requestAnimationFrame(focusAfter);
    else focusAfter();
  }

  function openMobileFiltersSheet() {
    // Seed group disclosure from the current active filters only when the sheet
    // opens. While it stays open, edits must not collapse an open group or drop
    // focus from the field being edited.
    setOpenSheetGroups(Object.fromEntries(
      advancedGroups.map(group => [group.key, group.activeCount > 0]),
    ));
    setSheetOpen(true);
  }

  function setSheetGroupOpen(key: string, open: boolean) {
    setOpenSheetGroups(current => current[key] === open ? current : { ...current, [key]: open });
  }

  const activeFiltersRow = activeFilters.length > 0
    ? <div className="jobs-active-filters" role="group" aria-label="Active job filters">
        <span className="jobs-active-filters-label num">
          {activeFilters.length} active {activeFilters.length === 1 ? 'filter' : 'filters'}
        </span>
        <ul className="jobs-active-filter-list">
          {activeFilters.map((filter, index) => <li key={filter.key}>
            <button
              type="button"
              className="jobs-active-filter-chip"
              aria-label={`Remove filter: ${filter.label}`}
              title="Remove this filter"
              onClick={() => removeFilter(filter, index)}
            >
              <span className="jobs-active-filter-text">{filter.label}</span>
              <Icon name="close" size={13}/>
            </button>
          </li>)}
        </ul>
      </div>
    : null;

  if (isMobile) {
    const mobileLabel = totalActiveCount > 0 ? `Filters (${totalActiveCount})` : 'Filters';
    return <div className="jobs-filters-shell is-mobile" ref={rootRef}>
      <div className="jobs-filters-primary">
        <div className="jobs-filter-slot jobs-filter-search">{searchControl}</div>
        <Button
          type="button"
          variant={totalActiveCount > 0 ? 'primary' : 'secondary'}
          className="jobs-filters-trigger"
          aria-haspopup="dialog"
          aria-expanded={sheetOpen}
          onClick={openMobileFiltersSheet}
        >
          <Icon name="search" size={16}/>
          <span>{mobileLabel}</span>
        </Button>
      </div>
      {activeFiltersRow}
      {!sheetOpen && validationBanner}
      <Dialog open={sheetOpen} title="Filters" onClose={() => setSheetOpen(false)} closeLabel="Close filters">
        {sheetOpen && <div className="jobs-filters-sheet-body">
          {validationBanner}
          <div className="jobs-filters-sheet-group jobs-filters-sheet-essentials">
            {savedSearchControl}
            {remoteControl}
            {sortControl}
          </div>
          {advancedGroups.length > 0
            ? <div className="jobs-filters-sheet-groups" role="group" aria-label="Advanced job filters">
                {advancedGroups.map(group => {
                  const groupOpen = openSheetGroups[group.key] ?? group.activeCount > 0;
                  return <details
                    key={group.key}
                    className="jobs-filter-sheet-group"
                    open={groupOpen}
                    onToggle={event => setSheetGroupOpen(group.key, event.currentTarget.open)}
                  >
                    <summary className="jobs-filter-sheet-summary">
                      <span>{group.label}</span>
                      {group.activeCount > 0 && <span className="jobs-filter-sheet-active num">{group.activeCount} active</span>}
                      <Icon name="chevron" size={16} className="jobs-filter-sheet-chevron"/>
                    </summary>
                    {group.fields}
                  </details>;
                })}
              </div>
            : <div className="jobs-filters-sheet-group jobs-filters-grid">
                {advancedFilters}
              </div>}
          <div className="jobs-filters-sheet-toggles">
            {visibilityControls}
          </div>
          <div className="jobs-filters-sheet-footer">
            {totalActiveCount > 0 && (
              <Button type="button" variant="quiet" title="Clear filters, saved search selection, and reset sort" onClick={() => clearFilters('mobile')}>
                Clear filters
              </Button>
            )}
            <Button type="button" variant="primary" onClick={() => setSheetOpen(false)}>
              Show results
            </Button>
          </div>
        </div>}
      </Dialog>
    </div>;
  }

  const desktopLabel = desktopOpen
    ? (advancedCount > 0 ? `Hide filters (${advancedCount})` : 'Hide filters')
    : (advancedCount > 0 ? `Filters (${advancedCount})` : 'Filters');
  return <div className="jobs-filters-shell filters" ref={rootRef}>
    <div className="jobs-filters-primary">
      <div className="jobs-filter-slot jobs-filter-search">{searchControl}</div>
      <div className="jobs-filter-slot">{savedSearchControl}</div>
      <div className="jobs-filter-slot">{remoteControl}</div>
      <div className="jobs-filter-slot">{sortControl}</div>
      <div className="jobs-filters-actions">
        <Button
          type="button"
          variant={advancedCount > 0 ? 'primary' : 'secondary'}
          className="jobs-filters-trigger"
          aria-expanded={desktopOpen}
          aria-controls={desktopOpen ? panelId : undefined}
          onClick={toggleDesktopFilters}
        >
          <span>{desktopLabel}</span>
        </Button>
        {totalActiveCount > 0 && (
          <Button type="button" variant="quiet" title="Clear filters, saved search selection, and reset sort" onClick={() => clearFilters('desktop')}>
            Clear filters
          </Button>
        )}
      </div>
    </div>
    {activeFiltersRow}
    {validationBanner}
    <div className="jobs-filters-visibility-strip">
      <div className="jobs-filters-toggles">{visibilityControls}</div>
    </div>
    {desktopOpen && (
      <div id={panelId} className="jobs-filters-advanced" role="region" aria-label="Additional job filters">
        <div className="jobs-filters-grid">
          {advancedFilters}
        </div>
      </div>
    )}
  </div>;
}
