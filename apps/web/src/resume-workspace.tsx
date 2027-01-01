import React, { useSyncExternalStore } from 'react';
import { useLocale } from './i18n/locale-context';
import { ResumeWorkspaceClientError } from './resume-workspace-client';
import type { ResumeWorkspaceClient, ResumeWorkspacePreviewInput, ResumeWorkspaceRevision, ResumeWorkspaceSaveInput, ResumeWorkspaceSection } from './resume-workspace-client';
export type { ResumeWorkspaceClient } from './resume-workspace-client';

export type ResumeWorkspaceContext = { profileId: string; jobId: string; profileVersion: string | number; jobFingerprint: string };
export type ResumeWorkspaceSectionSource = { sectionId: string; label: string; factIds: string[]; visible?: boolean; items: { factId: string; text: string }[] };
type Preview = Awaited<ReturnType<ResumeWorkspaceClient['preview']>>;
type Snapshot = { context: ResumeWorkspaceContext; sections: ResumeWorkspaceSectionSource[]; templateId: string; preview: Preview | null; reviewed: boolean; canSave: boolean; savedVersion: number | null; versions: ResumeWorkspaceRevision[]; error: string | null; loading: boolean; previewStale: boolean };
type KeywordCoverageRow = { key: string; term: string; factIds: string[] };

function keywordCoverage(preview: Preview) {
  const record = (value: unknown): Record<string, unknown> | null => value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : null;
  const nonblank = (value: unknown): value is string => typeof value === 'string' && value.trim().length > 0;
  const alignment = record(preview.keyword_alignment);
  const matches = record(alignment?.matches);
  const unmatched = record(alignment?.unmatched);
  const selection = alignment?.selected_fact_ids;
  const selectedIds = Array.isArray(selection) && selection.every(nonblank) ? selection : null;
  const facts = record(preview.source_refs)?.facts;
  const sourceIds = Array.isArray(facts) ? facts.map(fact => record(fact)?.fact_id) : null;
  const validSourceIds = sourceIds?.every(nonblank) ? sourceIds : null;
  const selected = new Set(selectedIds ?? []);
  const sourced = new Set(validSourceIds ?? []);
  const evidenceAvailable = alignment?.analysis_only === true && selectedIds !== null && validSourceIds !== null;
  let incomplete = !evidenceAvailable || !matches || !unmatched;
  const rows: KeywordCoverageRow[] = [];

  for (const group of ['skills', 'responsibilities']) {
    const matchRows = matches?.[group];
    const unknownTerms = unmatched?.[group];
    const groupAvailable = Array.isArray(matchRows) && Array.isArray(unknownTerms) && unknownTerms.every(nonblank);
    if (!groupAvailable) incomplete = true;
    const terms = new Map<string, KeywordCoverageRow>();
    for (const value of Array.isArray(matchRows) ? matchRows : []) {
      const row = record(value);
      const term = row?.term;
      if (!nonblank(term)) { incomplete = true; continue; }
      const references = row?.fact_ids;
      const validReferences = Array.isArray(references) && references.every(nonblank) && references.every(id => selected.has(id) && sourced.has(id));
      if (!validReferences) incomplete = true;
      let factIds = evidenceAvailable && groupAvailable && validReferences ? references : [];
      if (terms.has(term)) { incomplete = true; factIds = []; }
      terms.set(term, { key: `${group}:${term}`, term, factIds });
    }
    for (const term of Array.isArray(unknownTerms) ? unknownTerms : []) {
      if (!nonblank(term)) { incomplete = true; continue; }
      if (terms.get(term)?.factIds.length) incomplete = true;
      // The API supplies unknown terms as strings; explicit unknown evidence wins.
      terms.set(term, { key: `${group}:${term}`, term, factIds: [] });
    }
    rows.push(...terms.values());
  }
  return { rows, incomplete };
}

const DECLARED_LANGUAGE_TAG = /^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$/;

