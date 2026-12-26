// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { ErrorManagementDiagnostics, type DiagnosticOperation, type DiagnosticSource } from './error-management';
import type { DiscoveryRequest } from './company-discovery-requests';
import type { DiscoveryActivity } from './company-activity';

const callbacks = () => ({
  onRetryOperation: vi.fn(),
  onDismissOperation: vi.fn(),
  onReviewDiscovery: vi.fn(async () => undefined),
  onDismissDiscovery: vi.fn(async () => undefined),
  onOpenJob: vi.fn(),
  onOpenApplication: vi.fn(),
  onOpenSources: vi.fn(),
  onRefresh: vi.fn(),
});

const baseProps = () => ({
  profileId: 'profile-one',
  busy: false,
  loading: false,
  loadError: false,
  operationMode: 'PERSONAL' as const,
  operations: [] as DiagnosticOperation[],
  deadLetters: [] as DiagnosticOperation[],
  sources: [] as DiagnosticSource[],
  discoveryRequests: [] as DiscoveryRequest[],
  discoveryActivity: [] as DiscoveryActivity[],
  ...callbacks(),
});

describe('ErrorManagementDiagnostics', () => {
  it('classifies ATS failures from safe error metadata rather than detection confidence', () => {
    const props = baseProps();
    props.operations = [
      {
        id: 'ats-review-required', entity_id: 'company-one', kind: 'COMPANY_DISCOVER',
        state: 'FAILED', error: 'COMPANY_ATS_REVIEW_REQUIRED', error_category: 'COMPANY_ATS_REVIEW_REQUIRED',
      },
      {
        id: 'ats-enumeration-unsupported', entity_id: 'company-two', kind: 'COMPANY_DISCOVER',
        state: 'FAILED', error: 'COMPANY_ATS_ENUMERATION_UNSUPPORTED', error_category: 'COMPANY_ATS_ENUMERATION_UNSUPPORTED',
      },
      {
        id: 'ats-tenant-review', entity_id: 'company-four', kind: 'COMPANY_DISCOVER',
        state: 'FAILED', error: 'COMPANY_ATS_TENANT_REVIEW_REQUIRED', error_category: 'COMPANY_ATS_TENANT_REVIEW_REQUIRED',
      },
      {
        id: 'ats-binding-review', entity_id: 'company-five', kind: 'COMPANY_SOURCE_REFRESH',
        state: 'BLOCKED', error: 'COMPANY_ATS_BINDING_REVIEW_REQUIRED', error_category: 'COMPANY_ATS_BINDING_REVIEW_REQUIRED',
      },
      {
        id: 'ats-tenant-review-lookalike', entity_id: 'company-six', kind: 'COMPANY_DISCOVER',
        state: 'FAILED', error: 'COMPANY_ATS_TENANT_REVIEW_REQUIRED_FAKE',
      },
      {
        id: 'company-discovery-failure', entity_id: 'company-three', kind: 'COMPANY_DISCOVER',
        state: 'FAILED', error: 'COMPANY_DISCOVERY_REVIEW_REQUIRED',
      },
    ];
    props.discoveryActivity = [
      {
        id: 'ats-failed-without-match', message: 'Company discovery attempt needs review.', timestamp: null,
        details: {
          company: 'Example Employer', triggers: [], attemptState: 'FAILED', attemptCount: 1,
          atsProvider: null, confidence: null, confidenceBasis: null, evidence: [],
          sourceCreated: false, results: null, error: 'The careers system needs a manual review.',
        },
      },
      {
        id: 'ats-unsupported-without-match', message: 'Company discovery attempt needs review.', timestamp: null,
        details: {
          company: 'Unsupported Employer', triggers: [], attemptState: 'FAILED', attemptCount: 1,
          atsProvider: null, confidence: null, confidenceBasis: null, evidence: [],
          sourceCreated: false, results: null, error: 'This careers system is not supported yet.',
        },
      },
      {
        id: 'discovery-failure-after-ats-match', message: 'Company discovery attempt needs review.', timestamp: null,
        details: {
          company: 'Another Employer', triggers: [], attemptState: 'FAILED', attemptCount: 1,
          atsProvider: 'Greenhouse', confidence: 0.94, confidenceBasis: 'ATS detection',
          evidence: ['ATS detected'], sourceCreated: false, results: null,
          error: 'No official employer website could be verified.',
        },
      },
    ];

    const html = renderToStaticMarkup(<ErrorManagementDiagnostics {...props} />);
    const rendered = new DOMParser().parseFromString(html, 'text/html');
    const atsFailures = rendered.querySelector('[aria-label="ATS detection failures"]')?.textContent || '';
    const companyFailures = rendered.querySelector('[aria-label="Company discovery failures"]')?.textContent || '';

    expect(atsFailures).toContain('COMPANY_ATS_REVIEW_REQUIRED');
    expect(atsFailures).toContain('COMPANY_ATS_ENUMERATION_UNSUPPORTED');
    expect(atsFailures).toContain('COMPANY_ATS_TENANT_REVIEW_REQUIRED');
    expect(atsFailures).toContain('COMPANY_ATS_BINDING_REVIEW_REQUIRED');
    expect(atsFailures).toContain('The careers system needs a manual review.');
    expect(atsFailures).toContain('This careers system is not supported yet.');
    expect(atsFailures).not.toContain('No official employer website could be verified.');
    expect(companyFailures).toContain('COMPANY_DISCOVERY_REVIEW_REQUIRED');
    expect(companyFailures).toContain('COMPANY_ATS_TENANT_REVIEW_REQUIRED_FAKE');
    expect(companyFailures).not.toContain('COMPANY_ATS_REVIEW_REQUIRED');
    expect(companyFailures).not.toContain('COMPANY_ATS_ENUMERATION_UNSUPPORTED');
    expect(companyFailures).not.toMatch(/\bCOMPANY_ATS_TENANT_REVIEW_REQUIRED\b/);
    expect(companyFailures).not.toMatch(/\bCOMPANY_ATS_BINDING_REVIEW_REQUIRED\b/);
  });

  it('lists all required error categories and presents only safe failure details', () => {
    const props = baseProps();
    props.sources = [{
      id: 'source-one', name: 'Public jobs', provider: 'greenhouse', tenant: 'sample',
      enabled: true, health_status: 'FAILED', last_error: 'https://private.invalid/?token=private-token',
    }];
    props.operations = [
      { id: 'browser-one', entity_id: 'profile-one', kind: 'APPLICATION_DRY_RUN', state: 'FAILED', error: 'BROWSER_TIMEOUT', error_category: 'BROWSER_FAILURE', attempt_count: 1, updated_at: '2026-12-01T00:00:00Z', params: { job_id: 'job-one' } },
      { id: 'ai-one', entity_id: 'profile-one', kind: 'AI_EVALUATE', state: 'DEAD_LETTERED', error: 'AI_PROVIDER_UNAVAILABLE', error_category: 'AI_PROVIDER_UNAVAILABLE', attempt_count: 2, updated_at: '2026-12-02T00:00:00Z' },
      { id: 'document-one', entity_id: 'profile-one', kind: 'PREPARE', state: 'FAILED', error: 'DOCUMENT_GENERATION_FAILED', attempt_count: 1, updated_at: '2026-12-03T00:00:00Z' },
      { id: 'application-one', entity_id: 'application-one', kind: 'APPLY_MOCK', state: 'BLOCKED', error: 'SUBMISSION_UNCONFIRMED', error_category: 'SUBMISSION_UNCONFIRMED', attempt_count: 1, updated_at: '2026-12-04T00:00:00Z' },
    ];
    props.discoveryRequests = [{
      id: 'discovery-one', revision: 2, company_name: 'Example Employer', job_title: null,
      reasons: [], highest_match_score: null, status: 'FAILED', reason: 'SOURCE_REVIEW_REQUIRED',
      selected_website: null, authorization: null, operation_id: null, last_seen_at: '2026-12-05T00:00:00Z',
    }];
    props.discoveryActivity = [{
      id: 'ats-failure', message: 'Company discovery attempt needs review.', timestamp: null,
      details: {
        company: 'Example Employer', triggers: [], attemptState: 'FAILED', attemptCount: 1,
        atsProvider: null, confidence: null, confidenceBasis: 'ATS detection', evidence: [],
        sourceCreated: false, results: null, error: 'The careers system needs a manual review.',
      },
    }];

    const html = renderToStaticMarkup(<ErrorManagementDiagnostics {...props} />);

    for (const category of [
      'Source failures', 'Company discovery failures', 'ATS detection failures',
      'Browser failures', 'AI errors', 'Document failures', 'Submission failures',
    ]) expect(html).toContain(category);
    expect(html).toContain('Public jobs');
    expect(html).toContain('Example Employer');
    expect(html).toContain('BROWSER_TIMEOUT');
    expect(html).toContain('AI_PROVIDER_UNAVAILABLE');
    expect(html).toContain('DOCUMENT_GENERATION_FAILED');
    expect(html).toContain('SUBMISSION_UNCONFIRMED');
    expect(html).toContain('The careers system needs a manual review.');
    expect(html).not.toContain('private.invalid');
    expect(html).not.toContain('private-token');
    expect(renderToStaticMarkup(<ErrorManagementDiagnostics {...props} discoveryActivity={[]} />))
      .toContain('does not retain standalone ATS detection failures');
  });

  it('offers explicit retry and dismiss only for listed dead-letter operations', async () => {
    const props = baseProps();
    const retryable: DiagnosticOperation = {
      id: 'dead-ai', entity_id: 'profile-one', kind: 'AI_EVALUATE', state: 'DEAD_LETTERED',
      error: 'AI_PROVIDER_UNAVAILABLE', attempt_count: 3, updated_at: '2026-12-02T00:00:00Z', retryable: true,
      params: { job_id: 'job-one' },
    };
    const applicationFailure: DiagnosticOperation = {
      id: 'blocked-application', entity_id: 'application-one', kind: 'APPLY_MOCK', state: 'BLOCKED',
      error: 'SUBMISSION_UNCONFIRMED', attempt_count: 1, updated_at: '2026-12-03T00:00:00Z',
    };
    const nonRetryable: DiagnosticOperation = {
      id: 'dead-company', entity_id: 'profile-one', kind: 'COMPANY_DISCOVER', state: 'DEAD_LETTERED',
      error: 'COMPANY_DISCOVERY_REVIEW_REQUIRED', attempt_count: 2, updated_at: '2026-12-03T00:00:00Z', retryable: false,
    };
    props.operations = [retryable, applicationFailure, nonRetryable, {
      id: 'failed-document', entity_id: 'profile-one', kind: 'PREPARE', state: 'FAILED',
      error: 'DOCUMENT_GENERATION_FAILED', attempt_count: 1, updated_at: '2026-12-04T00:00:00Z',
    }];
    props.deadLetters = [retryable, nonRetryable];
    const container = document.createElement('div');
    document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<ErrorManagementDiagnostics {...props} />));
      expect(container.querySelector('[aria-label="Retry AI_EVALUATE operation"]')).not.toBeNull();
      expect(container.querySelector('[aria-label="Dismiss AI_EVALUATE operation"]')).not.toBeNull();
      expect(container.querySelector('[aria-label="Retry COMPANY_DISCOVER operation"]')).toBeNull();
      expect(container.querySelector('[aria-label="Dismiss COMPANY_DISCOVER operation"]')).not.toBeNull();
      expect(container.querySelector('[aria-label="Retry PREPARE operation"]')).toBeNull();
      expect(container.textContent).toContain('Open Job');
      expect(container.textContent).toContain('Open Application');
      await act(async () => (container.querySelector('[aria-label="Retry AI_EVALUATE operation"]') as HTMLButtonElement).click());
      await act(async () => (container.querySelector('[aria-label="Dismiss AI_EVALUATE operation"]') as HTMLButtonElement).click());
      await act(async () => Array.from(container.querySelectorAll('button')).find(button => button.textContent === 'Open Job')!.click());
      await act(async () => Array.from(container.querySelectorAll('button')).find(button => button.textContent === 'Open Application')!.click());
      expect(props.onRetryOperation).toHaveBeenCalledWith(retryable);
      expect(props.onDismissOperation).toHaveBeenCalledWith(retryable);
      expect(props.onOpenJob).toHaveBeenCalledWith('job-one');
      expect(props.onOpenApplication).toHaveBeenCalledWith('application-one');
    } finally {
      await act(async () => root.unmount());
      container.remove();
    }
  });

  it('shows an honest profile-selection state and load error', () => {
    const noProfile = renderToStaticMarkup(<ErrorManagementDiagnostics {...baseProps()} profileId={null} />);
    expect(noProfile).toContain('Select a profile to view saved operation failures.');
    const failedLoad = renderToStaticMarkup(<ErrorManagementDiagnostics {...baseProps()} loadError />);
    expect(failedLoad).toContain('Some diagnostic records could not be loaded.');
    expect(failedLoad).toContain('role="alert"');
  });

  it('collapses healthy workflows into a single ruled status table without empty panel cards', () => {
    const html = renderToStaticMarkup(<ErrorManagementDiagnostics {...baseProps()} />);
    const rendered = new DOMParser().parseFromString(html, 'text/html');
    const text = rendered.body.textContent || '';

    expect(rendered.querySelectorAll('.panel').length).toBe(0);
    expect(rendered.querySelectorAll('.diagnostic-grid').length).toBe(0);
    expect(rendered.querySelectorAll('[role="table"]').length).toBe(1);
    expect(rendered.querySelectorAll('.diagnostics-summary-row').length).toBe(7);
    expect(text).toContain('Workflow health');
    expect(text).toContain('6 of 6');
    expect(text).toContain('Not retained');
    expect(text).toContain('Clear');
    expect(text).not.toContain('Needs attention');
  });

  it('derives the monitored workflow denominator from the applicable categories', () => {
    const selectedProfile = renderToStaticMarkup(<ErrorManagementDiagnostics {...baseProps()} />);
    const noProfile = renderToStaticMarkup(<ErrorManagementDiagnostics {...baseProps()} profileId={null} />);
    const selectedSummary = new DOMParser().parseFromString(selectedProfile, 'text/html')
      .querySelector('[aria-label="Diagnostics summary"]')?.textContent;
    const noProfileSummary = new DOMParser().parseFromString(noProfile, 'text/html')
      .querySelector('[aria-label="Diagnostics summary"]')?.textContent;

    expect(selectedSummary).toContain('6 of 6');
    expect(noProfileSummary).toContain('2 of 2');
  });

  it('uses non-claim summary placeholders while loading or when records are incomplete', () => {
    for (const [state, placeholder] of [
      ['loading', 'Loading…'],
      ['loadError', 'Unavailable'],
    ] as const) {
      const props = baseProps();
      props[state] = true;
      const html = renderToStaticMarkup(<ErrorManagementDiagnostics {...props} />);
      const rendered = new DOMParser().parseFromString(html, 'text/html');
      const summary = rendered.querySelector('[aria-label="Diagnostics summary"]');

      expect(Array.from(summary?.querySelectorAll('dd') || []).map(value => value.textContent))
        .toEqual([placeholder, placeholder, placeholder, placeholder]);
      expect(rendered.querySelectorAll('.diagnostics-summary-row').length).toBe(0);
      expect(rendered.body.textContent).not.toContain('6 of 6');
      expect(rendered.body.textContent).not.toContain('Active failures0');
      expect(rendered.body.textContent).not.toContain('Clear');
    }
  });

  it('separates failing workflows from clear workflows and renders safe Career Ledger states', async () => {
    const props = baseProps();
    props.operations = [{
      id: 'ai-fail-one', entity_id: 'profile-one', kind: 'AI_EVALUATE', state: 'FAILED',
      error: 'AI_PROVIDER_UNAVAILABLE', error_category: 'AI_PROVIDER_UNAVAILABLE', attempt_count: 2,
      updated_at: '2026-12-02T00:00:00Z',
    }];
    const mixedHtml = renderToStaticMarkup(<ErrorManagementDiagnostics {...props} />);
    const mixedDoc = new DOMParser().parseFromString(mixedHtml, 'text/html');
    const mixedText = mixedDoc.body.textContent || '';
    expect(mixedText).toContain('Needs attention');
    expect(mixedText).toContain('Other workflows');
    expect(mixedDoc.querySelectorAll('.diagnostics-category').length).toBe(1);
    expect(mixedDoc.querySelectorAll('.diagnostics-summary-row').length).toBe(6);

    const loadingHtml = renderToStaticMarkup(<ErrorManagementDiagnostics {...baseProps()} loading />);
    expect(loadingHtml).toContain('Loading diagnostics…');
    expect(loadingHtml).toContain('aria-label="Loading records"');

    const container = document.createElement('div');
    document.body.append(container);
    const root = createRoot(container);
    try {
      const errorProps = baseProps();
      errorProps.loadError = true;
      await act(async () => root.render(<ErrorManagementDiagnostics {...errorProps} />));
      const refreshButtons = Array.from(container.querySelectorAll('button'))
        .filter(button => button.textContent === 'Refresh diagnostics');
      expect(refreshButtons.length).toBe(2);
      await act(async () => refreshButtons[1].click());
      const openSources = Array.from(container.querySelectorAll('button'))
        .find(button => button.textContent === 'Open Sources')!;
      await act(async () => openSources.click());
      expect(errorProps.onRefresh).toHaveBeenCalledTimes(1);
      expect(errorProps.onOpenSources).toHaveBeenCalledTimes(1);
      expect(container.textContent).toContain('Diagnostics never submits an application.');
    } finally {
      await act(async () => root.unmount());
      container.remove();
    }
  });

  it('prioritizes urgent failure status and remediation while keeping secondary notes on demand', () => {
    const props = baseProps();
    const retryable: DiagnosticOperation = {
      id: 'dead-ai', entity_id: 'profile-one', kind: 'AI_EVALUATE', state: 'DEAD_LETTERED',
      error: 'AI_PROVIDER_UNAVAILABLE', error_category: 'AI_PROVIDER_UNAVAILABLE',
      attempt_count: 3, updated_at: '2026-12-02T00:00:00Z', retryable: true,
      params: { job_id: 'job-one' },
    };
    props.operations = [
      retryable,
      {
        id: 'browser-one', entity_id: 'profile-one', kind: 'APPLICATION_DRY_RUN',
        state: 'FAILED', error: 'BROWSER_TIMEOUT', error_category: 'BROWSER_FAILURE',
        attempt_count: 1, updated_at: '2026-12-01T00:00:00Z',
      },
    ];
    props.deadLetters = [retryable];
    props.sources = [{
      id: 'source-one', name: 'Public jobs', provider: 'greenhouse', tenant: 'sample',
      enabled: true, health_status: 'FAILED', last_error: 'SOURCE_RATE_LIMITED',
    }];

    const html = renderToStaticMarkup(<ErrorManagementDiagnostics {...props} />);
    const rendered = new DOMParser().parseFromString(html, 'text/html');
    const summaryLabels = Array.from(rendered.querySelectorAll('[aria-label="Diagnostics summary"] dt'))
      .map(label => label.textContent);
    expect(summaryLabels).toEqual([
      'Active failures', 'Retry available', 'Monitored workflows clear', 'Profile scope',
    ]);
    const urgent = rendered.querySelector('.diagnostics-summary-stat.is-urgent');
    expect(urgent?.querySelector('dt')?.textContent).toBe('Active failures');
    expect(urgent?.querySelector('dd')?.textContent).toBe('3');
    expect(rendered.querySelector('[aria-label="Diagnostics summary"] dd')?.textContent).toBe('3');

    const retry = rendered.querySelector('[aria-label="Retry AI_EVALUATE operation"]');
    const dismiss = rendered.querySelector('[aria-label="Dismiss AI_EVALUATE operation"]');
    expect(retry?.className).toContain('ui-button-primary');
    expect(dismiss?.className).toContain('ui-button-quiet');

    const retention = rendered.querySelector('details.diagnostics-retention-disclosure');
    expect(retention).not.toBeNull();
    expect(retention?.hasAttribute('open')).toBe(false);
    expect(retention?.querySelector('summary')?.textContent).toBe('Record limits and retention');
    expect(retention?.textContent).toContain(
      'Operation, company request, and discovery activity lists are bounded to recent records.',
    );
    expect(retention?.textContent).toContain(
      'Older retained failures remain available in Activity and their source workflows.',
    );

    const health = rendered.querySelector('details.diagnostics-health-disclosure');
    expect(health).not.toBeNull();
    expect(health?.hasAttribute('open')).toBe(false);
    expect(health?.querySelector('summary')?.textContent).toBe('Show 4 clear workflows');
    expect(health?.querySelectorAll('.diagnostics-summary-row').length).toBe(4);
    expect(rendered.querySelectorAll('details.diagnostics-details').length).toBe(3);
    expect(Array.from(rendered.querySelectorAll('.diagnostics-failure-row [data-label]'))
      .map(cell => cell.getAttribute('data-label'))).toEqual(expect.arrayContaining([
        'Operation', 'Code and attempts', 'Details', 'Actions',
        'Source', 'Status', 'Error',
      ]));
  });

  it('keeps workflow health directly visible when no failures remain', () => {
    const html = renderToStaticMarkup(<ErrorManagementDiagnostics {...baseProps()} />);
    const rendered = new DOMParser().parseFromString(html, 'text/html');

    expect(rendered.querySelector('details.diagnostics-health-disclosure')).toBeNull();
    expect(rendered.querySelectorAll('.diagnostics-summary-row').length).toBe(7);
    expect(rendered.body.textContent).toContain('Workflow health');
    const retention = rendered.querySelector('details.diagnostics-retention-disclosure');
    expect(retention?.hasAttribute('open')).toBe(false);
  });

  it('renders redacted failure details inside collapsed native row disclosures', () => {
    const props = baseProps();
    props.operations = [{
      id: 'browser-one', entity_id: 'profile-one', kind: 'APPLICATION_DRY_RUN',
      state: 'FAILED', error: 'BROWSER_TIMEOUT', error_category: 'BROWSER_FAILURE',
      attempt_count: 1, updated_at: '2026-12-01T00:00:00Z',
    }];
    props.sources = [{
      id: 'source-one', name: 'Public jobs', provider: 'greenhouse', tenant: 'sample',
      enabled: true, health_status: 'FAILED', last_error: 'https://private.invalid/?token=private-token',
    }];

    const html = renderToStaticMarkup(<ErrorManagementDiagnostics {...props} />);
    const rendered = new DOMParser().parseFromString(html, 'text/html');
    const disclosures = Array.from(rendered.querySelectorAll('details.diagnostics-details'));
    expect(disclosures.length).toBe(2);
    expect(disclosures.every(details => !details.hasAttribute('open'))).toBe(true);
    expect(disclosures.map(details => details.querySelector('summary')?.textContent))
      .toEqual(['Inspect source', 'Inspect failure']);
    expect(rendered.querySelector('code.diagnostics-code')?.textContent).toBe('BROWSER_TIMEOUT');
    expect(rendered.body.textContent).not.toContain('private.invalid');
    expect(rendered.body.textContent).not.toContain('private-token');
  });

  it('tracks the actual sticky shell topbar height for anchor spacing', async () => {
    const topbar = document.createElement('div');
    topbar.className = 'app-topbar';
    topbar.style.position = 'sticky';
    let topbarHeight = 282;
    topbar.getBoundingClientRect = () => ({
      x: 0, y: 0, top: 0, left: 0, right: 390, bottom: topbarHeight,
      width: 390, height: topbarHeight, toJSON: () => undefined,
    });
    document.body.append(topbar);
    const container = document.createElement('div');
    document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<ErrorManagementDiagnostics {...baseProps()} />));
      const view = container.querySelector('#diagnostics') as HTMLElement;
      expect(view.style.getPropertyValue('--diagnostics-topbar-offset')).toBe('282px');

      topbarHeight = 310;
      await act(async () => { window.dispatchEvent(new Event('resize')); });
      expect(view.style.getPropertyValue('--diagnostics-topbar-offset')).toBe('310px');

      topbar.style.position = 'static';
      await act(async () => { window.dispatchEvent(new Event('resize')); });
      expect(view.style.getPropertyValue('--diagnostics-topbar-offset')).toBe('');
    } finally {
      await act(async () => root.unmount());
      container.remove();
      topbar.remove();
    }
  });
});
