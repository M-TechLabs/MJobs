import {useEffect, useRef, useState, type FormEvent} from 'react';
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
  target?: string;
  campaign_configuration_version: string | null;
};
export type CampaignLocalOnlyCounts = {
  applications: number;
  responses: number;
  interviews: number;
  outcomes: {offers: number; rejections: number; withdrawals: number; unknown: number};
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
  local_only?: CampaignLocalOnlyCounts;
  configurations: CampaignConfiguration[];
  time_series: {date: string; search_runs: number; runs_with_new_job_counts: number; known_new_jobs: number; discovered_jobs: number | null;
    qualified_matches?: number; applications?: number; responses?: number; interviews?: number;
    offers?: number; rejections?: number; withdrawals?: number}[];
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
  localOnly: number | null;
};
type Request = (path: string) => Promise<CampaignAnalyticsReport>;
const defaultRequest: Request = path => api<CampaignAnalyticsReport>(path);

export const PIPELINE_FLOW_STAGES = [
  'discovery','evaluation','preparation','form_fill','validation','confirmation','tracking',
] as const;
export type PipelineFlowStage = typeof PIPELINE_FLOW_STAGES[number];
const PIPELINE_FLOW_STAGE_LABELS: Record<PipelineFlowStage, string> = {
  discovery: 'Discovery',
  evaluation: 'Evaluation',
  preparation: 'Preparation',
  form_fill: 'Form fill',
  validation: 'Validation',
  confirmation: 'Confirmation',
  tracking: 'Tracking',
};
export type PipelineFlowMockRun = {
  application_id: string;
  job_id: string | null;
  operation_id: string | null;
  mode: string | null;
  operation_state: string | null;
  attempt_state: string | null;
  form_fill_completed: boolean;
  validation_completed: boolean;
  confirmation_verified: boolean;
};
export type PipelineFlowConfirmation = {
  application_id: string;
  job_id: string | null;
  state: string;
  confirmation_reference: string | null;
  submission_count: number | null;
};
export type PipelineFlowTracking = {
  application_id: string;
  job_id: string | null;
  pipeline_tracking_status: string | null;
  pipeline_tracking_attribution: string | null;
};
export type PipelineFlowReadback = {
  discovery_operation_id: string;
  profile_id: string;
  stage_status: Record<PipelineFlowStage, boolean>;
  mock_runs: PipelineFlowMockRun[];
  confirmations: PipelineFlowConfirmation[];
  tracking: PipelineFlowTracking[];
  application_ids: string[];
  external_submission_enabled: boolean;
  truncated: boolean;
};
type FlowRequest = (path: string) => Promise<unknown>;
const defaultFlowRequest: FlowRequest = path => api<unknown>(path);
const FLOW_IDENTITY_ERROR = 'FLOW_READBACK_SCOPE_MISMATCH';
const FLOW_RESPONSE_ERROR = 'FLOW_READBACK_INVALID';
const MAX_FLOW_RECORDS = 100;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}
function invalidFlow(): never {
  throw new Error(FLOW_RESPONSE_ERROR);
}
function validFlowId(value: unknown): value is string {
  return typeof value === 'string' && value.length > 0 && value.length <= 200
    && value === value.trim() && !/[\u0000-\u001f\u007f]/.test(value);
}
function requiredFlowId(value: unknown): string {
  if (!validFlowId(value)) invalidFlow();
  return value;
}
function optionalFlowId(value: unknown): string | null {
  if (value === null || value === undefined) return null;
  if (!validFlowId(value)) invalidFlow();
  return value;
}
function optionalFlowText(value: unknown, max = 120): string | null {
  if (value === null || value === undefined) return null;
  if (typeof value !== 'string' || value.length === 0 || value.length > max
      || /[\u0000-\u001f\u007f]/.test(value)) invalidFlow();
  return value;
}
function requiredFlowBoolean(value: unknown): boolean {
  if (typeof value !== 'boolean') invalidFlow();
  return value;
}
function optionalFlowCount(value: unknown): number | null {
  if (value === null || value === undefined) return null;
  if (typeof value !== 'number' || !Number.isInteger(value) || value < 0 || value > 1_000_000) {
    invalidFlow();
  }
  return value;
}

