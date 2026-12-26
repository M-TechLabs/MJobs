import React, { useEffect, useState } from 'react';
import { api } from './api';
import { Button, EmptyState, ErrorState, SkeletonRows, StatusChip } from './ui/components';
import './analytics.css';

type TimelinePoint = {date: string; count: number};
type Rate = {value: number | null; numerator: number; denominator: number};
type SourceMetric = {
  source_id: string;
  source: string;
  jobs: number;
  jobs_with_applications: number;
  application_rate: number | null;
};
export type AnalyticsReport = {
  profile_id: string;
  window_days: number;
  window_start: string;
  window_end: string;
  jobs: {total: number; timeline: TimelinePoint[]};
  applications: {total: number; timeline: TimelinePoint[]};
  confirmations_reported_by_you?: number;
  source_effectiveness: SourceMetric[];
  company_source_effectiveness: SourceMetric[];
  source_attribution_coverage: {
    jobs_with_global_source: number;
    jobs_without_global_source: number;
    jobs_with_company_source: number;
    jobs_without_company_source: number;
  };
  average_match: {value: number | null; sample_size: number};
  interview_rate: Rate;
  rejection_rate: Rate;
  salary_distribution: {
    currency: string;
    period: string;
    sample_size: number;
    minimum: number;
    median: number;
    maximum: number;
  }[];
  ats_success_rate: Rate;
  manual_intervention_rate: Rate;
  attribution_note: string;
};

type Status = 'loading' | 'ready' | 'error';
type AnalyticsRequest = (path: string) => Promise<AnalyticsReport>;
const defaultAnalyticsRequest: AnalyticsRequest = path => api<AnalyticsReport>(path);

function percent(value: number | null): string {
  return value === null ? 'Not enough recorded data' : `${value.toFixed(1)}%`;
}

function amount(value: number, currency: string): string {
  if (!/^[A-Z]{3}$/.test(currency)) return `${Math.round(value).toLocaleString()} ${currency}`;
  try {
    return new Intl.NumberFormat(undefined, {
      style: 'currency', currency, maximumFractionDigits: 0,
    }).format(value);
  } catch {
    return `${Math.round(value).toLocaleString()} ${currency}`;
  }
}

function SummaryMetric({
  title,
  value,
  description,
  unknown = false,
  accent = false,
}: {
  title: string;
  value: string;
  description: string;
  unknown?: boolean;
  accent?: boolean;
}) {
  const valueClass = [
    'analytics-summary-value',
    'num',
    unknown ? 'is-unknown' : '',
    accent && !unknown ? 'is-accent' : '',
  ].filter(Boolean).join(' ');
  return <article className="analytics-summary-item" aria-label={title}>
    <h4>{title}</h4>
    <strong className={valueClass}>{value}</strong>
    <p>{description}</p>
  </article>;
}

function RateMetric({title, rate, basis}: {title: string; rate: Rate; basis: string}) {
  return <SummaryMetric
    title={title}
    value={percent(rate.value)}
    unknown={rate.value === null}
    description={`${rate.numerator} of ${rate.denominator} · ${basis}`}
  />;
}

function Timeline({title, points}: {title: string; points: TimelinePoint[]}) {
  const active = points.filter(point => point.count > 0);
  const maxCount = active.reduce((max, point) => Math.max(max, point.count), 1);
  return <section className="analytics-subsection" aria-label={title}>
    <div className="analytics-subsection-head">
      <h4>{title}</h4>
      {active.length > 0 && <span className="analytics-subsection-meta num">{active.length} active day{active.length === 1 ? '' : 's'}</span>}
    </div>
    {!active.length
      ? <p className="analytics-empty-inline">No recorded activity in this window.</p>
      : <ol className="analytics-timeline" aria-label={`${title} daily counts`}>
          {active.map(point => {
            const width = Math.max(4, Math.round((point.count / maxCount) * 100));
            return <li key={point.date}>
              <span className="analytics-timeline-label">
                <time dateTime={point.date}>{point.date}</time> · <span className="num">{point.count}</span>
              </span>
              <span className="analytics-timeline-bar-track" aria-hidden="true">
                <span className="analytics-timeline-bar-fill" style={{width: `${width}%`}}/>
              </span>
            </li>;
          })}
        </ol>}
  </section>;
}

