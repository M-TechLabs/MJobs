import React, { useEffect, useState } from 'react';
import {
  isValidSavedSearchScheduleWindow,
  SavedSearchSchedule,
  type SavedSearchScheduleValue,
  type SavedSearchSchedulerPayload,
} from './saved-search-schedule';
import { displayTechnologySkillPreferences } from './technology-skill-seed';
import {
  Button,
  EmptyState,
  ErrorState,
  Field,
  LedgerSection,
  RecordCell,
  RecordHeader,
  RecordRow,
  RecordTable,
  SkeletonRows,
  StatusChip,
} from './ui/components';

export type SavedSearchCriteriaView = {
  include_titles: string[];
  remote: string;
  employment_types: string[];
  optional_skills?: string[];
  remote_residence_state?: string | null;
  states?: string[];
  cities?: string[];
  work_arrangements?: string[];
  scheduler?: SavedSearchSchedulerPayload;
  job_filters?: Record<string, unknown>;
};

export type SavedSearchItem = {
  id: string;
  profile_id: string;
  name: string;
  enabled: boolean;
  scheduler?: SavedSearchSchedulerPayload;
  criteria: SavedSearchCriteriaView;
  source_ids: string[];
  created_at: string;
  updated_at: string;
};

export type SavedSearchSourceItem = {
  id: string;
  name: string;
  enabled: boolean;
  backoff_until?: string | null;
};

export type UnresolvedCollectionNotice = {
  key: string;
  searchName: string;
  sourceName: string;
  onReconcile: () => void;
};

function formatDate(value?: string | null): string {
  if (!value) return 'Not recorded';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toISOString().slice(0, 10);
}

function formatRemoteLabel(remote: string): string {
  const value = (remote || 'ANY').toUpperCase();
  if (value === 'REQUIRED') return 'Remote required';
  if (value === 'EXCLUDED') return 'Exclude remote';
  return 'Any remote';
}

function formatEmploymentLabel(types: string[]): string {
  if (!types.length) return 'Any employment type';
  return types
    .map(type => type.toLowerCase().replace(/_/g, ' '))
    .map(label => label.charAt(0).toUpperCase() + label.slice(1))
    .join(', ');
}

function formatIntervalSummary(scheduler?: SavedSearchSchedulerPayload): string {
  if (!scheduler?.enabled) return 'Schedule off';
  const seconds = scheduler.interval_seconds;
  if (!Number.isSafeInteger(seconds) || seconds <= 0) return 'Scheduled';
  if (seconds % 86400 === 0) {
    const days = seconds / 86400;
    return `Every ${days} day${days === 1 ? '' : 's'}`;
  }
  if (seconds % 3600 === 0) {
    const hours = seconds / 3600;
    return `Every ${hours} hour${hours === 1 ? '' : 's'}`;
  }
  if (seconds % 60 === 0) {
    const minutes = seconds / 60;
    return `Every ${minutes} min`;
  }
  return `Every ${seconds} s`;
}

function formatCriteriaSummary(search: SavedSearchItem): string {
  const includeTitles = Array.isArray(search.criteria?.include_titles)
    ? search.criteria.include_titles
    : [];
  const employmentTypes = Array.isArray(search.criteria?.employment_types)
    ? search.criteria.employment_types
    : [];
  const titles = includeTitles.length
    ? includeTitles.join(', ')
    : 'Any title';
  return `${titles} — ${formatRemoteLabel(search.criteria?.remote)}, ${formatEmploymentLabel(employmentTypes)}`;
}

function formatLocationMeta(search: SavedSearchItem): string | null {
  const parts: string[] = [];
  if (search.criteria.remote_residence_state) {
    parts.push(`Remote eligibility: ${search.criteria.remote_residence_state}`);
  }
  if (search.criteria.states?.length) {
    parts.push(`States: ${search.criteria.states.join(', ')}`);
  }
  if (search.criteria.cities?.length) {
    parts.push(`Cities: ${search.criteria.cities.join(', ')}`);
  }
  if (search.criteria.work_arrangements?.length) {
    parts.push(
      `Arrangement: ${search.criteria.work_arrangements
        .map(item => (item === 'REMOTE' ? 'Remote' : item === 'HYBRID' ? 'Hybrid' : 'On-site'))
        .join(', ')}`,
    );
  }
  return parts.length ? parts.join(' · ') : null;
}