/** Recover the discovery operation id from the durable `<operation_id>:<attempt>` run id. */
export function operationIdForRunId(runId: string): string | null {
  if (typeof runId !== 'string' || !runId || runId.length > 128) return null;
  const separator = runId.lastIndexOf(':');
  if (separator <= 0) return null;
  if (!/^[1-9][0-9]*$/.test(runId.slice(separator + 1))) return null;
  const operationId = runId.slice(0, separator);
  if (!/^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/.test(operationId)) return null;
  return operationId;
}

export function parsePipelineFlowReadback(
  value: unknown,
  profileId: string,
  operationId: string,
): PipelineFlowReadback {
  if (!isRecord(value)) invalidFlow();
  if (value.profile_id !== profileId || value.discovery_operation_id !== operationId) {
    throw new Error(FLOW_IDENTITY_ERROR);
  }
  if (typeof value.external_submission_enabled !== 'boolean') invalidFlow();
  if (!isRecord(value.stage_status)) invalidFlow();
  const stageStatus = {} as Record<PipelineFlowStage, boolean>;
  for (const stage of PIPELINE_FLOW_STAGES) {
    const recorded = value.stage_status[stage];
    if (typeof recorded !== 'boolean') invalidFlow();
    stageStatus[stage] = recorded;
  }
  if (!Array.isArray(value.evaluations) || !Array.isArray(value.mock_runs)
      || !Array.isArray(value.confirmations) || !Array.isArray(value.tracking)) invalidFlow();
  const truncated = value.mock_runs.length > MAX_FLOW_RECORDS
    || value.confirmations.length > MAX_FLOW_RECORDS
    || value.tracking.length > MAX_FLOW_RECORDS;
  const mockRuns: PipelineFlowMockRun[] = value.mock_runs.slice(0, MAX_FLOW_RECORDS).map(item => {
    if (!isRecord(item)) invalidFlow();
    return {
      application_id: requiredFlowId(item.application_id),
      job_id: optionalFlowId(item.job_id),
      operation_id: optionalFlowId(item.operation_id),
      mode: optionalFlowText(item.mode, 60),
      operation_state: optionalFlowText(item.operation_state, 60),
      attempt_state: optionalFlowText(item.attempt_state, 60),
      form_fill_completed: requiredFlowBoolean(item.form_fill_completed),
      validation_completed: requiredFlowBoolean(item.validation_completed),
      confirmation_verified: requiredFlowBoolean(item.confirmation_verified),
    };
  });
  const confirmations: PipelineFlowConfirmation[] = value.confirmations.slice(0, MAX_FLOW_RECORDS).map(item => {
    if (!isRecord(item)) invalidFlow();
    return {
      application_id: requiredFlowId(item.application_id),
      job_id: optionalFlowId(item.job_id),
      state: requiredFlowId(item.state),
      confirmation_reference: optionalFlowId(item.confirmation_reference),
      submission_count: optionalFlowCount(item.submission_count),
    };
  });
  const tracking: PipelineFlowTracking[] = value.tracking.slice(0, MAX_FLOW_RECORDS).map(item => {
    if (!isRecord(item)) invalidFlow();
    return {
      application_id: requiredFlowId(item.application_id),
      job_id: optionalFlowId(item.job_id),
      pipeline_tracking_status: optionalFlowText(item.pipeline_tracking_status, 60),
      pipeline_tracking_attribution: optionalFlowText(item.pipeline_tracking_attribution, 60),
    };
  });
  const applicationIds = Array.from(new Set([
    ...mockRuns.map(item => item.application_id),
    ...confirmations.map(item => item.application_id),
    ...tracking.map(item => item.application_id),
  ]));
  return {
    discovery_operation_id: operationId,
    profile_id: profileId,
    stage_status: stageStatus,
    mock_runs: mockRuns,
    confirmations,
    tracking,
    application_ids: applicationIds,
    external_submission_enabled: value.external_submission_enabled,
    truncated,
  };
}

type FlowReadbackState =
  | {status: 'idle'}
  | {status: 'loading'}
  | {status: 'ready'; readback: PipelineFlowReadback}
  | {status: 'unavailable'; reason: 'NOT_FOUND' | 'NOT_READY' | 'INPUT_INVALID'}
  | {status: 'stale'}
  | {status: 'invalid'}
  | {status: 'failed'};

