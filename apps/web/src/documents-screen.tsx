import React, { useMemo, useRef, useState } from 'react';
import { DocumentArchive, type ArchivableDocument } from './document-archive';
import { DocumentLibrary, type DocumentLibrarySummary } from './document-library';
import { AtsResumeCompatibility } from './ats-resume-compatibility';
import { LinkedInProfileImport } from './linkedin-profile-import';
import type { Resume } from './resume-library';
import { Icon } from './icons';
import { message, supportedLocale } from './i18n/catalog';
import { LocaleProvider, useLocale } from './i18n/locale-context';
import './documents-screen.css';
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

function stickyTopInset(): number {
  if (typeof window === 'undefined' || typeof document === 'undefined') return 0;
  const viewportHeight = window.innerHeight || 0;
  let inset = 0;
  for (const element of Array.from(document.body.querySelectorAll<HTMLElement>('*'))) {
    if (element.closest('#documents')) continue;
    const style = window.getComputedStyle(element);
    if (style.position !== 'sticky' && style.position !== 'fixed') continue;
    if (style.display === 'none' || style.visibility === 'hidden') continue;
    const rect = element.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) continue;
    if (rect.top <= 4 && rect.bottom > 0 && rect.bottom < viewportHeight / 2) {
      inset = Math.max(inset, rect.bottom);
    }
  }
  return inset;
}

export function DocumentsScreen(props: DocumentsScreenProps) {
  const { hasProvider } = useLocale();
  if (hasProvider) {
    return <DocumentsScreenContent {...props} />;
  }
  return (
    <LocaleProvider>
      <DocumentsScreenContent {...props} />
    </LocaleProvider>
  );
}

function DocumentsScreenContent({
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
  const { locale, setLocale, t } = useLocale();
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
      'select[data-upload-kind="true"], select[aria-label="Document type"], input[type="file"]',
    );
    const prefersReducedMotion = typeof window !== 'undefined'
      && typeof window.matchMedia === 'function'
      && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    // scrollIntoView adds the root's scroll padding to the anchor margin.
    // Reserve only the sticky clearance the shell hasn't already provided.
    const stickyInset = stickyTopInset();
    if (stickyInset > 0) {
      const rootPadding = parseFloat(getComputedStyle(document.documentElement).scrollPaddingTop) || 0;
      const scrollMargin = Math.max(0, Math.ceil(stickyInset + 12 - rootPadding));
      section.style.scrollMarginTop = `${scrollMargin}px`;
    } else {
      section.style.removeProperty('scroll-margin-top');
    }
    if (typeof section.scrollIntoView === 'function') {
      section.scrollIntoView({ behavior: prefersReducedMotion ? 'auto' : 'smooth', block: 'start' });
    }
    target?.focus({ preventScroll: true });
  }

  return (
    <section id="documents" className="documents-screen" aria-label={message(locale, 'documentsScreen')}>
      <PageHeader
        headingLevel={2}
        title={message(locale, 'title')}
        description={message(locale, 'description')}
        action={
          <div className="documents-header-actions">
            {profileId && profileSaved ? (
              <Button
                variant="primary"
                aria-controls="documents-upload"
                onClick={focusUploadForm}
              >
                {message(locale, 'upload')}
              </Button>
            ) : profileId && !profileSaved && onOpenProfile ? (
              <Button variant="primary" onClick={onOpenProfile}>
                {message(locale, 'openProfile')}
              </Button>
            ) : undefined}
            <label className="documents-language-control">
              {message(locale, 'language')}
              <select
                aria-label={message(locale, 'language')}
                value={locale}
                onChange={event => setLocale(supportedLocale(event.target.value))}
              >
                <option value="en">{message(locale, 'english')}</option>
                <option value="es">{message(locale, 'spanish')}</option>
              </select>
            </label>
          </div>
        }
      />

      {!profileId ? (
        <EmptyState
          title={message(locale, 'noProfileTitle')}
          reason={message(locale, 'noProfileReason')}
          action={
            onOpenProfile ? (
              <Button variant="primary" onClick={onOpenProfile}>
                {message(locale, 'openProfile')}
              </Button>
            ) : undefined
          }
        />
      ) : (
        <>
          <dl className="documents-scope-strip" aria-label={message(locale, 'inventorySummary')}>
            <div>
              <dt>{message(locale, 'uploadedFiles')}</dt>
              <dd className="num">{librarySummary ? librarySummary.uploadedCount : '—'}</dd>
            </div>
            <div>
              <dt>{message(locale, 'generatedRevisions')}</dt>
              <dd className="num">{librarySummary ? librarySummary.generatedCount : '—'}</dd>
            </div>
            <div>
              <dt>{message(locale, 'activeInArchive')}</dt>
              <dd className="num">{archiveLoading && !archiveDocuments.length ? '—' : counts.active}</dd>
            </div>
            <div>
              <dt>{message(locale, 'archived')}</dt>
              <dd className="num">{archiveLoading && !archiveDocuments.length ? '—' : counts.archived}</dd>
            </div>
            <div>
              <dt>{message(locale, 'storagePolicy')}</dt>
              <dd>{message(locale, 'storageValue')}</dd>
            </div>
          </dl>

          <div id="documents-upload" ref={uploadAnchorRef as React.RefObject<HTMLDivElement>}>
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
              title={message(locale, 'archive')}
              description={message(locale, 'loadingArchive')}
            >
              <SkeletonRows count={3} />
            </LedgerSection>
          )}

          {archiveError && (
            <div className="documents-error-slot">
              <ErrorState
                title={message(locale, 'archiveErrorTitle')}
                problem={archiveError}
                recovery={message(locale, 'archiveErrorRecovery')}
                action={
                  <Button
                    variant="secondary"
                    disabled={archiveLoading || archiveBusy}
                    onClick={onRefreshArchive}
                  >
                    {message(locale, 'refreshArchive')}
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
                    ? message(locale, 'noArchivedRevisions')
                    : message(locale, 'noActiveRevisions')
                  : undefined
              }
              filterControl={
                archiveDocuments.length > 0 ? (
                  <div
                    className="documents-filter-group"
                    role="group"
                    aria-label={message(locale, 'filterArchive')}
                  >
                    {(
                      [
                        ['all', `${message(locale, 'all')} (${counts.total})`],
                        ['active', `${message(locale, 'active')} (${counts.active})`],
                        ['archived', `${message(locale, 'archived')} (${counts.archived})`],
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
            <details className="documents-tools-disclosure">
              <summary>
                <Icon name="chevron" size={15} />
                <span>{t.atsCompatibility.title}</span>
              </summary>
              <div className="documents-tools-body">
                <AtsResumeCompatibility
                  key={`ats-compat:${profileId}`}
                  profileId={profileId}
                  resumes={resumes}
                  disabled={busy}
                  heading={false}
                />
              </div>
            </details>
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
