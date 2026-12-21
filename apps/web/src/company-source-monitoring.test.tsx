import React, { act } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { JSDOM } from 'jsdom';
import { createRoot, type Root } from 'react-dom/client';
import { fireEvent, getByLabelText } from '@testing-library/dom';
import { describe, expect, it, vi } from 'vitest';
import { CompanySourceMonitoring, type Monitoring } from './company-source-monitoring';
import { CompanySources, type CompanySourceView } from './company-sources';

const healthy: Monitoring = {revision:2, enabled:true, poll_interval:3600, status:'HEALTHY', failure_count:0, last_attempt:'2026-10-03T12:00:00Z', next_due:'2026-10-03T13:00:00Z', last_error:null, operation_id:null, rediscovery_operation_id:null, authorization:'USER_REVIEW'};
const props = {sourceId:'source-1', sourceVersion:'v2', sourceEnabled:true, supported:true, busy:false, profileSelected:true, onMonitor:vi.fn(), onRun:vi.fn()};
const sourceRow: CompanySourceView = {
  id:'source-1', company_id:'company-1', profile_id:null, company_name:'Example Employer',
  official_domain:'employer.example', career_url:'https://employer.example/careers', provider:'json_feed',
  tenant:'company-1', collection_strategy:'PUBLIC_JSON', confidence:0.9, priority:'NORMAL', enabled:true,
  origin:'DISCOVERED', discovered_automatically:true, status:'ACTIVE', jobs_found:0, relevant_jobs:0,
  applications:0, last_checked:null, next_check:null, monitoring_supported:true, monitoring:healthy,
  provenance:{tenant_evidence:[], events:[], source_linked_history_available:false},
};

async function mount(element: React.ReactNode) {
  const dom = new JSDOM('<div id="root"></div>');
  const previousWindow = globalThis.window;
  const previousDocument = globalThis.document;
  const previousActEnvironment = (globalThis as {IS_REACT_ACT_ENVIRONMENT?: boolean}).IS_REACT_ACT_ENVIRONMENT;
  globalThis.window = dom.window as unknown as Window & typeof globalThis;
  globalThis.document = dom.window.document;
  (globalThis as {IS_REACT_ACT_ENVIRONMENT?: boolean}).IS_REACT_ACT_ENVIRONMENT = true;
  const root: Root = createRoot(dom.window.document.querySelector('#root')!);
  await act(async () => root.render(element));
  return {
    document: dom.window.document,
    rerender: async (next: React.ReactNode) => act(async () => root.render(next)),
    cleanup: async () => {
      await act(async () => root.unmount());
      globalThis.window = previousWindow;
      globalThis.document = previousDocument;
      (globalThis as {IS_REACT_ACT_ENVIRONMENT?: boolean}).IS_REACT_ACT_ENVIRONMENT = previousActEnvironment;
      dom.window.close();
    },
  };
}