function classifyFlowRequestFailure(error: unknown): FlowReadbackState {
  if (typeof error === 'object' && error !== null) {
    const status = (error as {status?: unknown}).status;
    const code = (error as {code?: unknown}).code;
    if (status === 404 && code === 'PIPELINE_DISCOVERY_NOT_FOUND') {
      return {status: 'unavailable', reason: 'NOT_FOUND'};
    }
    if (status === 409 && code === 'PIPELINE_DISCOVERY_NOT_READY') {
      return {status: 'unavailable', reason: 'NOT_READY'};
    }
    if (status === 422 && code === 'PIPELINE_FLOW_INPUT_INVALID') {
      return {status: 'unavailable', reason: 'INPUT_INVALID'};
    }
  }
  return {status: 'failed'};
}

function FlowReadbackDetails({runId, operationId, readback}: {
  runId: string; operationId: string; readback: PipelineFlowReadback;
}) {
  return <div className="campaign-run-flow-readback" role="group"
    aria-label={`Persisted continuous-flow readback for run ${runId}`}>
    <p className="campaign-run-flow-note">
      Persisted readback for discovery operation {operationId}. External submission: {readback.external_submission_enabled ? 'enabled' : 'off'}.
    </p>
    <dl className="campaign-flow-stages" aria-label="Continuous-flow stage status">
      {PIPELINE_FLOW_STAGES.map(stage => <div
        key={stage}
        className={`campaign-flow-stage is-${readback.stage_status[stage] ? 'recorded' : 'not-recorded'}`}
        data-flow-stage={stage}
        data-flow-recorded={String(readback.stage_status[stage])}
      >
        <dt>{PIPELINE_FLOW_STAGE_LABELS[stage]}</dt>
        <dd>{readback.stage_status[stage] ? 'Recorded' : 'Not recorded'}</dd>
      </div>)}
    </dl>
    <h5>Associated application identifiers</h5>
    {readback.application_ids.length === 0
      ? <p className="campaign-run-flow-note">No application identifiers are recorded in this run’s continuous-flow readback.</p>
      : <ul className="campaign-drilldown-list" aria-label="Associated application identifiers">
        {readback.application_ids.map(applicationId => {
          const mockRuns = readback.mock_runs.filter(item => item.application_id === applicationId);
          const confirmations = readback.confirmations.filter(item => item.application_id === applicationId);
          const tracking = readback.tracking.filter(item => item.application_id === applicationId);
          const jobIds = Array.from(new Set(
            [...mockRuns, ...confirmations, ...tracking]
              .map(item => item.job_id)
              .filter((jobId): jobId is string => jobId !== null),
          ));
          return <li key={applicationId}>
            <strong>Application {applicationId}</strong>{jobIds.length > 0 ? ` · job ${jobIds.join(', ')}` : ' · job identifier not recorded'}
            {mockRuns.map((run, index) => <span key={`mock:${index}`}><br/>Mock run: {run.mode || 'mode unknown'} · operation {run.operation_state || 'state unknown'} · attempt {run.attempt_state || 'state unknown'} · form fill {run.form_fill_completed ? 'recorded' : 'not recorded'} · validation {run.validation_completed ? 'recorded' : 'not recorded'} · confirmation {run.confirmation_verified ? 'verified' : 'not verified'}</span>)}
            {confirmations.map((confirmation, index) => <span key={`confirm:${index}`}><br/>Confirmation: {confirmation.state}{confirmation.confirmation_reference ? ` · reference ${confirmation.confirmation_reference}` : ' · reference not recorded'}{confirmation.submission_count !== null ? ` · submission count ${confirmation.submission_count}` : ' · submission count unknown'}</span>)}
            {tracking.map((track, index) => <span key={`track:${index}`}><br/>Tracking: {track.pipeline_tracking_status || 'no user status recorded'} · {track.pipeline_tracking_attribution || 'attribution unknown'}</span>)}
          </li>;
        })}
      </ul>}
    {readback.truncated && <p className="campaign-run-flow-note">
      Showing the first {MAX_FLOW_RECORDS} records per section from this readback.
    </p>}
  </div>;
}

