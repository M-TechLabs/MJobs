import React from 'react';
import { EmptyState, StatusChip } from './ui/components';

export type ArchivableDocument = {
  id: string;
  profileId: string;
  applicationId?: string | null;
  revisionId?: string | null;
  label: string;
  kind: 'resume' | 'cover letter' | string;
  archivedAt: string | null;
};

function archivedDate(value: string) {
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString();
}

export function DocumentArchive({
  documents,
  busy = false,
  onArchive,
  onRestore,
  filterControl,
  emptyReason,
}: {
  documents: ArchivableDocument[];
  busy?: boolean;
  onArchive: (document: ArchivableDocument) => void;
  onRestore: (document: ArchivableDocument) => void;
  filterControl?: React.ReactNode;
  emptyReason?: string;
}) {
  return (
    <section className="ledger-section document-archive" aria-label="Document archive">
      <div className="ledger-section-heading">
        <div>
          <h2>Document archive</h2>
          <p>
            Archive keeps a document revision in your history while removing it from active
            documents. Review the document and its scope before choosing an action.
          </p>
        </div>
        {filterControl && <div className="ledger-section-action">{filterControl}</div>}
      </div>
      {!documents.length ? (
        <EmptyState
          title="No revisions shown"
          reason={emptyReason || 'No resumes or cover letters are available to archive.'}
        />
      ) : (
        <ul className="documents-archive-list" aria-label="Resumes and cover letters">
          {documents.map(document => {
            const scope = [
              document.applicationId && `application ${document.applicationId}`,
              document.revisionId && `revision ${document.revisionId}`,
            ]
              .filter(Boolean)
              .join(' · ');
            const archived = document.archivedAt !== null;
            const actionName = `${archived ? 'Restore' : 'Archive'} ${document.kind} ${document.label}`;
            return (
              <li
                key={`${document.profileId}:${document.applicationId || ''}:${document.revisionId || document.id}`}
              >
                <article
                  className="documents-archive-row"
                  aria-label={`${document.kind}: ${document.label}`}
                >
                  <div className="documents-archive-copy">
                    <h3>{document.label}</h3>
                    <p className="documents-archive-meta">
                      {document.kind}
                      {scope ? ` · ${scope}` : ''}
                    </p>
                  </div>
                  <div className="documents-archive-state">
                    <StatusChip
                      variant={archived ? 'stale' : 'current'}
                      icon={archived ? 'clock' : 'check'}
                    >
                      <strong>{archived ? 'Archived' : 'Active'}</strong>
                    </StatusChip>
                    <p className="documents-archive-detail">
                      {archived
                        ? `archived ${archivedDate(document.archivedAt!)}`
                        : 'available in active documents'}
                    </p>
                  </div>
                  <div className="documents-archive-action">
                    <button
                      type="button"
                      className="ui-button ui-button-secondary ui-button-small"
                      disabled={busy}
                      aria-label={actionName + ` for profile ${document.profileId}`}
                      onClick={() => (archived ? onRestore(document) : onArchive(document))}
                    >
                      {archived ? 'Restore after review' : 'Archive after review'}
                    </button>
                  </div>
                </article>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
