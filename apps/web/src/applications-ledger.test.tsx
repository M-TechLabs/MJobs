import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import {
  ApplicationReviewLedger,
  ApplicationsPipelineList,
  ApplicationsScopeStrip,
  applicationChannelLabel,
  applicationOriginLabel,
  applicationStateMeta,
  type ApplicationLedgerItem,
} from './applications-ledger';
import { catalogFor } from './i18n/catalog';

const STAGES = ['SAVED', 'READY', 'APPLIED', 'INTERVIEW', 'WITHDRAWN'] as const;
const stageLabel = (stage: string | null | undefined) => {
  if (!stage) return 'Not tracked';
  if (stage === 'APPLIED') return 'Applied — reported by you';
  return stage.split('_').map(word => word[0] + word.slice(1).toLowerCase()).join(' ');
};

const sampleApplications: ApplicationLedgerItem[] = [
  {
    id: 'app-1',
    title: 'Data Engineer',
    company: 'Example Systems Inc.',
    state: 'AUTH_REQUIRED',
    target: 'MOCK',
    profile_id: 'fixture',
    route_id: 'route-greenhouse',
    route_provider: 'greenhouse',
    route_tenant: 'example-org',
    document_version: 1,
    pipeline_status: null,
  },
  {
    id: 'app-2',
    title: 'Platform Engineer',
    company: 'Cedar Labs',
    state: 'PREPARED',
    target: 'REAL',
    profile_id: 'fixture',
    route_id: 'route-lever',
    route_provider: 'lever',
    route_tenant: 'cedar-labs',
    document_version: 2,
    pipeline_status: 'APPLIED',
  },
  {
    id: 'app-3',
    title: 'Systems Administrator',
    company: 'Northstar Metrics',
    state: 'EXTERNALLY_APPLIED',
    target: 'REAL',
    profile_id: 'fixture',
    document_version: 1,
    pipeline_status: 'INTERVIEW',
    external_reports: [
      { source: 'REFERRAL', applied_at: '2026-10-03T09:30', sequence: 1, timestamp: '2026-10-03T09:30:00Z' },
    ],
  },
];

describe('applicationStateMeta and applicationOriginLabel', () => {
  it('maps internal application states to human-readable StatusChip metadata', () => {
    expect(applicationStateMeta('AUTH_REQUIRED')).toEqual({
      label: 'Needs sign-in',
      variant: 'degraded',
      icon: 'warning',
    });
    expect(applicationStateMeta('PREPARED')).toEqual({
      label: 'Prepared',
      variant: 'current',
      icon: 'check',
    });
    expect(applicationStateMeta('EXTERNALLY_APPLIED')).toEqual({
      label: 'Externally applied',
      variant: 'current',
      icon: 'check',
    });
    expect(applicationStateMeta('QUEUED')).toEqual({
      label: 'Queued',
      variant: 'stale',
      icon: 'clock',
    });
    expect(applicationStateMeta('CUSTOM_WAIT')).toEqual({
      label: 'Custom wait',
      variant: 'attribute',
    });
  });

  it('localizes state labels through the catalog and falls back safely for unknown states', () => {
    const en = catalogFor('en').applications.states;
    const es = catalogFor('es').applications.states;
    expect(applicationStateMeta('REVIEW_REQUIRED', en)).toEqual({
      label: 'Needs review',
      variant: 'degraded',
      icon: 'warning',
    });
    expect(applicationStateMeta('REVIEW_REQUIRED', es)).toEqual({
      label: 'Necesita revisión',
      variant: 'degraded',
      icon: 'warning',
    });
    expect(applicationStateMeta('DRY_RUN_COMPLETE', es)).toEqual({
      label: 'Prueba en seco completada',
      variant: 'current',
      icon: 'check',
    });
    expect(applicationStateMeta('ERROR', es)).toEqual({
      label: 'Fallida',
      variant: 'degraded',
      icon: 'warning',
    });
    expect(applicationStateMeta('PENDING', en)).toEqual({
      label: 'In progress',
      variant: 'stale',
      icon: 'clock',
    });
    expect(applicationStateMeta(' prepared ', es).label).toBe('Preparada');
    expect(applicationStateMeta('', en)).toEqual({
      label: 'Unknown state',
      variant: 'attribute',
    });
    expect(applicationStateMeta('   ', es)).toEqual({
      label: 'Estado desconocido',
      variant: 'attribute',
    });
    expect(applicationStateMeta('CUSTOM_WAIT', es)).toEqual({
      label: 'Estado desconocido',
      variant: 'attribute',
    });
  });

  it('derives origin labels truthfully without claiming employer verification', () => {
    expect(applicationOriginLabel(sampleApplications[0])).toBe('Fictional mock');
    expect(applicationOriginLabel(sampleApplications[1])).toBe('Manual only');
    expect(applicationOriginLabel(sampleApplications[2])).toBe('Externally reported');
  });

  it('renders the selected application route as a channel label when available', () => {
    expect(applicationChannelLabel(sampleApplications[0])).toBe('Greenhouse · example-org');
    expect(applicationChannelLabel({ route_provider: null, route_tenant: null })).toBeNull();
  });
});