function SourceTable({title, rows, unattributedJobs}: {
  title: string;
  rows: SourceMetric[];
  unattributedJobs: number;
}) {
  return <section className="analytics-subsection" aria-label={title}>
    <div className="analytics-subsection-head">
      <h4>{title}</h4>
      {unattributedJobs > 0 && <StatusChip variant="attribute">{unattributedJobs} unattributed</StatusChip>}
    </div>
    {!rows.length && unattributedJobs === 0
      ? <p className="analytics-empty-inline">No jobs are recorded in this window.</p>
      : !rows.length
        ? <p className="analytics-empty-inline">Source attribution is unavailable for {unattributedJobs} job{unattributedJobs === 1 ? '' : 's'}; effectiveness is unknown.</p>
        : <div
            className="analytics-table-scroll table-scroll"
            role="region"
            aria-label={title === 'Source effectiveness'
              ? 'Scrollable source table'
              : 'Scrollable company source table'}
            tabIndex={0}
          >
            <table className="analytics-table">
              <thead><tr>
                <th scope="col">Source</th>
                <th scope="col" className="analytics-col-num">Jobs</th>
                <th scope="col" className="analytics-col-num">Jobs with applications</th>
                <th scope="col" className="analytics-col-num">Application rate</th>
              </tr></thead>
              <tbody>{rows.map(row => <tr key={row.source_id}>
                <th scope="row">{row.source}</th>
                <td className="analytics-col-num num">{row.jobs}</td>
                <td className="analytics-col-num num">{row.jobs_with_applications}</td>
                <td className="analytics-col-num num">{percent(row.application_rate)}</td>
              </tr>)}</tbody>
            </table>
          </div>}
    {rows.length > 0 && unattributedJobs > 0 &&
      <p className="analytics-note">Source attribution is unavailable for {unattributedJobs} job{unattributedJobs === 1 ? '' : 's'}; effectiveness for those jobs is unknown.</p>}
    <p className="analytics-note">Application rate is jobs with applications divided by attributed jobs in this window. A job can appear under more than one source.</p>
  </section>;
}

