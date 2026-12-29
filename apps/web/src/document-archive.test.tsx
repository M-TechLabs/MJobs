// @vitest-environment jsdom
import React from 'react';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { DocumentArchive, type ArchivableDocument } from './document-archive';

const active:ArchivableDocument={
  id:'document-1',profileId:'profile-1',applicationId:'application-1',revisionId:'revision-1',
  label:'Platform resume',kind:'resume',archivedAt:null,
};
const archived:ArchivableDocument={
  id:'document-2',profileId:'profile-1',applicationId:'application-2',revisionId:'revision-2',
  label:'Cover letter version 2',kind:'cover letter',archivedAt:'2026-10-07T12:00:00Z',
};

describe('document archive',()=>{
  it('shows active and archived history states and offers clearly named review actions',()=>{
    const html=renderToStaticMarkup(<DocumentArchive documents={[active,archived]} onArchive={vi.fn()} onRestore={vi.fn()}/>);
    expect(html).toContain('Active');
    expect(html).toContain('available in active documents');
    expect(html).toContain('Archived');
    expect(html).toContain('archived ');
    expect(html).toContain('Archive after review');
    expect(html).toContain('Restore after review');
    expect(html).toContain('application application-1');
    expect(html).toContain('revision revision-1');
    expect(html).toContain('aria-label="Archive resume Platform resume for profile profile-1"');
    expect(html).toContain('aria-label="Restore cover letter Cover letter version 2 for profile profile-1"');
  });

  it('emits only the selected row, preserving profile, application, and revision scope',async()=>{
    const onArchive=vi.fn();const onRestore=vi.fn();
    (globalThis as typeof globalThis&{IS_REACT_ACT_ENVIRONMENT?:boolean}).IS_REACT_ACT_ENVIRONMENT=true;
    const host=document.createElement('div');document.body.append(host);
    const root=createRoot(host);
    try {
      await act(async()=>root.render(<DocumentArchive documents={[active,archived]} onArchive={onArchive} onRestore={onRestore}/>));
      const buttons=Array.from(host.querySelectorAll('button'));
      expect(buttons).toHaveLength(2);
      await act(async()=>buttons[0]!.click());
      await act(async()=>buttons[1]!.click());
      expect(onArchive).toHaveBeenCalledExactlyOnceWith(active);
      expect(onRestore).toHaveBeenCalledExactlyOnceWith(archived);
    } finally {
      await act(async()=>root.unmount());
      host.remove();
    }
  });

  it('disables archive and restore while a parent action is pending',()=>{
    const html=renderToStaticMarkup(<DocumentArchive documents={[active,archived]} busy onArchive={vi.fn()} onRestore={vi.fn()}/>);
    expect(html.match(/disabled=""/g)).toHaveLength(2);
  });
});
