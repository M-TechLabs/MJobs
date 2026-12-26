import { api } from './api';

export type DashboardMetricValues = {
  jobs_discovered_today: number;
  unique_jobs: number;
  duplicates_merged: number;
  new_companies: number;
  direct_company_sources_added: number;
  strong_matches: number;
  applications_prepared: number;
  applications_submitted: number;
  confirmations_reported_by_you?: number;
  manual_reviews: number;
  interviews: number;
  offers: number;
};

export type DashboardMetricsResponse = {
  profile_id: string;
  as_of_date_utc: string;
  metrics: DashboardMetricValues;
};

const METRIC_KEYS: (keyof DashboardMetricValues)[] = [
  'jobs_discovered_today', 'unique_jobs', 'duplicates_merged', 'new_companies',
  'direct_company_sources_added', 'strong_matches', 'applications_prepared',
  'applications_submitted', 'manual_reviews', 'interviews', 'offers',
];

function isRecord(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value);
}

function validProfileId(value: string): boolean {
  return typeof value === 'string' && !!value.trim() && value === value.trim() &&
    value.length <= 128 && value !== '.' && value !== '..' &&
    !/[\\/\u0000-\u001f\u007f]/.test(value);
}

function validDate(value: unknown): value is string {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const parsed = new Date(`${value}T00:00:00Z`);
  return Number.isFinite(parsed.getTime()) && parsed.toISOString().slice(0, 10) === value;
}

function normalizeResponse(value: unknown, profileId: string): DashboardMetricsResponse {
  if (!isRecord(value) || value.profile_id !== profileId) {
    throw new Error('DASHBOARD_METRICS_RESPONSE_INVALID');
  }
  const asOfDate = value.as_of_date_utc;
  const metrics = value.metrics;
  const keys = [...METRIC_KEYS];
  if (isRecord(metrics) && 'confirmations_reported_by_you' in metrics) keys.push('confirmations_reported_by_you');
  if (!validDate(asOfDate) || !isRecord(metrics) || keys.some(key => {
    const metric = metrics[key];
    return typeof metric !== 'number' || !Number.isSafeInteger(metric) || metric < 0;
  })) throw new Error('DASHBOARD_METRICS_RESPONSE_INVALID');
  return {
    profile_id: profileId,
    as_of_date_utc: asOfDate,
    metrics: Object.fromEntries(keys.map(key => [key, metrics[key]])) as DashboardMetricValues,
  };
}

export async function loadDashboardMetrics(profileId: string): Promise<DashboardMetricsResponse> {
  if (!validProfileId(profileId)) throw new Error('DASHBOARD_METRICS_PROFILE_INVALID');
  const result = await api<unknown>(
    `/profiles/${encodeURIComponent(profileId)}/dashboard/metrics`,
  );
  return normalizeResponse(result, profileId);
}