function declaredLanguageTag(value: unknown): string | null {
  if (typeof value !== 'string' || value.length > 64 || !DECLARED_LANGUAGE_TAG.test(value)) return null;
  return value.toLowerCase();
}

function RevisionLanguage({ revision }: { revision: ResumeWorkspaceRevision }) {
  const { t } = useLocale();
  const documentLanguage = declaredLanguageTag(revision.document_language);
  const sourceLanguage = declaredLanguageTag(revision.source_language);
  if (!documentLanguage && !sourceLanguage) return null;
  return <p className="documents-language-readback">
    {documentLanguage && <span>{t.documents.documentLanguage}: <code>{documentLanguage}</code></span>}
    {documentLanguage && sourceLanguage && <span> · </span>}
    {sourceLanguage && <span>{t.documents.sourceLanguage}: <code>{sourceLanguage}</code></span>}
    <span> · {t.documents.preserveSource}</span>
  </p>;
}

export function createResumeWorkspaceController(options: ResumeWorkspaceContext & { sections: ResumeWorkspaceSectionSource[]; client: ResumeWorkspaceClient }) {
  let generation = 0;
  let pendingSave: { key: string; requestId: string } | null = null;
  let snapshot: Snapshot = { context: { profileId: options.profileId, jobId: options.jobId, profileVersion: options.profileVersion, jobFingerprint: options.jobFingerprint }, sections: options.sections, templateId: 'verified-headings-v1', preview: null, reviewed: false, canSave: false, savedVersion: null, versions: [], error: null, loading: false, previewStale: false };
  const listeners = new Set<() => void>();
  const emit = () => { snapshot = { ...snapshot, canSave: !!snapshot.preview && snapshot.reviewed && !snapshot.loading && !snapshot.error && !snapshot.previewStale }; listeners.forEach(fn => fn()); };
  const scope = () => ({ ...snapshot.context, templateId: snapshot.templateId, sections: toLayout(snapshot.sections) });
  function toLayout(rows: ResumeWorkspaceSectionSource[]): ResumeWorkspaceSection[] { return rows.map((row, position) => ({ section_id: row.sectionId, visible: row.visible ?? true, position, fact_ids: [...row.factIds] })); }
  return {
    subscribe(fn: () => void) { listeners.add(fn); return () => listeners.delete(fn); },
    getSnapshot() { return snapshot; },
    async load() { const current = generation; snapshot = { ...snapshot, loading: true, error: null }; emit(); try { const data = await options.client.load(snapshot.context.profileId, snapshot.context.jobId); if (current !== generation) return; const confirmed = !!snapshot.preview && data.current?.preview_fingerprint === snapshot.preview.preview_fingerprint; if (confirmed) pendingSave = null; snapshot = { ...snapshot, versions: data.versions, savedVersion: data.current?.version ?? null, loading: false, reviewed: confirmed ? false : snapshot.reviewed, previewStale: false }; } catch { if (current === generation) snapshot = { ...snapshot, loading: false, error: 'Could not load this workspace. Reload and try again.' }; } emit(); },
    async preview() { if (snapshot.previewStale) return; const current = generation; const expectedWorkspaceVersion = snapshot.savedVersion; snapshot = { ...snapshot, loading: true, error: null, preview: null, reviewed: false }; emit(); try { const state = scope(); const input: ResumeWorkspacePreviewInput = { profileId: state.profileId, jobId: state.jobId, profileVersion: state.profileVersion, jobFingerprint: state.jobFingerprint, templateId: state.templateId, templateVersion: '1', sections: state.sections, ...(expectedWorkspaceVersion === null ? {} : { expectedWorkspaceVersion }) }; const preview = await options.client.preview(input); if (current !== generation) return; snapshot = { ...snapshot, preview, loading: false }; } catch (error) { if (current === generation) { const stale = error instanceof ResumeWorkspaceClientError && error.status === 409; snapshot = { ...snapshot, preview: null, loading: false, reviewed: false, previewStale: stale, error: stale ? 'Workspace snapshot changed. Reload the workspace before previewing again.' : 'Preview is stale or unavailable. Reload the workspace and try again.' }; } } emit(); },
    setReviewed(reviewed: boolean) { snapshot = { ...snapshot, reviewed: !!reviewed && !!snapshot.preview, error: null }; emit(); },
    toggleSection(sectionId: string, visible: boolean) { if (!visible && snapshot.sections.filter(row => row.visible !== false).length <= 1) return; generation++; pendingSave = null; snapshot = { ...snapshot, sections: snapshot.sections.map(row => row.sectionId === sectionId ? { ...row, visible } : row), preview: null, reviewed: false, error: null, loading: false }; emit(); },
    moveSection(sectionId: string, offset: number) { const index = snapshot.sections.findIndex(row => row.sectionId === sectionId); const target = index + offset; if (index < 0 || target < 0 || target >= snapshot.sections.length) return; const rows = [...snapshot.sections]; [rows[index], rows[target]] = [rows[target], rows[index]]; generation++; pendingSave = null; snapshot = { ...snapshot, sections: rows, preview: null, reviewed: false, error: null, loading: false }; emit(); },
    setTemplate(templateId: string) { const order: Record<string, string[]> = { 'verified-headings-v1': ['summary','experience','skill','education','certification','project'], 'approved-skill-order-headings-v1': ['summary','skill','experience','project','education','certification'], 'approved-fact-selection-headings-v1': ['experience','summary','skill','education','certification','project'] }; const desired = order[templateId]; if (!desired) return; generation++; pendingSave = null; snapshot = { ...snapshot, templateId, sections: [...snapshot.sections].sort((a, b) => desired.indexOf(a.sectionId) - desired.indexOf(b.sectionId)), preview: null, reviewed: false, error: null, loading: false }; emit(); },
    setContext(context: ResumeWorkspaceContext) { generation++; pendingSave = null; snapshot = { ...snapshot, context, preview: null, reviewed: false, savedVersion: null, versions: [], error: null, loading: false, previewStale: false }; emit(); },
    async save() { if (!snapshot.canSave || !snapshot.preview) return; const current = generation; const state = scope(); const key = JSON.stringify([state, snapshot.savedVersion, snapshot.preview.preview_fingerprint]); if (!pendingSave || pendingSave.key !== key) pendingSave = { key, requestId: crypto.randomUUID() }; snapshot = { ...snapshot, loading: true, error: null }; emit(); try { const input: ResumeWorkspaceSaveInput = { profileId: state.profileId, jobId: state.jobId, profileVersion: state.profileVersion, jobFingerprint: state.jobFingerprint, templateId: state.templateId, sections: state.sections, expectedVersion: snapshot.savedVersion, previewFingerprint: snapshot.preview.preview_fingerprint, reviewed: true, requestId: pendingSave.requestId }; const result = await options.client.save(input); if (current !== generation) return; const history = await options.client.load(state.profileId, state.jobId); if (current !== generation) return; const saved = result.workspace_revision; const durable = history.versions.find(row => row.id === saved.id); if (!durable || durable.version !== saved.version || durable.preview_fingerprint !== saved.preview_fingerprint) throw new Error('readback'); pendingSave = null; snapshot = { ...snapshot, versions: history.versions, savedVersion: saved.version, loading: false, reviewed: false }; } catch { if (current === generation) snapshot = { ...snapshot, loading: false, error: 'Save could not be confirmed by durable readback. Reload before retrying.' }; } emit(); },
  };
}

