import React, { useId } from 'react';
import { formatJobSalarySummary, type JobSalaryData } from './job-salary';
import { type SelectableCardFooterItem, type SelectableCardProps } from './selectable-card';
import { JobRouteProvenance, type JobRouteProvenanceProps } from './job-route-provenance';
import { BulkSelectCheckbox } from './bulk-actions';
import { Icon } from './icons';
import { formatMatchScore } from './match-category';
import { hasValidMatchScore, matchScoreReason, type MatchComponents } from './match-score-reason';
import './job-card.css';

type JobCardRoute = {
  id?: string;
  provider?: string;
  authority?: string;
  adapter_knowledge?: {
    provider?: string | null;
    adapter_status?: string;
    external_submission_enabled?: boolean;
  };
};

export type JobCardData = JobSalaryData & {
  id: string;
  title: string;
  company: string;
  location?: string | null;
  remote_type?: string | null;
  match_score?: number | null;
  match_components?: MatchComponents | null;
  posting_count?: number | null;
  posting_sources?: string[];
  routes?: JobCardRoute[];
  attributes?: JobSalaryData['attributes'] & {reported_posted_at?: string | null};
};

export type JobCardProps = {
  job: JobCardData;
  applicationStatus?: string | null;
  now?: Date;
  footerItems?: readonly SelectableCardFooterItem[];
  provenance?: JobRouteProvenanceProps;
  selected?: boolean;
  bulkSelection?: SelectableCardProps['bulkSelection'];
  profileSelected?: boolean;
  onActivate: () => void;
};

type Capability = 'FIXTURE_ONLY' | 'UNSUPPORTED' | 'REVIEW_REQUIRED' | 'UNKNOWN';

function displayRemote(value: string | null | undefined): string {
  const labels: Record<string, string> = {
    REMOTE: 'Remote',
    REMOTE_US: 'Remote (US)',
    REMOTE_WORLDWIDE: 'Remote (worldwide)',
    REMOTE_COUNTRY: 'Remote (country restricted)',
    REMOTE_SPECIFIC_STATES: 'Remote (state restricted)',
    HYBRID: 'Hybrid',
    ONSITE: 'On-site',
  };
  return value ? labels[value.toUpperCase()] || 'Unknown' : 'Unknown';
}

export function formatPostedAge(value: string | null | undefined, now = new Date()): string {
  if (!value) return 'Unknown';
  const postedAt = Date.parse(value);
  const elapsedMs = now.getTime() - postedAt;
  if (!Number.isFinite(postedAt) || elapsedMs < 0) return 'Unknown';
  if (elapsedMs < 60_000) return 'Just now';
  const minutes = Math.floor(elapsedMs / 60_000);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  return `${Math.floor(hours / 24)}d ago`;
}

function isNewPosting(value: string | null | undefined, now = new Date()): boolean {
  if (!value) return false;
  const postedAt = Date.parse(value);
  const elapsedMs = now.getTime() - postedAt;
  return Number.isFinite(postedAt) && elapsedMs >= 0 && elapsedMs <= 24 * 60 * 60 * 1000;
}

function sourceCount(job: JobCardData): number {
  if (Array.isArray(job.posting_sources)) {
    return new Set(job.posting_sources.map(source => source.trim().toLowerCase()).filter(Boolean)).size;
  }
  return typeof job.posting_count === 'number' && Number.isFinite(job.posting_count)
    ? Math.max(0, Math.floor(job.posting_count)) : 0;
}

function applicationCapability(routes: JobCardRoute[] = []): {label: string; statuses: Capability[]} {
  const known = new Set<Capability>(['FIXTURE_ONLY', 'UNSUPPORTED', 'REVIEW_REQUIRED', 'UNKNOWN']);
  const statuses = [...new Set(routes.map(route => route.adapter_knowledge?.adapter_status)
    .filter((value): value is Capability => typeof value === 'string' && known.has(value as Capability)))];
  if (!statuses.length) return {label: 'Unknown', statuses: ['UNKNOWN']};
  const labels: Record<Capability, string> = {
    FIXTURE_ONLY: 'Fixture only',
    UNSUPPORTED: 'Unsupported',
    REVIEW_REQUIRED: 'Review required',
    UNKNOWN: 'Unknown',
  };
  return {label: statuses.map(status => labels[status]).join('; '), statuses};
}