describe('company source monitoring', () => {
  it('renders durable monitoring state and update controls without identity claims', () => {
    const html = renderToStaticMarkup(<CompanySourceMonitoring {...props} monitoring={healthy} />);
    expect(html).toContain('Source monitoring');
    expect(html).toContain('Healthy');
    expect(html).toContain('Update monitoring');
    expect(html).toContain('Run now');
    expect(html).toContain('Bounded public read checks');
    expect(html).toContain('does not verify employer identity');
    expect(html).not.toContain('USER_REVIEW');
    expect(html).toContain('company-source-monitoring-interval-source-1');
  });

  it('discards an old cadence draft when a refreshed monitoring revision arrives', async () => {
    const onMonitor = vi.fn(async (_pollInterval: number) => {});
    const view = await mount(<CompanySourceMonitoring {...props} onMonitor={onMonitor} monitoring={healthy} />);
    try {
      const interval = getByLabelText(view.document.body, 'Check interval (minutes)') as HTMLInputElement;
      await act(async () => { fireEvent.change(interval, {target:{value:'75'}}); });
      expect(interval.value).toBe('75');

      const refreshed: Monitoring = {...healthy, revision:healthy.revision + 1, poll_interval:7200};
      await view.rerender(<CompanySourceMonitoring {...props} onMonitor={onMonitor} monitoring={refreshed} />);
      expect(interval.value).toBe('120');
      await act(async () => { fireEvent.submit(interval.closest('form')!); });
      expect(onMonitor).toHaveBeenCalledTimes(1);
      expect(onMonitor).toHaveBeenLastCalledWith(7200);
    } finally {
      await view.cleanup();
    }
  });

  it('enables Edit only for an enabled, reviewable monitored source', () => {
    const render = (row: CompanySourceView, busy = false) => renderToStaticMarkup(<CompanySources
      rows={[row]} busy={busy} profileSelected={false} onSet={vi.fn()} onMonitor={vi.fn()} onRun={vi.fn()}/>);
    const eligible = render(sourceRow);
    expect(eligible).toMatch(/<button type="button"[^>]*>Edit<\/button>/);
    expect(eligible).toContain('company-source-monitoring-interval-source-1');

    const queued = render({...sourceRow, monitoring:{...healthy, status:'QUEUED'}});
    expect(queued).not.toMatch(/<button type="button"[^>]*>Edit<\/button>/);
    expect(queued).toContain('Not implemented for this company-source view');
    const disabled = render({...sourceRow, enabled:false});
    expect(disabled).not.toMatch(/<button type="button"[^>]*>Edit<\/button>/);
    const unavailable = render({...sourceRow, monitoring_supported:false});
    expect(unavailable).not.toMatch(/<button type="button"[^>]*>Edit<\/button>/);
    const busy = render(sourceRow, true);
    expect(busy).not.toMatch(/<button type="button"[^>]*>Edit<\/button>/);
  });

  it('offers initial review monitoring and preserves HTTPS-independent interval bounds', () => {
    const html = renderToStaticMarkup(<CompanySourceMonitoring {...props} monitoring={null} />);
    expect(html).toContain('Monitor this reviewed source');
    expect(html).toContain('min="5"');
    expect(html).toContain('max="10080"');
    expect(html).not.toContain('Run now');
  });

  it('blocks controls for unsupported or disabled sources', () => {
    const unsupported = renderToStaticMarkup(<CompanySourceMonitoring {...props} supported={false} monitoring={healthy} />);
    expect(unsupported).toContain('Monitoring is not supported for this source');
    expect(unsupported).not.toContain('Update monitoring');
    const disabled = renderToStaticMarkup(<CompanySourceMonitoring {...props} sourceEnabled={false} monitoring={healthy} />);
    expect(disabled).toContain('Enable the existing source before monitoring can run');
    expect(disabled).not.toContain('Run now');
  });

  it('uses idle and failed as reviewable monitoring states but gates run now', () => {
    const idle = {...healthy, status:'IDLE'};
    const idleHtml = renderToStaticMarkup(<CompanySourceMonitoring {...props} monitoring={idle} />);
    expect(idleHtml).toContain('Idle');
    expect(idleHtml).toContain('Update monitoring');
    expect(idleHtml).toContain('Run now');
    const failedHtml = renderToStaticMarkup(<CompanySourceMonitoring {...props} monitoring={{...healthy, status:'FAILED'}} />);
    expect(failedHtml).toContain('Failed');
    expect(failedHtml).toContain('Update monitoring');
    expect(failedHtml).toContain('Run now');
    const queuedHtml = renderToStaticMarkup(<CompanySourceMonitoring {...props} monitoring={{...healthy, status:'QUEUED'}} />);
    expect(queuedHtml).toContain('Queued');
    expect(queuedHtml).not.toContain('Run now');
    const blockedHtml = renderToStaticMarkup(<CompanySourceMonitoring {...props} monitoring={{...healthy, status:'BLOCKED'}} />);
    expect(blockedHtml).toContain('Monitor this reviewed source');
    expect(blockedHtml).not.toContain('Run now');
  });

  it('explains degraded health and stopped automatic retries while keeping manual recovery available', () => {
    const degraded = renderToStaticMarkup(<CompanySourceMonitoring {...props} monitoring={{...healthy, status:'IDLE', failure_count:2, last_error:'HTTP_STATUS_ERROR'}} />);
    expect(degraded).toContain('Degraded');
    expect(degraded).toContain('Consecutive failures');
    expect(degraded).toContain('2 (retry scheduled)');
    expect(degraded).toContain('Run now');
    const retrying = renderToStaticMarkup(<CompanySourceMonitoring {...props} monitoring={{...healthy, status:'SCHEDULED', failure_count:1}} />);
    expect(retrying).toContain('Degraded');

    const stopped = renderToStaticMarkup(<CompanySourceMonitoring {...props} monitoring={{...healthy, status:'FAILED', failure_count:3, last_error:'HTTP_STATUS_ERROR'}} />);
    expect(stopped).toContain('Failed');
    expect(stopped).toContain('3 (automatic retries stopped)');
    expect(stopped).toContain('Run now');
  });

  it('explains that failed-source rediscovery is queued without changing the source', () => {
    const failed: Monitoring = {
      ...healthy, status:'FAILED', failure_count:3,
      rediscovery_operation_id:'rediscovery-1', last_error:'HTTP_STATUS_ERROR',
    };
    const queued = renderToStaticMarkup(<CompanySourceMonitoring {...props} monitoring={{
      ...failed, rediscovery_active:true, rediscovery_operation_state:'QUEUED',
    }} />);
    expect(queued).toContain('Employer-source rediscovery is queued');
    expect(queued).toContain('saved source and its settings remain unchanged');
    expect(queued).toContain('review any findings');
    const running = renderToStaticMarkup(<CompanySourceMonitoring {...props} monitoring={{
      ...failed, rediscovery_active:true, rediscovery_operation_state:'RUNNING',
    }} />);
    expect(running).toContain('Employer-source rediscovery is running');
    const completed = renderToStaticMarkup(<CompanySourceMonitoring {...props} monitoring={{
      ...failed, rediscovery_active:false, rediscovery_operation_state:'COMPLETED',
    }} />);
    expect(completed).not.toContain('Employer-source rediscovery is queued');
  });
  it('explains learned polling frequency while preserving the configured interval', () => {
    const html = renderToStaticMarkup(<CompanySourceMonitoring {...props} monitoring={{
      ...healthy,
      schedule_learning: {
        mode: 'PRODUCTIVE', baseline_seconds: 3600, effective_seconds: 1800,
        sampled_jobs_90d: 8, strong_matches_90d: 3, strong_matches_180d: 3,
        successful_refreshes_180d: 13, history_span_days: 88,
        reason: '3 strong matches among 8 distinct source jobs in the last 90 days support more frequent checks.',
      },
    }} />);
    expect(html).toContain('Learned schedule');
    expect(html).toContain('estimated interval is 30 minutes before jitter');
    expect(html).toContain('Your configured interval is 1 hour');
    expect(html).toContain('3 strong matches');
  });

  it('opens a collapsed monitoring disclosure when Edit is clicked', async () => {
    const view = await mount(<CompanySources
      rows={[{...sourceRow, monitoring:{...healthy, failure_count:0}}]}
      busy={false} profileSelected={false} onSet={vi.fn()} onMonitor={vi.fn()} onRun={vi.fn()}/>);
    try {
      const input = view.document.getElementById('company-source-monitoring-interval-source-1') as HTMLInputElement;
      const details = input.closest('details') as HTMLDetailsElement;
      expect(details.open).toBe(false);
      const edit = Array.from(view.document.querySelectorAll('button')).find(btn => btn.textContent === 'Edit')!;
      await act(async () => { fireEvent.click(edit); });
      expect(details.open).toBe(true);
      expect(view.document.activeElement).toBe(input);
    } finally {
      await view.cleanup();
    }
  });
});
