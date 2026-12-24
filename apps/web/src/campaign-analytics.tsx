import {useEffect, useState, type FormEvent} from 'react';
import {api} from './api';

export type CampaignConfiguration = {
  id: string;
  name: string;
  criteria: Record<string, unknown>;
  source_ids: string[];
  updated_at: string;
};
export type CampaignFunnelMatch = {
  job_id: string;
  evaluated_at: string;
  score: number;
};
export type CampaignFunnelApplication = {
  application_id: string;
  job_id: string;
  created_at: string | null;
  state: string;
  target: string;
  lineage_status: 'ATTRIBUTED' | 'MISSING' | 'AMBIGUOUS' | 'INVALID';
  campaign_configuration_version: string | null;
};
export type CampaignFunnelEvent = {
  application_id: string;
  record_kind: 'PIPELINE_STATUS' | 'OBSERVED_OUTCOME';
  kind: string;
  occurred_at: string;
  attribution: string;
};
export type CampaignDrilldown = {
  qualified_matches: CampaignFunnelMatch[];
  applications: CampaignFunnelApplication[];
  responses: CampaignFunnelEvent[];
  interviews: CampaignFunnelEvent[];
  outcomes: {
    offers: CampaignFunnelEvent[];
    rejections: CampaignFunnelEvent[];
    withdrawals: CampaignFunnelEvent[];
  };
  truncated: boolean;
};
export type CampaignAnalyticsReport = {
  profile_id: string;
  window: {start_at: string | null; end_at: string | null};
  campaigns: {
    campaign_id: string | null;
    campaign_name: string | null;
    source: string;
    sample_sizes: {
      search_runs: number;
      runs_with_new_job_counts: number;
      runs_missing_new_job_counts: number;
      match_batches: number;
      match_results: number;
      applications: number;
      raw_application_events: number;
      deduplicated_application_events: number;
      outcome_unknown: number;
    };
    known_new_jobs: number;
    discovered_jobs: number | null;
    qualified_matches: number | null;
    applications: number;
    responses: number;
    interviews: number;
    outcomes: {offers: number; rejections: number; withdrawals: number; unknown: number};
    configurations: CampaignConfiguration[];
    time_series: {date: string; search_runs: number; runs_with_new_job_counts: number; known_new_jobs: number; discovered_jobs: number | null}[];
    attribution_coverage: 'DISCOVERY_ONLY' | 'DISCOVERY_AND_FUNNEL' | 'UNATTRIBUTED';
    drilldown: CampaignDrilldown;
  }[];
  limitations: string[];
};
type Request = (path: string) => Promise<CampaignAnalyticsReport>;
const defaultRequest: Request = path => api<CampaignAnalyticsReport>(path);

function apiWindowBound(value?: string): string | null {
  if (!value) return null;
  const milliseconds = Date.parse(value);
  if (!Number.isFinite(milliseconds)) return null;
  const fraction = value.match(/T\d{2}:\d{2}:\d{2}(?:\.(\d+))?/i)?.[1] || '';
  return `${new Date(milliseconds).toISOString().slice(0, 19)}.${fraction.slice(0, 6).padEnd(6, '0')}+00:00`;
}

const UTC_DATE = /^\d{4}-\d{2}-\d{2}$/;

function validUtcDate(value: string): boolean {
  if (!UTC_DATE.test(value)) return false;
  const [year, month, day] = value.split('-').map(Number);
  const date = new Date(Date.UTC(year, month - 1, day));
  return date.getUTCFullYear() === year && date.getUTCMonth() === month - 1 && date.getUTCDate() === day;
}

function utcDayBound(day: string, end: boolean): string {
  return `${day}T${end ? '23:59:59.999999' : '00:00:00'}Z`;
}