function SearchRunFlowReadback({profileId, runId, flowRequest}: {
  profileId: string; runId: string; flowRequest: FlowRequest;
}) {
  const operationId = operationIdForRunId(runId);
  const [state, setState] = useState<FlowReadbackState>({status: 'idle'});
  const sequence = useRef(0);
  useEffect(() => {
    sequence.current += 1;
    setState({status: 'idle'});
    return () => {sequence.current += 1;};
  }, [profileId, runId]);

  async function loadReadback() {
    if (!operationId) return;
    const requestId = ++sequence.current;
    setState({status: 'loading'});
    const path = `/profiles/${encodeURIComponent(profileId)}/pipeline/${encodeURIComponent(operationId)}/flow`;
    let value: unknown;
    try {
      value = await flowRequest(path);
    } catch (error) {
      if (requestId !== sequence.current) return;
      setState(classifyFlowRequestFailure(error));
      return;
    }
    if (requestId !== sequence.current) return;
    try {
      setState({status: 'ready', readback: parsePipelineFlowReadback(value, profileId, operationId)});
    } catch (error) {
      setState({status: error instanceof Error && error.message === FLOW_IDENTITY_ERROR ? 'stale' : 'invalid'});
    }
  }

  if (!operationId) {
    return <p className="campaign-run-flow-note">
      Continuous-flow readback unavailable: this run record does not identify a discovery operation.
    </p>;
  }
  const busy = state.status === 'loading';
  const buttonText = state.status === 'idle' ? 'Show continuous-flow readback'
    : state.status === 'loading' ? 'Checking continuous-flow readback…'
      : state.status === 'ready' ? 'Refresh continuous-flow readback'
        : state.status === 'failed' ? 'Retry continuous-flow readback'
          : 'Check continuous-flow readback again';
  const buttonLabel = state.status === 'idle'
    ? `Show continuous-flow readback for run ${runId}`
    : state.status === 'ready'
      ? `Refresh continuous-flow readback for run ${runId}`
      : `Check continuous-flow readback for run ${runId}`;
  return <div className="campaign-run-flow">
    <button type="button" className="quiet" disabled={busy} aria-label={buttonLabel}
      onClick={() => void loadReadback()}>{buttonText}</button>
    {state.status === 'loading' && <p className="campaign-run-flow-note" role="status">Loading continuous-flow readback…</p>}
    {state.status === 'unavailable' && <p className="campaign-run-flow-note">
      {state.reason === 'NOT_FOUND'
        ? 'No persisted continuous-flow readback exists for this run’s discovery operation.'
        : state.reason === 'NOT_READY'
          ? 'This run’s discovery operation has no completed continuous-flow readback yet.'
          : 'This run record does not contain a valid discovery operation identifier for flow readback.'}
    </p>}
    {state.status === 'stale' && <p className="campaign-run-flow-note" role="alert">
      Continuous-flow readback did not match this profile and run, so it was not displayed.
    </p>}
    {state.status === 'invalid' && <p className="campaign-run-flow-note" role="alert">
      Continuous-flow readback was not in the expected format and was not displayed.
    </p>}
    {state.status === 'failed' && <p className="campaign-run-flow-note" role="alert">
      Continuous-flow readback could not be loaded.
    </p>}
    {state.status === 'ready' && <FlowReadbackDetails runId={runId} operationId={operationId} readback={state.readback}/>}
  </div>;
}

const ISO_WINDOW_BOUND = /^(\d{4}-\d{2}-\d{2})[Tt ](\d{2}):(\d{2})(?::(\d{2})(?:[.,](\d+))?)?(Z|z|[+-]\d{2}:?\d{2})?$/;