function isViewOnly(search: SavedSearchItem): boolean {
  return !!search.criteria.job_filters;
}

function isCompactViewport(): boolean {
  return typeof window !== 'undefined' && window.innerWidth <= 780;
}

export type SavedSearchQuickLedgerProps = {
  profileId: string;
  searchProfiles: SavedSearchItem[];
  selectedSearchProfileId: string;
  loading?: boolean;
  storageUnavailable?: boolean;
  savedJobSearchName: string;
  busy?: boolean;
  onNameChange: (value: string) => void;
  onSaveCurrentFilters: () => void;
  onSelectSearch: (searchId: string) => void;
  onToggleEnabled: (search: SavedSearchItem) => void;
  onEditSearch: (search: SavedSearchItem) => void;
  onDeleteSearch: (search: SavedSearchItem) => void;
  onManageInSources: () => void;
};

export function SavedSearchQuickLedger({
  profileId,
  searchProfiles,
  selectedSearchProfileId,
  loading = false,
  storageUnavailable = false,
  savedJobSearchName,
  busy = false,
  onNameChange,
  onSaveCurrentFilters,
  onSelectSearch,
  onToggleEnabled,
  onEditSearch,
  onDeleteSearch,
  onManageInSources,
}: SavedSearchQuickLedgerProps) {
  if (!profileId) return null;
  const scoped = searchProfiles.filter(search => search.profile_id === profileId);

  return (
    <div id="saved-searches" className="saved-searches-ledger">
      <LedgerSection
        title="Saved searches"
        description="Save your current Jobs filters as a reusable search, or switch between saved searches for this profile."
        action={
          <>
            <StatusChip variant="attribute">{scoped.length} saved</StatusChip>
            <Button
              type="button"
              variant="quiet"
              size="small"
              className="saved-search-action saved-search-action-manage"
              onClick={onManageInSources}
            >
              Manage schedules
            </Button>
          </>
        }
      >
        {storageUnavailable && (
          <ErrorState
            title="Collection history storage unavailable"
            problem="Local browser storage for pending collections could not be accessed."
            recovery="Saved searches remain viewable below. Resolve browser storage restrictions before starting a new collection."
          />
        )}

        <form
          className="saved-search-quick-form"
          onSubmit={event => {
            event.preventDefault();
            if (!busy && savedJobSearchName.trim()) onSaveCurrentFilters();
          }}
        >
          <Field
            id="saved-search-quick-name"
            label="Saved search name"
            hint="Saves the current Jobs filters for this profile (view only, schedule off)."
          >
            <input
              aria-label="Saved search name"
              maxLength={200}
              value={savedJobSearchName}
              disabled={busy}
              onChange={event => onNameChange(event.target.value)}
              placeholder="Remote Python roles"
            />
          </Field>
          <Button
            type="submit"
            variant="primary"
            disabled={busy || !savedJobSearchName.trim()}
          >
            Save current filters
          </Button>
        </form>

        {loading ? (
          <SkeletonRows count={2} />
        ) : scoped.length === 0 ? (
          <EmptyState
            title="No saved searches yet"
            reason="Enter a name above to save your current filters, or create a scheduled search profile in Sources."
            action={
              <Button type="button" variant="secondary" onClick={onManageInSources}>
                Open scheduled search profiles
              </Button>
            }
          />
        ) : (
          <div className="saved-searches-table-wrap">
            <RecordTable label="Saved searches for this profile">
              <RecordHeader columns={['Search and criteria', 'Status', 'Scope', 'Actions']} />
              {scoped.map(search => {
                const viewOnly = isViewOnly(search);
                const selected = search.id === selectedSearchProfileId;
                const locationMeta = formatLocationMeta(search);
                const optionalSkills = displayTechnologySkillPreferences(search.criteria.optional_skills);
                const scheduler = search.scheduler || search.criteria.scheduler;
                return (
                  <RecordRow key={search.id} selected={selected}>
                    <RecordCell className="saved-search-cell-primary">
                      <button
                        type="button"
                        className="saved-search-name-button"
                        onClick={() => onSelectSearch(search.id)}
                      >
                        <span className="saved-search-primary-block">
                          <strong>{search.name}</strong>
                          <span className="saved-search-criteria">{formatCriteriaSummary(search)}</span>
                          {locationMeta && <span className="saved-search-meta">{locationMeta}</span>}
                          {optionalSkills.length > 0 && (
                            <span className="saved-search-meta">
                              Optional skills: {optionalSkills.join(', ')}
                            </span>
                          )}
                        </span>
                      </button>
                    </RecordCell>
                    <RecordCell className="saved-search-cell-status">
                      <div className="saved-search-status-stack">
                        {viewOnly ? (
                          <StatusChip variant="attribute">View only</StatusChip>
                        ) : search.enabled ? (
                          <StatusChip variant="current" icon="check">Search enabled</StatusChip>
                        ) : (
                          <StatusChip variant="stale" icon="clock">Search paused</StatusChip>
                        )}
                        {!viewOnly && (
                          <span className="saved-search-meta">{formatIntervalSummary(scheduler)}</span>
                        )}
                      </div>
                    </RecordCell>
                    <RecordCell className="saved-search-cell-scope">
                      <div className="saved-search-scope-block">
                        <span>
                          {viewOnly
                            ? 'Workspace snapshot'
                            : search.source_ids.length
                              ? `${search.source_ids.length} selected source(s)`
                              : 'All enabled sources'}
                        </span>
                        <time className="saved-search-meta num" dateTime={search.updated_at}>
                          Updated {formatDate(search.updated_at)}
                        </time>
                      </div>
                    </RecordCell>
                    <RecordCell className="saved-search-cell-actions">
                      <div className="saved-search-row-actions">
                        <Button
                          type="button"
                          variant={selected ? 'quiet' : 'secondary'}
                          size="small"
                          className="saved-search-action saved-search-action-apply"
                          disabled={busy}
                          onClick={() => onSelectSearch(selected ? '' : search.id)}
                        >
                          {selected ? 'Clear' : 'Apply'}
                        </Button>
                        {!viewOnly && (
                          <Button
                            type="button"
                            variant="quiet"
                            size="small"
                            className="saved-search-action saved-search-action-toggle"
                            disabled={busy}
                            onClick={() => onToggleEnabled(search)}
                          >
                            {search.enabled ? 'Pause' : 'Resume'}
                          </Button>
                        )}
                        <Button
                          type="button"
                          variant="quiet"
                          size="small"
                          className="saved-search-action saved-search-action-edit"
                          disabled={busy}
                          onClick={() => onEditSearch(search)}
                        >
                          Edit
                        </Button>
                        <Button
                          type="button"
                          variant="danger"
                          size="small"
                          className="saved-search-action saved-search-action-delete"
                          aria-label={`Delete saved search ${search.name}`}
                          disabled={busy}
                          onClick={() => onDeleteSearch(search)}
                        >
                          Delete
                        </Button>
                      </div>
                    </RecordCell>
                  </RecordRow>
                );
              })}
            </RecordTable>
          </div>
        )}

        <p className="saved-search-safety-note">
          Manual review only. Saved searches discover postings locally and never submit applications.
        </p>
      </LedgerSection>
    </div>
  );
}