describe('ApplicationsScopeStrip', () => {
  it('summarizes ledger counts and exposes accessible List/Board toggle state', () => {
    const html = renderToStaticMarkup(
      <ApplicationsScopeStrip
        applications={sampleApplications}
        viewMode="list"
        onViewModeChange={vi.fn()}
      />,
    );
    expect(html).toContain('aria-label="Application ledger summary"');
    expect(html).toContain('<dt>Logged</dt><dd class="num">3</dd>');
    expect(html).toContain('<dt>Needs attention</dt><dd class="num is-accent">1</dd>');
    expect(html).toContain('<dt>Prepared</dt><dd class="num">1</dd>');
    expect(html).toContain('<dt>Externally reported</dt><dd class="num">1</dd>');
    expect(html).toContain('aria-pressed="true">List view</button>');
    expect(html).toContain('aria-pressed="false">Board view</button>');
  });
});

describe('ApplicationsPipelineList', () => {
  it('renders EmptyState with a safe next action when no applications exist', () => {
    const html = renderToStaticMarkup(
      <ApplicationsPipelineList
        applications={[]}
        stages={STAGES}
        stageLabel={stageLabel}
        viewMode="list"
        selectedBulkIds={[]}
        bulkDisabled={false}
        onToggleBulk={vi.fn()}
        onSelectApplication={vi.fn()}
        onLogExternal={vi.fn()}
      />,
    );
    expect(html).toContain('No applications logged yet');
    expect(html).toContain('Log external application');
    expect(html).toContain('0 logged applications');
  });

  it('renders ruled list rows grouped by populated stages only and preserves test contracts', () => {
    const html = renderToStaticMarkup(
      <ApplicationsPipelineList
        applications={sampleApplications}
        stages={STAGES}
        stageLabel={stageLabel}
        viewMode="list"
        selectedApplicationId="app-3"
        selectedBulkIds={['app-1']}
        bulkDisabled={false}
        onToggleBulk={vi.fn()}
        onSelectApplication={vi.fn()}
      />,
    );
    expect(html).toContain('aria-label="Application pipeline"');
    expect(html).toContain('aria-label="Not tracked"');
    expect(html).toContain('aria-label="Applied — reported by you"');
    expect(html).toContain('aria-label="Interview"');
    expect(html).toContain('Channel: Lever · cedar-labs');
    // Unpopulated stages are omitted from the list view.
    expect(html).not.toContain('aria-label="Withdrawn"');
    expect(html).not.toContain('aria-label="Saved"');
    // Valid ARIA table with matching 2-column header and row cells.
    expect(html).toContain('role="table"');
    expect(html).toContain('Role, status, and origin');
    // Selected row and bulk selection contracts stay intact.
    expect(html).toContain('aria-current="true"');
    expect(html).toContain('job-card app-ledger-row-btn selected');
    expect(html).toContain('Select Example Systems Inc. Data Engineer for bulk actions');
    // Preserves human StatusChip labels alongside exact state/origin references.
    expect(html).toContain('Needs sign-in');
    expect(html).toContain('Channel: Greenhouse · example-org');
    expect(html).toContain('Externally applied');
    expect(html).toContain('Externally reported');
    expect(html).toContain('EXTERNALLY_APPLIED · documents v1');
  });

  it('renders Board view with populated stage columns and an empty-stages note', () => {
    const html = renderToStaticMarkup(
      <ApplicationsPipelineList
        applications={sampleApplications}
        stages={STAGES}
        stageLabel={stageLabel}
        viewMode="board"
        selectedBulkIds={[]}
        bulkDisabled={false}
        onToggleBulk={vi.fn()}
        onSelectApplication={vi.fn()}
      />,
    );
    expect(html).toContain('pipeline-columns app-board-columns');
    expect(html).toContain('aria-label="Not tracked"');
    expect(html).toContain('aria-label="Interview"');
    expect(html).not.toContain('aria-label="Withdrawn"');
    expect(html).toContain('3 stages with no logged applications are hidden from the board.');
  });
});

