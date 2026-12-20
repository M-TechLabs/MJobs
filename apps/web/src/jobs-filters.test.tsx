// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { fireEvent, within } from '@testing-library/dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { JobsFiltersBar } from './jobs-filters';

function stubMatchMedia(mobile: boolean) {
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches: query.includes('max-width: 780px') ? mobile : false,
    media: query,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  }));
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('JobsFiltersBar progressive disclosure', () => {
  it('keeps desktop filters and visibility toggles directly visible by default and allows collapsing', () => {
    stubMatchMedia(false);
    const onClear = vi.fn();
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);

    act(() => root.render(<JobsFiltersBar
      advancedCount={2}
      totalActiveCount={3}
      savedSearchControl={<label>Saved search<select defaultValue=""><option value="">All jobs</option></select></label>}
      searchControl={<label>Search jobs<input type="search"/></label>}
      remoteControl={<label>Work location<select defaultValue=""><option value="">All</option></select></label>}
      sortControl={<label>Sort<select defaultValue="score"><option value="score">Score</option></select></label>}
      advancedFilters={<label>ATS<select defaultValue=""><option value="">All ATS</option></select></label>}
      visibilityControls={<label><input type="checkbox"/> Show hidden</label>}
      onClearFilters={onClear}
    />));

    // Default open on desktop so existing controls remain directly reachable.
    const hideTrigger = within(host).getByRole('button', { name: 'Hide filters (2)' });
    expect(hideTrigger.getAttribute('aria-expanded')).toBe('true');
    expect(within(host).getByLabelText('ATS')).toBeTruthy();
    expect(within(host).getByLabelText('Show hidden')).toBeTruthy();

    // Collapsing hides advanced filters while keeping visibility toggles accessible.
    act(() => { fireEvent.click(hideTrigger); });
    const openTrigger = within(host).getByRole('button', { name: 'Filters (2)' });
    expect(openTrigger.getAttribute('aria-expanded')).toBe('false');
    expect(within(host).queryByLabelText('ATS')).toBeNull();
    expect(within(host).getByLabelText('Show hidden')).toBeTruthy();

    // Re-expanding restores advanced filters.
    act(() => { fireEvent.click(openTrigger); });
    expect(within(host).getByLabelText('ATS')).toBeTruthy();

    act(() => { fireEvent.click(within(host).getByRole('button', { name: 'Clear filters' })); });
    expect(onClear).toHaveBeenCalledOnce();

    act(() => root.unmount());
    host.remove();
  });

  it('uses one Filters (n) dialog trigger on mobile, supports Clear/Show results, and returns focus on Escape', () => {
    stubMatchMedia(true);
    const onClear = vi.fn();
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);

    act(() => root.render(<JobsFiltersBar
      advancedCount={1}
      totalActiveCount={2}
      savedSearchControl={<label>Saved search<select defaultValue=""><option value="">All jobs</option></select></label>}
      searchControl={<label>Search jobs<input type="search"/></label>}
      remoteControl={<label>Work location<select defaultValue=""><option value="">All</option></select></label>}
      sortControl={<label>Sort<select defaultValue="score"><option value="score">Score</option></select></label>}
      advancedFilters={<label>ATS<select defaultValue=""><option value="">All ATS</option></select></label>}
      visibilityControls={<label><input type="checkbox"/> Show hidden</label>}
      onClearFilters={onClear}
    />));

    const trigger = within(host).getByRole('button', { name: 'Filters (2)' });
    expect(within(host).queryByLabelText('Saved search')).toBeNull();
    trigger.focus();

    act(() => { fireEvent.click(trigger); });
    const dialog = within(host).getByRole('dialog', { name: 'Filters' });
    expect(within(dialog).getByLabelText('Saved search')).toBeTruthy();
    expect(within(dialog).getByLabelText('ATS')).toBeTruthy();
    expect(within(dialog).getByLabelText('Show hidden')).toBeTruthy();

    act(() => { fireEvent.click(within(dialog).getByRole('button', { name: 'Clear filters' })); });
    expect(onClear).toHaveBeenCalledOnce();

    act(() => { fireEvent.keyDown(dialog, { key: 'Escape' }); });
    expect(document.activeElement).toBe(trigger);

    act(() => { fireEvent.click(trigger); });
    const reopened = within(host).getByRole('dialog', { name: 'Filters' });
    act(() => { fireEvent.click(within(reopened).getByRole('button', { name: 'Show results' })); });
    expect(document.activeElement).toBe(trigger);

    act(() => root.unmount());
    host.remove();
  });
});
