import React, { useMemo, useRef, useState } from 'react';
import { DocumentArchive, type ArchivableDocument } from './document-archive';
import { DocumentLibrary, type DocumentLibrarySummary } from './document-library';
import { AtsResumeCompatibility } from './ats-resume-compatibility';
import { LinkedInProfileImport } from './linkedin-profile-import';
import type { Resume } from './resume-library';
import {
  Button,
  EmptyState,
  ErrorState,
  LedgerSection,
  PageHeader,
  SkeletonRows,
} from './ui/components';

export type DocumentArchiveFilter = 'all' | 'active' | 'archived';

export type DocumentsScreenProps = {
  profileId: string;
  profileSaved: boolean;
  resumes: Resume[];
  busy: boolean;
  action: (label: string, run: () => Promise<void>) => Promise<void>;
  onBaseStored: () => Promise<void>;
  onEditApplication: (applicationId: string) => void;
  archiveDocuments: ArchivableDocument[];
  archiveLoading: boolean;
  archiveBusy: boolean;
  archiveError: string;
  onRefreshArchive: () => void;
  onArchiveDocument: (document: ArchivableDocument) => void;
  onRestoreDocument: (document: ArchivableDocument) => void;
  onOpenProfile?: () => void;
};

export function DocumentsScreen({
  profileId,
  profileSaved,
  resumes,
  busy,
  action,
  onBaseStored,
  onEditApplication,
  archiveDocuments,
  archiveLoading,
  archiveBusy,
  archiveError,
  onRefreshArchive,
  onArchiveDocument,
  onRestoreDocument,
  onOpenProfile,
}: DocumentsScreenProps) {
  const [librarySummary, setLibrarySummary] = useState<DocumentLibrarySummary | null>(null);
  const [archiveFilter, setArchiveFilter] = useState<DocumentArchiveFilter>('all');
  const uploadAnchorRef = useRef<HTMLElement>(null);

  const counts = useMemo(() => {
    const active = archiveDocuments.filter(doc => doc.archivedAt === null).length;
    const archived = archiveDocuments.length - active;
    return { total: archiveDocuments.length, active, archived };
  }, [archiveDocuments]);

  const filteredArchive = useMemo(() => {
    if (archiveFilter === 'active') return archiveDocuments.filter(doc => doc.archivedAt === null);
    if (archiveFilter === 'archived') return archiveDocuments.filter(doc => doc.archivedAt !== null);
    return archiveDocuments;
  }, [archiveDocuments, archiveFilter]);

  function focusUploadForm() {
    const section = uploadAnchorRef.current;
    if (!section) return;
    const target = section.querySelector<HTMLElement>(
      'select[aria-label="Document type"], input[type="file"]',
    );
    if (typeof section.scrollIntoView === 'function') {
      section.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    }
    target?.focus();
  }

  return (
    <section id="documents" className="documents-screen" aria-label="Documents screen">
      <PageHeader
        headingLevel={2}
        title="Resumes and cover letters"
        description="Review saved versions, download or compare them, upload edited files as new revisions, and archive documents you no longer want active."
        action={
          profileId && profileSaved ? (
            <Button variant="primary" onClick={focusUploadForm}>
              Upload document
            </Button>
          ) : undefined
        }
      />

      {!profileId ? (
        <EmptyState
          title="No profile selected"
          reason="Select or create a profile to view its documents."
          action={
            onOpenProfile ? (
              <Button variant="secondary" onClick={onOpenProfile}>
                Open profile
              </Button>
            ) : undefined
          }
        />
      ) : (
        <>
          <dl className="documents-scope-strip" aria-label="Document inventory summary">
            <div>
              <dt>Uploaded files</dt>
              <dd className="num">{librarySummary ? librarySummary.uploadedCount : '—'}</dd>
            </div>
            <div>
              <dt>Generated revisions</dt>
              <dd className="num">{librarySummary ? librarySummary.generatedCount : '—'}</dd>
            </div>
            <div>
              <dt>Active in archive</dt>
              <dd className="num">{archiveLoading && !archiveDocuments.length ? '—' : counts.active}</dd>
            </div>
            <div>
              <dt>Archived</dt>
              <dd className="num">{archiveLoading && !archiveDocuments.length ? '—' : counts.archived}</dd>
            </div>
            <div>
              <dt>Storage policy</dt>
              <dd>Local only · unverified until reviewed</dd>
            </div>
          </dl>

          <div ref={uploadAnchorRef as React.RefObject<HTMLDivElement>}>
            <DocumentLibrary
              key={`documents-${profileId}`}
              profileId={profileId}
              saved={profileSaved}
              baseResumes={resumes}
              busy={busy}
              action={action}
              onBaseStored={onBaseStored}
              onEditApplication={onEditApplication}
              onSummaryChange={setLibrarySummary}
            />
          </div>

          {archiveLoading && archiveDocuments.length === 0 && (
            <LedgerSection
              title="Document archive"
              description="Loading active and archived document revisions…"
            >
              <SkeletonRows count={3} />
            </LedgerSection>
          )}

          {archiveError && (
            <div className="documents-error-slot">
              <ErrorState
                title="Could not load the document archive"
                problem={archiveError}
                recovery="Refresh the document archive to confirm the latest saved revision states."
                action={
                  <Button
                    variant="secondary"
                    disabled={archiveLoading || archiveBusy}
                    onClick={onRefreshArchive}
                  >
                    Refresh document archive
                  </Button>
                }
              />
            </div>
          )}

          {(archiveDocuments.length > 0 || (!archiveLoading && !archiveError)) && (
            <DocumentArchive
              documents={filteredArchive}
              busy={busy || archiveBusy}
              onArchive={onArchiveDocument}
              onRestore={onRestoreDocument}
              emptyReason={
                archiveDocuments.length > 0
                  ? archiveFilter === 'archived'
                    ? 'No archived document revisions yet.'
                    : 'No active document revisions match this filter.'
                  : undefined
              }
              filterControl={
                archiveDocuments.length > 0 ? (
                  <div
                    className="documents-filter-group"
                    role="group"
                    aria-label="Filter archive revisions"
                  >
                    {(
                      [
                        ['all', `All (${counts.total})`],
                        ['active', `Active (${counts.active})`],
                        ['archived', `Archived (${counts.archived})`],
                      ] as const
                    ).map(([value, label]) => (
                      <button
                        key={value}
                        type="button"
                        className={`documents-filter-btn${archiveFilter === value ? ' is-active' : ''}`}
                        aria-pressed={archiveFilter === value}
                        onClick={() => setArchiveFilter(value)}
                      >
                        {label}
                      </button>
                    ))}
                  </div>
                ) : undefined
              }
            />
          )}

          <div className="documents-secondary-tools">
            <AtsResumeCompatibility
              key={`ats-compat:${profileId}`}
              profileId={profileId}
              resumes={resumes}
              disabled={busy}
            />
            <LinkedInProfileImport
              key={`linkedin-import-${profileId}`}
              profileId={profileId}
              saved={profileSaved}
              busy={busy}
            />
          </div>
        </>
      )}
    </section>
  );
}
