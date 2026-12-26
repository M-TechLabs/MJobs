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
  event_id: string;
  application_id: string;
  record_kind: 'PIPELINE_STATUS' | 'OBSERVED_OUTCOME';
  kind: string;
  occurred_at: string;
  attribution: string;
  campaign_configuration_version: string | null;
};
type CampaignSearchRun = {
  run_id: string;
  finished_at: string;
  status: 'COMPLETED' | 'FAILED' | 'CANCELLED';
  new_jobs: number | null;
  campaign_configuration_version: string | null;
};
export type CampaignDrilldown = {
  search_runs: CampaignSearchRun[];
  search_runs_truncated: boolean;
  qualified_matches: CampaignFunnelMatch[];
  applications: CampaignFunnelApplication[];
  responses: CampaignFunnelEvent[];
  interviews: CampaignFunnelEvent[];
  outcomes: {
    offers: CampaignFunnelEvent[];
    rejections: CampaignFunnelEvent[];
    withdrawals: CampaignFunnelEvent[];
    unknown: CampaignFunnelApplication[];
  };
  truncated: boolean;
};
export type CampaignAnalyticsGroup = {
  campaign_id: string | null;
  campaign_name: string | null;
  source: string;
  source_label?: string;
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
};
export type CampaignAnalyticsReport = {
  profile_id: string;
  window: {start_at: string | null; end_at: string | null};
  campaigns: CampaignAnalyticsGroup[];
  limitations: string[];
};
type FunnelStage =
  | 'all'
  | 'qualified_matches'
  | 'applications'
  | 'responses'
  | 'interviews'
  | 'offers'
  | 'rejections'
  | 'withdrawals'
  | 'unknown';