export function AnalyticsDashboard({status, report, error, onRetry}: {
  status: Status;
  report?: AnalyticsReport | null;
  error?: string;
  onRetry?: () => void;
}) {
  if (status === 'loading') {
    return <section className="analytics-section" aria-busy="true" aria-label="Analytics">
      <header className="analytics-page-header">
        <div><h2>Analytics</h2><p className="analytics-loading-label" role="status">Loading profile analytics…</p></div>
      </header>
      <SkeletonRows count={4}/>
    </section>;
  }
  if (status === 'error') {
    return <section className="analytics-section" aria-label="Analytics">
      <header className="analytics-page-header"><div><h2>Analytics</h2></div></header>
      <ErrorState
        title="Analytics unavailable"
        problem={error || 'Analytics could not be loaded. Try again.'}
        recovery="Check that the local workspace service is running, then retry."
        action={onRetry && <Button variant="secondary" onClick={onRetry}>Retry analytics</Button>}
      />
    </section>;
  }
  if (!report) {
    return <section className="analytics-section" aria-label="Analytics">
      <header className="analytics-page-header"><div><h2>Analytics</h2></div></header>
      <EmptyState
        title="No profile selected"
        reason="Select a profile to view its analytics."
      />
    </section>;
  }

  return <section className="analytics-section" aria-labelledby="analytics-heading">
    <header className="analytics-page-header">
      <div>
        <h2 id="analytics-heading">Analytics</h2>
        <p>Profile activity over the last {report.window_days} days.</p>
      </div>
      <div className="analytics-header-actions">
        <StatusChip variant="attribute">Last {report.window_days} days</StatusChip>
        {onRetry && <Button variant="secondary" size="small" onClick={onRetry}>Refresh</Button>}
      </div>
    </header>

    <div className="analytics-summary-grid">
      <section className="analytics-summary-group" aria-labelledby="analytics-outcomes-heading">
        <h3 id="analytics-outcomes-heading" className="analytics-group-heading">Outcomes</h3>
        <div className="analytics-summary-items">
          <RateMetric title="Interview rate" rate={report.interview_rate} basis="user-reported pipeline outcomes"/>
          <RateMetric title="Rejection rate" rate={report.rejection_rate} basis="user-reported pipeline outcomes"/>
          <RateMetric title="ATS success rate" rate={report.ats_success_rate} basis="confirmed or unconfirmed submission outcomes"/>
          {report.confirmations_reported_by_you !== undefined && <SummaryMetric
            title="Confirmations reported by you"
            value={String(report.confirmations_reported_by_you)}
            description="Active reports for applications created in this window. Reports do not affect ATS success."
          />}
          <RateMetric title="Manual-intervention rate" rate={report.manual_intervention_rate} basis="applications with recorded attempts"/>
        </div>
      </section>

      <section className="analytics-summary-group" aria-labelledby="analytics-activity-heading">
        <h3 id="analytics-activity-heading" className="analytics-group-heading">Activity and match</h3>
        <div className="analytics-summary-items">
          <SummaryMetric
            title="Jobs discovered"
            value={String(report.jobs.total)}
            description="Recorded for this profile."
          />
          <SummaryMetric
            title="Applications created"
            value={String(report.applications.total)}
            description="Preparation records created in this window."
          />
          <SummaryMetric
            title="Average match"
            value={report.average_match.value === null ? 'Not enough recorded data' : `${report.average_match.value.toFixed(1)} / 100`}
            unknown={report.average_match.value === null}
            accent={report.average_match.value !== null && report.average_match.value >= 75}
            description={`${report.average_match.sample_size} current-profile-version scores.`}
          />
        </div>
      </section>
    </div>

    <section className="analytics-details" aria-labelledby="analytics-details-heading">
      <h3 id="analytics-details-heading" className="analytics-group-heading">Supporting details</h3>

      <div className="analytics-split">
        <Timeline title="Jobs over time" points={report.jobs.timeline}/>
        <Timeline title="Applications over time" points={report.applications.timeline}/>
      </div>

      <div className="analytics-split">
        <SourceTable
          title="Source effectiveness"
          rows={report.source_effectiveness}
          unattributedJobs={report.source_attribution_coverage.jobs_without_global_source}
        />
        <SourceTable
          title="Company-source effectiveness"
          rows={report.company_source_effectiveness}
          unattributedJobs={report.source_attribution_coverage.jobs_without_company_source}
        />
      </div>

      <section className="analytics-subsection analytics-subsection-standalone" aria-label="Salary distribution">
        <div className="analytics-subsection-head">
          <h4>Salary distribution</h4>
          <span className="analytics-subsection-meta">Grouped by reported currency and pay period</span>
        </div>
        {!report.salary_distribution.length
          ? <p className="analytics-empty-inline">No jobs with a parseable salary are recorded in this window.</p>
          : <div
              className="analytics-table-scroll table-scroll"
              role="region"
              aria-label="Scrollable salary table"
              tabIndex={0}
            >
              <table className="analytics-table">
                <thead><tr>
                  <th scope="col">Currency</th>
                  <th scope="col">Pay period</th>
                  <th scope="col" className="analytics-col-num">Jobs with salary</th>
                  <th scope="col" className="analytics-col-num">Observed range</th>
                  <th scope="col" className="analytics-col-num">Median midpoint</th>
                </tr></thead>
                <tbody>{report.salary_distribution.map(row => <tr key={`${row.currency}:${row.period}`}>
                  <th scope="row">{row.currency}</th>
                  <td>{row.period}</td>
                  <td className="analytics-col-num num">{row.sample_size}</td>
                  <td className="analytics-col-num num">{amount(row.minimum, row.currency)} – {amount(row.maximum, row.currency)}</td>
                  <td className="analytics-col-num num">{amount(row.median, row.currency)}</td>
                </tr>)}</tbody>
              </table>
            </div>}
        <p className="analytics-note">Salary values remain grouped by reported currency and pay period; values are not converted.</p>
      </section>

      <p className="analytics-note">{report.attribution_note}</p>
    </section>
  </section>;
}

export function AnalyticsConnected({profileId, request = defaultAnalyticsRequest}: {
  profileId: string;
  request?: AnalyticsRequest;
}) {
  const [status, setStatus] = useState<Status>('loading');
  const [report, setReport] = useState<AnalyticsReport | null>(null);
  const [error, setError] = useState('');
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    let current = true;
    if (!profileId) {
      setReport(null);
      setStatus('ready');
      setError('');
      return () => { current = false; };
    }
    setStatus('loading');
    setError('');
    void request(`/profiles/${encodeURIComponent(profileId)}/analytics?days=90`)
      .then(value => {
        if (current) {
          setReport(value);
          setStatus('ready');
        }
      })
      .catch(reason => {
        if (current) {
          setReport(null);
          setError(reason instanceof Error ? reason.message : 'Analytics could not be loaded. Try again.');
          setStatus('error');
        }
      });
    return () => { current = false; };
  }, [profileId, request, retry]);

  return <AnalyticsDashboard status={status} report={report} error={error} onRetry={() => setRetry(value => value + 1)}/>;
}
