import {readFileSync} from 'node:fs';
import {fileURLToPath} from 'node:url';
import React from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {JSDOM} from 'jsdom';
import {describe, expect, it} from 'vitest';
import {WorkerHealthPanel, type WorkerHealthSnapshot} from './worker-health';

const workerName = '0123456789abcdef0123456789abcdef';
const longAuditEventType = 'APPLICATION_CONFIRMATION_CHECKED';

function topLevelRules(): CSSStyleRule[] {
  const css = readFileSync(fileURLToPath(new URL('./style.css', import.meta.url)), 'utf8');
  const dom = new JSDOM(`<style>${css}</style>`);
  const sheet = dom.window.document.styleSheets.item(0);
  return Array.from(sheet?.cssRules ?? []).filter(
    (rule): rule is CSSStyleRule => rule.type === dom.window.CSSRule.STYLE_RULE,
  );
}

function ruleContaining(selector: string): CSSStyleRule | undefined {
  return topLevelRules().find(rule =>
    rule.selectorText.split(',').map(part => part.trim()).includes(selector));
}

const snapshot: WorkerHealthSnapshot = {
  observed_at: '2026-12-19T04:00:00Z',
  workers: [{
    name: workerName, queues: ['mjobs-ai'], state: 'busy',
    heartbeat: '2026-12-19T03:59:30Z', stale: false,
  }],
  queues: [{
    name: 'mjobs-ai', worker_heartbeat: '2026-12-19T03:59:30Z', active_workers: 1, stale_workers: 0,
    running_tasks: 1, queue_depth: 2, failed_tasks: 0, average_duration_seconds: 6,
  }],
};

describe('Activity mobile overflow protection', () => {
  it('keeps the complete 32-character RQ worker identifier readable in the DOM', () => {
    const html = renderToStaticMarkup(
      <WorkerHealthPanel health={snapshot} loading={false} error={false}/>);

    expect(html).toContain(`<strong>${workerName}</strong>`);
    expect(html).toContain('Worker processes');
  });

  it('declares wrapping and shrink constraints for worker names and audit event types', () => {
    const workerList = ruleContaining('.worker-health li');
    const workerNameRule = ruleContaining('.worker-health li strong');
    const auditPanel = ruleContaining('.panel[aria-label="Audit history"]');
    const auditItem = ruleContaining('.panel[aria-label="Audit history"] li');
    const auditItemStrong = ruleContaining('.panel[aria-label="Audit history"] li strong');

    expect(workerList, 'expected .worker-health li constraints').toBeDefined();
    expect(workerList?.style.getPropertyValue('min-width')).toBe('0');
    expect(workerNameRule, 'expected .worker-health li strong wrapping').toBeDefined();
    expect(workerNameRule?.style.getPropertyValue('overflow-wrap')).toBe('anywhere');
    expect(workerNameRule?.style.getPropertyValue('word-break')).toBe('break-word');
    expect(auditPanel, 'expected audit history panel constraints').toBeDefined();
    expect(auditPanel?.style.getPropertyValue('min-width')).toBe('0');
    expect(auditItem, 'expected audit history list item wrapping').toBeDefined();
    expect(auditItem?.style.getPropertyValue('overflow-wrap')).toBe('anywhere');
    expect(auditItem?.style.getPropertyValue('word-break')).toBe('break-word');
    expect(auditItemStrong, 'expected audit history bold text wrapping').toBeDefined();
    expect(auditItemStrong?.style.getPropertyValue('overflow-wrap')).toBe('anywhere');
    expect(longAuditEventType.length).toBeGreaterThanOrEqual(32);
  });
});