describe('ApplicationReviewLedger', () => {
  it('renders Career Ledger metadata rows, cover letter sheet, and confidence evidence', () => {
    const html = renderToStaticMarkup(
      <ApplicationReviewLedger
        profileId="fixture"
        application={{
          id: 'app-1',
          profile_id: 'fixture',
          job_id: 'job-1',
          title: 'Data Engineer',
          company: 'Example Systems Inc.',
          state: 'PREPARED',
          profile_version: 'v1',
          document_version: 1,
          route_id: 'route-1',
          route_choices: [
            { route_id: 'route-1', underlying_key: 'mock', requested_mode: 'DEFAULT', state: 'PLANNED' },
          ],
          adapter_knowledge: {
            provider: 'mock-ats',
            tenant_identifier: 'example',
            basis: 'ROUTE',
            adapter_status: 'FIXTURE_ONLY',
            external_submission_enabled: false,
          },
          question_preflight: { result: 'PASS', is_current: true, missing: [] },
        }}
        documents={[
          {
            id: 'doc-r',
            kind: 'resume',
            version: 1,
            application_id: 'app-1',
            profile_id: 'fixture',
            profile_version: 'v1',
            fact_ids: ['f1', 'f2'],
            files: { docx: 'r.docx', pdf: 'r.pdf', txt: 'r.txt' },
            preview_text: 'Morgan Example\nSynthetic resume preview',
          },
          {
            id: 'doc-c',
            kind: 'cover-letter',
            version: 1,
            application_id: 'app-1',
            profile_id: 'fixture',
            profile_version: 'v1',
            fact_ids: ['f1'],
            files: { txt: 'c.txt' },
            preview_text: 'Morgan Example\nApplication for Data Engineer at Example Systems Inc.',
          },
          {
            id: 'doc-e',
            kind: 'application-answer-export',
            version: 1,
            application_id: 'app-1',
            profile_id: 'fixture',
            profile_version: 'v1',
            fact_ids: [],
            files: { txt: 'a.txt' },
          },
        ]}
        answerExportText={{ documentId: 'doc-e', text: 'I built a small synthetic Python project.' }}
        issues={['No blockers were returned by the saved application and document records.']}
      />,
    );
    expect(html).toContain('aria-label="Application review"');
    expect(html).toContain('class="app-review-dl"');
    expect(html).toContain('mock-ats · example · DEFAULT · PLANNED');
    expect(html).toContain('Saved version 1 · 2 source facts · files docx, pdf, txt');
    expect(html).toContain('Validated saved preview · version 1');
    expect(html).toContain('class="app-document-preview" aria-label="Saved cover letter preview"');
    expect(html).toContain('Reviewed export version 1');
    expect(html).toContain('I built a small synthetic Python project.');
    expect(html).toContain('aria-label="Outstanding application issues"');
    expect(html).toContain('Automation confidence');
    expect(html).toContain('COMPLETE');
  });

  it('handles missing documents and route clearly as UNKNOWN without inventing values', () => {
    const html = renderToStaticMarkup(
      <ApplicationReviewLedger
        profileId="fixture"
        application={{
          id: 'app-empty',
          profile_id: 'fixture',
          job_id: 'job-empty',
          title: 'Analyst',
          company: 'Example Org',
          state: 'AUTH_REQUIRED',
          profile_version: 'v1',
          document_version: 0,
        }}
        documents={[]}
        answerExportText={null}
        issues={['Selected application route: UNKNOWN.']}
      />,
    );
    expect(html).toContain('UNKNOWN — no saved route choice is available.');
    expect(html).toContain('UNKNOWN — no resume document is saved.');
    expect(html).toContain('UNKNOWN — no validated cover-letter preview is available.');
    expect(html).toContain('UNKNOWN — no reviewed answer export is saved.');
  });
});
