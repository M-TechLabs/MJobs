// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { fireEvent, within } from '@testing-library/dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { JobsWorkspace } from './jobs-workspace';

function stubMatchMedia(mobile: boolean) {
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches: query.includes('max-width: 780px') ? mobile : false,
    media: query, addEventListener: () => undefined, removeEventListener: () => undefined,
  }));
}
function immediateFrameStub() {
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => { callback(0); return 0; });
  vi.stubGlobal('cancelAnimationFrame', () => undefined);
}

function mount(node: React.ReactNode) {
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  act(() => root.render(node));
  return { host, cleanup: () => { act(() => root.unmount()); host.remove(); } };
}

afterEach(() => vi.unstubAllGlobals());

describe('JobsWorkspace on-demand detail', () => {
  it('keeps the list full-width at rest and shows a quiet placeholder instead of an empty detail pane', () => {
    stubMatchMedia(false);
    const onBack = vi.fn();
    const { host, cleanup } = mount(<JobsWorkspace
      list={<div className="job-list"/>}
      detail={null}
      emptyDetail={<div className="empty-state"><h2>A closer look.</h2><p>Select a role.</p></div>}
      detailLabel="Job detail"
      mobileDetailOpen={false}
      onBack={onBack}
    />);
    expect(host.querySelector('.jobs-workspace.no-detail')).toBeTruthy();
    expect(host.querySelector('.jobs-detail-pane')).toBeNull();
    expect(host.querySelector('.jobs-detail-placeholder .empty-state')).toBeTruthy();
    expect(within(host).getByRole('heading', { name: 'A closer look.' })).toBeTruthy();
    expect(onBack).not.toHaveBeenCalled();
    cleanup();
  });

  it('renders the selected detail beside the list on desktop without stealing row focus', () => {
    stubMatchMedia(false);
    immediateFrameStub();
    const onBack = vi.fn();
    const { host, cleanup } = mount(<div>
      <button type="button" className="job-card" data-job-id="a">Row A</button>
      <JobsWorkspace
        list={<div className="job-list"/>}
        detail={<h2>Senior Product Designer</h2>}
        detailLabel="Job detail"
        detailKey="a"
        mobileDetailOpen
        onBack={onBack}
      />
    </div>);
    const row = host.querySelector<HTMLButtonElement>('.job-card')!;
    row.focus();
    expect(host.querySelector('.jobs-workspace.has-detail')).toBeTruthy();
    expect(host.querySelector('.jobs-workspace.is-mobile-detail')).toBeNull();
    expect(host.querySelector('.jobs-detail-pane')).toBeTruthy();
    expect(within(host).getByRole('region', { name: 'Job detail' })).toBeTruthy();
    expect(document.activeElement).toBe(row);
    cleanup();
  });

  it('gives mobile detail an explicit Back to jobs control with focus', () => {
    stubMatchMedia(true);
    immediateFrameStub();
    const onBack = vi.fn();
    const { host, cleanup } = mount(<JobsWorkspace
      list={<div className="job-list"/>}
      detail={<h2>Senior Product Designer</h2>}
      detailLabel="Job detail"
      detailKey="a"
      mobileDetailOpen
      onBack={onBack}
    />);
    expect(host.querySelector('.jobs-workspace.is-mobile-detail')).toBeTruthy();
    const back = within(host).getByRole('button', { name: 'Back to jobs' });
    expect(document.activeElement).toBe(back);
    fireEvent.click(back);
    expect(onBack).toHaveBeenCalledOnce();
    cleanup();
  });
});
