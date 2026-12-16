import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { SourceHealthDashboard, type GlobalSourceHealth, type CompanySourceHealth } from './source-health-dashboard';

const globalSource: GlobalSourceHealth = {
  id: 'feed-a', name: 'Public Jobs', provider: 'remotive', strategy: 'PUBLIC_JSON',
  enabled: true, health_status: 'HEALTHY', last_success: '2026-11-15T12:00:00Z',
  last_attempt: '2026-11-15T12:00:00Z', consecutive_failures: 0, jobs_seen: 24,
  backoff_until: null, last_error: null,
};

const companySource: CompanySourceHealth = {
  id: 'employer-a', company_name: 'Example Employer', provider: 'json_feed', ats_provider: 'greenhouse',
  collection_strategy: 'ATS_API', enabled: true, status: 'HEALTHY',
  profile_id: 'applicant-a', priority: 'USER_PINNED',
  jobs_found: 7, relevant_jobs: 3, last_checked: '2026-11-15T11:30:00Z',
  last_success: '2026-11-15T13:00:00Z', next_check: '2026-11-16T13:00:00Z',
};

function render(globals: GlobalSourceHealth[], companies: CompanySourceHealth[]) {
  return renderToStaticMarkup(<SourceHealthDashboard globalSources={globals} companySources={companies}/>);
}

