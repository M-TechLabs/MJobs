import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import {
  createResumeWorkspaceController,
  ResumeWorkspace,
  type ResumeWorkspaceClient,
  type ResumeWorkspaceContext,
  type ResumeWorkspaceSectionSource,
} from './resume-workspace';
import { ResumeWorkspaceClientError } from './resume-workspace-client';

const context: ResumeWorkspaceContext = {
  profileId: 'profile-1', jobId: 'job-1', profileVersion: 4, jobFingerprint: 'job-sha-1',
};
const sections: ResumeWorkspaceSectionSource[] = [
  { sectionId: 'experience', label: 'Experience', factIds: ['fact-7'], items: [{ factId: 'fact-7', text: 'Maintained approved systems.' }] },
  { sectionId: 'skills', label: 'Skills', factIds: ['fact-8'], items: [{ factId: 'fact-8', text: 'Linux administration.' }] },
];
const preview = {
  profile_id: 'profile-1', profile_version: 4, job_id: 'job-1', job_fingerprint: 'job-sha-1',
  template_id: 'verified-headings-v1', template_version: '1', preview_fingerprint: 'preview-sha-1',
  rendered_text: 'Experience\nMaintained approved systems.',
  source_refs: { facts: [
    { fact_id: 'fact-7', source: 'Synthetic approved experience', fact_fingerprint: 'fact-sha-7' },
    { fact_id: 'fact-8', source: 'Synthetic approved skill', fact_fingerprint: 'fact-sha-8' },
  ] },
  keyword_alignment: {
    matches: {
      skills: [{ term: 'Linux', fact_ids: ['fact-8'] }, { term: 'Terraform', fact_ids: [] }],
      responsibilities: [{ term: 'Maintain systems', fact_ids: ['fact-7'] }, { term: 'Manage infrastructure', fact_ids: [] }],
    },
    unmatched: { skills: ['Terraform'], responsibilities: ['Manage infrastructure'] },
    selected_fact_ids: ['fact-7', 'fact-8'], analysis_only: true,
  },
};
const saved = {
  workspace_revision: {
    id: 'workspace-row-1', profile_id: 'profile-1', job_id: 'job-1', version: 1,
    profile_version: 4, job_fingerprint: 'job-sha-1', template_id: 'verified-headings-v1',
    sections: [
      { section_id: 'experience', visible: true, position: 0, fact_ids: ['fact-7'] },
      { section_id: 'skills', visible: true, position: 1, fact_ids: ['fact-8'] },
    ], preview_fingerprint: 'preview-sha-1', rendered_text: preview.rendered_text,
    source_refs: preview.source_refs, created_at: '2026-10-09T10:00:00Z',
  }, replayed: false,
};

const client: ResumeWorkspaceClient = {
  load: vi.fn().mockResolvedValue({ profile_id: 'profile-1', job_id: 'job-1', current: null, versions: [] }),
  preview: vi.fn().mockResolvedValue(preview),
  save: vi.fn().mockResolvedValue(saved),
};

async function renderPreview(overrides: Record<string, unknown> = {}) {
  const previewClient: ResumeWorkspaceClient = { ...client, preview: vi.fn().mockResolvedValue({ ...preview, ...overrides }), save: vi.fn().mockResolvedValue(saved) };
  const controller = createResumeWorkspaceController({ ...context, sections, client: previewClient });
  await controller.preview();
  return { html: renderToStaticMarkup(<ResumeWorkspace controller={controller} />), controller, previewClient };
}

