import React from 'react';
import type { ApplicationRoutePreferenceValue } from './application-route-preference';

export type JobApplicationRouteMode = 'DEFAULT' | 'EMPLOYER_SITE' | 'THIS_ROUTE' | 'ALL_DISTINCT';

export type PreparationCampaignOption = {
  id: string;
  name: string;
  documentPolicyLabel: string;
};

export type JobApplicationActionsProps = {
  disabled: boolean;
  directRouteAvailable: boolean;
  distinctRouteCount: number;
  routePreference: ApplicationRoutePreferenceValue;
  selectedRouteId: string;
  routeReviewRequired: boolean;
  preservedRouteId: string | null;
  onPrepare: (routeMode: JobApplicationRouteMode, routeId?: string) => void;
  campaigns?: PreparationCampaignOption[];
  selectedCampaignId?: string;
  onSelectCampaign?: (campaignId: string) => void;
  onGenerateResume?: () => void;
  onGenerateCoverLetter?: () => void;
  documentShortcutsDisabled?: boolean;
};

export type JobActionJumpTarget = {
  id: string;
  label: string;
};

export function jumpToJobActionSection(sectionId: string): boolean {
  if (typeof document === 'undefined') return false;
  const target = document.getElementById(sectionId);
  if (!target) return false;
  const prefersReducedMotion = typeof window !== 'undefined'
    && typeof window.matchMedia === 'function'
    && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (typeof target.scrollIntoView === 'function') {
    target.scrollIntoView({ behavior: prefersReducedMotion ? 'auto' : 'smooth', block: 'start' });
  }
  if (typeof target.focus === 'function') {
    target.focus({ preventScroll: true });
  }
  return true;
}

export function JobActionsQuickNav({
  targets,
  onJump = jumpToJobActionSection,
}: {
  targets: readonly JobActionJumpTarget[];
  onJump?: (sectionId: string) => void;
}) {
  if (!targets.length) return null;
  return <nav className="job-detail-quick-actions" aria-label="Job quick actions">
    <span className="job-detail-quick-actions-label">Jump to</span>
    <div className="job-detail-quick-actions-list">
      {targets.map(target => (
        <button key={target.id} type="button" className="job-detail-quick-action-btn"
          onClick={() => onJump(target.id)}>{target.label}</button>
      ))}
    </div>
  </nav>;
}

export function JobApplicationActions({
  disabled, directRouteAvailable, distinctRouteCount, routePreference,
  selectedRouteId, routeReviewRequired, preservedRouteId, onPrepare,
  campaigns = [], selectedCampaignId = '', onSelectCampaign,
  onGenerateResume, onGenerateCoverLetter, documentShortcutsDisabled = false,
}: JobApplicationActionsProps) {
  const explicitRouteRequired = routePreference === 'USER_CHOICE';
  const hasDocumentShortcuts = Boolean(onGenerateResume || onGenerateCoverLetter);
  return <section id="job-application-actions-section" tabIndex={-1}
    className="job-detail-section job-application-actions job-action-anchor" aria-label="Application actions">
    <h3>Prepare and apply</h3>
    <p>Preparing creates a factual resume and cover letter for review. These actions never submit to an employer.</p>
    {campaigns.length > 0 && onSelectCampaign && <div className="job-application-campaign-selector">
      <label>
        Campaign policy for document preparation
        <select
          aria-label="Campaign policy for document preparation"
          value={selectedCampaignId}
          disabled={disabled}
          onChange={event => onSelectCampaign(event.currentTarget.value)}
        >
          <option value="">No campaign (global policy)</option>
          {campaigns.map(campaign => <option key={campaign.id} value={campaign.id}>
            {campaign.name}: {campaign.documentPolicyLabel}
          </option>)}
        </select>
      </label>
      <p className="muted">A linked campaign pins its saved configuration version for this request. Global safety limits, review and submission-off rules still apply.</p>
    </div>}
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
    {hasDocumentShortcuts && <div className="job-application-doc-shortcuts" role="group" aria-label="Document generation actions">
      <div className="job-application-action-row">
        {onGenerateResume && <button type="button" className="ui-button ui-button-quiet"
          disabled={documentShortcutsDisabled}
          onClick={onGenerateResume}>Generate Resume</button>}
        {onGenerateCoverLetter && <button type="button" className="ui-button ui-button-quiet"
          disabled={documentShortcutsDisabled}
          onClick={onGenerateCoverLetter}>Generate Cover Letter</button>}
      </div>
      <p className="muted">Opens the review-first resume PDF page-fit or read-only cover letter preview section above.</p>
    </div>}
    <p className="muted">Distinct routes are resolved by employer and requisition; duplicate postings are prepared once.</p>
  </section>;
}