export function ResumeWorkspace({ controller }: { controller: ReturnType<typeof createResumeWorkspaceController> }) {
  const state = useSyncExternalStore(controller.subscribe, controller.getSnapshot, controller.getSnapshot);
  const { t } = useLocale();
  const coverage = state.preview ? keywordCoverage(state.preview) : null;
  return <section className="panel" aria-label="Resume workspace"><h2>Resume workspace</h2><p>Arrange only your current approved facts for this job. Keyword coverage is analysis only and never adds content.</p>
    {state.error && <div role="alert"><p>{state.error}</p><button type="button" onClick={() => void controller.load()}>Reload workspace</button></div>}
    {state.loading && <p role="status">Working…</p>}
    <label>Resume template<select aria-label="Resume template" value={state.templateId} onChange={event => controller.setTemplate(event.target.value)}><option value="verified-headings-v1">Classic · single column</option><option value="approved-skill-order-headings-v1">Skills forward · ATS safe</option><option value="approved-fact-selection-headings-v1">Approved facts · ATS safe</option></select></label>
    <ol>{state.sections.map((row, index) => <li key={row.sectionId}><label><input type="checkbox" checked={row.visible ?? true} disabled={!row.visible && state.sections.filter(item => item.visible !== false).length === 1} onChange={event => controller.toggleSection(row.sectionId, event.target.checked)} /> {row.label}</label>{' '}<button type="button" aria-label={`Move ${row.label} up`} disabled={index === 0} onClick={() => controller.moveSection(row.sectionId, -1)}>Move up</button>{' '}<button type="button" aria-label={`Move ${row.label} down`} disabled={index === state.sections.length - 1} onClick={() => controller.moveSection(row.sectionId, 1)}>Move down</button></li>)}</ol>
    <button type="button" disabled={state.loading || state.previewStale || !state.context.profileId || !state.context.jobId} onClick={() => void controller.preview()}>Preview this resume</button>
    {state.preview && coverage && <><h3>Preview</h3><pre>{state.preview.rendered_text}</pre><section aria-label="Keyword coverage analysis"><h4>Keyword coverage analysis</h4><p>Analysis only; no keywords are inserted automatically.</p>{coverage.incomplete && <p role="status">Some keyword coverage could not be verified.</p>}{coverage.rows.map(row => <p key={row.key}>{row.factIds.length ? <><strong>{row.term}: SUPPORTED</strong> · approved fact {row.factIds.join(', ')}</> : <>{row.term}: UNKNOWN</>}</p>)}</section><label><input type="checkbox" aria-label="I reviewed this resume workspace preview" checked={state.reviewed} onChange={event => controller.setReviewed(event.target.checked)} /> I reviewed this resume workspace preview</label></>}
    <button type="button" disabled={!state.canSave} onClick={() => void controller.save()}>Save reviewed version</button>
    <h3>{t.resumeWorkspace.savedVersions}</h3><ol>{state.versions.map((version, index) => { const previous = state.versions[index - 1]; const before = previous?.rendered_text?.split('\n') ?? []; const after = version.rendered_text?.split('\n') ?? []; const removed = before.filter(line => !after.includes(line)); const added = after.filter(line => !before.includes(line)); return <li key={version.id}>{t.resumeWorkspace.version} {version.version} · {version.template_id} · <a href={`/profiles/${encodeURIComponent(state.context.profileId)}/jobs/${encodeURIComponent(state.context.jobId)}/resume-workspace/versions/${version.version}/docx`} download={`resume-workspace-v${version.version}.docx`}>{t.resumeWorkspace.downloadDocx}</a>{' · '}<a href={`/profiles/${encodeURIComponent(state.context.profileId)}/jobs/${encodeURIComponent(state.context.jobId)}/resume-workspace/versions/${version.version}/pdf`} download={`resume-workspace-v${version.version}.pdf`}>{t.resumeWorkspace.downloadPdf}</a>{' · '}<a href={`/profiles/${encodeURIComponent(state.context.profileId)}/jobs/${encodeURIComponent(state.context.jobId)}/resume-workspace/versions/${version.version}/txt`} download={`resume-workspace-v${version.version}.txt`}>{t.resumeWorkspace.downloadTxt}</a><RevisionLanguage revision={version}/>{previous&&<details><summary>{t.resumeWorkspace.compareWithVersion} {previous.version}</summary><pre>{[...removed.map(line => `− ${line}`), ...added.map(line => `+ ${line}`)].join('\n') || t.resumeWorkspace.noTextChanges}</pre></details>}</li>; })}</ol>
  </section>;
}
