// @vitest-environment jsdom
import { existsSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { fireEvent, within } from '@testing-library/dom';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import {
  SavedSearchQuickLedger,
  SavedSearchesManagerSection,
  type SavedSearchItem,
} from './saved-searches-panel';

const scheduledSearch: SavedSearchItem = {
  id: 'search-1',
  profile_id: 'profile-1',
  name: 'Remote data and platform roles',
  enabled: true,
  scheduler: { enabled: true, interval_seconds: 3600 },
  criteria: {
    include_titles: ['Platform Engineer', 'Data Engineer'],
    remote: 'REQUIRED',
    employment_types: ['FULL_TIME'],
    remote_residence_state: 'OK',
    optional_skills: ['AZURE'],
  },
  source_ids: [],
  created_at: '2026-12-10T10:00:00Z',
  updated_at: '2026-12-20T08:00:00Z',
};

const snapshotSearch: SavedSearchItem = {
  id: 'search-2',
  profile_id: 'profile-1',
  name: 'Python remote snapshot',
  enabled: false,
  criteria: {
    include_titles: [],
    remote: 'ANY',
    employment_types: [],
    job_filters: { q: 'python' },
  },
  source_ids: ['source-1'],
  created_at: '2026-12-11T10:00:00Z',
  updated_at: '2026-12-19T08:00:00Z',
};

const defaultCollection = {
  collectionSources: [{ id: 'source-1', name: 'Loopback Fixture', enabled: true }],
  selectedCollectionSourceId: 'source-1',
  collectionSource: { id: 'source-1', name: 'Loopback Fixture', enabled: true },
  collectionBackedOff: false,
  collectionUnavailableMessage: '',
  canCollect: true,
};

describe('SavedSearchQuickLedger', () => {
  it('renders saved searches directly inside #saved-searches with Career Ledger grammar and safety copy', () => {
    const html = renderToStaticMarkup(
      <SavedSearchQuickLedger
        profileId="profile-1"
        searchProfiles={[scheduledSearch, snapshotSearch]}
        selectedSearchProfileId="search-1"
        savedJobSearchName="Remote Python roles"
        onNameChange={() => {}}
        onSaveCurrentFilters={() => {}}
        onSelectSearch={() => {}}
        onToggleEnabled={() => {}}
        onEditSearch={() => {}}
        onDeleteSearch={() => {}}
        onManageInSources={() => {}}
      />,
    );

    expect(html).toContain('id="saved-searches"');
    expect(html).toContain('2 saved');
    expect(html).toContain('role="table"');
    expect(html).toContain('Remote data and platform roles');
    expect(html).toContain('Python remote snapshot');
    expect(html).toContain('Search enabled');
    expect(html).toContain('View only');
    expect(html).toContain('Every 1 hour');
    expect(html).toContain('Optional skills: Azure');
    expect(html).toContain('aria-current="true"');
    expect(html).toContain('Manual review only. Saved searches discover postings locally and never submit applications.');
  });

  it('renders loading, empty, and error states without falling back to bare text', () => {
    const loadingHtml = renderToStaticMarkup(
      <SavedSearchQuickLedger
        profileId="profile-1"
        searchProfiles={[]}
        selectedSearchProfileId=""
        loading
        savedJobSearchName=""
        onNameChange={() => {}}
        onSaveCurrentFilters={() => {}}
        onSelectSearch={() => {}}
        onToggleEnabled={() => {}}
        onEditSearch={() => {}}
        onDeleteSearch={() => {}}
        onManageInSources={() => {}}
      />,
    );
    expect(loadingHtml).toContain('aria-label="Loading records"');

    const emptyHtml = renderToStaticMarkup(
      <SavedSearchQuickLedger
        profileId="profile-1"
        searchProfiles={[]}
        selectedSearchProfileId=""
        storageUnavailable
        savedJobSearchName=""
        onNameChange={() => {}}
        onSaveCurrentFilters={() => {}}
        onSelectSearch={() => {}}
        onToggleEnabled={() => {}}
        onEditSearch={() => {}}
        onDeleteSearch={() => {}}
        onManageInSources={() => {}}
      />,
    );
    expect(emptyHtml).toContain('No saved searches yet');
    expect(emptyHtml).toContain('role="alert"');
    expect(emptyHtml).toContain('Collection history storage unavailable');
  });

  it('wires apply, pause, edit, delete, and save callbacks cleanly', () => {
    const container = document.createElement('div');
    document.body.append(container);
    const root = createRoot(container);
    const onSaveCurrentFilters = vi.fn();
    const onSelectSearch = vi.fn();
    const onToggleEnabled = vi.fn();
    const onEditSearch = vi.fn();
    const onDeleteSearch = vi.fn();

    act(() => {
      root.render(
        <SavedSearchQuickLedger
          profileId="profile-1"
          searchProfiles={[scheduledSearch]}
          selectedSearchProfileId=""
          savedJobSearchName="Platform roles"
          onNameChange={() => {}}
          onSaveCurrentFilters={onSaveCurrentFilters}
          onSelectSearch={onSelectSearch}
          onToggleEnabled={onToggleEnabled}
          onEditSearch={onEditSearch}
          onDeleteSearch={onDeleteSearch}
          onManageInSources={() => {}}
        />,
      );
    });

    fireEvent.click(within(container).getByRole('button', { name: 'Save current filters' }));
    fireEvent.click(within(container).getByRole('button', { name: 'Apply' }));
    fireEvent.click(within(container).getByRole('button', { name: 'Pause' }));
    fireEvent.click(within(container).getByRole('button', { name: 'Edit' }));
    fireEvent.click(within(container).getByRole('button', { name: 'Delete saved search Remote data and platform roles' }));

    expect(onSaveCurrentFilters).toHaveBeenCalledOnce();
    expect(onSelectSearch).toHaveBeenCalledExactlyOnceWith('search-1');
    expect(onToggleEnabled).toHaveBeenCalledExactlyOnceWith(scheduledSearch);
    expect(onEditSearch).toHaveBeenCalledExactlyOnceWith(scheduledSearch);
    expect(onDeleteSearch).toHaveBeenCalledExactlyOnceWith(scheduledSearch);

    act(() => root.unmount());
    container.remove();
  });
});

describe('SavedSearchesManagerSection', () => {
  it('renders the saved search table before the create/edit editor, keeps contract landmarks visible by default, and toggles cleanly', () => {
    const container = document.createElement('div');
    document.body.append(container);
    const root = createRoot(container);

    act(() => {
      root.render(
        <SavedSearchesManagerSection
          profileId="profile-1"
          searchProfiles={[scheduledSearch]}
          editingSearchId=""
          unresolvedNotices={[]}
          searchScheduleDrafts={{}}
          getSavedSchedule={() => ({ enabled: true, interval: 3600, window: null })}
          getCollectionState={() => defaultCollection}
          onSelectCollectionSource={() => {}}
          onCollectSearch={() => {}}
          onEditSearch={() => {}}
          onToggleEnabled={() => {}}
          onDeleteSearch={() => {}}
          onScheduleDraftChange={() => {}}
          onSaveSchedule={() => {}}
          editorSlot={<form aria-label="Search editor form"><button type="submit">Save search</button></form>}
        />,
      );
    });

    const html = container.innerHTML;
    const tableIndex = html.indexOf('role="table"');
    const editorIndex = html.indexOf('Create a saved search');
    expect(tableIndex).toBeGreaterThan(-1);
    expect(editorIndex).toBeGreaterThan(tableIndex);
    // Semantic landmarks preserved for existing browser suites
    expect(container.querySelector('section.panel.saved-searches-manager')).not.toBeNull();
    expect(container.querySelector('.document.saved-search-entry[role="rowgroup"]')).not.toBeNull();
    // Editor and schedule region stay open by default so existing contracts remain visible
    expect(container.querySelector('form[aria-label="Search editor form"]')).not.toBeNull();
    expect(html).toContain('Interval (seconds)');

    act(() => {
      fireEvent.click(within(container).getByRole('button', { name: 'Hide schedule' }));
    });
    expect(container.innerHTML).not.toContain('Interval (seconds)');

    act(() => {
      fireEvent.click(within(container).getByRole('button', { name: 'Schedule' }));
    });
    expect(container.innerHTML).toContain('Interval (seconds)');

    act(() => {
      fireEvent.click(within(container).getByRole('button', { name: 'Hide form' }));
    });
    expect(container.querySelector('form[aria-label="Search editor form"]')).toBeNull();

    act(() => {
      fireEvent.click(within(container).getByRole('button', { name: 'Show form' }));
    });
    expect(container.querySelector('form[aria-label="Search editor form"]')).not.toBeNull();

    act(() => root.unmount());
    container.remove();
  });

  it('uses only semantic Career Ledger tokens in saved-searches.css (no raw hex values)', () => {
    const cssPath = existsSync(resolve('apps/web/src/saved-searches.css'))
      ? resolve('apps/web/src/saved-searches.css')
      : resolve('src/saved-searches.css');
    const css = readFileSync(cssPath, 'utf8').replace(/\/\*[\s\S]*?\*\//g, '');
    expect(css).not.toMatch(/#[0-9A-Fa-f]{3,8}\b/);
    expect(css).not.toMatch(/rgba?\(/);
  });
});