function apiWindowBound(value?: string): string | null {
  if (!value) return null;
  const match = value.match(ISO_WINDOW_BOUND);
  if (!match) {
    const milliseconds = Date.parse(value);
    if (!Number.isFinite(milliseconds)) return null;
    return `${new Date(milliseconds).toISOString().slice(0, 19)}.000000+00:00`;
  }
  const [, date, hours, minutes, seconds = '00', fraction = '', zoneRaw = 'Z'] = match;
  const zone = zoneRaw.toUpperCase() === 'Z'
    ? 'Z'
    : zoneRaw.length === 5
      ? `${zoneRaw.slice(0, 3)}:${zoneRaw.slice(3)}`
      : zoneRaw;
  const milliseconds = Date.parse(
    `${date}T${hours}:${minutes}:${seconds}${fraction ? `.${fraction}` : ''}${zone}`,
  );
  if (!Number.isFinite(milliseconds)) return null;
  const fractionPart = fraction.slice(0, 6).padEnd(6, '0');
  return `${new Date(milliseconds).toISOString().slice(0, 19)}.${fractionPart}+00:00`;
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

function isLocalOnlyTarget(target?: string | null): boolean {
  return target === 'MOCK';
}

function isExternalReportedTarget(target?: string | null): boolean {
  return target === 'EXTERNAL_REPORTED';
}

function isKnownTarget(target?: string | null): boolean {
  return target === 'MOCK' || target === 'REAL' || isExternalReportedTarget(target);
}

function LocalOnlyMarker() {
  return <> · <strong>Local-only mock</strong></>;
}

function ExternalReportedMarker() {
  return <> · <strong>Externally reported</strong></>;
}

function TargetStatusMarker({target}: {target?: string | null}) {
  if (isLocalOnlyTarget(target)) return <LocalOnlyMarker/>;
  if (isExternalReportedTarget(target)) return <ExternalReportedMarker/>;
  if (isKnownTarget(target)) return null;
  return <> · <strong>Target not recorded</strong></>;
}

type LocalOnlyBreakdown =
  | {status: 'available'; counts: CampaignLocalOnlyCounts}
  | {status: 'unavailable'; reason: 'truncated' | 'missing-target'};

function localOnlyBreakdown(campaign: CampaignAnalyticsGroup): LocalOnlyBreakdown {
  if (campaign.local_only) {
    return {status: 'available', counts: campaign.local_only};
  }
  const applications = campaign.drilldown.applications;
  const responses = campaign.drilldown.responses;
  const interviews = campaign.drilldown.interviews;
  const offers = campaign.drilldown.outcomes.offers;
  const rejections = campaign.drilldown.outcomes.rejections;
  const withdrawals = campaign.drilldown.outcomes.withdrawals;
  const unknown = campaign.drilldown.outcomes.unknown;
  const records = [
    ...applications, ...responses, ...interviews, ...offers,
    ...rejections, ...withdrawals, ...unknown,
  ];
  if (campaign.drilldown.truncated) {
    return {status: 'unavailable', reason: 'truncated'};
  }
  if (records.some(record => !isKnownTarget(record.target))) {
    return {status: 'unavailable', reason: 'missing-target'};
  }
  const count = (records: Array<{target?: string | null}>) =>
    records.filter(record => isLocalOnlyTarget(record.target)).length;
  return {
    status: 'available',
    counts: {
      applications: count(applications),
      responses: count(responses),
      interviews: count(interviews),
      outcomes: {
        offers: count(offers),
        rejections: count(rejections),
        withdrawals: count(withdrawals),
        unknown: count(unknown),
      },
    },
  };
}

function FunnelEventRecord({label, record}: {label: string; record: CampaignFunnelEvent}) {
  return <li>{label} · {record.application_id} · {record.kind} · {record.occurred_at}
    {' · '}{record.attribution || 'attribution unknown'}{' · '}{record.record_kind || 'record kind unknown'}
    <TargetStatusMarker target={record.target}/>
    {record.campaign_configuration_version && <> · <ConfigurationVersion version={record.campaign_configuration_version}/></>}
  </li>;
}

function coverageLabel(coverage: CampaignAnalyticsGroup['attribution_coverage']): string {
  if (coverage === 'DISCOVERY_AND_FUNNEL') return 'Discovery + funnel';
  if (coverage === 'DISCOVERY_ONLY') return 'Discovery only';
  return 'Unattributed';
}

function CampaignGroupCard({campaign, profileId, flowRequest}: {
  campaign: CampaignAnalyticsGroup; profileId: string; flowRequest: FlowRequest;
}) {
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
  const localOnly = localOnlyBreakdown(campaign);
  const localOnlyCounts = localOnly.status === 'available' ? localOnly.counts : null;
  const hasLocalOnly = localOnlyCounts !== null && (
    localOnlyCounts.applications > 0 || localOnlyCounts.responses > 0
    || localOnlyCounts.interviews > 0 || localOnlyCounts.outcomes.offers > 0
    || localOnlyCounts.outcomes.rejections > 0
    || localOnlyCounts.outcomes.withdrawals > 0
    || localOnlyCounts.outcomes.unknown > 0
  );
  const stages: StageSpec[] = [
    {
      key: 'qualified_matches',
      label: 'Qualified matches',
      count: campaign.qualified_matches,
      denominator: campaign.sample_sizes.match_results > 0
        ? `${campaign.sample_sizes.match_results} captured`
        : null,
      displayed: campaign.drilldown.qualified_matches.length,
      localOnly: localOnlyCounts ? 0 : null,
    },
    {
      key: 'applications',
      label: 'Applications',
      count: campaign.applications,
      denominator: null,
      displayed: campaign.drilldown.applications.length,
      localOnly: localOnlyCounts ? localOnlyCounts.applications : null,
    },
    {
      key: 'responses',
      label: 'Responses',
      count: campaign.responses,
      denominator: applicationDenominator(responseCohort),
      displayed: campaign.drilldown.responses.length,
      localOnly: localOnlyCounts ? localOnlyCounts.responses : null,
    },
    {
      key: 'interviews',
      label: 'Interviews',
      count: campaign.interviews,
      denominator: applicationDenominator(interviewCohort),
      displayed: campaign.drilldown.interviews.length,
      localOnly: localOnlyCounts ? localOnlyCounts.interviews : null,
    },
    {
      key: 'offers',
      label: 'Offers',
      count: campaign.outcomes.offers,
      denominator: applicationDenominator(offerCohort),
      displayed: campaign.drilldown.outcomes.offers.length,
      localOnly: localOnlyCounts ? localOnlyCounts.outcomes.offers : null,
    },
    {
      key: 'rejections',
      label: 'Rejections',
      count: campaign.outcomes.rejections,
      denominator: applicationDenominator(rejectionCohort),
      displayed: campaign.drilldown.outcomes.rejections.length,
      localOnly: localOnlyCounts ? localOnlyCounts.outcomes.rejections : null,
    },
    {
      key: 'withdrawals',
      label: 'Withdrawals',
      count: campaign.outcomes.withdrawals,
      denominator: applicationDenominator(withdrawalCohort),
      displayed: campaign.drilldown.outcomes.withdrawals.length,
      localOnly: localOnlyCounts ? localOnlyCounts.outcomes.withdrawals : null,
    },
    {
      key: 'unknown',
      label: 'Unknown outcomes',
      count: campaign.outcomes.unknown,
      denominator: campaign.applications > 0 ? `${campaign.applications} apps` : null,
      displayed: campaign.drilldown.outcomes.unknown.length,
      localOnly: localOnlyCounts ? localOnlyCounts.outcomes.unknown : null,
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
    {localOnly.status === 'unavailable'
      ? <p className="campaign-analytics-local-only">
        Local-only mock breakdown unavailable: {localOnly.reason === 'truncated'
          ? 'capped drill-through rows are incomplete'
          : 'some legacy records do not record a target'}.
      </p>
      : hasLocalOnly && localOnlyCounts && <p className="campaign-analytics-local-only">
        Local-only mock records included in these totals and rates (not real employer outcomes): {localOnlyCounts.applications} application{localOnlyCounts.applications === 1 ? '' : 's'}, {localOnlyCounts.responses} response{localOnlyCounts.responses === 1 ? '' : 's'}, {localOnlyCounts.interviews} interview{localOnlyCounts.interviews === 1 ? '' : 's'}, {localOnlyCounts.outcomes.offers} offer{localOnlyCounts.outcomes.offers === 1 ? '' : 's'}, {localOnlyCounts.outcomes.rejections} rejection{localOnlyCounts.outcomes.rejections === 1 ? '' : 's'}, {localOnlyCounts.outcomes.withdrawals} withdrawal{localOnlyCounts.outcomes.withdrawals === 1 ? '' : 's'}, {localOnlyCounts.outcomes.unknown} unknown outcome{localOnlyCounts.outcomes.unknown === 1 ? '' : 's'}.
      </p>}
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
              {stage.localOnly !== null && stage.localOnly > 0 ? <small> · {stage.localOnly} local-only mock</small> : null}
            </span>
          </button>;
        })}
      </div>
    </section>
    {campaign.configurations.length > 0 && <section aria-label="Historical campaign configuration"><h4>Captured campaign configuration</h4><ul>{campaign.configurations.map(config => <li key={campaignConfigurationKey(config)}><strong>{config.name}</strong> · version captured <time>{config.updated_at}</time><pre>{JSON.stringify(config, null, 2)}</pre></li>)}</ul></section>}
    <section aria-label="Daily campaign event totals"><h4>Daily campaign activity (UTC)</h4>
      <p>Counts reflect deduplicated records on each event date; unrecorded outcomes are not assigned a date.</p>
      {campaign.time_series.length ? <ul className="campaign-daily-list">{campaign.time_series.map(day => {
      const width = day.known_new_jobs > 0
        ? Math.max(4, Math.round((day.known_new_jobs / maxDayJobs) * 100))
        : 0;
      return <li key={day.date} className="campaign-daily-row">
        <span>{day.date}: {day.search_runs} runs; {day.runs_with_new_job_counts} counted; {day.discovered_jobs === null ? `${day.known_new_jobs} known jobs, total unknown` : `${day.discovered_jobs} jobs`}<br/>
          Qualified matches: {campaign.qualified_matches === null ? 'unknown' : day.qualified_matches ?? 'unavailable'}; applications: {day.applications ?? 'unavailable'}; responses: {day.responses ?? 'unavailable'}; interviews: {day.interviews ?? 'unavailable'}; offers: {day.offers ?? 'unavailable'}; rejections: {day.rejections ?? 'unavailable'}; withdrawals: {day.withdrawals ?? 'unavailable'}.
        </span>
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
            <SearchRunFlowReadback profileId={profileId} runId={run.run_id} flowRequest={flowRequest}/>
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
            {show('applications') && campaign.drilldown.applications.map((record, index) => <li key={`application:${index}:${record.application_id}`}>Application · {record.application_id} · job {record.job_id} · {record.lineage_status}<TargetStatusMarker target={record.target}/>{record.campaign_configuration_version && <> · <ConfigurationVersion version={record.campaign_configuration_version}/></>} · created {record.created_at || 'unknown'}</li>)}
            {show('responses') && campaign.drilldown.responses.map(record => <FunnelEventRecord key={`response:${record.event_id}`} label="Response" record={record}/>)}
            {show('interviews') && campaign.drilldown.interviews.map(record => <FunnelEventRecord key={`interview:${record.event_id}`} label="Interview" record={record}/>)}
            {show('offers') && campaign.drilldown.outcomes.offers.map(record => <FunnelEventRecord key={`offer:${record.event_id}`} label="Offer" record={record}/>)}
            {show('rejections') && campaign.drilldown.outcomes.rejections.map(record => <FunnelEventRecord key={`rejection:${record.event_id}`} label="Rejection" record={record}/>)}
            {show('withdrawals') && campaign.drilldown.outcomes.withdrawals.map(record => <FunnelEventRecord key={`withdrawal:${record.event_id}`} label="Withdrawal" record={record}/>)}
            {show('unknown') && campaign.drilldown.outcomes.unknown.map((record, index) => <li key={`unknown:${index}:${record.application_id}`}>Unknown outcome · {record.application_id} · job {record.job_id} · {record.lineage_status}<TargetStatusMarker target={record.target}/> · created {record.created_at || 'unknown'}</li>)}
          </ul>}
    </section>
    <p>{campaign.attribution_coverage === 'DISCOVERY_ONLY' ? 'Campaign attribution covers discovery runs only.' : campaign.attribution_coverage === 'DISCOVERY_AND_FUNNEL' ? 'Campaign attribution includes explicit downstream lineage records.' : 'This activity is unattributed to a campaign; records without deterministic campaign lineage are shown here as unknown/unattributed.'}</p>
  </article>;
}

export function CampaignAnalytics({profileId, startAt, endAt, request = defaultRequest, flowRequest = defaultFlowRequest}: {
  profileId: string; startAt?: string; endAt?: string; request?: Request; flowRequest?: FlowRequest;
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
        profileId={profileId}
        flowRequest={flowRequest}
      />)}
      <ul>{visible.limitations.map((item, index) => <li key={`${index}:${item}`}>{item}</li>)}</ul>
    </>}
  </section>;
}