export type SavedSearchCollectionRowState = {
  collectionSources: SavedSearchSourceItem[];
  selectedCollectionSourceId: string;
  collectionSource: SavedSearchSourceItem | null;
  collectionBackedOff: boolean;
  collectionUnavailableMessage: string;
  canCollect: boolean;
};

export type SavedSearchesManagerSectionProps = {
  profileId: string;
  searchProfiles: SavedSearchItem[];
  loading?: boolean;
  busy?: boolean;
  editingSearchId: string;
  storageUnavailable?: boolean;
  storageErrorMessage?: string;
  otherProfileUnresolved?: boolean;
  unresolvedNotices: UnresolvedCollectionNotice[];
  searchScheduleDrafts: Record<string, SavedSearchScheduleValue>;
  getSavedSchedule: (search: SavedSearchItem) => SavedSearchScheduleValue;
  getCollectionState: (search: SavedSearchItem) => SavedSearchCollectionRowState;
  onSelectCollectionSource: (searchId: string, sourceId: string) => void;
  onCollectSearch: (search: SavedSearchItem, sourceId: string) => void;
  onEditSearch: (search: SavedSearchItem) => void;
  onToggleEnabled: (search: SavedSearchItem) => void;
  onDeleteSearch: (search: SavedSearchItem) => void;
  onScheduleDraftChange: (
    searchId: string,
    saved: SavedSearchScheduleValue,
    next: SavedSearchScheduleValue,
  ) => void;
  onSaveSchedule: (search: SavedSearchItem, schedule: SavedSearchScheduleValue) => void;
  onNewSearch?: () => void;
  editorSlot?: React.ReactNode;
  analyticsSlot?: React.ReactNode;
};

