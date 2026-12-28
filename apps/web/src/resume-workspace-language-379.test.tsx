import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { LocaleProvider } from './i18n/locale-context';
import {
  createResumeWorkspaceController,
  ResumeWorkspace,
  type ResumeWorkspaceClient,
  type ResumeWorkspaceContext,
  type ResumeWorkspaceSectionSource,
} from './resume-workspace';
import type { ResumeWorkspaceRevision } from './resume-workspace-client';

const context: ResumeWorkspaceContext = {
  profileId: 'profile-1',
  jobId: 'job-1',
  profileVersion: 4,
  jobFingerprint: 'job-sha-1',
};

const sections: ResumeWorkspaceSectionSource[] = [
  {
    sectionId: 'experience',
    label: 'Experience',
    factIds: ['fact-es'],
    items: [{ factId: 'fact-es', text: 'Administración de sistemas Linux.' }],
  },
];

function revision(overrides: Partial<ResumeWorkspaceRevision> = {}): ResumeWorkspaceRevision {
  return {
    id: 'workspace-row-1',
    profile_id: 'profile-1',
    job_id: 'job-1',
    version: 1,
    profile_version: 4,
    job_fingerprint: 'job-sha-1',
    template_id: 'verified-headings-v1',
    sections: [
      { section_id: 'experience', visible: true, position: 0, fact_ids: ['fact-es'] },
    ],
    preview_fingerprint: 'a'.repeat(64),
    rendered_text: 'Experiencia\nAdministración de sistemas Linux.',
    source_refs: {},
    created_at: '2026-12-28T00:00:00Z',
    ...overrides,
  };
}

async function renderHistory(
  versions: ResumeWorkspaceRevision[],
  locale: 'en' | 'es' = 'es',
) {
  const client: ResumeWorkspaceClient = {
    load: vi.fn().mockResolvedValue({
      profile_id: 'profile-1',
      job_id: 'job-1',
      current: versions.at(-1) ?? null,
      versions,
    }),
    preview: vi.fn(),
    save: vi.fn(),
  };
  const controller = createResumeWorkspaceController({ ...context, sections, client });
  await controller.load();
  return renderToStaticMarkup(
    <LocaleProvider locale={locale}>
      <ResumeWorkspace controller={controller} />
    </LocaleProvider>,
  );
}

describe('resume workspace multilingual export copy and revision readback (MJ-REF-009)', () => {
  it('renders Spanish revision/export copy and explicit saved language readback without changing source text or links', async () => {
    const html = await renderHistory([
      revision({
        version: 1,
        source_language: 'ES-MX',
        document_language: 'ES',
      }),
      revision({
        id: 'workspace-row-2',
        version: 2,
        rendered_text: 'Experiencia\nAdministración de sistemas Linux.\nSoporte técnico bilingüe.',
        source_language: 'es-mx',
        document_language: 'es',
      }),
    ], 'es');

    expect(html).toContain('Versiones guardadas');
    expect(html).toContain('Versión 1');
    expect(html).toContain('Versión 2');
    expect(html).toContain('Descargar DOCX');
    expect(html).toContain('Descargar PDF');
    expect(html).toContain('Descargar TXT');
    expect(html).toContain('Comparar con la versión 1');
    expect(html).toContain('Idioma del documento');
    expect(html).toContain('Idioma de origen');
    expect(html).toContain('<code>es</code>');
    expect(html).toContain('<code>es-mx</code>');
    expect(html).toContain('Se conserva el texto original de origen.');
    expect(html).toContain('Soporte técnico bilingüe.');
    expect(html).toContain(
      'href="/profiles/profile-1/jobs/job-1/resume-workspace/versions/1/docx"',
    );
    expect(html).toContain(
      'href="/profiles/profile-1/jobs/job-1/resume-workspace/versions/2/txt"',
    );
    expect(html).not.toContain('Saved versions');
    expect(html).not.toContain('Download DOCX');
  });

  it('keeps English revision/export copy and readback as the fallback locale', async () => {
    const html = await renderHistory([
      revision({source_language: 'es-mx', document_language: 'es'}),
    ], 'en');

    expect(html).toContain('Saved versions');
    expect(html).toContain('Version 1');
    expect(html).toContain('Download DOCX');
    expect(html).toContain('Download PDF');
    expect(html).toContain('Download TXT');
    expect(html).toContain('Document language');
    expect(html).toContain('Source language');
    expect(html).toContain('<code>es</code>');
    expect(html).toContain('<code>es-mx</code>');
    expect(html).toContain('Original source text is preserved.');
    expect(html).not.toContain('Versiones guardadas');
  });

  it('renders no inferred language readback for untagged, source-only, or malformed metadata', async () => {
    const untagged = await renderHistory([revision({version: 1})], 'es');
    expect(untagged).toContain('Versiones guardadas');
    expect(untagged).not.toContain('Idioma del documento');
    expect(untagged).not.toContain('Idioma de origen');
    expect(untagged).not.toContain('Se conserva el texto original de origen.');

    const sourceOnly = await renderHistory([
      revision({version: 1, source_language: 'es-mx'}),
    ], 'es');
    expect(sourceOnly).toContain('Idioma de origen');
    expect(sourceOnly).toContain('<code>es-mx</code>');
    expect(sourceOnly).not.toContain('Idioma del documento');

    for (const invalid of [
      {document_language: 'es_ES'},
      {document_language: 'e'},
      {source_language: 'x'.repeat(65)},
      {document_language: 7 as unknown as string},
      {source_language: null},
    ]) {
      const html = await renderHistory([revision({version: 1, ...invalid})], 'es');
      expect(html).not.toContain('Idioma del documento');
      expect(html).not.toContain('Idioma de origen');
      expect(html).not.toContain('Se conserva el texto original de origen.');
    }
  });

  it('localizes unchanged-revision compare copy', async () => {
    const html = await renderHistory([
      revision({version: 1}),
      revision({id: 'workspace-row-2', version: 2}),
    ], 'es');

    expect(html).toContain('Comparar con la versión 1');
    expect(html).toContain(
      'Sin cambios de texto; cambiaron el diseño o los metadatos de la plantilla.',
    );
  });
});