describe('resume workspace', () => {
  it('requires a fresh explicit preview review before save and shows exact keyword support provenance', async () => {
    const controller = createResumeWorkspaceController({ ...context, sections, client });
    await controller.load();
    expect(controller.getSnapshot().reviewed).toBe(false);
    expect(controller.getSnapshot().canSave).toBe(false);

    await controller.preview();
    expect(controller.getSnapshot().canSave).toBe(false);
    controller.setReviewed(true);
    expect(controller.getSnapshot().canSave).toBe(true);

    const html = renderToStaticMarkup(<ResumeWorkspace controller={controller} />);
    expect(html).toContain('Resume workspace');
    expect(html).toContain('Keyword coverage analysis');
    expect(html).toContain('Linux: SUPPORTED</strong> · approved fact fact-8');
    expect(html).toContain('Maintain systems: SUPPORTED</strong> · approved fact fact-7');
    expect(html.match(/Terraform: UNKNOWN/g)).toHaveLength(1);
    expect(html.match(/Manage infrastructure: UNKNOWN/g)).toHaveLength(1);
    expect(html).not.toContain('Terraform: SUPPORTED');
    expect(html).not.toContain('Manage infrastructure: SUPPORTED');
    expect(html).not.toContain('undefined');
    expect(html).toContain('analysis only');
    expect(html).toContain('aria-label="I reviewed this resume workspace preview" checked=""');
  });

  it('names every unsupported term when the preview has no supporting facts', async () => {
    const { html, controller } = await renderPreview({
      source_refs: { facts: [] },
      keyword_alignment: {
        matches: { skills: [{ term: 'Terraform', fact_ids: [] }], responsibilities: [{ term: 'Manage infrastructure', fact_ids: [] }] },
        unmatched: { skills: ['Terraform'], responsibilities: ['Manage infrastructure'] },
        selected_fact_ids: [], analysis_only: true,
      },
    });
    expect(html).toContain('Terraform: UNKNOWN');
    expect(html).toContain('Manage infrastructure: UNKNOWN');
    expect(html).not.toContain(': SUPPORTED');
    expect(html).not.toContain('<p>: UNKNOWN</p>');
    expect(controller.getSnapshot().canSave).toBe(false);
    expect(controller.getSnapshot().preview.rendered_text).toBe(preview.rendered_text);
  });

  it('keeps all-supported analysis informational and requires explicit review', async () => {
    const { html, controller, previewClient } = await renderPreview({
      keyword_alignment: {
        matches: { skills: [{ term: 'Linux', fact_ids: ['fact-8'] }], responsibilities: [{ term: 'Maintain systems', fact_ids: ['fact-7'] }] },
        unmatched: { skills: [], responsibilities: [] },
        selected_fact_ids: ['fact-7', 'fact-8'], analysis_only: true,
      },
    });
    expect(html).toContain('Linux: SUPPORTED</strong> · approved fact fact-8');
    expect(html).toContain('Maintain systems: SUPPORTED</strong> · approved fact fact-7');
    expect(html).not.toContain(': UNKNOWN');
    expect(html).toContain('no keywords are inserted automatically');
    expect(html).toContain(`<pre>${preview.rendered_text}</pre>`);
    expect(controller.getSnapshot().reviewed).toBe(false);
    await controller.save();
    expect(previewClient.save).not.toHaveBeenCalled();
  });

  it.each([
    ['empty references', []],
    ['missing references', undefined],
    ['null references', null],
    ['scalar references', 'fact-8'],
    ['blank reference', [' ']],
    ['non-string reference', [8]],
    ['mixed invalid references', ['fact-8', null]],
    ['foreign reference', ['fact-other']],
    ['mixed foreign references', ['fact-8', 'fact-other']],
  ])('does not claim support from %s', async (_description, factIds) => {
    const { html } = await renderPreview({
      keyword_alignment: {
        ...preview.keyword_alignment,
        matches: { skills: [{ term: 'Linux', fact_ids: factIds }], responsibilities: [] },
        unmatched: { skills: [], responsibilities: [] },
      },
    });
    expect(html).toContain('Linux: UNKNOWN');
    expect(html).not.toContain(': SUPPORTED');
    expect(html).not.toContain(' · approved fact ');
  });

  it.each([
    ['absent from selection', { keyword_alignment: { ...preview.keyword_alignment, selected_fact_ids: ['fact-7'] } }],
    ['absent from provenance', { source_refs: { facts: [preview.source_refs.facts[0]] } }],
    ['missing provenance', { source_refs: null }],
  ])('does not claim support when a fact is %s', async (_description, overrides) => {
    const { html } = await renderPreview(overrides);
    expect(html).toContain('Linux: UNKNOWN');
    expect(html).not.toContain('Linux: SUPPORTED');
  });

  it('lets explicit unknown evidence override a contradictory supported match', async () => {
    const { html } = await renderPreview({
      keyword_alignment: {
        ...preview.keyword_alignment,
        matches: { skills: [{ term: 'Linux', fact_ids: ['fact-8'] }], responsibilities: [] },
        unmatched: { skills: ['Linux'], responsibilities: [] },
      },
    });
    expect(html.match(/Linux: UNKNOWN/g)).toHaveLength(1);
    expect(html).not.toContain('Linux: SUPPORTED');
  });

  it.each([
    ['missing alignment', undefined],
    ['null alignment', null],
    ['missing groups', {}],
    ['invalid groups', { ...preview.keyword_alignment, matches: { skills: null, responsibilities: {} }, unmatched: null }],
    ['invalid rows', { ...preview.keyword_alignment, matches: { skills: [null, { term: 8, fact_ids: ['fact-8'] }], responsibilities: [] }, unmatched: { skills: [null, { term: 'Terraform' }], responsibilities: [] } }],
    ['missing selection', { ...preview.keyword_alignment, selected_fact_ids: undefined }],
    ['invalid selection', { ...preview.keyword_alignment, selected_fact_ids: ['fact-8', null] }],
    ['non-analysis payload', { ...preview.keyword_alignment, analysis_only: false }],
  ])('renders an honest unavailable state for %s', async (_description, keywordAlignment) => {
    const { html } = await renderPreview({ keyword_alignment: keywordAlignment });
    expect(html).toContain('Some keyword coverage could not be verified.');
    expect(html).not.toContain(': SUPPORTED');
    expect(html).not.toContain('undefined');
    expect(html).not.toContain('[object Object]');
    expect(html).not.toContain('<p>: UNKNOWN</p>');
  });

  it('clears preview acknowledgement when layout changes and confirms only durable readback', async () => {
    const readbackClient: ResumeWorkspaceClient = { ...client,
      load: vi.fn().mockResolvedValueOnce({ profile_id: 'profile-1', job_id: 'job-1', current: null, versions: [] })
        .mockResolvedValue({ profile_id: 'profile-1', job_id: 'job-1', current: saved.workspace_revision, versions: [saved.workspace_revision] }),
    };
    const controller = createResumeWorkspaceController({ ...context, sections, client: readbackClient });
    await controller.load();
    await controller.preview();
    controller.setReviewed(true);
    controller.toggleSection('skills', false);
    expect(controller.getSnapshot().preview).toBeNull();
    expect(controller.getSnapshot().reviewed).toBe(false);
    expect(controller.getSnapshot().canSave).toBe(false);

    await controller.preview();
    controller.setReviewed(true);
    await controller.save();
    expect(controller.getSnapshot().savedVersion).toBe(1);
    expect(controller.getSnapshot().error).toBeNull();
    expect(readbackClient.save).toHaveBeenCalledWith(expect.objectContaining({ reviewed: true, requestId: expect.any(String) }));
  });

  it('uses the loaded durable version and clears review when a guarded preview is stale', async () => {
    let loadCount = 0;
    const nextRevision = { ...saved.workspace_revision, id: 'workspace-row-2', version: 2 };
    const savedClient: ResumeWorkspaceClient = {
      ...client,
      load: vi.fn().mockImplementation(async () => {
        const current = loadCount++ === 0 ? saved.workspace_revision : nextRevision;
        return { profile_id: 'profile-1', job_id: 'job-1', current, versions: [current] };
      }),
      preview: vi.fn().mockResolvedValueOnce(preview)
        .mockRejectedValueOnce(new ResumeWorkspaceClientError('Workspace snapshot is stale (409).', 409))
        .mockResolvedValueOnce(preview),
    };
    const controller = createResumeWorkspaceController({ ...context, sections, client: savedClient });
    await controller.load();
    expect(controller.getSnapshot().savedVersion).toBe(1);

    await controller.preview();
    expect(savedClient.preview).toHaveBeenLastCalledWith(expect.objectContaining({
      expectedWorkspaceVersion: 1,
    }));
    controller.setReviewed(true);
    expect(controller.getSnapshot().canSave).toBe(true);

    await controller.preview();
    expect(savedClient.preview).toHaveBeenLastCalledWith(expect.objectContaining({
      expectedWorkspaceVersion: 1,
    }));
    expect(controller.getSnapshot().preview).toBeNull();
    expect(controller.getSnapshot().reviewed).toBe(false);
    expect(controller.getSnapshot().canSave).toBe(false);
    expect(controller.getSnapshot().error).toMatch(/stale|reload/i);
    expect(controller.getSnapshot().previewStale).toBe(true);
    expect(renderToStaticMarkup(<ResumeWorkspace controller={controller} />))
      .toMatch(/<button[^>]*disabled=""[^>]*>Preview this resume<\/button>/);

    await controller.preview();
    expect(savedClient.preview).toHaveBeenCalledTimes(2);

    await controller.load();
    expect(controller.getSnapshot().previewStale).toBe(false);
    expect(controller.getSnapshot().savedVersion).toBe(2);
    await controller.preview();
    expect(savedClient.preview).toHaveBeenCalledTimes(3);
    expect(savedClient.preview).toHaveBeenLastCalledWith(expect.objectContaining({
      expectedWorkspaceVersion: 2,
    }));
  });

  it('keeps generic preview transport errors retryable', async () => {
    const retryClient: ResumeWorkspaceClient = {
      ...client,
      preview: vi.fn().mockRejectedValueOnce(new Error('temporary transport failure'))
        .mockResolvedValueOnce(preview),
    };
    const controller = createResumeWorkspaceController({ ...context, sections, client: retryClient });
    await controller.preview();
    expect(controller.getSnapshot().previewStale).toBe(false);
    expect(controller.getSnapshot().preview).toBeNull();
    expect(retryClient.preview).toHaveBeenCalledTimes(1);

    await controller.preview();
    expect(retryClient.preview).toHaveBeenCalledTimes(2);
    expect(controller.getSnapshot().preview).toBe(preview);
  });

  it('does not let a late profile response restore preview or approval in the new scope', async () => {
    let resolveOld!: (value: Awaited<ReturnType<ResumeWorkspaceClient['preview']>>) => void;
    const delayedClient: ResumeWorkspaceClient = {
      ...client,
      preview: vi.fn(() => new Promise(resolve => { resolveOld = resolve; })),
    };
    const controller = createResumeWorkspaceController({ ...context, sections, client: delayedClient });
    await controller.load();
    const pending = controller.preview();
    controller.setContext({ ...context, profileId: 'profile-2' });
    resolveOld({ ...preview, profile_id: 'profile-1' });
    await pending;
    expect(controller.getSnapshot().context.profileId).toBe('profile-2');
    expect(controller.getSnapshot().preview).toBeNull();
    expect(controller.getSnapshot().reviewed).toBe(false);
  });

  it('renders stale errors as a blocker and offers a reload action', async () => {
    const staleClient: ResumeWorkspaceClient = {
      ...client,
      load: vi.fn().mockRejectedValue(new Error('The profile/job snapshot is stale.')),
    };
    const controller = createResumeWorkspaceController({ ...context, sections, client: staleClient });
    await controller.load();
    const html = renderToStaticMarkup(<ResumeWorkspace controller={controller} />);
    expect(html).toContain('role="alert"');
    expect(html).toContain('Reload workspace');
    expect(controller.getSnapshot().canSave).toBe(false);
  });

  it('hides the previous preview during recomputation and requires review of the new result', async () => {
    let resolveCurrent!: (value: Awaited<ReturnType<ResumeWorkspaceClient['preview']>>) => void;
    const currentPreview = { ...preview, preview_fingerprint: 'recomputed-preview', rendered_text: 'Current approved wording.' };
    const pendingClient: ResumeWorkspaceClient = {
      ...client,
      preview: vi.fn().mockResolvedValueOnce(preview).mockImplementationOnce(() => new Promise(resolve => { resolveCurrent = resolve; })),
      save: vi.fn().mockResolvedValue(saved),
    };
    const controller = createResumeWorkspaceController({ ...context, sections, client: pendingClient });
    await controller.preview();
    controller.setReviewed(true);
    expect(controller.getSnapshot().canSave).toBe(true);

    const pending = controller.preview();
    expect(controller.getSnapshot().preview).toBeNull();
    const html = renderToStaticMarkup(<ResumeWorkspace controller={controller} />);
    expect(html).not.toContain(preview.rendered_text);
    expect(html).not.toContain('aria-label="I reviewed this resume workspace preview"');
    controller.setReviewed(true);
    expect(controller.getSnapshot().reviewed).toBe(false);
    await controller.save();
    expect(pendingClient.save).not.toHaveBeenCalled();

    resolveCurrent(currentPreview);
    await pending;
    expect(controller.getSnapshot().preview).toEqual(currentPreview);
    expect(controller.getSnapshot().reviewed).toBe(false);
    expect(controller.getSnapshot().canSave).toBe(false);
    controller.setReviewed(true);
    expect(controller.getSnapshot().canSave).toBe(true);
    expect(pendingClient.save).not.toHaveBeenCalled();
  });

  const contextChanges = [
    { name: 'section visibility', change: (controller: ReturnType<typeof createResumeWorkspaceController>) => controller.toggleSection('skills', false) },
    { name: 'section order', change: (controller: ReturnType<typeof createResumeWorkspaceController>) => controller.moveSection('skills', -1) },
    { name: 'template selection', change: (controller: ReturnType<typeof createResumeWorkspaceController>) => controller.setTemplate('approved-skill-order-headings-v1') },
    { name: 'profile context', change: (controller: ReturnType<typeof createResumeWorkspaceController>) => controller.setContext({ ...context, profileId: 'profile-2' }) },
  ];

  it.each(contextChanges.flatMap(change => ['success', 'failure'].map(outcome => ({ ...change, outcome }))))(
    'recovers after changing $name and ignores the earlier preview $outcome', async ({ change, outcome }) => {
      let resolveEarlier!: (value: Awaited<ReturnType<ResumeWorkspaceClient['preview']>>) => void;
      let rejectEarlier!: (error: unknown) => void;
      const currentPreview = { ...preview, preview_fingerprint: 'current-preview', rendered_text: 'Current layout preview.' };
      const pendingClient: ResumeWorkspaceClient = {
        ...client,
        preview: vi.fn().mockImplementationOnce(() => new Promise((resolve, reject) => { resolveEarlier = resolve; rejectEarlier = reject; }))
          .mockResolvedValueOnce(currentPreview),
        save: vi.fn().mockResolvedValue(saved),
      };
      const controller = createResumeWorkspaceController({ ...context, sections, client: pendingClient });
      const pending = controller.preview();
      expect(controller.getSnapshot().loading).toBe(true);
      change(controller);
      expect(controller.getSnapshot().loading).toBe(false);
      expect(controller.getSnapshot().preview).toBeNull();
      expect(controller.getSnapshot().reviewed).toBe(false);
      expect(controller.getSnapshot().canSave).toBe(false);
      expect(renderToStaticMarkup(<ResumeWorkspace controller={controller} />)).not.toContain('role="status">Working');
      currentPreview.profile_id = controller.getSnapshot().context.profileId;

      await controller.preview();
      expect(controller.getSnapshot().preview).toEqual(currentPreview);
      controller.setReviewed(true);
      if (outcome === 'success') resolveEarlier(preview);
      else rejectEarlier(new Error('Earlier preview failed.'));
      await pending;
      expect(controller.getSnapshot().preview).toEqual(currentPreview);
      expect(controller.getSnapshot().loading).toBe(false);
      expect(controller.getSnapshot().error).toBeNull();
      expect(controller.getSnapshot().reviewed).toBe(true);
      expect(controller.getSnapshot().canSave).toBe(true);
      expect(pendingClient.preview).toHaveBeenCalledTimes(2);
      expect(pendingClient.save).not.toHaveBeenCalled();
    },
  );

  it('does not confirm or repeat an in-flight save after the layout is changed', async () => {
    let resolveSave!: (value: Awaited<ReturnType<ResumeWorkspaceClient['save']>>) => void;
    const pendingClient: ResumeWorkspaceClient = {
      ...client,
      load: vi.fn().mockResolvedValue({ profile_id: context.profileId, job_id: context.jobId, current: null, versions: [] }),
      preview: vi.fn().mockResolvedValue(preview),
      save: vi.fn(() => new Promise<Awaited<ReturnType<ResumeWorkspaceClient['save']>>>(resolve => { resolveSave = resolve; })),
    };
    const controller = createResumeWorkspaceController({ ...context, sections, client: pendingClient });
    await controller.load();
    await controller.preview();
    controller.setReviewed(true);
    const pending = controller.save();
    controller.toggleSection('skills', false);
    expect(controller.getSnapshot().loading).toBe(false);
    expect(controller.getSnapshot().canSave).toBe(false);
    await controller.save();
    expect(pendingClient.save).toHaveBeenCalledTimes(1);
    resolveSave(saved);
    await pending;
    expect(controller.getSnapshot().preview).toBeNull();
    expect(controller.getSnapshot().reviewed).toBe(false);
    expect(controller.getSnapshot().savedVersion).toBeNull();
    expect(controller.getSnapshot().versions).toEqual([]);
    expect(pendingClient.load).toHaveBeenCalledTimes(1);
    expect(pendingClient.preview).toHaveBeenCalledTimes(1);
    expect(pendingClient.save).toHaveBeenCalledTimes(1);
  });
});
