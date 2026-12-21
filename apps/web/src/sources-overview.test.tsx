import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import {
  EnrolledPublicSourceRow,
  SourcesOverviewHeader,
  candidateStateChipVariant,
  sourceHealthChipVariant,
} from './sources-overview';

describe('SourcesOverviewHeader', () => {
  it('renders task-first PageHeader with one primary Add source button and summary strip', () => {
    const html = renderToStaticMarkup(
      <SourcesOverviewHeader
        publicSourcesCount={4}
        enabledPublicSourcesCount={2}
        companySourcesCount={3}
        candidateCount={5}
        searchProfileCount={1}
        hasProfile
        onAddSource={vi.fn()}
      />,
    );
    expect(html).toContain('Sources overview');
    expect(html).toContain('Add source');
    expect(html).toContain('ui-button-primary');
    expect(html).toContain('2 enabled / 4 total');
    expect(html).toContain('Company sources');
    expect(html).toContain('>3</dd>');
    expect(html).toContain('Candidate queue');
    expect(html).toContain('>5</dd>');
    expect(html).toContain('Saved searches');
    expect(html).toContain('>1</dd>');
  });

  it('guides the user when no profile is selected', () => {
    const html = renderToStaticMarkup(
      <SourcesOverviewHeader
        publicSourcesCount={0}
        enabledPublicSourcesCount={0}
        companySourcesCount={0}
        candidateCount={0}
        searchProfileCount={0}
        hasProfile={false}
        onAddSource={vi.fn()}
      />,
    );
    expect(html).toContain('select a career profile');
  });
});

describe('status chip mappings', () => {
  it('maps source health statuses to semantic Career Ledger chips', () => {
    expect(sourceHealthChipVariant(false, 'HEALTHY')).toMatchObject({ variant: 'attribute', label: 'Disabled' });
    expect(sourceHealthChipVariant(true, 'HEALTHY')).toMatchObject({ variant: 'current', label: 'Healthy' });
    expect(sourceHealthChipVariant(true, 'FAILED')).toMatchObject({ variant: 'degraded', label: 'Failed' });
    expect(sourceHealthChipVariant(true, 'BLOCKED')).toMatchObject({ variant: 'degraded', label: 'Blocked' });
    expect(sourceHealthChipVariant(true, 'DEGRADED')).toMatchObject({ variant: 'stale', label: 'Degraded' });
    expect(sourceHealthChipVariant(true, 'REDISCOVERY_REQUIRED')).toMatchObject({ variant: 'stale', label: 'Rediscovery needed' });
    expect(sourceHealthChipVariant(true, '')).toMatchObject({ variant: 'attribute', label: 'Unknown' });
  });

  it('maps candidate states to sentence-case semantic chips', () => {
    expect(candidateStateChipVariant('INTEGRATED')).toMatchObject({ variant: 'current', label: 'Integrated' });
    expect(candidateStateChipVariant('INTEGRATION_QUEUED')).toMatchObject({ variant: 'current', label: 'Integration queued' });
    expect(candidateStateChipVariant('NEEDS_REVIEW')).toMatchObject({ variant: 'stale', label: 'Needs review' });
    expect(candidateStateChipVariant('BLOCKED')).toMatchObject({ variant: 'degraded', label: 'Blocked' });
    expect(candidateStateChipVariant('REJECTED')).toMatchObject({ variant: 'attribute', label: 'Rejected' });
    expect(candidateStateChipVariant('DISCOVERED')).toMatchObject({ variant: 'attribute', label: 'Discovered' });
  });
});

describe('EnrolledPublicSourceRow', () => {
  it('renders a ruled record row with collapsed cadence details and backoff status', () => {
    const html = renderToStaticMarkup(
      <EnrolledPublicSourceRow
        id="src-1"
        name="Example Board"
        provider="greenhouse"
        tenant="example"
        strategy="ATS_API"
        enabled
        healthStatus="DEGRADED"
        jobsSeen={12}
        pollIntervalSeconds={3600}
        requestTimeoutSeconds={15}
        rateLimit={30}
        concurrency={2}
        jitterSeconds={10}
        capabilities={['discovery', 'job_detail']}
        lastSuccessLabel="2026-12-20 10:00 UTC"
        backoffUntilLabel="2026-12-20 12:00 UTC"
        lastError="Rate limited"
        busy={false}
        hasProfile
        onCollect={vi.fn()}
        onToggleEnabled={vi.fn()}
      />,
    );
    expect(html).toContain('Example Board');
    expect(html).toContain('greenhouse / example');
    expect(html).toContain('12 jobs collected');
    expect(html).toContain('Degraded');
    expect(html).toContain('Cadence and capabilities');
    expect(html).not.toContain('<details class="sources-inline-details" open');
    expect(html).toContain('Backoff until 2026-12-20 12:00 UTC: Rate limited');
    expect(html).toContain('Collect now');
    expect(html).toContain('Disable');
  });

  it('disables Collect now when no profile is selected or source is disabled', () => {
    const disabledHtml = renderToStaticMarkup(
      <EnrolledPublicSourceRow
        id="src-2"
        name="Paused Board"
        provider="remotive"
        tenant="default"
        strategy="PUBLIC_JSON"
        enabled={false}
        healthStatus="HEALTHY"
        jobsSeen={0}
        pollIntervalSeconds={3600}
        requestTimeoutSeconds={15}
        rateLimit={30}
        concurrency={1}
        jitterSeconds={0}
        lastSuccessLabel="Not yet"
        busy={false}
        hasProfile={false}
        onCollect={vi.fn()}
        onToggleEnabled={vi.fn()}
      />,
    );
    expect(disabledHtml).toContain('Disabled');
    expect(disabledHtml).toContain('Enable');
    expect(disabledHtml).toMatch(/<button[^>]*disabled=""[^>]*>Collect now<\/button>/);
  });
});

describe('Career Ledger Sources CSS discipline', () => {
  it('uses shared design tokens with zero raw hex values in the Sources block', () => {
    const css = readFileSync(fileURLToPath(new URL('./style.css', import.meta.url)), 'utf8');
    const marker = '/* Career Ledger Sources screen (#1845):';
    const start = css.indexOf(marker);
    expect(start).toBeGreaterThan(-1);
    const section = css.slice(start).replace(/\/\*[\s\S]*?\*\//g, '');
    expect(section).not.toMatch(/#[0-9A-Fa-f]{3,8}\b/);
    expect(section).not.toMatch(/rgba?\(/i);
    expect(section).toContain('.sources-scope-strip');
    expect(section).toContain('.source-candidate-disclosure');
    expect(section).toContain('.sources-disclosure');
  });
});
