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
      throw new Error('Document must be nonempty and no larger than 10 MiB.');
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
    <section className="ledger-section documents-library" aria-label="Document library" aria-labelledby={headingId}>
      <div className="ledger-section-heading">
        <div>
          <h2 id={headingId}>Document library</h2>
          <p>
            Keep original files and their versions together. Earlier versions remain unchanged.
            Uploading never verifies career facts or approves a document for submission.
          </p>
        </div>
        {saved && (
          <div className="ledger-section-action">
            <Button
              type="button"
              variant="secondary"
              disabled={busy}
              onClick={() => void action('Refreshing document library', refresh)}
            >
              Refresh library
            </Button>
          </div>
        )}
      </div>

      {!saved ? (
        <EmptyState
          title="Save your profile first"
          reason="Save your profile before adding documents."
        />
      ) : (
        <>
          <div className="documents-upload-bar">
            <div className={`documents-upload-fields${series ? ' is-existing-series' : ''}`}>
              <Field id={`${fieldPrefix}-kind`} label="Document type">
                <select
                  aria-label="Document type"
                  value={kind}
                  disabled={busy}
                  onChange={e => {
                    setKind(e.target.value);
                    setSeries('');
                  }}
                >
                  {Object.entries(documentKinds).map(([key, name]) => (
                    <option key={key} value={key}>{name}</option>
                  ))}
                </select>
              </Field>
              <Field id={`${fieldPrefix}-collection`} label="Document collection">
                <select
                  aria-label="Document collection"
                  value={series}
                  disabled={busy}
                  onChange={e => setSeries(e.target.value)}
                >
                  <option value="">New collection</option>
                  {groups
                    .filter(row => row.document_kind === kind)
                    .map(row => (
                      <option key={row.series_id} value={row.series_id}>{row.label}</option>
                    ))}
                </select>
              </Field>
              {!series && (
                <Field id={`${fieldPrefix}-label`} label="Document label">
                  <input
                    maxLength={200}
                    placeholder="e.g., Platform resume"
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
                label="Choose a document (PDF, DOCX or TXT; up to 10 MiB)"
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
                  Store document
                </Button>
              </div>
            </div>
          </div>

          {error && (
            <div className="documents-error-slot">
              <ErrorState
                title="Document library error"
                problem={error}
                recovery="Check that the file is nonempty, under 10 MiB, and PDF, DOCX, or TXT, then try again."
              />
            </div>
          )}

          {groups.map(group => (
            <section
              key={group.series_id}
              className="documents-collection"
              aria-label={group.label + ' collection'}
            >
              <div className="documents-collection-head">
                <h3>{group.label}</h3>
                <StatusChip variant="attribute">{documentKinds[group.document_kind]}</StatusChip>
              </div>
              <div className="documents-rows">
                {library.uploaded
                  .filter(row => row.series_id === group.series_id)
                  .sort((a, b) => b.version - a.version)
                  .map(row => (
                    <div className="document documents-row" key={row.revision_id}>
                      <div className="documents-row-main">
                        <div className="documents-row-copy">
                          <strong>Version {row.version} · {row.filename}</strong>
                          <p className="documents-row-meta">
                            Stored unreviewed · {row.format.toUpperCase()} ·{' '}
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
                            Download original version {row.version}
                          </a>
                          {['BASE_RESUME', 'MASTER_RESUME', 'TAILORED_RESUME', 'COVER_LETTER'].includes(
                            row.document_kind,
                          ) && (
                            <Button
                              type="button"
                              variant="secondary"
                              disabled={busy}
                              aria-label={`Upload revised version of ${row.label} version ${row.version}`}
                              onClick={() => uploadEditedVersion(row)}
                            >
                              Upload revised version
                            </Button>
                          )}
                        </div>
                      </div>
                      <details className="documents-disclosure">
                        <summary>File checksum</summary>
                        <code className="documents-hash">SHA-256: {row.sha256}</code>
                      </details>
                    </div>
                  ))}
              </div>
            </section>
          ))}

          <div className="documents-generated-block">
            <div className="documents-subhead">
              <h3>Generated application documents</h3>
              <p>
                These retain their application revision and original profile snapshot. Generic
                generated resumes are not labeled as tailored.
              </p>
            </div>
            {generatedApplications.map(application => (
              <section key={application.application_id} className="documents-application-group">
                <div className="documents-application-head">
                  <div>
                    <h4>{application.job_title} · {application.company}</h4>
                    <p>
                      Open the saved application to review its documents and, if needed, explicitly
                      prepare a new immutable revision. Earlier generated versions remain unchanged.
                    </p>
                  </div>
                  {onEditApplication && (
                    <Button
                      type="button"
                      variant="secondary"
                      aria-label={`Open saved application for ${application.job_title} at ${application.company}`}
                      onClick={() => onEditApplication(application.application_id)}
                    >
                      Open saved application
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

          {!library.uploaded.length && !library.generated.length && (
            <EmptyState
              title="No documents yet"
              reason="No documents stored for this profile."
            />
          )}
        </>
      )}
    </section>
  );
}