describe('source health dashboard', () => {
  it('shows separate global/company tables with every named metric and a truthful unknown', () => {
    const html = render([globalSource], [companySource]);
    for (const header of ['Source', 'Type', 'Strategy', 'Health', 'Last Success',
      'Last Failure', 'Jobs Seen', 'New Jobs', 'Duplicates', 'Duration', 'Next Run']) {
      expect(html).toContain('<th scope="col">' + header + '</th>');
    }
    expect(html).toContain('Global Sources');
    expect(html).toContain('Company Sources');
    expect(html).toContain('Public Jobs');
    expect(html).toContain('Example Employer');
    expect(html).toContain('24');
    expect(html).toContain('7 (currently found)');
    expect(html).toContain('Not recorded');
    expect(html).toContain('Unmeasured fields are not zero');
  });

  it('uses only verified failure timestamps, never raw error details or secret API fields', () => {
    const html = render([Object.assign({
      ...globalSource, health_status: 'DEGRADED', consecutive_failures: 2,
      last_attempt: '2026-11-16T02:00:00Z',
      last_error: 'PRIVATE_DETAIL_DO_NOT_PRINT',
    }, {endpoint: 'https://private.example/token'})], [{
      ...companySource, status: 'FAILED', monitoring: {
        revision: 1, enabled: true, poll_interval: 3600,
        status: 'FAILED', failure_count: 1, last_attempt: '2026-11-16T03:00:00Z',
        next_due: null, last_error: 'SECRET_FAILURE', operation_id: null,
        rediscovery_operation_id: null, authorization: null,
      },
    }]);
    expect(html).toContain('2026-11-16 02:00 UTC');
    expect(html).toContain('2026-11-16 03:00 UTC');
    expect(html).not.toContain('PRIVATE_DETAIL_DO_NOT_PRINT');
    expect(html).not.toContain('SECRET_FAILURE');
    expect(html).not.toContain('private.example');
  });

  it('keeps disabled sources paused and never invents scheduled execution', () => {
    const html = render([{
      ...globalSource, enabled: false, backoff_until: '2026-11-18T12:00:00Z',
    }], [{...companySource, enabled: false, next_check: '2026-11-18T12:00:00Z'}]);
    expect(html).toContain('Disabled');
    expect(html.match(/Paused/g)?.length).toBe(2);
    expect(html).not.toContain('2026-11-18');
  });

  it('shows global schedule eligibility, running work, and unknown evidence accurately', () => {
    const html = render([
      {...globalSource, source_policy_schedule: {
        state: 'ELIGIBLE_AFTER', eligible_after: '2026-12-13T15:10:00+00:00',
      }},
      {...globalSource, id: 'queued', source_policy_schedule: {
        state: 'ACTIVE_QUEUED', eligible_after: null,
      }},
      {...globalSource, id: 'running', source_policy_schedule: {
        state: 'ACTIVE_RUNNING', eligible_after: null,
      }},
      {...globalSource, id: 'no-profile', source_policy_schedule: {
        state: 'NO_ELIGIBLE_PROFILE', eligible_after: null,
      }},
      {...globalSource, id: 'eligible', source_policy_schedule: {
        state: 'ELIGIBLE_NOW', eligible_after: null,
      }},
      {...globalSource, id: 'unknown', source_policy_schedule: {
        state: 'UNKNOWN_OTHER_SCHEDULE', eligible_after: '2026-12-14T02:00:00+00:00',
      }},
      {...globalSource, id: 'unavailable', backoff_until: '2025-12-13T14:10:00+00:00'},
    ], []);
    expect(html).toContain('Eligible after 2026-12-13 15:10 UTC');
    expect(html).toContain('Collection queued');
    expect(html).toContain('Collection running');
    expect(html).toContain('No eligible search profile');
    expect(html).toContain('Eligible now');
    expect(html).toContain('Schedule not exposed');
    expect(html).toContain('For company sources, it shows the recorded next check.');
    expect(html).not.toContain('2026-12-14');
    expect(html).not.toContain('2025-12-13');
  });

  it('renders measured zeroes separately from unknown and labels partial observed batches', () => {
    const html = render([
      {...globalSource, collection_snapshot: {
        captured_at: '2026-12-12T10:00:00+00:00', new_postings: 0,
        duplicates: 0, rejected: 0, partial: false, scope: 'OBSERVED_BATCH',
      }},
      {...globalSource, id: 'partial', collection_snapshot: {
        captured_at: '2026-12-12T11:00:00+00:00', new_postings: 2,
        duplicates: 1, rejected: 3, partial: true, scope: 'OBSERVED_BATCH',
      }},
      {...globalSource, id: 'legacy', collection_snapshot: null},
    ], []);
    const table = html.match(/<table aria-label="Global Sources health table">([\s\S]*?)<\/table>/)?.[1];
    expect(table).toBeDefined();
    expect(table).toContain('<th scope="col">Count Snapshot</th>');
    expect(table).toContain('>0</td>');
    expect(table).toContain('>2 (partial observed batch; 3 rejected)</td>');
    expect(table).toContain('>1 (partial observed batch; 3 rejected)</td>');
    expect(table).toContain('2026-12-12 10:00 UTC');
    expect(table).toContain('2026-12-12 11:00 UTC');
    expect(table).toContain('Not recorded');
    expect(html).toContain('not profile match totals or full-feed totals');
  });

  it('handles empty source groups without implying successful collection', () => {
    const html = render([], []);
    expect(html).toContain('No global sources configured.');
    expect(html).toContain('No company sources enrolled.');
    expect(html).not.toContain('0 jobs collected');
  });

  it('shows a company-specific health table with all eight required live columns', () => {
    const feedSource: CompanySourceHealth = {
      ...companySource, id: 'feed-source', company_name: 'JSON Feed Employer',
      provider: 'json_feed', ats_provider: null,
    };
    const html = render([globalSource], [companySource, feedSource]);
    const table = html.match(/<table aria-label="Company health dashboard table">([\s\S]*?)<\/table>/)?.[1];
    expect(table).toBeDefined();
    for (const header of ['Company', 'ATS', 'Priority', 'Jobs', 'Relevant Jobs',
      'Last Validation', 'Last Collection', 'Consecutive Failures']) {
      expect(table).toContain('<th scope="col">' + header + '</th>');
    }
    const knownAtsRow = table?.match(/<tr[^>]*>[\s\S]*?Example Employer[\s\S]*?<\/tr>/)?.[0];
    expect(knownAtsRow).toContain('<td>greenhouse</td>');
    const feedRow = table?.match(/<tr[^>]*>[\s\S]*?JSON Feed Employer[\s\S]*?<\/tr>/)?.[0];
    expect(feedRow).toContain('<td>Not recorded</td>');
    expect(feedRow).not.toContain('<td>json_feed</td>');
    for (const value of ['Example Employer', 'USER_PINNED',
      '>7</td>', '>3</td>', '2026-11-15 11:30 UTC', '2026-11-15 13:00 UTC',
      'Not monitored']) expect(table).toContain(value);
    expect(html).toContain('Last Validation records source validation');
    expect(html).toContain('Possible Match or stronger (score 60+)');
  });

  it('does not invent relevant jobs or failure counts for unmonitored companies', () => {
    const html = render([], [{...companySource, profile_id: null, relevant_jobs: 0,
      jobs_found: -3, monitoring: null, last_checked: null, last_success: null}]);
    const table = html.match(/<table aria-label="Company health dashboard table">([\s\S]*?)<\/table>/)?.[1];
    expect(table).toContain('Select a profile');
    expect(table).toContain('Not monitored');
    expect(table).toContain('Not recorded');
    expect(table).not.toContain('>-3</td>');
    expect(table).not.toContain('>0</td>');
  });

  it('shows monitored consecutive failures and escapes untrusted employer fields', () => {
    const html = render([], [{...companySource, company_name: '<img src=x>',
      ats_provider: '<script>ats</script>', priority: '<svg onload=alert(1)>',
      last_checked: 'invalid-time', monitoring: {
        revision: 1, enabled: true, poll_interval: 3600,
        status: 'FAILED', failure_count: 3, last_attempt: '2026-11-15T13:00:00Z',
        next_due: null, last_error: 'PRIVATE_MONITOR_FAILURE', operation_id: null,
        rediscovery_operation_id: null, authorization: null,
      }}]);
    const table = html.match(/<table aria-label="Company health dashboard table">([\s\S]*?)<\/table>/)?.[1];
    expect(table).toContain('&lt;img src=x&gt;');
    expect(table).toContain('&lt;script&gt;ats&lt;/script&gt;');
    expect(table).toContain('&lt;svg onload=alert(1)&gt;');
    expect(table).toContain('>3</td>');
    expect(table).toContain('Not recorded');
    expect(html).not.toContain('PRIVATE_MONITOR_FAILURE');
    expect(html).not.toContain('<img');
  });

  it('rejects invalid timestamps and escapes untrusted source names', () => {
    const html = render([{
      ...globalSource, name: '<script>danger</script>', last_success: 'bad-time',
      last_attempt: null, jobs_seen: Number.NaN,
    }], []);
    expect(html).toContain('&lt;script&gt;danger&lt;/script&gt;');
    expect(html).not.toContain('<script>');
    expect(html).not.toContain('NaN');
    expect(html).toContain('Not recorded');
  });

  it('renders measured nonnegative duration including explicit 0 ms and explains snapshot scope', () => {
    const html = render([
      {...globalSource, id: 'zero-ms', collection_snapshot: {
        captured_at: '2026-12-13T10:00:00+00:00', new_postings: 0,
        duplicates: 0, rejected: 0, partial: false, duration_ms: 0, scope: 'OBSERVED_BATCH',
      }},
      {...globalSource, id: 'measured-ms', collection_snapshot: {
        captured_at: '2026-12-13T11:00:00+00:00', new_postings: 1,
        duplicates: 0, rejected: 0, partial: false, duration_ms: 375, scope: 'OBSERVED_BATCH',
      }},
    ], [companySource]);
    const globalTable = html.match(/<table aria-label="Global Sources health table">([\s\S]*?)<\/table>/)?.[1];
    const companyTable = html.match(/<table aria-label="Company Sources health table">([\s\S]*?)<\/table>/)?.[1];
    expect(globalTable).toContain('>0 ms</td>');
    expect(globalTable).toContain('>375 ms</td>');
    expect(companyTable).not.toContain('ms</td>');
    expect(companyTable).toContain('<td>Not recorded</td>');
    expect(html).toContain('observed collection and ingestion time through the snapshot');
  });

  it('keeps legacy null or invalid snapshot durations as Not recorded', () => {
    const baseSnapshot = {
      captured_at: '2026-12-13T10:00:00+00:00', new_postings: 1,
      duplicates: 0, rejected: 0, partial: false, scope: 'OBSERVED_BATCH' as const,
    };
    const html = render([
      {...globalSource, id: 'legacy-omitted', collection_snapshot: {...baseSnapshot}},
      {...globalSource, id: 'legacy-null', collection_snapshot: {...baseSnapshot, duration_ms: null}},
      {...globalSource, id: 'neg', collection_snapshot: {...baseSnapshot, duration_ms: -5}},
      {...globalSource, id: 'frac', collection_snapshot: {...baseSnapshot, duration_ms: 12.5}},
      {...globalSource, id: 'nan', collection_snapshot: {...baseSnapshot, duration_ms: Number.NaN}},
      {...globalSource, id: 'inf', collection_snapshot: {...baseSnapshot, duration_ms: Number.POSITIVE_INFINITY}},
    ], []);
    const globalTable = html.match(/<table aria-label="Global Sources health table">([\s\S]*?)<\/table>/)?.[1];
    expect(globalTable).toBeDefined();
    expect(globalTable).not.toContain('ms</td>');
    expect(globalTable).not.toContain('-5');
    expect(globalTable).not.toContain('12.5');
    expect(globalTable).not.toContain('NaN');
    expect(globalTable).not.toContain('Infinity');
    expect(globalTable?.match(/<td>Not recorded<\/td>/g)?.length).toBeGreaterThanOrEqual(6);
  });

  it('renders measured monitored company refresh duration including 0 ms and explains company scope', () => {
    const monitoringBase = {
      revision: 1, enabled: true, poll_interval: 3600, status: 'HEALTHY', failure_count: 0,
      last_attempt: '2026-12-13T12:00:00Z', next_due: '2026-12-13T13:00:00Z', last_error: null,
      operation_id: null, rediscovery_operation_id: null, authorization: 'USER_REVIEWED',
    };
    const html = render([], [
      {...companySource, id: 'company-zero', monitoring: {...monitoringBase, duration_ms: 0}},
      {...companySource, id: 'company-measured', monitoring: {...monitoringBase, duration_ms: 425}},
    ]);
    const companyTable = html.match(/<table aria-label="Company Sources health table">([\s\S]*?)<\/table>/)?.[1];
    const companyHealthTable = html.match(/<table aria-label="Company health dashboard table">([\s\S]*?)<\/table>/)?.[1];
    expect(companyTable).toContain('>0 ms</td>');
    expect(companyTable).toContain('>425 ms</td>');
    expect(companyHealthTable).toBeDefined();
    expect(companyHealthTable).not.toContain('ms</td>');
    expect(html).toContain('latest qualifying observed global batch');
    expect(html).toContain('last successful monitored refresh and import');
  });

  it('keeps legacy null or invalid company monitoring durations as Not recorded', () => {
    const monitoringBase = {
      revision: 1, enabled: true, poll_interval: 3600, status: 'HEALTHY', failure_count: 0,
      last_attempt: '2026-12-13T12:00:00Z', next_due: '2026-12-13T13:00:00Z', last_error: null,
      operation_id: null, rediscovery_operation_id: null, authorization: 'USER_REVIEWED',
    };
    const html = render([], [
      {...companySource, id: 'company-unmonitored', monitoring: null},
      {...companySource, id: 'company-legacy-omitted', monitoring: {...monitoringBase}},
      {...companySource, id: 'company-legacy-null', monitoring: {...monitoringBase, duration_ms: null}},
      {...companySource, id: 'company-neg', monitoring: {...monitoringBase, duration_ms: -1}},
      {...companySource, id: 'company-frac', monitoring: {...monitoringBase, duration_ms: 12.5}},
      {...companySource, id: 'company-nan', monitoring: {...monitoringBase, duration_ms: Number.NaN}},
      {...companySource, id: 'company-inf', monitoring: {...monitoringBase, duration_ms: Number.POSITIVE_INFINITY}},
    ]);
    const companyTable = html.match(/<table aria-label="Company Sources health table">([\s\S]*?)<\/table>/)?.[1];
    expect(companyTable).toBeDefined();
    expect(companyTable).not.toContain('ms</td>');
    expect(companyTable).not.toContain('>-1 ms</td>');
    expect(companyTable).not.toMatch(/<td>-1<\/td>|>-1 ms<\/td>/);
    expect(companyTable).not.toContain('12.5');
    expect(companyTable).not.toContain('NaN');
    expect(companyTable).not.toContain('Infinity');
    expect(companyTable?.match(/<td>Not recorded<\/td>/g)?.length).toBeGreaterThanOrEqual(7);
  });

  it('renders measured monitored company batch counts including zero and preserves Company health table', () => {
    const monitoringBase = {
      revision: 1, enabled: true, poll_interval: 3600, status: 'HEALTHY', failure_count: 0,
      last_attempt: '2026-12-13T12:00:00Z', next_due: '2026-12-13T13:00:00Z', last_error: null,
      operation_id: null, rediscovery_operation_id: null, authorization: 'USER_REVIEWED',
    };
    const html = render([], [
      {...companySource, id: 'company-empty', monitoring: {
        ...monitoringBase, new_postings: 0, duplicates: 0, duration_ms: 0,
      }},
      {...companySource, id: 'company-measured', monitoring: {
        ...monitoringBase, new_postings: 1, duplicates: 1, duration_ms: 425,
      }},
      {...companySource, id: 'company-html-unpreserved', monitoring: {
        ...monitoringBase, new_postings: 2, duplicates: null, duration_ms: 150,
      }},
    ]);
    const companyTable = html.match(/<table aria-label="Company Sources health table">([\s\S]*?)<\/table>/)?.[1];
    const companyHealthTable = html.match(/<table aria-label="Company health dashboard table">([\s\S]*?)<\/table>/)?.[1];
    expect(companyTable).toBeDefined();
    expect(companyTable).toContain('>0</td>');
    expect(companyTable).toContain('>1</td>');
    expect(companyTable).toContain('>2</td>');
    expect(companyTable).toContain('<td>Not recorded</td>');
    expect(companyHealthTable).toBeDefined();
    expect(companyHealthTable).not.toContain('New Jobs');
    expect(companyHealthTable).not.toContain('Duplicates');
    expect(html).toContain('observed batch scope only');
  });

  it('keeps legacy null or invalid company monitoring counts as Not recorded', () => {
    const monitoringBase = {
      revision: 1, enabled: true, poll_interval: 3600, status: 'HEALTHY', failure_count: 0,
      last_attempt: '2026-12-13T12:00:00Z', next_due: '2026-12-13T13:00:00Z', last_error: null,
      operation_id: null, rediscovery_operation_id: null, authorization: 'USER_REVIEWED',
    };
    const html = render([], [
      {...companySource, id: 'company-unmonitored', monitoring: null},
      {...companySource, id: 'company-legacy-omitted', monitoring: {...monitoringBase}},
      {...companySource, id: 'company-legacy-null', monitoring: {
        ...monitoringBase, new_postings: null, duplicates: null,
      }},
      {...companySource, id: 'company-neg', monitoring: {
        ...monitoringBase, new_postings: -1, duplicates: -2,
      }},
      {...companySource, id: 'company-frac', monitoring: {
        ...monitoringBase, new_postings: 1.5, duplicates: 2.5,
      }},
      {...companySource, id: 'company-nan', monitoring: {
        ...monitoringBase, new_postings: Number.NaN, duplicates: Number.POSITIVE_INFINITY,
      }},
    ]);
    const companyTable = html.match(/<table aria-label="Company Sources health table">([\s\S]*?)<\/table>/)?.[1];
    expect(companyTable).toBeDefined();
    expect(companyTable).not.toContain('>-1</td>');
    expect(companyTable).not.toContain('>-2</td>');
    expect(companyTable).not.toContain('1.5');
    expect(companyTable).not.toContain('2.5');
    expect(companyTable).not.toContain('NaN');
    expect(companyTable).not.toContain('Infinity');
    expect(companyTable).not.toContain('>0</td>');
    expect(companyTable?.match(/<td>Not recorded<\/td>/g)?.length).toBeGreaterThanOrEqual(12);
  });
});
