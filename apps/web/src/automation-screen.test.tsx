// @vitest-environment jsdom
import { existsSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getByRole, getByText } from '@testing-library/dom';
import { renderToStaticMarkup } from 'react-dom/server';
import { JSDOM } from 'jsdom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AutomationScreen, type AutomationScreenProps } from './automation-screen';
import { LocaleProvider } from './i18n/locale-context';

const cssPath = existsSync(resolve(process.cwd(), 'src/automation-screen.css'))
  ? resolve(process.cwd(), 'src/automation-screen.css')
  : resolve(process.cwd(), 'apps/web/src/automation-screen.css');
const css = readFileSync(cssPath, 'utf8');

function baseProps(overrides: Partial<AutomationScreenProps> = {}): AutomationScreenProps {
  return {
    profileId: 'ui-audit-fictional-profile',
    profileName: 'Morgan Example',
    schedulerReady: true,
    queueDepth: {queued: 2, running: 1, total: 3},
    pendingApplications: 4,
    dailySubmissionCount: 1,
    countScope: 'selected profile',
    externalSubmissionEnabled: false,
    limits: {hourly: 3, daily: 10, company: 1},
    sourceSchedules: [
      {id: 'src-1', name: 'Greenhouse Feed', enabled: true, intervalSeconds: 1800, status: 'HEALTHY'},
    ],
    savedSearchSchedules: [
      {id: 'search-1', name: 'Remote Platform Roles', enabled: false, intervalSeconds: 3600},
    ],
    companySchedules: [
      {
        id: 'co-1',
        companyId: 'company-example',
        companyName: 'Example Systems',
        enabled: true,
        intervalSeconds: 7200,
        status: 'SCHEDULED',
        nextDue: '2026-12-20T18:00:00Z',
      },
    ],
    onRefresh: vi.fn(),
    ...overrides,
  };
}

