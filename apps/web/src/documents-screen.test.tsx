// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ArchivableDocument } from './document-archive';

const { apiMock } = vi.hoisted(() => ({ apiMock: vi.fn() }));
vi.mock('./api', () => ({
  api: apiMock,
  resumeMediaType: (filename: string) =>
    filename.endsWith('.txt') ? 'text/plain' : 'application/octet-stream',
}));

import { DocumentsScreen } from './documents-screen';

const activeDoc: ArchivableDocument = {
  id: 'doc-active',
  profileId: 'profile-1',
  applicationId: 'app-1',
  revisionId: 'rev-1',
  label: 'Platform resume · version 1',
  kind: 'resume',
  archivedAt: null,
};

const archivedDoc: ArchivableDocument = {
  id: 'doc-archived',
  profileId: 'profile-1',
  applicationId: 'app-2',
  revisionId: 'rev-2',
  label: 'Cover letter · version 1',
  kind: 'cover letter',
  archivedAt: '2026-12-10T12:00:00Z',
};

const libraryResponse = {
  uploaded: [
    {
      id: 'rev-u1',
      revision_id: 'rev-u1',
      profile_id: 'profile-1',
      series_id: 'series-1',
      document_kind: 'BASE_RESUME',
      label: 'Morgan Example Base Resume',
      filename: 'morgan-resume.txt',
      version: 1,
      format: 'txt',
      sha256: 'a'.repeat(64),
      version_created_at: '2026-12-15T12:00:00Z',
    },
  ],
  generated: [],
};

let host: HTMLDivElement;
let root: Root;

async function settle() {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
}

function renderScreen(overrides: Partial<React.ComponentProps<typeof DocumentsScreen>> = {}) {
  const props: React.ComponentProps<typeof DocumentsScreen> = {
    profileId: 'profile-1',
    profileSaved: true,
    resumes: [],
    busy: false,
    action: async (_label, run) => run(),
    onBaseStored: async () => undefined,
    onEditApplication: vi.fn(),
    archiveDocuments: [activeDoc, archivedDoc],
    archiveLoading: false,
    archiveBusy: false,
    archiveError: '',
    onRefreshArchive: vi.fn(),
    onArchiveDocument: vi.fn(),
    onRestoreDocument: vi.fn(),
    onOpenProfile: vi.fn(),
    ...overrides,
  };
  return act(async () => {
    root.render(<DocumentsScreen {...props} />);
  });
}

beforeEach(() => {
  localStorage.clear();
  (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean })
    .IS_REACT_ACT_ENVIRONMENT = true;
  apiMock.mockReset().mockImplementation(async (path: string) => {
    if (path.endsWith('/document-library')) return libraryResponse;
    if (path.endsWith('/ats-resume-compatibility/profiles')) {
      return {
        owner_profile_id: 'profile-1',
        as_of: null,
        supported_ats_providers: [],
        profiles: [],
      };
    }
    if (path.endsWith('/linkedin-exports')) {
      return { profile_id: 'profile-1', imports: [] };
    }
    throw new Error(`Unexpected API path: ${path}`);
  });
  host = document.createElement('div');
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.restoreAllMocks();
  localStorage.clear();
});

