import React, { useEffect, useId, useRef, useState } from 'react';
import { api, resumeMediaType } from './api';
import { DocumentHistory, type GeneratedDocument } from './document-history';
import type { Resume } from './resume-library';
import {
  Button,
  EmptyState,
  ErrorState,
  Field,
  StatusChip,
} from './ui/components';
import { useLocale } from './i18n/locale-context';

export const documentKinds: Record<string, string> = {
  BASE_RESUME: 'Base resume',
  MASTER_RESUME: 'Master resume',
  TAILORED_RESUME: 'Tailored resume',
  COVER_LETTER: 'Cover letter',
  APPLICATION_ANSWER_EXPORT: 'Application answer export',
  SUPPORTING_DOCUMENT: 'Supporting document',
  CERTIFICATION: 'Certification',
};

export type DocumentLibrarySummary = {
  uploadedCount: number;
  generatedCount: number;
};

type StoredDocument = Resume & {
  revision_id: string;
  document_kind: string;
  version_created_at: string;
};

type Library = {
  uploaded: StoredDocument[];
  generated: (GeneratedDocument & { application_id: string; job_title: string; company: string })[];
};

export function DocumentLibrary({
  profileId,
  saved,
  baseResumes,
  busy,
  action,
  onBaseStored,
  onEditApplication,
  onSummaryChange,
}: {
  profileId: string;
  saved: boolean;
  baseResumes: Resume[];
  busy: boolean;
  action: (label: string, run: () => Promise<void>) => Promise<void>;
  onBaseStored: () => Promise<void>;
  onEditApplication?: (applicationId: string) => void;
  onSummaryChange?: (summary: DocumentLibrarySummary) => void;
}) {
  const { t } = useLocale();
  const copy = t.documentLibrary;
  const [library, setLibrary] = useState<Library>({ uploaded: [], generated: [] });
  const [kind, setKind] = useState('SUPPORTING_DOCUMENT');
  const [series, setSeries] = useState('');
  const [label, setLabel] = useState('');
  const [file, setFile] = useState<File | null>(null);
  const [error, setError] = useState('');
  const input = useRef<HTMLInputElement>(null);
  const sequence = useRef(0);
  const mounted = useRef(true);
  const headingId = useId();
  const fieldPrefix = useId();
  const onSummaryChangeRef = useRef(onSummaryChange);
  onSummaryChangeRef.current = onSummaryChange;

  const path = '/profiles/' + encodeURIComponent(profileId) + '/document-library';

  async function refresh() {
    const current = ++sequence.current;
    const result = await api<Library>(path);
    if (mounted.current && current === sequence.current) {
      setLibrary(result);
      setError('');
      onSummaryChangeRef.current?.({
        uploadedCount: result.uploaded.length,
        generatedCount: result.generated.length,
      });
    }
  }

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      ++sequence.current;
    };
  }, []);

  useEffect(() => {
    if (saved) {
      void refresh().catch(e => {
        if (mounted.current) setError(String(e));
      });
    } else {
      setLibrary({ uploaded: [], generated: [] });
      onSummaryChangeRef.current?.({ uploadedCount: 0, generatedCount: 0 });
    }
  }, [profileId, saved, baseResumes]);

  async function store() {
    if (!file) return;
    if (!file.size || file.size > 10 * 1024 * 1024) {
      throw new Error(copy.fileTooLargeError);
    }
    await api(path, {
      method: 'POST',
      body: file,
      headers: {
        'Content-Type': resumeMediaType(file.name),
        'X-Filename': encodeURIComponent(file.name),
        'X-Document-Kind': kind,
        ...(series ? { 'X-Document-Series': series } : { 'X-Document-Label': encodeURIComponent(label) }),
      },
    });
    if (!mounted.current) return;
    await refresh();
    if (!mounted.current) return;
    if (kind === 'BASE_RESUME') await onBaseStored();
    if (!mounted.current) return;
    setFile(null);
    setLabel('');
    if (input.current) input.current.value = '';
  }

  function uploadEditedVersion(document: StoredDocument) {
    setKind(document.document_kind);
    setSeries(document.series_id);
    setLabel(document.label);
    input.current?.click();
  }

  const groups = Array.from(new Map(library.uploaded.map(row => [row.series_id, row])).values());
  const generatedApplications = Array.from(
    new Map(library.generated.map(row => [row.application_id, row])).values(),
  );

  return (
    <section className="ledger-section documents-library" aria-label={copy.title} aria-labelledby={headingId}>
      <div className="ledger-section-heading">
        <div>
          <h2 id={headingId}>{copy.title}</h2>
          <p>{copy.description}</p>
        </div>
        {saved && (
          <div className="ledger-section-action">
            <Button
              type="button"
              variant="secondary"
              disabled={busy}
              onClick={() => void action('Refreshing document library', refresh)}
            >
              {copy.refreshLibrary}
            </Button>
          </div>
        )}
      </div>

      {!saved ? (
        <EmptyState
          title={t.common.saveProfileTitle}
          reason={copy.saveProfileReason}
        />
      ) : (
        <>
          <div className="documents-upload-bar">
            <div className={`documents-upload-fields${series ? ' is-existing-series' : ''}`}>
              <Field id={`${fieldPrefix}-kind`} label={copy.documentType}>
                <select
                  aria-label={copy.documentType}
                  data-upload-kind="true"
                  value={kind}
                  disabled={busy}
                  onChange={e => {
                    setKind(e.target.value);
                    setSeries('');
                  }}
                >
                  {Object.keys(documentKinds).map(key => (
                    <option key={key} value={key}>{copy.kinds[key as keyof typeof copy.kinds] ?? documentKinds[key]}</option>
                  ))}
                </select>
              </Field>
              <Field id={`${fieldPrefix}-collection`} label={copy.documentCollection}>
                <select
                  aria-label={copy.documentCollection}
                  value={series}
                  disabled={busy}
                  onChange={e => setSeries(e.target.value)}
                >
                  <option value="">{copy.newCollection}</option>
                  {groups
                    .filter(row => row.document_kind === kind)
                    .map(row => (
                      <option key={row.series_id} value={row.series_id}>{row.label}</option>
                    ))}
                </select>
              </Field>
              {!series && (
                <Field id={`${fieldPrefix}-label`} label={copy.documentLabel}>
                  <input
                    maxLength={200}
                    placeholder={copy.labelPlaceholder}
                    value={label}
                    disabled={busy}
                    onChange={e => setLabel(e.target.value)}
                  />
                </Field>
              )}
            </div>
            <div className="documents-upload-submit">
              <Field
                id={`${fieldPrefix}-file`}
                label={copy.chooseDocument}
              >
                <input
                  ref={input}
                  type="file"
                  accept=".pdf,.docx,.txt"
                  disabled={busy}
                  onChange={e => setFile(e.target.files?.[0] || null)}
                />
              </Field>
              <div className="documents-upload-actions">
                <Button
                  type="button"
                  variant="secondary"
                  disabled={busy || !file}
                  onClick={() => void action('Storing document', store)}
                >
                  {copy.storeDocument}
                </Button>
              </div>
            </div>
          </div>

          {error && (
            <div className="documents-error-slot">
              <ErrorState
                title={copy.errorTitle}
                problem={error}
                recovery={copy.errorRecovery}
              />
            </div>
          )}

          {groups.map(group => (
            <section
              key={group.series_id}
              className="documents-collection"
              aria-label={`${group.label} ${copy.collectionSuffix}`}
            >
              <div className="documents-collection-head">
                <h3>{group.label}</h3>
                <StatusChip variant="attribute">{copy.kinds[group.document_kind as keyof typeof copy.kinds] ?? documentKinds[group.document_kind]}</StatusChip>
              </div>
              <div className="documents-rows">
                {library.uploaded
                  .filter(row => row.series_id === group.series_id)
                  .sort((a, b) => b.version - a.version)
                  .map(row => (
                    <div className="document documents-row" key={row.revision_id}>
                      <div className="documents-row-main">
                        <div className="documents-row-copy">
                          <strong>{copy.versionLabel} {row.version} · {row.filename}</strong>
                          <p className="documents-row-meta">
                            {copy.storedUnreviewed} · {row.format.toUpperCase()} ·{' '}
                            <time dateTime={row.version_created_at}>
                              {new Date(row.version_created_at).toLocaleString()}
                            </time>
                          </p>
                        </div>
                        <div className="documents-row-actions">
                          <a
                            className="button-link"
                            href={path + '/' + encodeURIComponent(row.revision_id)}
                          >
                            {copy.downloadOriginalPrefix} {row.version}
                          </a>
                          {['BASE_RESUME', 'MASTER_RESUME', 'TAILORED_RESUME', 'COVER_LETTER'].includes(
                            row.document_kind,
                          ) && (
                            <Button
                              type="button"
                              variant="secondary"
                              disabled={busy}
                              aria-label={`${copy.uploadRevisedVersionOf} ${row.label} ${copy.versionWord} ${row.version}`}
                              onClick={() => uploadEditedVersion(row)}
                            >
                              {copy.uploadRevisedVersion}
                            </Button>
                          )}
                        </div>
                      </div>
                      <details className="documents-disclosure">
                        <summary>{copy.fileChecksum}</summary>
                        <code className="documents-hash">SHA-256: {row.sha256}</code>
                      </details>
                    </div>
                  ))}
              </div>
            </section>
          ))}

          {generatedApplications.length > 0 && (
            <div className="documents-generated-block">
              <div className="documents-subhead">
                <h3>{copy.generatedTitle}</h3>
                <p>{copy.generatedDescription}</p>
              </div>
              {generatedApplications.map(application => (
                <section key={application.application_id} className="documents-application-group">
                  <div className="documents-application-head">
                    <div>
                      <h4>{application.job_title} · {application.company}</h4>
                      <p>{copy.applicationNote}</p>
                    </div>
                    {onEditApplication && (
                      <Button
                        type="button"
                        variant="secondary"
                        aria-label={`${copy.openSavedApplicationFor} ${application.job_title} ${copy.openSavedApplicationAt} ${application.company}`}
                        onClick={() => onEditApplication(application.application_id)}
                      >
                        {copy.openSavedApplication}
                      </Button>
                    )}
                  </div>
                  <DocumentHistory
                    documents={library.generated.filter(
                      row => row.application_id === application.application_id,
                    )}
                  />
                </section>
              ))}
            </div>
          )}

          {!library.uploaded.length && !library.generated.length && (
            <EmptyState
              title={copy.noDocumentsTitle}
              reason={copy.noDocumentsReason}
            />
          )}
        </>
      )}
    </section>
  );
}