function applicationStatusLabel(status: string | null | undefined): string | null {
  if (!status) return null;
  const label = status === 'APPLIED'
    ? 'Applied'
    : status.split('_').map(word => word[0] + word.slice(1).toLowerCase()).join(' ');
  return `${label} (reported)`;
}

function verifiedATS(routes: JobCardRoute[] = []): string | null {
  const providers = [...new Set(routes.filter(route => route.authority === 'VERIFIED_ATS')
    .map(route => route.adapter_knowledge?.provider || route.provider)
    .filter((provider): provider is string => typeof provider === 'string' && !!provider.trim()))];
  if (!providers.length) return null;
  return `${providers.map(provider => provider.split(/[-_]/).map(part =>
    part ? part[0].toUpperCase() + part.slice(1) : part).join(' ')).join(', ')} (verified)`;
}

export function matchGradeLevel(score: number | null | undefined): 0 | 1 | 2 | 3 {
  if (typeof score !== 'number' || !Number.isFinite(score) || score < 0 || score > 100) return 0;
  if (score >= 85) return 3;
  if (score >= 65) return 2;
  if (score >= 40) return 1;
  return 0;
}

export function moveJobsListFocus(event: React.KeyboardEvent<HTMLElement>): boolean {
  if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return false;
  if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return false;
  const rows = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>('.job-card'));
  if (!rows.length) return false;
  const currentIndex = rows.findIndex(row => row === event.currentTarget.ownerDocument.activeElement);
  if (currentIndex < 0) return false;
  let nextIndex = currentIndex;
  if (event.key === 'ArrowDown') nextIndex = Math.min(rows.length - 1, currentIndex + 1);
  else if (event.key === 'ArrowUp') nextIndex = Math.max(0, currentIndex - 1);
  else if (event.key === 'Home') nextIndex = 0;
  else if (event.key === 'End') nextIndex = rows.length - 1;
  if (nextIndex === currentIndex) return false;
  event.preventDefault();
  rows[nextIndex].focus();
  return true;
}

function formatCompactSalary(job: JobCardData): {text: string; provenance?: string; title?: string; missing: boolean} {
  const full = formatJobSalarySummary(job);
  if (!full) return {text: 'Not reported', missing: true};
  const colon = full.indexOf(':');
  if (colon < 0) return {text: full, title: full, missing: false};
  const rawProvenance = full.slice(0, colon).trim().toLowerCase();
  const provenance = rawProvenance.includes('estimated')
    ? 'Estimated (not employer-confirmed)'
    : rawProvenance.includes('source-reported')
      ? 'Source-reported (not verified)'
      : 'Provenance not specified';
  return {text: full.slice(colon + 1).trim(), provenance, title: full, missing: false};
}

