import React, { useEffect, useRef, useState } from 'react';
import { Icon } from './icons';

function useNarrowViewport(breakpoint = 780): boolean {
  const [narrow, setNarrow] = useState(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false;
    return window.matchMedia(`(max-width: ${breakpoint}px)`).matches;
  });
  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
    const media = window.matchMedia(`(max-width: ${breakpoint}px)`);
    const update = () => setNarrow(media.matches);
    update();
    if (typeof media.addEventListener === 'function') {
      media.addEventListener('change', update);
      return () => media.removeEventListener('change', update);
    }
    return undefined;
  }, [breakpoint]);
  return narrow;
}

export type JobsWorkspaceProps = {
  /** The ruled Jobs result list. */
  list: React.ReactNode;
  /** The selected job detail; null keeps the list full-width at rest. */
  detail: React.ReactNode | null;
  /** Quiet guidance shown below the list when no job is selected. */
  emptyDetail?: React.ReactNode;
  detailLabel: string;
  detailKey?: string;
  /** Mobile drill-in state: when true the detail replaces the list on narrow screens. */
  mobileDetailOpen: boolean;
  onBack: () => void;
  backLabel?: string;
};

/**
 * Jobs-list-specific list/detail composition.
 *
 * Desktop: the list keeps the full width until a role is opened, then the
 * detail appears beside it. Below 1100px the detail moves under the list, and
 * at mobile widths it becomes a separate screen with an explicit Back to jobs
 * control that restores focus to the selected row.
 */
export function JobsWorkspace({
  list,
  detail,
  emptyDetail,
  detailLabel,
  detailKey,
  mobileDetailOpen,
  onBack,
  backLabel = 'Back to jobs',
}: JobsWorkspaceProps) {
  const backRef = useRef<HTMLButtonElement>(null);
  const hasDetail = Boolean(detail);
  const narrow = useNarrowViewport(780);
  const mobileDetail = hasDetail && mobileDetailOpen && narrow;

  useEffect(() => {
    if (!mobileDetail || !detailKey) return;
    const focus = () => backRef.current?.focus();
    if (typeof requestAnimationFrame === 'function') {
      const frame = requestAnimationFrame(focus);
      return () => {
        if (typeof cancelAnimationFrame === 'function') cancelAnimationFrame(frame);
      };
    }
    focus();
    return undefined;
  }, [mobileDetail, detailKey]);

  return <div className={`job-grid jobs-workspace${hasDetail ? ' has-detail' : ' no-detail'}${mobileDetail ? ' is-mobile-detail' : ''}`}>
    <div className="jobs-list-pane">{list}</div>
    {hasDetail
      ? <section
          key={detailKey}
          className="job-detail split-view-detail jobs-detail-pane"
          aria-label={detailLabel}
          tabIndex={-1}
        >
          <button ref={backRef} type="button" className="jobs-mobile-back" onClick={onBack}>
            <Icon name="chevron" size={14} className="jobs-back-icon"/>
            <span>{backLabel}</span>
          </button>
          {detail}
        </section>
      : emptyDetail
        ? <section className="job-detail jobs-detail-placeholder" aria-label={detailLabel}>{emptyDetail}</section>
        : null}
  </div>;
}
