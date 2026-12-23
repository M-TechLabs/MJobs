import React from 'react';
import type { ApplicationRoutePreferenceValue } from './application-route-preference';

export type JobApplicationRouteMode = 'DEFAULT' | 'EMPLOYER_SITE' | 'THIS_ROUTE' | 'ALL_DISTINCT';

export type JobApplicationActionsProps = {
  disabled: boolean;
  directRouteAvailable: boolean;
  distinctRouteCount: number;
  routePreference: ApplicationRoutePreferenceValue;
  selectedRouteId: string;
  routeReviewRequired: boolean;
  preservedRouteId: string | null;
  onPrepare: (routeMode: JobApplicationRouteMode, routeId?: string) => void;
};

export function JobApplicationActions({
  disabled, directRouteAvailable, distinctRouteCount, routePreference,
  selectedRouteId, routeReviewRequired, preservedRouteId, onPrepare,
}: JobApplicationActionsProps) {
  const explicitRouteRequired = routePreference === 'USER_CHOICE';
  return <section className="job-detail-section job-application-actions" aria-label="Application actions">
    <h3>Prepare and apply</h3>
    <p>Preparing creates a factual resume and cover letter for review. These actions never submit to an employer.</p>
    <div className="job-application-action-row">
      <button type="button" className="ui-button ui-button-primary" disabled={disabled || (explicitRouteRequired && !selectedRouteId) || routeReviewRequired}
        onClick={() => explicitRouteRequired
          ? onPrepare('THIS_ROUTE', selectedRouteId)
          : onPrepare('DEFAULT')}>Prepare Application</button>
      <button type="button" className="ui-button ui-button-secondary" disabled={disabled || explicitRouteRequired || routeReviewRequired || !directRouteAvailable}
        onClick={() => onPrepare('EMPLOYER_SITE')}>Apply Direct</button>
      <button type="button" className="ui-button ui-button-secondary" disabled={disabled || !selectedRouteId ||
        (routeReviewRequired && selectedRouteId !== preservedRouteId)}
        onClick={() => onPrepare('THIS_ROUTE', selectedRouteId)}>Apply via Selected Route</button>
      <button type="button" className="ui-button ui-button-secondary" disabled={disabled || explicitRouteRequired || routeReviewRequired || distinctRouteCount < 1}
        onClick={() => onPrepare('ALL_DISTINCT')}>Apply via Distinct Routes ({distinctRouteCount})</button>
    </div>
    <p className="muted">Distinct routes are resolved by employer and requisition; duplicate postings are prepared once.</p>
  </section>;
}