export function JobCard({
  job,
  applicationStatus,
  now,
  footerItems = [],
  provenance,
  selected = false,
  bulkSelection,
  profileSelected = true,
  onActivate,
}: JobCardProps) {
  const rowId = useId();
  const companyId = `${rowId}-company`;
  const titleId = `${rowId}-title`;
  const gradeId = `${rowId}-grade`;
  const payId = `${rowId}-pay`;
  const metaId = `${rowId}-meta`;
  const provenanceId = `${rowId}-provenance`;

  const postedAge = formatPostedAge(job.attributes?.reported_posted_at, now);
  const recentPosting = isNewPosting(job.attributes?.reported_posted_at, now);
  const remote = displayRemote(job.remote_type);
  const locationText = job.location?.trim() || 'Location unknown';
  const sourceTotal = sourceCount(job);
  const validScore = hasValidMatchScore(job.match_score);
  const gradeLevel = matchGradeLevel(job.match_score);
  const score = formatMatchScore(job.match_score) ?? 'Unscored';
  const scoreReason = matchScoreReason(job.match_score, job.match_components, profileSelected);
  const salary = formatCompactSalary(job);
  const capability = applicationCapability(job.routes);
  const hasDirectEmployer = (job.routes || []).some(route =>
    route.authority === 'VERIFIED_EMPLOYER' || route.authority === 'DIRECT_EMPLOYER');
  const atsLabel = verifiedATS(job.routes);
  const statusLabel = applicationStatusLabel(applicationStatus);

  const chips: {text: string; tone: 'attribute' | 'current' | 'stale'}[] = [];
  if (recentPosting) chips.push({text: 'New', tone: 'current'});
  if (remote !== 'Unknown') chips.push({text: remote, tone: 'attribute'});
  if (hasDirectEmployer) chips.push({text: 'Direct employer', tone: 'current'});
  if (capability.statuses.includes('REVIEW_REQUIRED')) chips.push({text: 'Review required', tone: 'stale'});
  if (atsLabel) chips.push({text: atsLabel, tone: 'current'});
  if (statusLabel) chips.push({text: statusLabel, tone: 'attribute'});

  const descriptionIds = [gradeId, payId, metaId];
  if (provenance) descriptionIds.push(provenanceId);

  const sourceLine = footerItems.length > 0
    ? footerItems.map(item => item.text).join(' · ')
    : `${sourceTotal} source${sourceTotal === 1 ? '' : 's'}`;

  const rowButton = <button
    type="button"
    data-job-id={job.id}
    className={`job-card job-ledger-row${selected ? ' selected is-selected' : ''}`}
    aria-labelledby={`${companyId} ${titleId}`}
    aria-describedby={descriptionIds.join(' ')}
    aria-current={selected || undefined}
    onClick={onActivate}
  >
    <span className="job-ledger-check" aria-hidden="true">
      {selected ? <Icon name="check" size={15}/> : null}
    </span>
    <span className="job-ledger-cell job-ledger-primary">
      <span className="job-card-company" id={companyId}>{job.company}</span>
      <span className="job-card-title" id={titleId}>{job.title}</span>
      <span className="job-ledger-location muted">{locationText}</span>
      {chips.length > 0 && <span className="job-ledger-chips">
        {chips.map((chip, index) => <span className={`job-ledger-chip is-${chip.tone}`} key={`${chip.tone}-${chip.text}-${index}`}>{chip.text}</span>)}
      </span>}
    </span>
    <span className={`job-ledger-cell job-ledger-grade${scoreReason ? ' has-reason' : ''}`} id={gradeId}>
      <span className="job-ledger-score-row">
        <span className="grade-meter" role="img" aria-label={validScore ? `Grade level ${gradeLevel} of 3` : 'Not scored'}>
          {[1, 2, 3].map(level => <i key={level} className={level <= gradeLevel ? 'is-filled' : undefined}/>)}
        </span>
        <span className={`score num${validScore ? '' : ' is-unscored'}`}>{score}</span>
      </span>
      {scoreReason && <span className={`job-ledger-score-reason is-${scoreReason.code.toLowerCase()}`}>{scoreReason.card}</span>}
    </span>
    <span className={`job-ledger-cell job-ledger-pay num${salary.missing ? ' is-missing' : ''}`} id={payId} title={salary.title}>
      <span className="job-ledger-mobile-label">Pay</span>
      <span>{salary.text}</span>
      {salary.provenance && <span className="job-ledger-pay-provenance muted">{salary.provenance}</span>}
    </span>
    <span className="job-ledger-cell job-ledger-source" id={metaId}>
      <span className="job-ledger-source-line">{sourceLine}</span>
      <span className="job-ledger-age muted num">Posted {postedAge}</span>
      {provenance && <span className="job-ledger-provenance" id={provenanceId}>
        <JobRouteProvenance {...provenance} />
      </span>}
    </span>
  </button>;

  if (!bulkSelection) return rowButton;
  return <div className={`bulk-selectable-card job-ledger-item${selected ? ' is-selected' : ''}`}>
    <BulkSelectCheckbox
      id={bulkSelection.id}
      label={`${job.company} ${job.title}`}
      selected={bulkSelection.selected}
      disabled={bulkSelection.disabled}
      onChange={(_, next) => bulkSelection.onChange(next)}
    />
    {rowButton}
  </div>;
}
