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
});
