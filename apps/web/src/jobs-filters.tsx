import React, { useEffect, useId, useState } from 'react';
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

export type JobsFiltersBarProps = {
  /** Number of active advanced (collapsed) filters for desktop badge. */
  advancedCount: number;
  /** Number of all active filters (including primary controls) for mobile badge & Clear action. */
  totalActiveCount: number;
  /** Optional control slots for the compact primary row. */
  savedSearchControl: React.ReactNode;
  searchControl: React.ReactNode;
  remoteControl: React.ReactNode;
  sortControl: React.ReactNode;
  /** All secondary/advanced filters (location text, salary, score, experience, ATS, etc.). */
  advancedFilters: React.ReactNode;
  /** Visibility toggles (show dismissed, show blacklisted). */
  visibilityControls: React.ReactNode;
  /** Reset all filters to defaults. */
  onClearFilters: () => void;
};

export function JobsFiltersBar({
  advancedCount,
  totalActiveCount,
  savedSearchControl,
  searchControl,
  remoteControl,
  sortControl,
  advancedFilters,
  visibilityControls,
  onClearFilters,
}: JobsFiltersBarProps) {
  const isMobile = useIsMobileViewport(780);
  const [desktopOpen, setDesktopOpen] = useState(false);
  const [sheetOpen, setSheetOpen] = useState(false);
  const panelId = useId();

  if (isMobile) {
    const mobileLabel = totalActiveCount > 0 ? `Filters (${totalActiveCount})` : 'Filters';
    return <div className="jobs-filters-shell is-mobile">
      <div className="jobs-filters-primary">
        <div className="jobs-filter-slot jobs-filter-search">{searchControl}</div>
        <Button
          type="button"
          variant={totalActiveCount > 0 ? 'primary' : 'secondary'}
          className="jobs-filters-trigger"
          aria-haspopup="dialog"
          aria-expanded={sheetOpen}
          onClick={() => setSheetOpen(true)}
        >
          <Icon name="search" size={16}/>
          <span>{mobileLabel}</span>
        </Button>
      </div>
      <Dialog open={sheetOpen} title="Filters" onClose={() => setSheetOpen(false)} closeLabel="Close filters">
        {sheetOpen && <div className="jobs-filters-sheet-body">
          <div className="jobs-filters-sheet-group">
            {savedSearchControl}
            {remoteControl}
            {sortControl}
          </div>
          <div className="jobs-filters-sheet-group">
            {advancedFilters}
          </div>
          <div className="jobs-filters-sheet-toggles">
            {visibilityControls}
          </div>
          <div className="jobs-filters-sheet-footer">
            {totalActiveCount > 0 && (
              <Button type="button" variant="quiet" onClick={onClearFilters}>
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

  const desktopLabel = advancedCount > 0 ? `Filters (${advancedCount})` : 'Filters';
  return <div className="jobs-filters-shell">
    <div className="jobs-filters-primary">
      <div className="jobs-filter-slot">{savedSearchControl}</div>
      <div className="jobs-filter-slot jobs-filter-search">{searchControl}</div>
      <div className="jobs-filter-slot">{remoteControl}</div>
      <div className="jobs-filter-slot">{sortControl}</div>
      <div className="jobs-filters-actions">
        <Button
          type="button"
          variant={desktopOpen || advancedCount > 0 ? 'primary' : 'secondary'}
          className="jobs-filters-trigger"
          aria-expanded={desktopOpen}
          aria-controls={panelId}
          onClick={() => setDesktopOpen(value => !value)}
        >
          <span>{desktopLabel}</span>
        </Button>
        {totalActiveCount > 0 && (
          <Button type="button" variant="quiet" onClick={onClearFilters}>
            Clear filters
          </Button>
        )}
      </div>
    </div>
    {desktopOpen && (
      <div id={panelId} className="jobs-filters-advanced" role="region" aria-label="Additional job filters">
        <div className="jobs-filters-grid">
          {advancedFilters}
        </div>
        <div className="jobs-filters-footer">
          <div className="jobs-filters-toggles">{visibilityControls}</div>
          {advancedCount > 0 && (
            <Button type="button" variant="quiet" size="small" onClick={onClearFilters}>
              Clear all filters
            </Button>
          )}
        </div>
      </div>
    )}
  </div>;
}