type StageSpec = {
  key: Exclude<FunnelStage, 'all'>;
  label: string;
  count: number | null;
  denominator: string | null;
  displayed: number;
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

function observationalRate(numerator: number | null, denominator: number): string {
  if (numerator === null || denominator <= 0) return 'unknown';
  return `${((numerator / denominator) * 100).toFixed(1)}% (${numerator}/${denominator})`;
}

type StageCohortStatus =
  | {status: 'aligned'}
  | {status: 'outside'; outside: number}
  | {status: 'unverified'};

function eventStageCohort(
  campaign: CampaignAnalyticsGroup,
  records: CampaignFunnelEvent[],
  count: number,
): StageCohortStatus {
  if (count === 0) return {status: 'aligned'};
  if (records.length !== count
      || campaign.drilldown.applications.length !== campaign.applications) {
    return {status: 'unverified'};
  }
  const applicationIds = new Set(
    campaign.drilldown.applications.map(item => item.application_id),
  );
  const outside = records.filter(
    record => !applicationIds.has(record.application_id),
  ).length;
  return outside === 0
    ? {status: 'aligned'}
    : {status: 'outside', outside};
}

function cohortRate(
  label: string,
  numerator: number,
  denominator: number,
  cohort: StageCohortStatus,
): string {
  if (cohort.status === 'unverified') {
    return `unverified (drill-through truncated)`;
  }
  if (cohort.status === 'outside') {
    const plural = cohort.outside === 1 ? '' : 's';
    const subject = cohort.outside === 1 ? 'an application' : 'applications';
    return `not comparable (${cohort.outside} ${label}${plural} from ${subject} created outside this window)`;
  }
  return observationalRate(numerator, denominator);
}

function shortConfigVersion(version: string | null): string | null {
  if (!version) return null;
  return version.length > 19 ? `${version.slice(0, 15)}…` : version;
}

function ConfigurationVersion({version}: {version: string}) {
  return <span title={version}>config {shortConfigVersion(version)}</span>;
}

function FunnelEventRecord({label, record}: {label: string; record: CampaignFunnelEvent}) {
  return <li>{label} · {record.application_id} · {record.kind} · {record.occurred_at}
    {record.campaign_configuration_version && <> · <ConfigurationVersion version={record.campaign_configuration_version}/></>}
  </li>;
}

function coverageLabel(coverage: CampaignAnalyticsGroup['attribution_coverage']): string {
  if (coverage === 'DISCOVERY_AND_FUNNEL') return 'Discovery + funnel';
  if (coverage === 'DISCOVERY_ONLY') return 'Discovery only';
  return 'Unattributed';
}

function CampaignGroupCard({campaign}: {campaign: CampaignAnalyticsGroup}) {
  const [selectedStage, setSelectedStage] = useState<FunnelStage>('all');
  const responseCohort = eventStageCohort(
    campaign, campaign.drilldown.responses, campaign.responses,
  );
  const interviewCohort = eventStageCohort(
    campaign, campaign.drilldown.interviews, campaign.interviews,
  );
  const offerCohort = eventStageCohort(
    campaign, campaign.drilldown.outcomes.offers, campaign.outcomes.offers,
  );
  const rejectionCohort = eventStageCohort(
    campaign, campaign.drilldown.outcomes.rejections, campaign.outcomes.rejections,
  );
  const withdrawalCohort = eventStageCohort(
    campaign, campaign.drilldown.outcomes.withdrawals, campaign.outcomes.withdrawals,
  );
  const applicationDenominator = (cohort: StageCohortStatus) =>
    campaign.applications > 0 && cohort.status === 'aligned'
      ? `${campaign.applications} apps`
      : null;
  const stages: StageSpec[] = [
    {
      key: 'qualified_matches',
      label: 'Qualified matches',
      count: campaign.qualified_matches,
      denominator: campaign.sample_sizes.match_results > 0
        ? `${campaign.sample_sizes.match_results} captured`
        : null,
      displayed: campaign.drilldown.qualified_matches.length,
    },
    {
      key: 'applications',
      label: 'Applications',
      count: campaign.applications,
      denominator: null,
      displayed: campaign.drilldown.applications.length,
    },
    {
      key: 'responses',
      label: 'Responses',
      count: campaign.responses,
      denominator: applicationDenominator(responseCohort),
      displayed: campaign.drilldown.responses.length,
    },
    {
      key: 'interviews',
      label: 'Interviews',
      count: campaign.interviews,
      denominator: applicationDenominator(interviewCohort),
      displayed: campaign.drilldown.interviews.length,
    },
    {
      key: 'offers',
      label: 'Offers',
      count: campaign.outcomes.offers,
      denominator: applicationDenominator(offerCohort),
      displayed: campaign.drilldown.outcomes.offers.length,
    },
    {
      key: 'rejections',
      label: 'Rejections',
      count: campaign.outcomes.rejections,
      denominator: applicationDenominator(rejectionCohort),
      displayed: campaign.drilldown.outcomes.rejections.length,
    },
    {
      key: 'withdrawals',
      label: 'Withdrawals',
      count: campaign.outcomes.withdrawals,
      denominator: applicationDenominator(withdrawalCohort),
      displayed: campaign.drilldown.outcomes.withdrawals.length,
    },
    {
      key: 'unknown',
      label: 'Unknown outcomes',
      count: campaign.outcomes.unknown,
      denominator: campaign.applications > 0 ? `${campaign.applications} apps` : null,
      displayed: campaign.drilldown.outcomes.unknown.length,
    },
  ];
  const maxStageCount = stages.reduce(
    (max, stage) => (stage.count !== null && stage.count > max ? stage.count : max),
    1,
  );
  const maxDayJobs = campaign.time_series.reduce(
    (max, day) => (day.known_new_jobs > max ? day.known_new_jobs : max),
    1,
  );
  const show = (stage: Exclude<FunnelStage, 'all'>) =>
    selectedStage === 'all' || selectedStage === stage;
  const activeStageSpec = selectedStage === 'all'
    ? null
    : stages.find(stage => stage.key === selectedStage) || null;
  const totalDisplayed = stages.reduce((sum, stage) => sum + stage.displayed, 0);
  const totalExpected = stages.reduce((sum, stage) => sum + (stage.count ?? 0), 0);
  const visibleDisplayed = activeStageSpec ? activeStageSpec.displayed : totalDisplayed;
  const visibleExpected = activeStageSpec ? activeStageSpec.count : totalExpected;
  const qualifiedRate = observationalRate(campaign.qualified_matches, campaign.sample_sizes.match_results);
  const responseRate = cohortRate('response', campaign.responses, campaign.applications, responseCohort);
  const interviewRate = cohortRate('interview', campaign.interviews, campaign.applications, interviewCohort);
  const unknownOutcomeRate = observationalRate(campaign.outcomes.unknown, campaign.applications);

  return <article className="fact">
    <div className="campaign-analytics-head">
      <h3>{campaign.campaign_name || (campaign.campaign_id ? 'Campaign name unavailable' : 'Unattributed saved search')}</h3>
      <span className={`campaign-analytics-coverage is-${campaign.attribution_coverage.toLowerCase()}`}>
        {coverageLabel(campaign.attribution_coverage)}
      </span>
    </div>
    <p>Source: {campaign.source_label || campaign.source}</p>
    <p>Search runs: {campaign.sample_sizes.search_runs}. Runs with job counts: {campaign.sample_sizes.runs_with_new_job_counts} of {campaign.sample_sizes.search_runs}; missing counts: {campaign.sample_sizes.runs_missing_new_job_counts}.</p>
    <p>Known newly discovered jobs: {campaign.known_new_jobs}. {campaign.discovered_jobs === null ? 'Complete discovered-job total is unknown because some runs have no count.' : `Discovered jobs: ${campaign.discovered_jobs}.`}</p>
    <p>{campaign.qualified_matches === null ? 'Qualified matches: unknown (no captured campaign match batches in this window).' : `Qualified matches: ${campaign.qualified_matches} from ${campaign.sample_sizes.match_results} captured match results.`}</p>
    <p>Applications: {campaign.applications}; responses: {campaign.responses}; interviews: {campaign.interviews}; outcomes: {campaign.outcomes.offers} offers, {campaign.outcomes.rejections} rejections, {campaign.outcomes.withdrawals} withdrawals, {campaign.outcomes.unknown} unknown.</p>
    <p className="campaign-analytics-denominators">
      Sample sizes: {campaign.sample_sizes.match_batches} campaign match batch{campaign.sample_sizes.match_batches === 1 ? '' : 'es'}; {campaign.sample_sizes.raw_application_events} raw application event{campaign.sample_sizes.raw_application_events === 1 ? '' : 's'} deduplicated to {campaign.sample_sizes.deduplicated_application_events}. Observational rates: qualified {qualifiedRate}, response {responseRate}, interview {interviewRate}, unknown outcome {unknownOutcomeRate}.
    </p>
    <section className="campaign-funnel-chart" aria-label="Funnel chart">
      <div className="campaign-section-head">
        <h4>Observational funnel chart</h4>
        <button
          type="button"
          className="quiet campaign-stage-reset"
          aria-pressed={selectedStage === 'all'}
          onClick={() => setSelectedStage('all')}
        >
          All stages
        </button>
      </div>
      <div className="campaign-funnel-bars" role="group" aria-label="Funnel stage filters">
        {stages.map(stage => {
          const isSelected = selectedStage === stage.key;
          const isUnknown = stage.count === null;
          const width = !isUnknown && stage.count! > 0
            ? Math.max(4, Math.round((stage.count! / maxStageCount) * 100))
            : 0;
          return <button
            key={stage.key}
            type="button"
            className={`campaign-funnel-row${isSelected ? ' is-selected' : ''}${isUnknown ? ' is-unknown' : ''}`}
            aria-pressed={isSelected}
            data-stage={stage.key}
            data-count={isUnknown ? 'unknown' : String(stage.count)}
            onClick={() => setSelectedStage(current => current === stage.key ? 'all' : stage.key)}
          >
            <span className="campaign-funnel-label">{stage.label}</span>
            <span className="campaign-funnel-track" aria-hidden="true">
              <span className={`campaign-funnel-fill is-${stage.key}`} style={{width: `${width}%`}}/>
            </span>
            <span className="campaign-funnel-value">
              {isUnknown ? 'Unknown' : stage.count}
              {stage.denominator ? <small> / {stage.denominator}</small> : null}
            </span>
          </button>;
        })}
      </div>
    </section>
    {campaign.configurations.length > 0 && <section aria-label="Historical campaign configuration"><h4>Captured campaign configuration</h4><ul>{campaign.configurations.map(config => <li key={campaignConfigurationKey(config)}><strong>{config.name}</strong> · version captured <time>{config.updated_at}</time><pre>{JSON.stringify(config, null, 2)}</pre></li>)}</ul></section>}
    <section aria-label="Daily campaign event totals"><h4>Daily discovery counts</h4>{campaign.time_series.length ? <ul className="campaign-daily-list">{campaign.time_series.map(day => {
      const width = day.known_new_jobs > 0
        ? Math.max(4, Math.round((day.known_new_jobs / maxDayJobs) * 100))
        : 0;
      return <li key={day.date} className="campaign-daily-row">
        <span>{day.date}: {day.search_runs} runs; {day.runs_with_new_job_counts} counted; {day.discovered_jobs === null ? `${day.known_new_jobs} known jobs, total unknown` : `${day.discovered_jobs} jobs`}</span>
        <span className="campaign-funnel-track" aria-hidden="true">
          <span className={`campaign-funnel-fill${day.discovered_jobs === null ? ' is-partial' : ''}`} style={{width: `${width}%`}}/>
        </span>
      </li>;
    })}</ul> : <p>No daily events in this window.</p>}
      {campaign.drilldown.search_runs.length > 0 && <details className="campaign-search-run-details">
        <summary>Search run records</summary>
        {campaign.drilldown.search_runs_truncated && <p>Showing {campaign.drilldown.search_runs.length} of {campaign.sample_sizes.search_runs} runs.</p>}
        <ul className="campaign-drilldown-list" aria-label="Search runs">
          {campaign.drilldown.search_runs.map(run => <li key={run.run_id}>
            <time>{run.finished_at}</time> · {run.status.toLowerCase()} · {run.new_jobs === null
              ? 'new job count unknown'
              : `${run.new_jobs} new job${run.new_jobs === 1 ? '' : 's'}`} · {run.campaign_configuration_version
              ? <ConfigurationVersion version={run.campaign_configuration_version}/>
              : 'configuration version unknown'}
            <br/>Run {run.run_id}
          </li>)}
        </ul>
      </details>}
    </section>
    <section aria-label="Funnel drill-through"><h4>Funnel drill-through</h4>
      <p>{campaign.drilldown.truncated ? 'Deduplicated records counted above; the displayed drill-through list is truncated.' : 'Deduplicated records counted above.'}</p>
      <p className="campaign-drilldown-reconciliation">
        {activeStageSpec && activeStageSpec.count === null
          ? 'Qualified matches are unknown because no campaign match batches were captured in this window.'
          : `Showing ${visibleDisplayed} of ${visibleExpected} deduplicated record${visibleExpected === 1 ? '' : 's'}${activeStageSpec ? ` for ${activeStageSpec.label.toLowerCase()}` : ''}.`}
      </p>
      {activeStageSpec && activeStageSpec.count === null
        ? <p>No captured match batches in this window.</p>
        : visibleDisplayed === 0
          ? <p>{activeStageSpec ? `No records for ${activeStageSpec.label.toLowerCase()} in this window.` : 'No attributed funnel records in this window.'}</p>
          : <ul className="campaign-drilldown-list">
            {show('qualified_matches') && campaign.drilldown.qualified_matches.map((record, index) => <li key={`match:${index}:${record.job_id}:${record.evaluated_at}`}>Qualified match · job {record.job_id} · score {record.score} · evaluated {record.evaluated_at}</li>)}
            {show('applications') && campaign.drilldown.applications.map((record, index) => <li key={`application:${index}:${record.application_id}`}>Application · {record.application_id} · job {record.job_id} · {record.lineage_status}{record.campaign_configuration_version && <> · <ConfigurationVersion version={record.campaign_configuration_version}/></>} · created {record.created_at || 'unknown'}</li>)}
            {show('responses') && campaign.drilldown.responses.map(record => <FunnelEventRecord key={`response:${record.event_id}`} label="Response" record={record}/>)}
            {show('interviews') && campaign.drilldown.interviews.map(record => <FunnelEventRecord key={`interview:${record.event_id}`} label="Interview" record={record}/>)}
            {show('offers') && campaign.drilldown.outcomes.offers.map(record => <FunnelEventRecord key={`offer:${record.event_id}`} label="Offer" record={record}/>)}
            {show('rejections') && campaign.drilldown.outcomes.rejections.map(record => <FunnelEventRecord key={`rejection:${record.event_id}`} label="Rejection" record={record}/>)}
            {show('withdrawals') && campaign.drilldown.outcomes.withdrawals.map(record => <FunnelEventRecord key={`withdrawal:${record.event_id}`} label="Withdrawal" record={record}/>)}
            {show('unknown') && campaign.drilldown.outcomes.unknown.map((record, index) => <li key={`unknown:${index}:${record.application_id}`}>Unknown outcome · {record.application_id} · job {record.job_id} · {record.lineage_status} · created {record.created_at || 'unknown'}</li>)}
          </ul>}
    </section>
    <p>{campaign.attribution_coverage === 'DISCOVERY_ONLY' ? 'Campaign attribution covers discovery runs only.' : campaign.attribution_coverage === 'DISCOVERY_AND_FUNNEL' ? 'Campaign attribution includes explicit downstream lineage records.' : 'This activity is unattributed to a campaign; records without deterministic campaign lineage are shown here as unknown/unattributed.'}</p>
  </article>;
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
      {visible.campaigns.map((campaign, index) => <CampaignGroupCard
        key={`${visible.profile_id}:${visible.window.start_at || ''}:${visible.window.end_at || ''}:${campaign.campaign_id || 'unattributed'}:${campaign.source}:${index}`}
        campaign={campaign}
      />)}
      <ul>{visible.limitations.map((item, index) => <li key={`${index}:${item}`}>{item}</li>)}</ul>
    </>}
  </section>;
}