function stableConfigurationValue(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(stableConfigurationValue).join(',')}]`;
  if (value !== null && typeof value === 'object') {
    const record = value as Record<string, unknown>;
    return `{${Object.keys(record).sort().map(key => `${JSON.stringify(key)}:${stableConfigurationValue(record[key])}`).join(',')}}`;
  }
  return JSON.stringify(value) ?? 'null';
}

export function campaignConfigurationKey(configuration: CampaignConfiguration): string {
  return stableConfigurationValue(configuration);
}

export function CampaignAnalytics({profileId, startAt, endAt, request = defaultRequest}: {
  profileId: string; startAt?: string; endAt?: string; request?: Request;
}) {
  const [report, setReport] = useState<CampaignAnalyticsReport | null>(null);
  const [state, setState] = useState<'idle'|'loading'|'ready'|'error'>('idle');
  const [retry, setRetry] = useState(0);
  const [startDate, setStartDate] = useState('');
  const [endDate, setEndDate] = useState('');
  const [appliedStart, setAppliedStart] = useState('');
  const [appliedEnd, setAppliedEnd] = useState('');
  const [validationError, setValidationError] = useState('');
  const controlled = startAt !== undefined || endAt !== undefined;
  const effectiveStart = controlled ? startAt : (appliedStart ? utcDayBound(appliedStart, false) : undefined);
  const effectiveEnd = controlled ? endAt : (appliedEnd ? utcDayBound(appliedEnd, true) : undefined);
  useEffect(() => {
    setValidationError('');
  }, [profileId]);
  useEffect(() => {
    let current = true;
    setReport(null);
    if (!profileId) { setState('idle'); return () => {current = false;}; }
    setState('loading');
    const params = new URLSearchParams();
    if (effectiveStart) params.set('start_at', effectiveStart);
    if (effectiveEnd) params.set('end_at', effectiveEnd);
    const query = params.toString();
    const path = `/profiles/${encodeURIComponent(profileId)}/campaign-analytics${query ? `?${query}` : ''}`;
    void request(path).then(value => {
      if (!current) return;
      if (value.profile_id !== profileId || value.window.start_at !== apiWindowBound(effectiveStart)
        || value.window.end_at !== apiWindowBound(effectiveEnd)) throw new Error('Campaign analytics scope mismatch');
      setReport(value); setState('ready');
    }).catch(() => {if (current) {setReport(null); setState('error');}});
    return () => {current = false;};
  }, [profileId, effectiveStart, effectiveEnd, request, retry]);

  function applyWindow(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!profileId) return;
    if ((startDate && !validUtcDate(startDate)) || (endDate && !validUtcDate(endDate))) {
      setValidationError('Enter valid UTC dates in YYYY-MM-DD format.');
      return;
    }
    if (startDate && endDate && startDate > endDate) {
      setValidationError('The UTC start date must be on or before the UTC end date.');
      return;
    }
    setValidationError('');
    setAppliedStart(startDate);
    setAppliedEnd(endDate);
  }

  function resetWindow() {
    setStartDate('');
    setEndDate('');
    setAppliedStart('');
    setAppliedEnd('');
    setValidationError('');
  }

  const requestedStart = apiWindowBound(effectiveStart);
  const requestedEnd = apiWindowBound(effectiveEnd);
  const visible = report?.profile_id === profileId
    && report.window.start_at === requestedStart && report.window.end_at === requestedEnd ? report : null;
  return <section className="panel" aria-label="Campaign analytics" aria-busy={state === 'loading'}>
    <h2>Campaign analytics</h2>
    {!controlled && <form className="toolbar" onSubmit={applyWindow} aria-label="Campaign analytics time window">
      <label>UTC start date<input aria-label="Campaign analytics start date" type="date" value={startDate} disabled={!profileId}
        onChange={event => {setStartDate(event.target.value); setValidationError('');}}/></label>
      <label>UTC end date<input aria-label="Campaign analytics end date" type="date" value={endDate} disabled={!profileId}
        onChange={event => {setEndDate(event.target.value); setValidationError('');}}/></label>
      <button type="submit" className="quiet" disabled={!profileId}>Apply dates</button>
      <button type="button" className="quiet" disabled={!profileId} onClick={resetWindow}>Reset dates</button>
    </form>}
    {!controlled && <p className="muted">Choose UTC calendar days; the start and end bounds are inclusive. Reset shows all available history through now.</p>}
    {validationError && <p role="alert">{validationError}</p>}
    {!profileId && <p>Select a profile to view its campaign analytics.</p>}
    {profileId && state === 'loading' && <p role="status">Loading campaign analytics…</p>}
    {profileId && state === 'error' && <div role="alert"><p>Campaign analytics could not be loaded for this profile.</p><button type="button" onClick={() => setRetry(value => value + 1)}>Retry campaign analytics</button></div>}
    {visible && <>
      <p>Profile-scoped saved-search discovery records. Window: {visible.window.start_at || 'all available history'} through {visible.window.end_at || 'now'}.</p>
      {!visible.campaigns.length && <p>No campaign events are recorded in this window.</p>}
      {visible.campaigns.map((campaign, index) => <article className="fact" key={`${campaign.campaign_id || 'unattributed'}:${campaign.source}:${index}`}>
        <h3>{campaign.campaign_name || (campaign.campaign_id ? 'Campaign name unavailable' : 'Unattributed saved search')}</h3>
        <p>Source: {campaign.source}</p>
        <p>Search runs: {campaign.sample_sizes.search_runs}. Runs with job counts: {campaign.sample_sizes.runs_with_new_job_counts} of {campaign.sample_sizes.search_runs}; missing counts: {campaign.sample_sizes.runs_missing_new_job_counts}.</p>
        <p>Known newly discovered jobs: {campaign.known_new_jobs}. {campaign.discovered_jobs === null ? 'Complete discovered-job total is unknown because some runs have no count.' : `Discovered jobs: ${campaign.discovered_jobs}.`}</p>
        <p>{campaign.qualified_matches === null ? 'Qualified matches: unknown (no captured campaign match batches in this window).' : `Qualified matches: ${campaign.qualified_matches} from ${campaign.sample_sizes.match_results} captured match results.`}</p>
        <p>Applications: {campaign.applications}; responses: {campaign.responses}; interviews: {campaign.interviews}; outcomes: {campaign.outcomes.offers} offers, {campaign.outcomes.rejections} rejections, {campaign.outcomes.withdrawals} withdrawals, {campaign.outcomes.unknown} unknown.</p>
        {campaign.configurations.length > 0 && <section aria-label="Historical campaign configuration"><h4>Captured campaign configuration</h4><ul>{campaign.configurations.map(config => <li key={campaignConfigurationKey(config)}><strong>{config.name}</strong> · version captured <time>{config.updated_at}</time><pre>{JSON.stringify(config, null, 2)}</pre></li>)}</ul></section>}
        <section aria-label="Daily campaign event totals"><h4>Daily discovery counts</h4>{campaign.time_series.length ? <ul>{campaign.time_series.map(day => <li key={day.date}>{day.date}: {day.search_runs} runs; {day.runs_with_new_job_counts} counted; {day.discovered_jobs === null ? `${day.known_new_jobs} known jobs, total unknown` : `${day.discovered_jobs} jobs`}</li>)}</ul> : <p>No daily events in this window.</p>}</section>
        <section aria-label="Funnel drill-through"><h4>Funnel drill-through</h4>
          <p>{campaign.drilldown.truncated ? 'Deduplicated records counted above; the displayed drill-through list is truncated.' : 'Deduplicated records counted above.'}</p>
          {campaign.drilldown.qualified_matches.length + campaign.drilldown.applications.length + campaign.drilldown.responses.length + campaign.drilldown.interviews.length + campaign.drilldown.outcomes.offers.length + campaign.drilldown.outcomes.rejections.length + campaign.drilldown.outcomes.withdrawals.length === 0
            ? <p>No attributed funnel records in this window.</p>
            : <ul>
              {campaign.drilldown.qualified_matches.map((record, index) => <li key={`match:${index}:${record.job_id}:${record.evaluated_at}`}>Qualified match · job {record.job_id} · score {record.score} · evaluated {record.evaluated_at}</li>)}
              {campaign.drilldown.applications.map((record, index) => <li key={`application:${index}:${record.application_id}`}>Application · {record.application_id} · job {record.job_id} · {record.lineage_status} · created {record.created_at || 'unknown'}</li>)}
              {campaign.drilldown.responses.map((record, index) => <li key={`response:${index}:${record.application_id}:${record.occurred_at}`}>Response · {record.application_id} · {record.kind} · {record.occurred_at}</li>)}
              {campaign.drilldown.interviews.map((record, index) => <li key={`interview:${index}:${record.application_id}:${record.occurred_at}`}>Interview · {record.application_id} · {record.kind} · {record.occurred_at}</li>)}
              {campaign.drilldown.outcomes.offers.map((record, index) => <li key={`offer:${index}:${record.application_id}:${record.occurred_at}`}>Offer · {record.application_id} · {record.kind} · {record.occurred_at}</li>)}
              {campaign.drilldown.outcomes.rejections.map((record, index) => <li key={`rejection:${index}:${record.application_id}:${record.occurred_at}`}>Rejection · {record.application_id} · {record.kind} · {record.occurred_at}</li>)}
              {campaign.drilldown.outcomes.withdrawals.map((record, index) => <li key={`withdrawal:${index}:${record.application_id}:${record.occurred_at}`}>Withdrawal · {record.application_id} · {record.kind} · {record.occurred_at}</li>)}
            </ul>}
        </section>
        <p>{campaign.attribution_coverage === 'DISCOVERY_ONLY' ? 'Campaign attribution covers discovery runs only.' : campaign.attribution_coverage === 'DISCOVERY_AND_FUNNEL' ? 'Campaign attribution includes explicit downstream lineage records.' : 'This activity is unattributed to a campaign; records without deterministic campaign lineage are shown here as unknown/unattributed.'}</p>
      </article>)}
      <ul>{visible.limitations.map((item, index) => <li key={`${index}:${item}`}>{item}</li>)}</ul>
    </>}
  </section>;
}
