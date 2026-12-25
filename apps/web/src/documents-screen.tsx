import React, { useEffect, useMemo, useRef, useState } from 'react';
import { DocumentArchive, type ArchivableDocument } from './document-archive';
import { DocumentLibrary, type DocumentLibrarySummary } from './document-library';
import { AtsResumeCompatibility } from './ats-resume-compatibility';
import { LinkedInProfileImport } from './linkedin-profile-import';
import type { Resume } from './resume-library';
import { LOCALE_STORAGE_KEY, message, supportedLocale, type SupportedLocale } from './i18n/catalog';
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

function initialLocale(): SupportedLocale {
  try {
    const stored = window.localStorage.getItem(LOCALE_STORAGE_KEY);
    if (stored) return supportedLocale(stored);
  } catch { /* Fall through to the browser language when storage is unavailable. */ }
  try {
    return supportedLocale(window.navigator.language);
  } catch {
    return 'en';
  }
}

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
  const [locale, setLocale] = useState<SupportedLocale>(initialLocale);
  const [librarySummary, setLibrarySummary] = useState<DocumentLibrarySummary | null>(null);
  const [archiveFilter, setArchiveFilter] = useState<DocumentArchiveFilter>('all');
  const uploadAnchorRef = useRef<HTMLElement>(null);
  useEffect(() => {
    const root = document.documentElement;
    const previous = root.getAttribute('lang');
    root.lang = locale;
    try { window.localStorage.setItem(LOCALE_STORAGE_KEY, locale); }
    catch { /* Keep the selected locale for this view when storage is unavailable. */ }
    return () => {
      if (previous === null) root.removeAttribute('lang');
      else root.setAttribute('lang', previous);
    };
  }, [locale]);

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
    <section id="documents" className="documents-screen" aria-label={message(locale, 'documentsScreen')}>
      <PageHeader
        headingLevel={2}
        title={message(locale, 'title')}
        description={message(locale, 'description')}
        action={
          <div className="documents-header-actions">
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
            {profileId && profileSaved ? (
              <Button variant="primary" onClick={focusUploadForm}>{message(locale, 'upload')}</Button>
            ) : undefined}
          </div>
        }
      />

      {!profileId ? (
        <EmptyState
          title={message(locale, 'noProfileTitle')}
          reason={message(locale, 'noProfileReason')}
          action={
            onOpenProfile ? (
              <Button variant="secondary" onClick={onOpenProfile}>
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