export function SavedSearchesManagerSection({
  profileId,
  searchProfiles,
  loading = false,
  busy = false,
  editingSearchId,
  storageUnavailable = false,
  storageErrorMessage = 'Pending collection storage is unavailable.',
  otherProfileUnresolved = false,
  unresolvedNotices,
  searchScheduleDrafts,
  getSavedSchedule,
  getCollectionState,
  onSelectCollectionSource,
  onCollectSearch,
  onEditSearch,
  onToggleEnabled,
  onDeleteSearch,
  onScheduleDraftChange,
  onSaveSchedule,
  onNewSearch,
  editorSlot,
  analyticsSlot,
}: SavedSearchesManagerSectionProps) {
  const [compactViewport, setCompactViewport] = useState<boolean>(() => isCompactViewport());
  const [scheduleOpenOverrides, setScheduleOpenOverrides] = useState<Record<string, boolean>>({});
  const [editorOpenOverrides, setEditorOpenOverrides] = useState<Record<string, boolean>>({});

  useEffect(() => {
    if (typeof window === 'undefined') return;
    const updateViewport = () => setCompactViewport(isCompactViewport());
    window.addEventListener('resize', updateViewport);
    return () => window.removeEventListener('resize', updateViewport);
  }, []);

  const defaultScheduleOpen = !compactViewport;
  const editorPreferenceKey = compactViewport ? 'compact' : 'wide';
  const editorDefaultOpen = !compactViewport || searchProfiles.length === 0;
  const isEditorOpen = Boolean(editingSearchId) || searchProfiles.length === 0
    || (editorOpenOverrides[editorPreferenceKey] ?? editorDefaultOpen);

  const toggleSchedule = (searchId: string) => {
    setScheduleOpenOverrides(current => ({
      ...current,
      [searchId]: !(current[searchId] ?? defaultScheduleOpen),
    }));
  };
  const setEditorOpen = (open: boolean) => {
    setEditorOpenOverrides(current => ({ ...current, [editorPreferenceKey]: open }));
  };

  return (
    <section className="panel saved-searches-manager ledger-section" aria-labelledby="automation">
      <div className="ledger-section-heading">
        <div>
          <h2 id="automation" data-first-run-anchor="configure-desired-jobs">
            Scheduled search profiles
          </h2>
          <p>
            Profiles are data-driven. The scheduler evaluates each enabled source independently and queues durable discovery work when it is due.
          </p>
        </div>
        <div className="ledger-section-action">
          <StatusChip variant="attribute">{searchProfiles.length} saved</StatusChip>
          {profileId && searchProfiles.length > 0 && (
            <Button
              type="button"
              variant="primary"
              size="small"
              className="saved-search-action saved-search-action-new"
              onClick={() => {
                setEditorOpen(true);
                onNewSearch?.();
              }}
            >
              New search profile
            </Button>
          )}
        </div>
      </div>

      {storageUnavailable && (
        <ErrorState
          title="Collection storage unavailable"
          problem={storageErrorMessage}
          recovery="Resolve browser storage restrictions before starting another collection."
        />
      )}

      {otherProfileUnresolved && (
        <div className="saved-search-notice-row" role="status">
          <p>
            Another profile has an unresolved collection. Select that profile to reconcile its original request before collecting again.
          </p>
        </div>
      )}

      {unresolvedNotices.map(notice => (
        <div
          key={notice.key}
          className="saved-search-notice-row"
          role="status"
          aria-label="Unresolved saved-search collection"
        >
          <p>
            A collection for {notice.searchName} from {notice.sourceName} is unresolved. Reconcile its original request before starting another collection. Reconciliation only reads saved status.
          </p>
          <Button
            type="button"
            variant="secondary"
            size="small"
            disabled={busy}
            onClick={notice.onReconcile}
          >
            Reconcile collection
          </Button>
        </div>
      ))}

      {loading ? (
        <SkeletonRows count={3} />
      ) : searchProfiles.length === 0 ? (
        <EmptyState
          title="No saved search profiles yet"
          reason={
            profileId
              ? 'Create a saved search below or load an example preset. Scheduled discovery stays off until you enable it.'
              : 'Select or create a career profile before adding a scheduled search.'
          }
        />
      ) : (
        <div className="saved-searches-table-wrap">
          <RecordTable label="Saved search profiles">
            <RecordHeader columns={['Search and criteria', 'Status', 'Scope', 'Actions']} />
            {searchProfiles.map(search => {
              const viewOnly = isViewOnly(search);
              const savedSchedule = getSavedSchedule(search);
              const hasScheduleDraft = Boolean(searchScheduleDrafts[search.id]);
              const schedule = searchScheduleDrafts[search.id] || savedSchedule;
              const scheduleOpen = !viewOnly && (hasScheduleDraft
                || (scheduleOpenOverrides[search.id] ?? defaultScheduleOpen));
              const collection = getCollectionState(search);
              const locationMeta = formatLocationMeta(search);
              const optionalSkills = displayTechnologySkillPreferences(search.criteria.optional_skills);
              const scheduler = search.scheduler || search.criteria.scheduler;
              const rowState = viewOnly ? 'is-view-only' : search.enabled ? 'is-enabled' : 'is-paused';

              return (
                <div
                  key={search.id}
                  className={`document saved-search-entry ${rowState}${search.id === editingSearchId ? ' is-editing' : ''}`}
                  role="rowgroup"
                >
                  <RecordRow selected={search.id === editingSearchId}>
                    <RecordCell className="saved-search-cell-primary">
                      <div className="saved-search-primary-block">
                        <strong>{search.name}</strong>
                        <p className="saved-search-criteria">{formatCriteriaSummary(search)}</p>
                        {locationMeta && <p className="saved-search-meta">{locationMeta}</p>}
                        {optionalSkills.length > 0 && (
                          <p className="saved-search-meta">
                            Optional technology preferences: {optionalSkills.join(', ')}
                          </p>
                        )}
                        {!viewOnly && collection.collectionSources.length > 1 && (
                          <div className="saved-search-collection-inline">
                            <label>
                              Collection source for {search.name}
                              <select
                                aria-label={`Collection source for ${search.name}`}
                                value={collection.selectedCollectionSourceId}
                                disabled={busy || !search.enabled || search.profile_id !== profileId}
                                onChange={event =>
                                  onSelectCollectionSource(search.id, event.currentTarget.value)
                                }
                              >
                                <option value="">Choose a source</option>
                                {collection.collectionSources.map(source => (
                                  <option key={source.id} value={source.id}>
                                    {source.name}
                                  </option>
                                ))}
                              </select>
                            </label>
                          </div>
                        )}
                        {!viewOnly && collection.collectionUnavailableMessage && (
                          <p className="saved-search-meta" role="status">
                            {collection.collectionUnavailableMessage}
                          </p>
                        )}
                        {!viewOnly && collection.collectionBackedOff && (
                          <p className="saved-search-meta" role="status">
                            This source is in backoff. Wait before collecting again.
                          </p>
                        )}
                      </div>
                    </RecordCell>
                    <RecordCell className="saved-search-cell-status">
                      <div className="saved-search-status-stack">
                        {viewOnly ? (
                          <StatusChip variant="attribute">View only</StatusChip>
                        ) : search.enabled ? (
                          <StatusChip variant="current" icon="check">Search enabled</StatusChip>
                        ) : (
                          <StatusChip variant="stale" icon="clock">Search paused</StatusChip>
                        )}
                        {!viewOnly && (
                          <span className="saved-search-meta">{formatIntervalSummary(scheduler)}</span>
                        )}
                      </div>
                    </RecordCell>
                    <RecordCell className="saved-search-cell-scope">
                      <div className="saved-search-scope-block">
                        <span>
                          {viewOnly
                            ? 'Shows jobs already in this workspace.'
                            : search.source_ids.length
                              ? `${search.source_ids.length} selected source(s)`
                              : 'All enabled sources'}
                        </span>
                        {!viewOnly && (
                          <time className="saved-search-meta num" dateTime={search.updated_at}>
                            Updated {formatDate(search.updated_at)}
                          </time>
                        )}
                      </div>
                    </RecordCell>
                    <RecordCell className="saved-search-cell-actions">
                      <div className="saved-search-row-actions">
                        {!viewOnly && (
                          <Button
                            type="button"
                            variant="secondary"
                            size="small"
                            className="saved-search-action saved-search-action-collect"
                            disabled={busy || !collection.canCollect}
                            onClick={() => {
                              if (collection.collectionSource) {
                                onCollectSearch(search, collection.collectionSource.id);
                              }
                            }}
                          >
                            {collection.collectionSource
                              ? `Collect ${search.name} from ${collection.collectionSource.name}`
                              : 'Collect for this search'}
                          </Button>
                        )}
                        {!viewOnly && (
                          <>
                            <Button
                              type="button"
                              variant="quiet"
                              size="small"
                              className="saved-search-action saved-search-action-toggle"
                              disabled={busy}
                              onClick={() => onToggleEnabled(search)}
                            >
                              {search.enabled ? 'Pause search' : 'Resume search'}
                            </Button>
                            <Button
                              type="button"
                              variant="quiet"
                              size="small"
                              className="saved-search-action saved-search-action-edit"
                              disabled={busy}
                              onClick={() => {
                                setEditorOpen(true);
                                onEditSearch(search);
                              }}
                            >
                              Edit search
                            </Button>
                            <Button
                              type="button"
                              variant="quiet"
                              size="small"
                              className="saved-search-action saved-search-action-schedule"
                              aria-expanded={scheduleOpen}
                              onClick={() => toggleSchedule(search.id)}
                            >
                              {scheduleOpen ? 'Hide schedule' : 'Schedule'}
                            </Button>
                            {search.profile_id === profileId && (
                              <Button
                                type="button"
                                variant="danger"
                                size="small"
                                className="saved-search-action saved-search-action-delete"
                                aria-label={`Delete saved search ${search.name}`}
                                disabled={busy}
                                onClick={() => onDeleteSearch(search)}
                              >
                                Delete search
                              </Button>
                            )}
                          </>
                        )}
                        {viewOnly && (
                          <Button
                            type="button"
                            variant="quiet"
                            size="small"
                            className="saved-search-action saved-search-action-edit"
                            disabled={busy}
                            onClick={() => {
                              setEditorOpen(true);
                              onEditSearch(search);
                            }}
                          >
                            Edit search
                          </Button>
                        )}
                      </div>
                    </RecordCell>
                  </RecordRow>

                  {scheduleOpen && (
                    <div className="saved-search-schedule-drawer">
                      <SavedSearchSchedule
                        searchName={search.name}
                        enabled={schedule.enabled}
                        interval={schedule.interval}
                        window={schedule.window}
                        disabled={busy}
                        onChange={next => onScheduleDraftChange(search.id, savedSchedule, next)}
                      />
                      {hasScheduleDraft && (
                        <div className="saved-search-schedule-actions">
                          <Button
                            type="button"
                            variant="primary"
                            size="small"
                            disabled={
                              busy ||
                              (Boolean(schedule.window) &&
                                !isValidSavedSearchScheduleWindow(schedule.window))
                            }
                            onClick={() => onSaveSchedule(search, schedule)}
                          >
                            Save schedule
                          </Button>
                        </div>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </RecordTable>
        </div>
      )}

      {editorSlot && (
        <div className="saved-search-editor-wrap" id="saved-search-editor">
          <div className="saved-search-editor-header">
            <div>
              <h3>{editingSearchId ? 'Edit saved search' : 'Create a saved search'}</h3>
              <p>
                Configure titles, remote preferences, and location scope. Scheduled discovery stays off until you enable it on a saved search.
              </p>
            </div>
            {profileId && searchProfiles.length > 0 && !editingSearchId && (
              <Button
                type="button"
                variant="quiet"
                size="small"
                className="saved-search-action saved-search-editor-toggle"
                aria-expanded={isEditorOpen}
                aria-controls={isEditorOpen ? 'saved-search-editor-body' : undefined}
                onClick={() => setEditorOpen(!isEditorOpen)}
              >
                {isEditorOpen ? 'Hide form' : 'Show form'}
              </Button>
            )}
          </div>
          {isEditorOpen && (
            <div className="saved-search-editor-body" id="saved-search-editor-body">
              {editorSlot}
            </div>
          )}
        </div>
      )}

      {analyticsSlot && <div className="saved-search-analytics-wrap">{analyticsSlot}</div>}
    </section>
  );
}