let container: HTMLDivElement;
let root: Root | null;

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  root = null;
  container.remove();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('Career Ledger Automation screen (#1855)', () => {
  it('uses only Career Ledger semantic tokens and valid CSS functions', () => {
    const withoutComments = css.replace(/\/\*[\s\S]*?\*\//g, '');
    expect(withoutComments).not.toMatch(/#[0-9a-fA-F]{3,8}\b/);
    expect(withoutComments).not.toMatch(/\b(?:rgb|rgba|hsl|hsla|oklch)\s*\(/i);
    expect(withoutComments).not.toMatch(/[\s:]-(?:clamp|min|max|var)\(/);
    expect(withoutComments).toContain('prefers-reduced-motion: reduce');
  });

  it('explains the refusal in Spanish even when the external submission setting is on', () => {
    const html = renderToStaticMarkup(
      <LocaleProvider locale="es">
        <AutomationScreen {...baseProps({externalSubmissionEnabled: true})} />
      </LocaleProvider>,
    );
    const warning = new JSDOM(html).window.document.querySelector('.safety-callout')?.textContent;
    expect(warning).toContain('El envío automático no está disponible en MJobs 1.0.');
    expect(warning).toContain('Greenhouse, Lever y Ashby');
    expect(warning).toContain('80/100');
    expect(warning).toContain('al menos 96/100');
    expect(warning).toContain('envíala manualmente en el sitio del empleador');
    expect(warning).toContain('Las tareas programadas no pueden enviar solicitudes.');
    expect(warning).toContain('Ajuste de envío externo ACTIVADO');
  });

  it('renders safety callout, exact status counts, schedules, limits, rules, and secondary refresh button', () => {
    const html = renderToStaticMarkup(<AutomationScreen {...baseProps()} />);
    const doc = new JSDOM(html).window.document;
    const overview = doc.querySelector('section#automation[aria-label="Automation overview"]');
    expect(overview).toBeTruthy();

    // No contradictory "Read-only status" subtitle and no raw internal profile ID leaked
    expect(overview?.textContent).not.toContain('Read-only status');
    expect(overview?.textContent).not.toContain('ui-audit-fictional-profile');
    expect(overview?.textContent).toContain('Morgan Example');

    // Primary shell safety callout and refresh button affordance
    expect(overview?.querySelector('.safety-callout')?.textContent).toContain('External submission OFF');
    const warning = overview?.querySelector('.safety-callout')?.textContent;
    expect(warning).toContain('Auto-submit is unavailable in MJobs 1.0.');
    expect(warning).toContain('Greenhouse, Lever and Ashby');
    expect(warning).toContain('80/100');
    expect(warning).toContain('96/100');
    expect(warning).toContain('submit it yourself');
    const refreshButton = overview?.querySelector('header.page-header button');
    expect(refreshButton?.textContent).toBe('Refresh automation status');
    expect(refreshButton?.classList.contains('ui-button-secondary')).toBe(true);

    // Exact <dt>/<dd> contract preserved for browser tests and screen readers
    const statusTerms = [...doc.querySelectorAll('dl[aria-label="Automation status and counts"] > div')].map(
      row => [row.querySelector('dt')?.textContent, row.querySelector('dd')?.textContent],
    );
    expect(statusTerms).toEqual([
      ['Global automation state', 'Scheduler ready'],
      ['External application submission', 'OFF'],
      ['Durable queue depth', '3 (2 queued, 1 running)'],
      ['Pending applications', '4'],
      ['Daily submission count (rolling 24 hours, UTC)', '1'],
    ]);

    // Schedules rendered in RecordTable regions
    expect(doc.querySelector('[role="table"][aria-label="Source schedule"]')?.textContent).toContain('Greenhouse Feed');
    expect(doc.querySelector('[role="table"][aria-label="Source schedule"]')?.textContent).toContain('Every 30 minutes');
    expect(doc.querySelector('[role="table"][aria-label="Saved search cadence"]')?.textContent).toContain('Remote Platform Roles');
    expect(doc.querySelector('[role="table"][aria-label="Saved search cadence"]')?.textContent).toContain('Paused');
    expect(doc.querySelector('[role="table"][aria-label="Company discovery schedule"]')?.textContent).toContain('Example Systems');
    expect(doc.querySelector('[role="table"][aria-label="Company discovery schedule"]')?.textContent).toContain('Every 2 hours');

    // Limits & rules
    const limitsText = doc.querySelector('dl[aria-label="Automation limits"]')?.textContent ?? '';
    expect(limitsText).toContain('Hourly limit');
    expect(limitsText).toContain('3');
    expect(limitsText).toContain('Daily limit');
    expect(limitsText).toContain('10');
    expect(limitsText).toContain('Per-company limit');
    expect(limitsText).toContain('1');
    expect(doc.querySelector('ul[aria-label="Automation rules"]')?.textContent).toContain('does not submit applications');
    // The per-source submission policy editor is mounted inside the Automation screen.
    expect(overview?.textContent).toContain('Source submission policy');
  });

  it('keeps unavailable counts exact and displays EmptyState / StatusChip when data is missing', () => {
    const html = renderToStaticMarkup(
      <AutomationScreen
        {...baseProps({
          schedulerReady: null,
          queueDepth: null,
          pendingApplications: null,
          dailySubmissionCount: null,
          countScope: 'whole workspace',
          limits: null,
          sourceSchedules: [],
          savedSearchSchedules: [],
          companySchedules: [],
        })}
      />,
    );
    const doc = new JSDOM(html).window.document;
    const statusTerms = [...doc.querySelectorAll('dl[aria-label="Automation status and counts"] > div')].map(
      row => [row.querySelector('dt')?.textContent, row.querySelector('dd')?.textContent],
    );
    expect(statusTerms).toEqual([
      ['Global automation state', 'Scheduler state unavailable'],
      ['External application submission', 'OFF'],
      ['Durable queue depth', 'Unavailable'],
      ['Pending applications', 'Unavailable'],
      ['Daily submission count (rolling 24 hours, UTC)', 'Unavailable'],
    ]);
    expect(doc.querySelectorAll('.empty-state').length).toBeGreaterThanOrEqual(3);
    expect(doc.querySelectorAll('dl[aria-label="Automation limits"] .status-chip').length).toBe(3);
  });

  it('shows exact zero only when known zero counts are supplied', () => {
    const html = renderToStaticMarkup(
      <AutomationScreen
        {...baseProps({
          queueDepth: {queued: 0, running: 0, total: 0},
          pendingApplications: 0,
          dailySubmissionCount: 0,
        })}
      />,
    );
    expect(html).toContain('>0 (0 queued, 0 running)</dd>');
    expect(html).toMatch(/<dt>Pending applications<\/dt><dd class="num">0<\/dd>/);
    expect(html).toMatch(/<dt>Daily submission count \(rolling 24 hours, UTC\)<\/dt><dd class="num">0<\/dd>/);
  });

  it('renders SkeletonRows while company schedules load and ErrorState with retry on pagination error', async () => {
    const onRetry = vi.fn();
    const onNext = vi.fn();
    const onPrev = vi.fn();
    const onRefresh = vi.fn();

    await act(async () => root!.render(
      <AutomationScreen
        {...baseProps({
          onRefresh,
          companySchedules: [],
          companySchedulesPagination: {
            pageRowCount: 0,
            totalCount: 12,
            pageNumber: 2,
            hasMore: true,
            loading: true,
            onPreviousPage: onPrev,
            onNextPage: onNext,
          },
        })}
      />,
    ));
    expect(container.querySelector('.skeleton-rows')).toBeTruthy();
    expect(getByText(container, 'Loading company sources page…')).toBeTruthy();

    await act(async () => root!.render(
      <AutomationScreen
        {...baseProps({
          onRefresh,
          companySchedules: [],
          companySchedulesPagination: {
            pageRowCount: 0,
            totalCount: 12,
            pageNumber: 2,
            hasMore: true,
            loading: false,
            pageError: 'Synthetic pagination outage',
            canRetryPage: true,
            retryPageLabel: 'Retry next page',
            onPreviousPage: onPrev,
            onNextPage: onNext,
            onRetryPage: onRetry,
          },
        })}
      />,
    ));
    const pagination = getByRole(container, 'region', {name: 'Company schedule pagination'});
    const alert = getByRole(pagination, 'alert');
    expect(alert.textContent).toContain('Could not load company sources page');
    expect(alert.textContent).toContain('Synthetic pagination outage');
    await act(async () => fireEvent.click(getByRole(pagination, 'button', {name: 'Retry next page'})));
    expect(onRetry).toHaveBeenCalledTimes(1);

    await act(async () => fireEvent.click(getByRole(pagination, 'button', {name: 'Previous'})));
    expect(onPrev).toHaveBeenCalledTimes(1);
    await act(async () => fireEvent.click(getByRole(pagination, 'button', {name: 'Next'})));
    expect(onNext).toHaveBeenCalledTimes(1);
    await act(async () => fireEvent.click(getByRole(container, 'button', {name: 'Refresh automation status'})));
    expect(onRefresh).toHaveBeenCalledTimes(1);
  });

  it('renders company-wide pause state and invokes toggle callback without altering default layout', async () => {
    const onToggleCompanyPause = vi.fn();
    await act(async () => root!.render(
      <AutomationScreen
        {...baseProps({
          companySchedules: [
            {
              id: 'co-1',
              companyId: 'company-1',
              companyName: 'Example Systems',
              enabled: true,
              intervalSeconds: 7200,
              status: 'HEALTHY',
              nextDue: '2026-12-20T18:00:00Z',
            },
            {
              id: 'co-2',
              companyId: 'company-2',
              companyName: 'Paused Labs',
              enabled: true,
              intervalSeconds: 3600,
              status: 'HEALTHY',
              nextDue: '2026-12-20T19:00:00Z',
            },
          ],
          pausedCompanyIds: ['company-2'],
          onToggleCompanyPause,
        })}
      />,
    ));

    const table = getByRole(container, 'table', {name: 'Company discovery schedule'});
    expect(table.textContent).toContain('Company paused');
    expect(table.textContent).toContain('PAUSED');

    const pauseBtn = getByRole(table, 'button', {name: 'Pause all automation for Example Systems'});
    const resumeBtn = getByRole(table, 'button', {name: 'Resume all automation for Paused Labs'});
    await act(async () => fireEvent.click(pauseBtn));
    await act(async () => fireEvent.click(resumeBtn));
    expect(onToggleCompanyPause).toHaveBeenNthCalledWith(1, 'company-1', true);
    expect(onToggleCompanyPause).toHaveBeenNthCalledWith(2, 'company-2', false);
  });

  it('keys company-wide pause by authoritative companyId across sources and never uses source id', async () => {
    const onToggleCompanyPause = vi.fn();
    await act(async () => root!.render(
      <AutomationScreen
        {...baseProps({
          companySchedules: [
            {
              id: 'source-one',
              companyId: 'company-shared',
              companyName: 'Same Company',
              enabled: true,
              intervalSeconds: 3600,
              status: 'HEALTHY',
              nextDue: '2026-12-20T18:00:00Z',
            },
            {
              id: 'source-two',
              companyId: 'company-shared',
              companyName: 'Same Company',
              enabled: true,
              intervalSeconds: 7200,
              status: 'SCHEDULED',
              nextDue: '2026-12-20T19:00:00Z',
            },
          ],
          pausedCompanyIds: ['company-shared'],
          onToggleCompanyPause,
        })}
      />,
    ));
    const table = getByRole(container, 'table', {name: 'Company discovery schedule'});
    expect(table.querySelectorAll('.status-chip').length).toBe(4);
    expect(table.textContent?.match(/Company paused/g)).toHaveLength(2);
    const buttons = table.querySelectorAll('button');
    expect(buttons).toHaveLength(2);
    expect(buttons[0].getAttribute('aria-label')).toBe('Resume all automation for Same Company');
    await act(async () => fireEvent.click(buttons[0]));
    expect(onToggleCompanyPause).toHaveBeenCalledWith('company-shared', false);
  });

  it('presents company-wide scope and fails closed when the authoritative companyId is missing', () => {
    const html = renderToStaticMarkup(
      <AutomationScreen
        {...baseProps({
          companySchedules: [{
            id: 'source-without-company',
            companyName: 'Unmapped Company',
            enabled: true,
            intervalSeconds: 3600,
            status: 'HEALTHY',
            nextDue: '2026-12-20T18:00:00Z',
          }],
          onToggleCompanyPause: vi.fn(),
        })}
      />,
    );
    const doc = new JSDOM(html).window.document;
    const scope = doc.querySelector('.automation-company-pause-scope');
    expect(scope?.textContent).toContain('Company-wide pause');
    expect(scope?.textContent).toContain('associated profiles');
    expect(scope?.textContent).toContain('Source-level pauses, monitoring settings');
    expect(scope?.textContent).toContain('External submission remains OFF');
    expect(scope?.textContent).toContain('manual review');
    const action = doc.querySelector('.automation-company-action');
    expect(action?.textContent).toContain('Company ID unavailable');
    expect(action?.querySelector('button')).toBeNull();
  });

  it('keeps safety, status, policy, and limits visible while secondary notes and rules are closed disclosures', () => {
    const html = renderToStaticMarkup(<AutomationScreen {...baseProps()} />);
    const doc = new JSDOM(html).window.document;
    const overview = doc.querySelector('section#automation');
    expect(overview).toBeTruthy();

    // Critical safety refusal and manual alternative remain visible, never inside a disclosure.
    const safety = overview?.querySelector('.safety-callout');
    expect(safety).toBeTruthy();
    expect(safety?.closest('details')).toBeNull();
    expect(safety?.textContent).toContain('Auto-submit is unavailable in MJobs 1.0.');
    expect(safety?.textContent).toContain('submit it yourself');
    expect(safety?.textContent).toContain('Schedules cannot send applications.');
    expect(safety?.textContent).toContain('External submission OFF');

    // Audit/safety status, limits, and policy/consent stay visible outside closed details.
    const statusStrip = overview?.querySelector('dl[aria-label="Automation status and counts"]');
    expect(statusStrip?.closest('details')).toBeNull();
    expect(overview?.querySelector('dl[aria-label="Automation limits"]')?.closest('details')).toBeNull();
    const policySection = [...(overview?.querySelectorAll('.ledger-section') ?? [])]
      .find(section => section.querySelector('h2')?.textContent === 'Source submission policy');
    expect(policySection).toBeTruthy();
    expect(policySection?.closest('details')).toBeNull();

    // Secondary informational content stays in the DOM with native, closed-by-default disclosures.
    const disclosures = [...(overview?.querySelectorAll('details') ?? [])];
    expect(disclosures).toHaveLength(2);
    for (const disclosure of disclosures) {
      expect(disclosure.hasAttribute('open')).toBe(false);
      expect(disclosure.querySelector('summary')).toBeTruthy();
    }
    const scopeDisclosure = disclosures[0];
    expect(scopeDisclosure.querySelector('summary')?.textContent).toContain('Count scope and definitions');
    expect(scopeDisclosure.textContent).toContain(
      'Queue depth, pending applications, and daily submission count cover the selected profile.',
    );
    expect(scopeDisclosure.textContent).toContain(
      'Daily count includes only real submissions with a confirmed receipt.',
    );
    const rulesDisclosure = disclosures[1];
    expect(rulesDisclosure.querySelector('summary')?.textContent).toContain('Automation rules');
    expect(rulesDisclosure.querySelector('summary')?.textContent).toContain(
      'Guardrails applied to every scheduled run.',
    );
    expect(rulesDisclosure.querySelector('ul[aria-label="Automation rules"]')?.textContent).toContain(
      'does not submit applications',
    );
  });

  it('declares a six-column company schedule row only when the pause action is rendered', () => {
    const withoutAction = new JSDOM(renderToStaticMarkup(
      <AutomationScreen {...baseProps()} />,
    )).window.document;
    expect(withoutAction.querySelector('.automation-table-companies.has-actions')).toBeNull();
    expect(
      withoutAction.querySelectorAll('.automation-table-companies .record-header [role="columnheader"]'),
    ).toHaveLength(5);

    const withAction = new JSDOM(renderToStaticMarkup(
      <AutomationScreen {...baseProps({ onToggleCompanyPause: vi.fn() })} />,
    )).window.document;
    expect(withAction.querySelector('.automation-table-companies.has-actions')).toBeTruthy();
    const headers = [
      ...withAction.querySelectorAll('.automation-table-companies .record-header [role="columnheader"]'),
    ].map(cell => cell.textContent);
    expect(headers).toEqual(['Company', 'Status', 'State', 'Cadence', 'Next check', 'Action']);
    expect(withAction.querySelector('.automation-company-action')?.textContent).toContain('Pause company');

    const hasActionsColumns = css.match(
      /\.automation-table-companies\.has-actions \.record-row\s*\{[^}]*grid-template-columns:\s*([^;]+);/,
    )?.[1];
    expect(hasActionsColumns).toBeTruthy();
    expect(hasActionsColumns?.match(/minmax\(/g)).toHaveLength(6);
  });

  it('reduces disclosure motion and keeps small controls touch-sized on mobile', () => {
    const reducedMotion = css.match(
      /@media \(prefers-reduced-motion: reduce\) \{([\s\S]*?)\n\}/,
    )?.[1] ?? '';
    expect(reducedMotion).toContain('.automation-disclosure-icon');
    expect(reducedMotion).toContain('transition: none;');
    const mobile = css.match(/@media \(max-width: 780px\) \{([\s\S]*?)\n\}/)?.[1] ?? '';
    expect(mobile).toContain('.automation-ledger .ui-button-small');
    expect(mobile).toContain('min-height: var(--height-control-touch);');
  });
});