describe('DocumentsScreen (Career Ledger)', () => {
  it('shows EmptyState when no profile is selected and routes to Profile', async () => {
    const onOpenProfile = vi.fn();
    await renderScreen({ profileId: '', profileSaved: false, onOpenProfile });
    expect(host.querySelector('.empty-state')).not.toBeNull();
    expect(host.textContent).toContain('Select or create a profile to view its documents.');
    expect(host.querySelector('.documents-scope-strip')).toBeNull();
    const button = Array.from(host.querySelectorAll('button')).find(
      item => item.textContent === 'Open profile',
    )!;
    await act(async () => button.click());
    expect(onOpenProfile).toHaveBeenCalledOnce();
  });

  it('renders Career Ledger sections without legacy panel or alert boxes', async () => {
    await renderScreen();
    await settle();
    expect(host.querySelector('.panel')).toBeNull();
    expect(host.querySelector('.alert')).toBeNull();
    expect(host.querySelector('[aria-label="Document library"]')).not.toBeNull();
    expect(host.querySelector('[aria-label="Document archive"]')).not.toBeNull();
    expect(host.querySelector(`[aria-label="Resume compatibility (MJobs' own parser)"]`)).not.toBeNull();
    expect(host.querySelector('[aria-label="LinkedIn profile export review"]')).not.toBeNull();
    const summary = host.querySelector('.documents-scope-strip');
    expect(summary?.textContent).toContain('Uploaded files1');
    expect(summary?.textContent).toContain('Active in archive1');
    expect(summary?.textContent).toContain('Archived1');
    expect(summary?.textContent).toContain('Local only · unverified until reviewed');
  });

  it('switches the Documents surface to Spanish and remembers the locale', async () => {
    await renderScreen();
    const selector = host.querySelector<HTMLSelectElement>('select[aria-label="Language"]')!;
    selector.value = 'es';
    await act(async () => selector.dispatchEvent(new Event('change', { bubbles: true })));
    expect(host.textContent).toContain('Currículos y cartas de presentación');
    expect(host.textContent).toContain('Archivos subidos');
    expect(host.textContent).toContain('Solo local · sin verificar hasta su revisión');
    expect(host.querySelector('.documents-scope-strip')?.getAttribute('aria-label'))
      .toBe('Resumen del inventario de documentos');
    expect(localStorage.getItem('mjobs.ui.locale')).toBe('es');
    expect(document.documentElement.lang).toBe('es');
    expect(host.querySelector('select[aria-label="Idioma"]')).not.toBeNull();
    // Child Documents components follow the shared locale without changing behavior.
    expect(host.querySelector('[aria-label="Biblioteca de documentos"]')).not.toBeNull();
    expect(host.querySelector('[aria-label="Archivo de documentos"]')).not.toBeNull();
    expect(host.querySelector('[aria-label="Compatibilidad del currículo (analizador de MJobs)"]')).not.toBeNull();
    expect(host.querySelector('[aria-label="Revisión de exportación de perfil de LinkedIn"]')).not.toBeNull();
  });

  it('uses the browser language when no locale is stored and exposes it on the document root', async () => {
    const language = vi.spyOn(window.navigator, 'language', 'get').mockReturnValue('es-MX');
    await renderScreen();
    expect(host.textContent).toContain('Currículos y cartas de presentación');
    expect(localStorage.getItem('mjobs.ui.locale')).toBe('es');
    expect(document.documentElement.lang).toBe('es');
    language.mockRestore();
  });

  it('localizes the empty profile state after the locale changes', async () => {
    await renderScreen({ profileId: '', profileSaved: false });
    const selector = host.querySelector<HTMLSelectElement>('select[aria-label="Language"]')!;
    selector.value = 'es';
    await act(async () => selector.dispatchEvent(new Event('change', { bubbles: true })));
    expect(host.textContent).toContain('Ningún perfil seleccionado');
    expect(host.textContent).toContain('Selecciona o crea un perfil para ver sus documentos.');
    expect(host.textContent).toContain('Abrir perfil');
    expect(host.querySelector('.documents-screen')?.getAttribute('aria-label')).toBe('Pantalla de documentos');
  });

  it('filters archive revisions between All, Active, and Archived', async () => {
    await renderScreen();
    await settle();
    const archive = host.querySelector('[aria-label="Document archive"]')!;
    expect(archive.querySelectorAll('article')).toHaveLength(2);

    const activeBtn = Array.from(archive.querySelectorAll('button')).find(
      btn => btn.textContent === 'Active (1)',
    )!;
    await act(async () => activeBtn.click());
    expect(activeBtn.getAttribute('aria-pressed')).toBe('true');
    expect(archive.querySelectorAll('article')).toHaveLength(1);
    expect(archive.textContent).toContain('Platform resume · version 1');

    const archivedBtn = Array.from(archive.querySelectorAll('button')).find(
      btn => btn.textContent === 'Archived (1)',
    )!;
    await act(async () => archivedBtn.click());
    expect(archivedBtn.getAttribute('aria-pressed')).toBe('true');
    expect(archive.querySelectorAll('article')).toHaveLength(1);
    expect(archive.textContent).toContain('Cover letter · version 1');

    const allBtn = Array.from(archive.querySelectorAll('button')).find(
      btn => btn.textContent === 'All (2)',
    )!;
    await act(async () => allBtn.click());
    expect(archive.querySelectorAll('article')).toHaveLength(2);
  });

  it('focuses the upload Document type control from the primary header button', async () => {
    await renderScreen();
    await settle();
    const uploadBtn = Array.from(host.querySelectorAll('button')).find(
      btn => btn.textContent === 'Upload document',
    )!;
    await act(async () => uploadBtn.click());
    expect(document.activeElement).toBe(
      host.querySelector('select[aria-label="Document type"]'),
    );
  });

  it('shows SkeletonRows while archive is loading and ErrorState when loading fails', async () => {
    await renderScreen({ archiveDocuments: [], archiveLoading: true });
    await settle();
    expect(host.querySelector('.skeleton-rows[role="status"]')).not.toBeNull();

    const onRefreshArchive = vi.fn();
    await renderScreen({
      archiveDocuments: [],
      archiveLoading: false,
      archiveError: 'Network unavailable.',
      onRefreshArchive,
    });
    await settle();
    const errorState = host.querySelector('.error-state[role="alert"]')!;
    expect(errorState.textContent).toContain('Could not load the document archive');
    expect(errorState.textContent).toContain('Network unavailable.');
    const retry = Array.from(errorState.querySelectorAll('button')).find(
      btn => btn.textContent === 'Refresh document archive',
    )!;
    await act(async () => retry.click());
    expect(onRefreshArchive).toHaveBeenCalledOnce();
  });
});
