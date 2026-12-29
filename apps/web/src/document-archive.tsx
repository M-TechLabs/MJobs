import React from 'react';
import { EmptyState, StatusChip } from './ui/components';
import { useLocale } from './i18n/locale-context';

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
  const { t } = useLocale();
  const copy = t.documentArchive;
  return (
    <section className="ledger-section document-archive" aria-label={copy.title}>
      <div className="ledger-section-heading">
        <div>
          <h2>{copy.title}</h2>
          <p>{copy.description}</p>
        </div>
        {filterControl && <div className="ledger-section-action">{filterControl}</div>}
      </div>
      {!documents.length ? (
        <EmptyState
          title={copy.emptyTitle}
          reason={emptyReason || copy.emptyReason}
        />
      ) : (
        <ul className="documents-archive-list" aria-label={copy.listAria}>
          {documents.map(document => {
            const scope = [
              document.applicationId && `${copy.application} ${document.applicationId}`,
              document.revisionId && `${copy.revision} ${document.revisionId}`,
            ]
              .filter(Boolean)
              .join(' · ');
            const archived = document.archivedAt !== null;
            const actionName = `${archived ? copy.restoreVerb : copy.archiveVerb} ${document.kind} ${document.label}`;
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
                      <strong>{archived ? copy.archived : copy.active}</strong>
                    </StatusChip>
                    <p className="documents-archive-detail">
                      {archived
                        ? `${copy.archivedPrefix} ${archivedDate(document.archivedAt!)}`
                        : copy.availableActive}
                    </p>
                  </div>
                  <div className="documents-archive-action">
                    <button
                      type="button"
                      className="ui-button ui-button-secondary ui-button-small"
                      disabled={busy}
                      aria-label={actionName + ` ${copy.forProfile} ${document.profileId}`}
                      onClick={() => (archived ? onRestore(document) : onArchive(document))}
                    >
                      {archived ? copy.restoreAction : copy.archiveAction}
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
